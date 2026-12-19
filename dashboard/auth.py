"""Who's using the dashboard, what they may do, and the audit log of what they changed.

With AUTH_PROXY=true the user comes from a header set by an auth proxy (oauth2-proxy, as the Helm chart's auth.enabled
runs it, an ingress's auth-url, IAP...) and requests without it get 401. Only enable it when the proxy is the only way
in: anyone who can reach the app directly can set the header themselves.

What people may do comes from permissions: view (every page), actions (the changes in actions.py) and terminal.
  - ACCESS_POLICY (a JSON file of roles and bindings, below) gives each signed-in user the permissions of every role
    bound to them or to one of their groups; nothing when none is. The admin role (everything) is built in.
  - Without it: signed-in users may view, and act (and open terminals) when WRITE_ALLOW is unset or lists them or
    one of their groups.
  - AUTH_PROXY off, on a laptop: you, with your kubeconfig's permissions (audited as local:<os user>), are admin.
  - AUTH_PROXY off, in a pod: everyone may view and nobody may act, since every request would act anonymously.

  {"roles": {"viewer": ["view"]},
   "bindings": [{"role": "admin", "users": ["ana@acme.io"], "groups": ["sre-admins"]},
                {"role": "viewer", "groups": ["engineering"]}]}
"""
import getpass
import json
import os
import sys
from datetime import datetime, timezone

env_list = lambda name, default="": [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]

AUTH_PROXY = os.environ.get("AUTH_PROXY", "").lower() in ("1", "true", "yes")
USER_HEADERS = env_list("AUTH_USER_HEADERS", "X-Forwarded-Email,X-Auth-Request-Email,X-Forwarded-User,X-Auth-Request-User")  # email, else the name (htpasswd users have no email)
GROUP_HEADERS = env_list("AUTH_GROUPS_HEADERS", "X-Forwarded-Groups,X-Auth-Request-Groups")
SIGN_IN_URL = os.environ.get("AUTH_SIGN_IN_URL", "/oauth2/start")
SIGN_OUT_URL = os.environ.get("AUTH_SIGN_OUT_URL", "/oauth2/sign_out")
WRITE_ALLOW = {x.lower() for x in env_list("WRITE_ALLOW")}
IN_CLUSTER = bool(os.environ.get("KUBERNETES_SERVICE_HOST"))
PERMISSIONS = ("view", "actions", "terminal")


def load_policy(path):
    """The ACCESS_POLICY file -> {"roles": {name: set of permissions}, "bindings": [...]}. Raises on mistakes, so a
    typo stops the app at start instead of quietly locking people out (or in)."""
    with open(path) as f:
        p = json.load(f)
    roles = {"admin": {"*"}, **{name: set(perms) for name, perms in (p.get("roles") or {}).items()}}
    for name, perms in roles.items():
        if bad := perms - {*PERMISSIONS, "*"}:
            raise ValueError(f"{path}: role {name} has unknown permissions {sorted(bad)} (known: {', '.join(PERMISSIONS)}, *)")
    bindings = p.get("bindings") or []
    for b in bindings:
        if b.get("role") not in roles:
            raise ValueError(f"{path}: binding to unknown role {b.get('role')!r} (roles: {', '.join(roles)})")
        if not (b.get("users") or b.get("groups")):
            raise ValueError(f"{path}: the binding to {b['role']} names no users or groups")
    return {"roles": roles, "bindings": [{"role": b["role"], "users": {u.lower() for u in b.get("users") or []},
                                          "groups": {g.lower() for g in b.get("groups") or []}} for b in bindings]}


POLICY = load_policy(os.environ["ACCESS_POLICY"]) if os.environ.get("ACCESS_POLICY") else None


def identity(headers):
    """{"user", "groups", "local"}, or None when the auth proxy is on and didn't say who this is."""
    if not AUTH_PROXY:
        return {"user": None if IN_CLUSTER else f"local:{getpass.getuser()}", "groups": [], "local": True}
    user = next((headers[h].strip() for h in USER_HEADERS if headers.get(h, "").strip()), None)
    if not user:
        return None
    groups = [g.strip() for h in GROUP_HEADERS for g in headers.get(h, "").split(",") if g.strip()]
    return {"user": user, "groups": groups, "local": False}


def roles(ident):
    """The policy's roles bound to this user or their groups."""
    if not POLICY or not ident or not ident["user"] or ident["local"]:
        return []
    me, groups = ident["user"].lower(), {g.lower() for g in ident["groups"]}
    return sorted({b["role"] for b in POLICY["bindings"] if me in b["users"] or groups & b["groups"]})


def permissions(ident):
    if not ident:
        return set()
    if ident["local"]:
        return {"view"} if IN_CLUSTER else set(PERMISSIONS)
    if POLICY:
        perms = set().union(*(POLICY["roles"][r] for r in roles(ident)))
        return set(PERMISSIONS) if "*" in perms else perms
    allowed = not WRITE_ALLOW or bool(WRITE_ALLOW & {ident["user"].lower(), *(g.lower() for g in ident["groups"])})
    return set(PERMISSIONS) if allowed else {"view"}


def can(ident, permission):
    return permission in permissions(ident)


def can_write(ident):
    return can(ident, "actions")


def audit(ident, action, cluster, namespace, kind, name, result="ok", **detail):
    """One JSON line on stdout per write attempt, allowed or not, for your log pipeline to keep."""
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "audit": True,
             "user": (ident or {}).get("user"), "groups": (ident or {}).get("groups", []), "action": action,
             "cluster": cluster, "namespace": namespace, "kind": kind, "name": name, "result": result, **detail}
    print(json.dumps(entry), file=sys.stdout, flush=True)
    return entry
