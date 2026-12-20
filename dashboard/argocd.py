"""What's out of sync, as Argo CD's Diff tab shows it. The desired state lives only in Argo CD (rendered from Git by its
repo server), so this reads its API with one read-only token: ARGOCD_URL (one URL, or `ctx=url,ctx2=url` per cluster)
and ARGOCD_TOKEN (same forms). Everything else on the app page comes from the Application object itself.

One-time setup in Argo CD (argocd-cm: accounts.sre-dashboard: apiKey; argocd-rbac-cm: g, sre-dashboard, role:readonly),
then `argocd account generate-token --account sre-dashboard`.
"""
import difflib
import json
import ssl
import urllib.parse
import urllib.request

import yaml

from dashboard import demo
from dashboard.history import urls
from dashboard.kube import DEMO

NOISE = ("managedFields", "resourceVersion", "uid", "generation", "creationTimestamp")
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"


def api_configured(cluster):
    return bool(urls("ARGOCD_URL", cluster) and urls("ARGOCD_TOKEN", cluster))


def configured(cluster):
    return DEMO or api_configured(cluster)


def _clean(obj):
    """The parts worth comparing: no status, server-set metadata or Secret values."""
    if not obj:
        return None
    obj = {k: v for k, v in obj.items() if k != "status"}
    md = {k: v for k, v in (obj.get("metadata") or {}).items() if k not in NOISE}
    if LAST_APPLIED in (md.get("annotations") or {}):
        md["annotations"] = {k: v for k, v in md["annotations"].items() if k != LAST_APPLIED} or None
    obj["metadata"] = {k: v for k, v in md.items() if v is not None}
    if obj.get("kind") == "Secret":
        for key in ("data", "stringData"):
            if obj.get(key):
                obj[key] = {k: "(hidden)" for k in obj[key]}
    return obj


def _load(s):
    return json.loads(s) if s and s != "null" else None


def _api(cluster, path, params):
    base, token = urls("ARGOCD_URL", cluster), urls("ARGOCD_TOKEN", cluster)
    req = urllib.request.Request(f"{base}{path}?{urllib.parse.urlencode(params)}", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as r:
        return json.load(r)


def sync_windows(cluster, app):
    """Argo CD's own verdict on the app's sync windows right now: {"canSync": bool, "activeWindows": [...], ...}."""
    return _api(cluster, f"/api/v1/applications/{urllib.parse.quote(app['name'])}/syncwindows", {"appNamespace": app["namespace"]})


def diffs(cluster, app, allowed=lambda ns: True):
    """[{kind, namespace, name, change: added|removed|changed, diff}] for the app's objects that differ from Git.
    allowed(namespace) -> whether the viewer may see that namespace's objects ("" for cluster-scoped)."""
    items = demo.argo_managed(cluster, app) if DEMO else _api(
        cluster, f"/api/v1/applications/{urllib.parse.quote(app['name'])}/managed-resources", {"appNamespace": app["namespace"]}).get("items") or []
    out = []
    for r in items:
        ns = r.get("namespace") or ""
        live = _clean(_load(r.get("normalizedLiveState")) or _load(r.get("liveState")))
        want = _clean(_load(r.get("predictedLiveState")) or _load(r.get("targetState")))
        if live == want or not allowed(ns):
            continue
        dump = lambda o: yaml.safe_dump(o, sort_keys=True, default_flow_style=False).splitlines() if o else []
        text = "\n".join(difflib.unified_diff(dump(live), dump(want), "live", "git", lineterm="", n=4))
        out.append({"kind": r.get("kind"), "namespace": ns, "name": r.get("name"),
                    "change": "added" if not live else "removed" if not want else "changed", "diff": text})
    return out
