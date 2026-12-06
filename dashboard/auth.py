"""Who's using the dashboard, who may change things, and the audit log of what they changed.

With AUTH_PROXY=true the user comes from a header set by an auth proxy (oauth2-proxy, an ingress's auth-url, IAP...)
and requests without it get 401. Only enable it when the proxy is the only way in: anyone who can reach the pod
directly can set the header themselves (restrict that with a NetworkPolicy).

Writes (the actions in #6) are allowed for:
  - AUTH_PROXY on: signed-in users, or only those in WRITE_ALLOW (emails and/or groups) when it's set;
  - AUTH_PROXY off, on a laptop: you, with your kubeconfig's permissions (audited as local:<os user>);
  - AUTH_PROXY off, in a pod: nobody, since every request would act with the ServiceAccount anonymously.
"""
import getpass
import json
import os
import sys
from datetime import datetime, timezone

env_list = lambda name, default="": [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]

AUTH_PROXY = os.environ.get("AUTH_PROXY", "").lower() in ("1", "true", "yes")
USER_HEADERS = env_list("AUTH_USER_HEADERS", "X-Forwarded-Email,X-Auth-Request-Email")
GROUP_HEADERS = env_list("AUTH_GROUPS_HEADERS", "X-Forwarded-Groups,X-Auth-Request-Groups")
SIGN_IN_URL = os.environ.get("AUTH_SIGN_IN_URL", "/oauth2/start")
WRITE_ALLOW = {x.lower() for x in env_list("WRITE_ALLOW")}
IN_CLUSTER = bool(os.environ.get("KUBERNETES_SERVICE_HOST"))


def identity(headers):
    """{"user", "groups", "local"}, or None when the auth proxy is on and didn't say who this is."""
    if not AUTH_PROXY:
        return {"user": None if IN_CLUSTER else f"local:{getpass.getuser()}", "groups": [], "local": True}
    user = next((headers[h].strip() for h in USER_HEADERS if headers.get(h, "").strip()), None)
    if not user:
        return None
    groups = [g.strip() for h in GROUP_HEADERS for g in headers.get(h, "").split(",") if g.strip()]
    return {"user": user, "groups": groups, "local": False}


def can_write(ident):
    if not ident or not ident["user"]:
        return False
    if ident["local"]:
        return not IN_CLUSTER
    return not WRITE_ALLOW or bool(WRITE_ALLOW & {ident["user"].lower(), *(g.lower() for g in ident["groups"])})


def audit(ident, action, cluster, namespace, kind, name, result="ok", **detail):
    """One JSON line on stdout per write attempt, allowed or not, for your log pipeline to keep."""
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "audit": True,
             "user": (ident or {}).get("user"), "groups": (ident or {}).get("groups", []), "action": action,
             "cluster": cluster, "namespace": namespace, "kind": kind, "name": name, "result": result, **detail}
    print(json.dumps(entry), file=sys.stdout, flush=True)
    return entry
