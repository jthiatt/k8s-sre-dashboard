"""Delivery pipelines: Argo CD Applications (CD) from each cluster, joined to GitHub Actions runs (CI).

The CI repo of an Application is its `sre-dashboard/ci-repo: owner/repo` annotation, else its GitHub source repo.
A run is linked to what's deployed when its commit is the synced revision or its short SHA is in a deployed image tag."""
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone

from dashboard import demo
from dashboard.kube import DEMO, cached, items

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com")
CI_ANNOTATION = "sre-dashboard/ci-repo"
CACHE_SECONDS = int(os.environ.get("PIPELINE_CACHE_SECONDS", "60"))


def github_repo(url):
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", url or "")
    return f"{m.group(1)}/{m.group(2)}" if m else None


def parse_app(cluster, app):
    md, spec, st = app["metadata"], app.get("spec") or {}, app.get("status") or {}
    sources = spec.get("sources") or [spec.get("source") or {}]
    op = st.get("operationState") or {}
    repo = sources[0].get("repoURL", "")
    return {
        "cluster": cluster, "name": md["name"], "namespace": md["namespace"], "project": spec.get("project"),
        "repo": repo, "path": sources[0].get("path") or sources[0].get("chart"), "chart": sources[0].get("chart"),
        "value_files": (sources[0].get("helm") or {}).get("valueFiles") or [],
        "target_revision": sources[0].get("targetRevision", "HEAD"),
        "destination": (spec.get("destination") or {}).get("namespace"),
        # deploys to another cluster than the one it lives in (destination.server / name)
        "remote": (spec.get("destination") or {}).get("server", "https://kubernetes.default.svc") != "https://kubernetes.default.svc"
                  or (spec.get("destination") or {}).get("name", "in-cluster") != "in-cluster",
        "sync": (st.get("sync") or {}).get("status", "Unknown"),
        "revision": (st.get("sync") or {}).get("revision"),
        "health": (st.get("health") or {}).get("status", "Unknown"),
        "operation": {"phase": op.get("phase"), "message": op.get("message"), "finished": op.get("finishedAt"),
                      "started": op.get("startedAt"), "revision": (op.get("syncResult") or {}).get("revision"),
                      "by": ((op.get("operation") or {}).get("initiatedBy") or {}).get("username")
                      or ("auto-sync" if ((op.get("operation") or {}).get("initiatedBy") or {}).get("automated") else None),
                      "resources": [{"kind": r.get("kind"), "namespace": r.get("namespace"), "name": r.get("name"),
                                     "status": r.get("status"), "message": r.get("message"), "hook": r.get("hookPhase")}
                                    for r in (op.get("syncResult") or {}).get("resources") or []]} if op else None,
        # what Argo CD's UI shows: each managed object's sync and health, and the app's errors and warnings
        "resources": [{"group": r.get("group", ""), "kind": r.get("kind"), "namespace": r.get("namespace", ""),
                       "name": r.get("name"), "sync": r.get("status", "Unknown"),
                       "health": (r.get("health") or {}).get("status"), "health_message": (r.get("health") or {}).get("message"),
                       "prune": bool(r.get("requiresPruning")), "hook": bool(r.get("hook"))}
                      for r in st.get("resources") or []],
        "conditions": [{"type": c.get("type"), "message": c.get("message"), "time": c.get("lastTransitionTime")}
                       for c in st.get("conditions") or []],
        "refreshed": st.get("reconciledAt"),
        "images": (st.get("summary") or {}).get("images") or [],
        "history": [{"revision": h.get("revision"), "deployed": h.get("deployedAt"), "id": h.get("id")}
                    for h in reversed(st.get("history") or [])][:10],
        "ci_repo": (md.get("annotations") or {}).get(CI_ANNOTATION) or github_repo(repo),
        "auto_sync": bool((spec.get("syncPolicy") or {}).get("automated")),
        "auto_prune": bool(((spec.get("syncPolicy") or {}).get("automated") or {}).get("prune")),
    }


def apps(cluster):
    return cached(("argo", cluster), CACHE_SECONDS,
                  lambda: [parse_app(cluster, a) for a in items(cluster, "/apis/argoproj.io/v1alpha1/applications")])


def github(path):
    if DEMO:
        return demo.github(path)
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    try:
        with urllib.request.urlopen(urllib.request.Request(GITHUB_API + path, headers=headers), timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):  # private repo without access, or rate limited: show the app without CI
            return {"error": f"GitHub {e.code}: {e.reason}"}
        raise


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def runs(repo):
    def fetch():
        # Over-fetch in one call: Dependabot's update jobs (event "dynamic") can be a third of all runs, and a burst
        # of Dependabot PRs can push the latest main build out of the newest 20.
        data = github(f"/repos/{repo}/actions/runs?per_page=100")
        if "error" in data:
            return {"error": data["error"], "runs": []}
        out = []
        for r in data.get("workflow_runs", []):
            if r.get("event") == "dynamic":  # Dependabot/Copilot jobs, not CI: they'd skew success rate and duration
                continue
            if len(out) >= 20 and (r.get("event") != "push" or any(o["event"] == "push" for o in out)):
                continue
            start, end = _ts(r.get("run_started_at") or r.get("created_at")), _ts(r.get("updated_at"))
            out.append({"id": r["id"], "workflow": r.get("name"), "title": r.get("display_title"),
                        "status": r.get("status"), "conclusion": r.get("conclusion"), "branch": r.get("head_branch"),
                        "sha": r.get("head_sha"), "event": r.get("event"), "url": r.get("html_url"),
                        "actor": (r.get("actor") or {}).get("login"), "started": r.get("run_started_at") or r.get("created_at"),
                        "duration": int((end - start).total_seconds()) if start and end and r.get("status") == "completed" else None})
        return {"error": None, "runs": out}
    return cached(("runs", repo), CACHE_SECONDS, fetch)


def link(app, rs):
    """Mark the runs that produced what's deployed."""
    tags = {img.rsplit(":", 1)[-1] for img in app["images"] if ":" in img}
    for r in rs:
        sha = r["sha"] or ""
        r["deployed"] = bool(sha) and (sha == app["revision"] or any(t and (t in sha or sha.startswith(t)) and len(t) >= 7 for t in tags))
    return rs


def dora(app, rs, now=None):
    """DORA-style signals from what we can see: deploys in the last 7 days and CI success rate."""
    now = now or datetime.now(timezone.utc)
    deploys = [h for h in app["history"] if h["deployed"] and (now - _ts(h["deployed"])).days < 7]
    done = [r for r in rs if r["status"] == "completed"]
    ok = [r for r in done if r["conclusion"] == "success"]
    durations = sorted(r["duration"] for r in done if r["duration"])
    return {"deploys_7d": len(deploys), "ci_success_rate": len(ok) / len(done) if done else None,
            "ci_median_seconds": durations[len(durations) // 2] if durations else None}


def pipeline(app):
    ci = runs(app["ci_repo"]) if app["ci_repo"] else {"error": "No GitHub repo for this app. Add the "
                                                               f"`{CI_ANNOTATION}: owner/repo` annotation to the Application.", "runs": []}
    rs = link(app, [dict(r) for r in ci["runs"]])
    return {**app, "ci_error": ci["error"], "runs": rs, "dora": dora(app, rs)}
