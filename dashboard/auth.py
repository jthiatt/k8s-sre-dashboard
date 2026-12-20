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
  - Without it: signed-in users may view; those WRITE_ALLOW lists (or one of whose groups it lists) may also act and
    open terminals. WRITE_ALLOW unset: nobody may (it used to mean everybody, #104).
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
import collections
import getpass
import json
import os
import sys
import threading
from datetime import datetime, timezone
from fnmatch import fnmatchcase

from dashboard import ldap, store

env_list = lambda name, default="": [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]

AUTH_PROXY = os.environ.get("AUTH_PROXY", "").lower() in ("1", "true", "yes")
# The two header families auth proxies use (oauth2-proxy upstream, nginx auth_request). With the defaults, the user and
# groups must come from one family and a request carrying both is refused: a proxy sets one and may not strip the other,
# so a second family is what a client adding its own looks like (#107). Set AUTH_USER_HEADERS (and AUTH_GROUPS_HEADERS)
# to exactly what your proxy sets and strips.
FAMILIES = (("X-Forwarded-Email", "X-Forwarded-User", "X-Forwarded-Groups"),
            ("X-Auth-Request-Email", "X-Auth-Request-User", "X-Auth-Request-Groups"))
DEFAULT_USER_HEADERS = ["X-Forwarded-Email", "X-Auth-Request-Email", "X-Forwarded-User", "X-Auth-Request-User"]
DEFAULT_GROUP_HEADERS = ["X-Forwarded-Groups", "X-Auth-Request-Groups"]
USER_HEADERS = env_list("AUTH_USER_HEADERS") or DEFAULT_USER_HEADERS  # email, else the name (htpasswd users have no email)
GROUP_HEADERS = env_list("AUTH_GROUPS_HEADERS") or DEFAULT_GROUP_HEADERS
SIGN_IN_URL = os.environ.get("AUTH_SIGN_IN_URL", "/oauth2/start")
SIGN_OUT_URL = os.environ.get("AUTH_SIGN_OUT_URL", "/oauth2/sign_out")
WRITE_ALLOW = {x.lower() for x in env_list("WRITE_ALLOW")}
IN_CLUSTER = bool(os.environ.get("KUBERNETES_SERVICE_HOST"))
PERMISSIONS = ("view", "status", "runbooks", "actions", "terminal", "access")
# about the cluster or the dashboard, not its objects: a binding's namespaces don't limit them
CLUSTER_WIDE = {"status", "runbooks", "access"}
BUILTIN_ROLES = {"admin": {"*"}, "developer": {"view", "actions", "terminal", "status", "runbooks"},
                 # people who need the cluster's state but not its objects (managers, support, product)
                 "observer": {"status", "runbooks"},
                 # a staff engineer or architect: a developer's permissions, bound to a whole org (every team in it)
                 "lead": {"view", "actions", "terminal", "status", "runbooks"},
                 "viewer": {"view", "status", "runbooks"}}
BINDING_KEYS = ("role", "users", "groups", "namespaces", "teams", "orgs", "clusters")


def load_policy(path):
    """The ACCESS_POLICY file -> parse()d. Raises on mistakes, so a typo stops the app at start instead of quietly
    locking people out (or in)."""
    with open(path) as f:
        return parse(json.load(f), path)


def parse(p, where="policy"):
    """A policy as JSON ({roles, teams, orgs, bindings}) -> {"roles": {name: permissions}, "bindings": [...]} with
    each binding's teams and orgs expanded into its scope. ValueError says what's wrong."""
    def bad(msg):
        raise ValueError(f"{where}: {msg}")
    strs = lambda v: isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v)
    if not isinstance(p, dict) or set(p) - {"roles", "teams", "orgs", "bindings"}:
        bad("expected an object with roles, teams, orgs and bindings")
    if "admin" in (p.get("roles") or {}):
        bad("admin is built in (everything) and can't be redefined")
    if not isinstance(p.get("roles") or {}, dict) or not all(strs(v) for v in (p.get("roles") or {}).values()):
        bad("roles maps each role name to a list of permissions")
    roles = {**BUILTIN_ROLES, **{name: set(perms) for name, perms in (p.get("roles") or {}).items()}}
    for name, perms in roles.items():
        if extra := perms - {*PERMISSIONS, "*"}:
            bad(f"role {name} has unknown permissions {sorted(extra)} (known: {', '.join(PERMISSIONS)}, *)")
    teams, orgs = p.get("teams") or {}, p.get("orgs") or {}  # team -> its namespaces; org -> its teams
    if not isinstance(teams, dict) or not isinstance(orgs, dict):
        bad("teams and orgs are objects")
    for name, nss in teams.items():
        if not strs(nss) or not nss:
            bad(f"team {name} needs a list of namespaces")
    for name, ts in orgs.items():
        if not strs(ts) or not ts or (unknown := set(ts) - set(teams)):
            bad(f"org {name} needs a list of teams" + (f"; unknown: {sorted(unknown)}" if strs(ts) and ts else ""))
    bindings = p.get("bindings") or []
    if not isinstance(bindings, list) or not all(isinstance(b, dict) for b in bindings):
        bad("bindings is a list of objects")
    out = []
    for b in bindings:
        if extra := set(b) - set(BINDING_KEYS):
            bad(f"a binding has unknown keys {sorted(extra)} (known: {', '.join(BINDING_KEYS)})")
        if b.get("role") not in roles:
            bad(f"binding to unknown role {b.get('role')!r} (roles: {', '.join(roles)})")
        if any(not strs(b.get(k, [])) for k in BINDING_KEYS[1:]):
            bad("users, groups, namespaces, teams, orgs and clusters are lists of names")
        if not (b.get("users") or b.get("groups")):
            bad(f"the binding to {b['role']} names no users or groups")
        if unknown := set(b.get("teams") or []) - set(teams) | set(b.get("orgs") or []) - set(orgs):
            bad(f"the binding to {b['role']} names unknown teams or orgs {sorted(unknown)}")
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
    users, group_headers = USER_HEADERS, GROUP_HEADERS
    if USER_HEADERS == DEFAULT_USER_HEADERS and GROUP_HEADERS == DEFAULT_GROUP_HEADERS:
        present = [f for f in FAMILIES if any(headers.get(h, "").strip() for h in f)]
        if len(present) > 1:
            return None  # both families: one of them came from the client
        users, group_headers = (present[0][:2], present[0][2:]) if present else ([], [])
    user = next((headers[h].strip() for h in users if headers.get(h, "").strip()), None)
    if not user:
        return None
    # groups from the first group header present, never several merged: a header the proxy doesn't set may be the client's
    raw = next((headers[h] for h in group_headers if headers.get(h, "").strip()), "")
    groups = [g.strip() for g in raw.split(",") if g.strip()]
    from_ldap = ldap.groups(user)
    return {"user": user, "groups": [*groups, *(x for x in from_ldap if x not in groups)], "local": False, "ldap_groups": from_ldap}


def _bound(ident, policy=None):
    """The policy's bindings that name this user or one of their groups. policy: a draft (default: the live one)."""
    policy = policy or POLICY
    if not policy or not ident or not ident["user"] or ident["local"]:
        return []
    me, groups = ident["user"].lower(), {g.lower() for g in ident["groups"]}
    return [b for b in policy["bindings"] if me in b["users"] or groups & b["groups"]]


def roles(ident, policy=None):
    return sorted({b["role"] for b in _bound(ident, policy)})


def teams_and_orgs(ident, policy=None):
    """-> (teams, orgs) this user's bindings name, for showing who they are."""
    bs = _bound(ident, policy)
    return sorted(set().union(*(b.get("teams", ()) for b in bs))), sorted(set().union(*(b.get("orgs", ()) for b in bs)))


def grants(ident, policy=None):
    """-> {permission: None (everywhere) or frozenset of (cluster, namespace) pairs it's limited to}."""
    policy = policy or POLICY
    if not ident:
        return {}
    if ident["local"]:
        return {p: None for p in ("view", "status", "runbooks")} if IN_CLUSTER else dict.fromkeys(PERMISSIONS)
    if not policy:  # nothing to administer without a policy, so never access; changes only for WRITE_ALLOW
        allowed = bool(WRITE_ALLOW & {ident["user"].lower(), *(g.lower() for g in ident["groups"])})
        return dict.fromkeys(set(PERMISSIONS) - {"access"} if allowed else ("view", "status", "runbooks"))
    out = {}
    for b in _bound(ident, policy):
        perms = policy["roles"][b["role"]]
        for p in PERMISSIONS if "*" in perms else perms:
            scope = None if p in CLUSTER_WIDE else b["scope"]
            out[p] = None if scope is None or (p in out and out[p] is None) else (out.get(p) or frozenset()) | scope
    return out


def permissions(ident, policy=None):
    """The permissions this user has somewhere."""
    return set(grants(ident, policy))


def scope(ident, permission="view", policy=None):
    """None if the permission holds everywhere, else the (cluster, namespace) pairs it's limited to (empty: nowhere)."""
    g = grants(ident, policy)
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
    _remember(entry)
    if AUDIT_EVENTS and cluster and namespace and kind and name and result not in ("proposed",):
        threading.Thread(target=_event, args=(entry,), daemon=True).start()
    return entry


# The latest entries, for admins on the Access page (#117): shared through Redis when it's set, so every replica shows
# the same list; otherwise this process's since it started. stdout stays the record to keep.
RECENT_MAX = 500
_recent = collections.deque(maxlen=RECENT_MAX)


def _remember(entry):
    if store.enabled():
        try:
            r = store.redis()
            r.lpush(store.P + "audit", json.dumps(entry, default=str))
            r.ltrim(store.P + "audit", 0, RECENT_MAX - 1)
            return
        except Exception:
            pass  # Redis away: keep it here instead
    _recent.appendleft(entry)


def recent(n=200):
    """The latest audit entries, newest first."""
    if store.enabled():
        try:
            return [json.loads(x) for x in store.redis().lrange(store.P + "audit", 0, n - 1)]
        except Exception:
            pass
    return list(_recent)[:n]


# Also record each change as a Kubernetes Event on the object (#117): it shows on the object's Events tab and in
# kubectl get events, and outlives the pod's stdout. Events expire (the API server keeps them ~1h by default), so ship
# the stdout lines for a lasting record.
AUDIT_EVENTS = os.environ.get("AUDIT_EVENTS", "true").lower() not in ("0", "false", "no")
API_VERSION = {"Deployment": "apps/v1", "StatefulSet": "apps/v1", "DaemonSet": "apps/v1", "Job": "batch/v1", "CronJob": "batch/v1",
               "Pod": "v1", "Application": "argoproj.io/v1alpha1", "HorizontalPodAutoscaler": "autoscaling/v2",
               "VerticalPodAutoscaler": "autoscaling.k8s.io/v1"}


def _event(e):
    from dashboard import kube
    if kube.DEMO:
        return
    ok = e["result"] == "ok"
    words = ["sre-dashboard:", e["user"] or "someone", e["action"]] + ([] if ok else [f"({e['result']})"])
    if e.get("message"):
        words.append(f"- {e['message']}")
    try:
        kube.write(e["cluster"], "POST", f"/api/v1/namespaces/{e['namespace']}/events", {
            "metadata": {"generateName": f"{e['name'][:200]}.sre-dashboard-", "namespace": e["namespace"]},
            "involvedObject": {"kind": e["kind"], "name": e["name"], "namespace": e["namespace"], "apiVersion": API_VERSION.get(e["kind"], "")},
            "reason": "SreDashboard" + "".join(w.title() for w in e["action"].split("-")), "type": "Normal" if ok else "Warning",
            "message": " ".join(words)[:1000], "source": {"component": "sre-dashboard"}, "reportingComponent": "sre-dashboard",
            "firstTimestamp": e["ts"], "lastTimestamp": e["ts"], "count": 1})
    except Exception as err:  # best effort: the stdout line is the record
        print(json.dumps({"audit_event_failed": str(err)[:200], "action": e["action"], "name": e["name"]}), file=sys.stderr, flush=True)
