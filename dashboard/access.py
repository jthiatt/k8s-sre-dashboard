"""Where the access policy lives, for the admin panel: read it, save it (refusing a stale edit), and pick up changes
made elsewhere (kubectl edit, a Helm upgrade, a kubelet refreshing a mounted file).

  ACCESS_POLICY_CONFIGMAP=namespace/name  a ConfigMap (key access.json) in the dashboard's own cluster; editable
                                         (the Helm chart's access.editable, with a Role to update just that one)
  ACCESS_POLICY=/path/access.json         a file; editable when the app can write it (not a mounted ConfigMap)

The live policy is auth.POLICY; refresh() keeps it current. A policy that can't be read or doesn't parse never opens
things up: with a ConfigMap source nobody has a role until it loads, and a bad edit made elsewhere keeps the last good
policy (the panel shows the error).
"""
import hashlib
import json
import os
import tempfile
import threading
import time

from dashboard import auth, kube, store

RELOAD_SECONDS = 15
KEY = "access.json"
CONFIGMAP = os.environ.get("ACCESS_POLICY_CONFIGMAP", "")
FILE = os.environ.get("ACCESS_POLICY", "")


class Conflict(Exception):
    """Someone else saved since this edit started."""


_lock = threading.Lock()
_state = {"version": None, "checked": 0.0, "error": None}
if CONFIGMAP:
    auth.POLICY = auth.parse({})  # nobody has a role until the ConfigMap loads (fail closed, not open)


def source():
    """-> ("configmap", namespace, name), ("file", path), or None."""
    if CONFIGMAP:
        ns, _, name = CONFIGMAP.rpartition("/")
        return ("configmap", ns or "default", name)
    return ("file", FILE) if FILE else None


def describe():
    s = source()
    return None if not s else f"ConfigMap {s[1]}/{s[2]}" if s[0] == "configmap" else f"file {s[1]}"


def editable():
    s = source()
    if not s:
        return False
    if s[0] == "configmap":
        return True
    return os.access(s[1], os.W_OK) and os.access(os.path.dirname(os.path.abspath(s[1])), os.W_OK)


def _cm_path(ns, name):
    return f"/api/v1/namespaces/{ns}/configmaps/{name}"


def read():
    """-> (policy as JSON, version). The version is what save() checks against."""
    s = source()
    if not s:
        return {}, None
    if s[0] == "file":
        with open(s[1], "rb") as f:
            text = f.read()
        return json.loads(text or b"{}"), hashlib.sha256(text).hexdigest()[:16]
    cm = kube.get(kube.clusters()[0], _cm_path(s[1], s[2]))
    if not cm:
        raise FileNotFoundError(f"ConfigMap {s[1]}/{s[2]} not found")
    return json.loads((cm.get("data") or {}).get(KEY) or "{}"), cm["metadata"]["resourceVersion"]


def save(policy, version):
    """Write a validated policy if nobody saved since `version` -> the new version. Raises Conflict."""
    s = source()
    text = json.dumps(policy, indent=2, sort_keys=True) + "\n"
    with _lock:
        if s[0] == "file":
            if read()[1] != version:
                raise Conflict("The policy changed since you loaded it.")
            d = os.path.dirname(os.path.abspath(s[1]))
            with tempfile.NamedTemporaryFile("w", dir=d, delete=False, suffix=".tmp") as f:  # never a half-written file
                f.write(text)
            os.chmod(f.name, 0o644)
            os.replace(f.name, s[1])
        else:
            cluster = kube.clusters()[0]
            cm = kube.get(cluster, _cm_path(s[1], s[2]))
            if not cm:
                raise FileNotFoundError(f"ConfigMap {s[1]}/{s[2]} not found")
            # a PUT replaces the whole object: keep its labels and annotations (Helm's, and the chart's
            # sre-dashboard/editable that tells an upgrade to keep these edits); only the data changes
            body = {**cm, "data": {**(cm.get("data") or {}), KEY: text}, "metadata": {**cm["metadata"], "resourceVersion": version}}
            try:  # the API server refuses a stale resourceVersion with 409
                kube.write(cluster, "PUT", _cm_path(s[1], s[2]), body)
            except kube.ApiError as e:
                if e.status == 409:
                    raise Conflict("The policy changed since you loaded it.") from e
                raise
    refresh(force=True)
    return _state["version"]


def refresh(force=False):
    """Reload the live policy if it changed (at most every RELOAD_SECONDS unless forced). Cheap to call per request."""
    if not source() or (not force and time.time() - _state["checked"] < RELOAD_SECONDS):
        return
    _state["checked"] = time.time()
    try:
        policy, version = read()
        if version != _state["version"]:
            auth.POLICY = auth.parse(policy, describe())
            _state["version"] = version
        _state["error"] = None
    except Exception as e:  # keep the last good policy
        _state["error"] = f"{type(e).__name__}: {e}"[:400]


def status():
    return {"source": describe(), "editable": editable(), "version": _state["version"], "error": _state["error"]}


# ---------- who has been here ----------

SEEN_MAX = 500
_seen = {}


def seen(ident):
    """Remember a signed-in user (once per page load, from /api/me), so admins can see who's using the dashboard."""
    if not ident or not ident.get("user") or ident.get("local"):
        return
    key = ident["user"].lower()
    if store.enabled():  # shared, so admins see everyone, whichever replica served them
        r, now = store.redis(), time.time()
        r.zadd(store.P + "seen", {key: now})
        r.hset(store.P + "seen:who", key, json.dumps({"user": ident["user"], "groups": ident["groups"], "last": now}))
        if old := r.zrange(store.P + "seen", 0, -SEEN_MAX - 1):
            r.zrem(store.P + "seen", *old)
            r.hdel(store.P + "seen:who", *old)
        return
    _seen.pop(key, None)  # re-insert: dict order is recency, so equal timestamps can't reorder it
    _seen[key] = {"user": ident["user"], "groups": ident["groups"], "last": time.time()}
    if len(_seen) > SEEN_MAX:
        del _seen[next(iter(_seen))]


def seen_users():
    if store.enabled():
        r = store.redis()
        keys = r.zrevrange(store.P + "seen", 0, SEEN_MAX - 1)
        return [json.loads(v) for v in (r.hmget(store.P + "seen:who", keys) if keys else []) if v]
    return list(reversed(_seen.values()))
