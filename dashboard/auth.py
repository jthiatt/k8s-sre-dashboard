"""Who's using the dashboard, what they may do, and the audit log of what they changed.

With AUTH_PROXY=true the user comes from a header set by an auth proxy (oauth2-proxy, as the Helm chart's auth.enabled
runs it, an ingress's auth-url, IAP...) and requests without it get 401. Only enable it when the proxy is the only way
in: anyone who can reach the app directly can set the header themselves.

What people may do comes from permissions. view (workloads, logs, cost, security, pipelines, traffic), actions (the
changes in actions.py) and terminal are about namespaced objects; status and runbooks are cluster-wide pages.
  - ACCESS_POLICY (a JSON file of roles and bindings, below) gives each signed-in user the permissions of every role
    bound to them or to one of their groups; nothing when none is. Built in: admin (everything), lead and developer
    (view, actions, terminal, status, runbooks) and viewer (view, status, runbooks). A binding with namespaces and/or
    clusters (shell-style patterns: prod-*) limits its role's namespaced permissions to those; without either it
    applies everywhere. Per environment, e.g. developer on staging-* and viewer on prod-*. teams name sets of
    namespaces and orgs name sets of teams, so a binding can say teams: [shop] or, for a lead (staff engineer,
    architect), orgs: [commerce]: every namespace of every team in the org.
  - Without it: signed-in users may view, and act (and open terminals) when WRITE_ALLOW is unset or lists them or
    one of their groups.
  - AUTH_PROXY off, on a laptop: you, with your kubeconfig's permissions (audited as local:<os user>), are admin.
  - AUTH_PROXY off, in a pod: everyone may view and nobody may act, since every request would act anonymously.

  {"roles": {"oncall": ["status", "runbooks"]},
   "teams": {"shop": ["shop", "shop-*"], "payments": ["payments"], "search": ["search"]},
   "orgs": {"commerce": ["shop", "payments"]},
   "bindings": [{"role": "admin", "users": ["ana@acme.io"], "groups": ["sre-admins"]},
                {"role": "lead", "groups": ["commerce-architects"], "orgs": ["commerce"]},
                {"role": "developer", "groups": ["team-shop"], "teams": ["shop"], "clusters": ["staging*"]},
                {"role": "viewer", "groups": ["team-shop"], "namespaces": ["shop"], "clusters": ["prod-*"]}]}
"""
import getpass
import json
import os
import sys
from datetime import datetime, timezone
from fnmatch import fnmatchcase

env_list = lambda name, default="": [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]

AUTH_PROXY = os.environ.get("AUTH_PROXY", "").lower() in ("1", "true", "yes")
USER_HEADERS = env_list("AUTH_USER_HEADERS", "X-Forwarded-Email,X-Auth-Request-Email,X-Forwarded-User,X-Auth-Request-User")  # email, else the name (htpasswd users have no email)
GROUP_HEADERS = env_list("AUTH_GROUPS_HEADERS", "X-Forwarded-Groups,X-Auth-Request-Groups")
SIGN_IN_URL = os.environ.get("AUTH_SIGN_IN_URL", "/oauth2/start")
SIGN_OUT_URL = os.environ.get("AUTH_SIGN_OUT_URL", "/oauth2/sign_out")
WRITE_ALLOW = {x.lower() for x in env_list("WRITE_ALLOW")}
IN_CLUSTER = bool(os.environ.get("KUBERNETES_SERVICE_HOST"))
PERMISSIONS = ("view", "status", "runbooks", "actions", "terminal")
CLUSTER_WIDE = {"status", "runbooks"}  # pages about the cluster, not its objects: a binding's namespaces don't limit them
BUILTIN_ROLES = {"admin": {"*"}, "developer": {"view", "actions", "terminal", "status", "runbooks"},
                 # a staff engineer or architect: a developer's permissions, bound to a whole org (every team in it)
                 "lead": {"view", "actions", "terminal", "status", "runbooks"},
                 "viewer": {"view", "status", "runbooks"}}


def load_policy(path):
    """The ACCESS_POLICY file -> {"roles": {name: set of permissions}, "bindings": [...]}. Raises on mistakes, so a
    typo stops the app at start instead of quietly locking people out (or in)."""
    with open(path) as f:
        p = json.load(f)
    if "admin" in (p.get("roles") or {}):
        raise ValueError(f"{path}: admin is built in (everything) and can't be redefined")
    roles = {**BUILTIN_ROLES, **{name: set(perms) for name, perms in (p.get("roles") or {}).items()}}
    for name, perms in roles.items():
        if bad := perms - {*PERMISSIONS, "*"}:
            raise ValueError(f"{path}: role {name} has unknown permissions {sorted(bad)} (known: {', '.join(PERMISSIONS)}, *)")
    teams, orgs = p.get("teams") or {}, p.get("orgs") or {}  # team -> its namespaces; org -> its teams
    for name, nss in teams.items():
        if not isinstance(nss, list) or not nss:
            raise ValueError(f"{path}: team {name} needs a list of namespaces")
    for name, ts in orgs.items():
        if not isinstance(ts, list) or not ts or (bad := set(ts) - set(teams)):
            raise ValueError(f"{path}: org {name} needs a list of teams" + (f"; unknown: {sorted(bad)}" if isinstance(ts, list) and ts else ""))
    bindings = p.get("bindings") or []
    out = []
    for b in bindings:
        if b.get("role") not in roles:
            raise ValueError(f"{path}: binding to unknown role {b.get('role')!r} (roles: {', '.join(roles)})")
        if not (b.get("users") or b.get("groups")):
            raise ValueError(f"{path}: the binding to {b['role']} names no users or groups")
        if any(not isinstance(b.get(k, []), list) for k in ("users", "groups", "namespaces", "clusters", "teams", "orgs")):
            raise ValueError(f"{path}: users, groups, namespaces, teams, orgs and clusters are lists")
        if bad := set(b.get("teams") or []) - set(teams) | set(b.get("orgs") or []) - set(orgs):
            raise ValueError(f"{path}: the binding to {b['role']} names unknown teams or orgs {sorted(bad)}")
        team_names = {*(b.get("teams") or []), *(t for o in b.get("orgs") or [] for t in orgs[o])}
        namespaces = [*(b.get("namespaces") or []), *(n for t in sorted(team_names) for n in teams[t])]
        out.append({"role": b["role"], "users": {u.lower() for u in b.get("users") or []},
                    "groups": {g.lower() for g in b.get("groups") or []}, "scope": _scope(b.get("clusters"), namespaces),
                    "teams": team_names, "orgs": set(b.get("orgs") or [])})
    return {"roles": roles, "bindings": out}


def _scope(clusters, namespaces):
    """-> None (everywhere) or a frozenset of (cluster, namespace) pairs, "*" for any."""
    if not clusters and not namespaces:
        return None
    return frozenset((c, n) for c in clusters or ["*"] for n in namespaces or ["*"])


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


def _bound(ident):
    """The policy's bindings that name this user or one of their groups."""
    if not POLICY or not ident or not ident["user"] or ident["local"]:
        return []
    me, groups = ident["user"].lower(), {g.lower() for g in ident["groups"]}
    return [b for b in POLICY["bindings"] if me in b["users"] or groups & b["groups"]]


def roles(ident):
    return sorted({b["role"] for b in _bound(ident)})


def teams_and_orgs(ident):
    """-> (teams, orgs) this user's bindings name, for showing who they are."""
    bs = _bound(ident)
    return sorted(set().union(*(b.get("teams", ()) for b in bs))), sorted(set().union(*(b.get("orgs", ()) for b in bs)))


def grants(ident):
    """-> {permission: None (everywhere) or frozenset of (cluster, namespace) pairs it's limited to}."""
    everything = dict.fromkeys(PERMISSIONS)
    if not ident:
        return {}
    if ident["local"]:
        return {p: None for p in ("view", *CLUSTER_WIDE)} if IN_CLUSTER else everything
    if not POLICY:
        allowed = not WRITE_ALLOW or bool(WRITE_ALLOW & {ident["user"].lower(), *(g.lower() for g in ident["groups"])})
        return everything if allowed else {p: None for p in ("view", *CLUSTER_WIDE)}
    out = {}
    for b in _bound(ident):
        perms = POLICY["roles"][b["role"]]
        for p in PERMISSIONS if "*" in perms else perms:
            scope = None if p in CLUSTER_WIDE else b["scope"]
            out[p] = None if scope is None or (p in out and out[p] is None) else (out.get(p) or frozenset()) | scope
    return out


def permissions(ident):
    """The permissions this user has somewhere."""
    return set(grants(ident))


def scope(ident, permission="view"):
    """None if the permission holds everywhere, else the (cluster, namespace) pairs it's limited to (empty: nowhere)."""
    g = grants(ident)
    return g[permission] if permission in g else frozenset()


def allows(sc, cluster, namespace):
    return sc is None or any(fnmatchcase(cluster, c) and fnmatchcase(namespace, n) for c, n in sc)


def in_cluster(sc, cluster):
    """Anything in this cluster is in scope."""
    return sc is None or any(fnmatchcase(cluster, c) for c, _ in sc)


def can(ident, permission, cluster=None, namespace=None):
    """The permission somewhere or, given a cluster and namespace, there."""
    g = grants(ident)
    return permission in g and (cluster is None and namespace is None or allows(g[permission], cluster, namespace))


def can_write(ident):
    return can(ident, "actions")


def audit(ident, action, cluster, namespace, kind, name, result="ok", **detail):
    """One JSON line on stdout per write attempt, allowed or not, for your log pipeline to keep."""
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "audit": True,
             "user": (ident or {}).get("user"), "groups": (ident or {}).get("groups", []), "action": action,
             "cluster": cluster, "namespace": namespace, "kind": kind, "name": name, "result": result, **detail}
    print(json.dumps(entry), file=sys.stdout, flush=True)
    return entry
