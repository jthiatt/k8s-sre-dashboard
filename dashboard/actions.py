"""Changes the dashboard can make, k9s-style. Off unless ACTIONS_ENABLED=true, and only for users auth.can_write allows.

Each action takes (cluster, namespace, name, user, **params) and returns a message, or raises Refused with why not."""
import os
import re
from datetime import datetime, timezone

from dashboard import auth, kube, pipelines

ENABLED = os.environ.get("ACTIONS_ENABLED", "").lower() in ("1", "true", "yes")
# Clusters whose actions need the object's name typed to confirm, not just a click
PROD = re.compile(os.environ.get("PROD_CONTEXT_PATTERN", r"prod"), re.I)
MAX_REPLICAS = int(os.environ.get("MAX_REPLICAS", "100"))
PLURAL = {"Deployment": "deployments", "StatefulSet": "statefulsets", "DaemonSet": "daemonsets"}


class Refused(Exception):
    pass


def needs_typed_name(cluster):
    return bool(PROD.search(cluster or ""))


def _workload(kind, kinds):
    if kind not in kinds:
        raise Refused(f"{kind} can't do that; only {', '.join(kinds)}")
    return PLURAL[kind]


def restart(cluster, namespace, name, user, kind=None, **_):
    """kubectl rollout restart: bump a pod-template annotation so the controller replaces every pod."""
    plural = _workload(kind, ("Deployment", "StatefulSet", "DaemonSet"))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    kube.write(cluster, "PATCH", f"/apis/apps/v1/namespaces/{namespace}/{plural}/{name}",
               {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": now}}}}}, "strategic")
    return f"Restarting {kind} {namespace}/{name}"


def scale(cluster, namespace, name, user, kind=None, replicas=None, **_):
    plural = _workload(kind, ("Deployment", "StatefulSet"))
    if not isinstance(replicas, int) or isinstance(replicas, bool) or not 0 <= replicas <= MAX_REPLICAS:
        raise Refused(f"Replicas must be a whole number from 0 to {MAX_REPLICAS} (MAX_REPLICAS)")
    kube.write(cluster, "PATCH", f"/apis/apps/v1/namespaces/{namespace}/{plural}/{name}/scale", {"spec": {"replicas": replicas}})
    return f"Scaled {kind} {namespace}/{name} to {replicas}"


def delete_pod(cluster, namespace, name, user, **_):
    kube.write(cluster, "DELETE", f"/api/v1/namespaces/{namespace}/pods/{name}")
    return f"Deleted pod {namespace}/{name}; its controller will replace it"


def _app(cluster, namespace, name):
    app = next((a for a in pipelines.apps(cluster) if (a["namespace"], a["name"]) == (namespace, name)), None)
    if not app:
        raise Refused(f"No Argo CD application {namespace}/{name}")
    if (app["operation"] or {}).get("phase") == "Running":
        raise Refused("A sync is already running for this application")
    return app


def _operate(cluster, app, user, revision):
    """Start a sync by setting the Application's operation field, as the Argo CD API does."""
    kube.write(cluster, "PATCH", f"/apis/argoproj.io/v1alpha1/namespaces/{app['namespace']}/applications/{app['name']}",
               {"operation": {"initiatedBy": {"username": user or "sre-dashboard"},
                              "sync": {"revision": revision}}})


def argo_sync(cluster, namespace, name, user, **_):
    app = _app(cluster, namespace, name)
    _operate(cluster, app, user, app["target_revision"])
    return f"Syncing {name} to {app['target_revision']}"


def argo_rollback(cluster, namespace, name, user, history_id=None, **_):
    app = _app(cluster, namespace, name)
    if app["auto_sync"]:
        raise Refused(f"{name} has auto-sync on, so Argo CD would sync it straight back to {app['target_revision']}. "
                      "Revert the change in Git, or turn off auto-sync first.")
    entry = next((h for h in app["history"] if h["id"] == history_id), None)
    if not entry:
        raise Refused(f"No history entry {history_id} for {name}")
    if entry["revision"] == app["revision"]:
        raise Refused(f"{entry['revision'][:7]} is already deployed")
    _operate(cluster, app, user, entry["revision"])
    return f"Rolling {name} back to {entry['revision'][:7]}"


# action -> (kind of object it acts on, function)
ACTIONS = {"restart": (None, restart), "scale": (None, scale), "delete-pod": ("Pod", delete_pod),
           "argo-sync": ("Application", argo_sync), "argo-rollback": ("Application", argo_rollback)}


def perform(ident, action, b, **audit):
    """Check, run and audit one action -> ({"ok", "message"}, HTTP status). The endpoint and chat approvals share it.
    b: cluster, namespace, kind, name, replicas / history_id, confirm. audit: extra fields for the audit line."""
    kind = ACTIONS[action][0] or b.get("kind")
    cluster, namespace, name = b.get("cluster"), b.get("namespace"), b.get("name")
    extra = {k: b[k] for k in ("replicas", "history_id") if k in b}

    def done(result, status, message):
        auth.audit(ident, action, cluster, namespace, kind, name, result=result, message=message, **extra, **audit)
        return {"ok": result == "ok", "message": message}, status

    if not ENABLED:
        return done("denied", 403, "Actions are turned off (ACTIONS_ENABLED).")
    if not auth.can_write(ident):
        return done("denied", 403, "You don't have permission to make changes.")
    if not all(isinstance(v, str) and v for v in (cluster, namespace, name)) or cluster not in kube.clusters():
        return done("refused", 400, "cluster, namespace and name are required")
    if needs_typed_name(cluster) and b.get("confirm") != name:
        return done("refused", 400, f"{cluster} looks like production: type the name ({name}) to confirm.")
    try:
        message = ACTIONS[action][1](cluster, namespace, name, ident["user"], kind=kind, **extra)
    except Refused as e:
        return done("refused", 409, str(e))
    except kube.ApiError as e:  # e.g. 403 from RBAC without deploy/rbac-actions.yaml
        return done("error", e.status if 400 <= e.status < 500 else 502, str(e))
    return done("ok", 200, message + (" (demo data: nothing was changed)" if kube.DEMO else ""))
