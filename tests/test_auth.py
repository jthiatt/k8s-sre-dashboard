import json

import pytest

from dashboard import auth
from dashboard.app import app


@pytest.fixture
def proxy(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    return monkeypatch


def test_without_proxy_on_a_laptop_you_are_the_user(monkeypatch):
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    me = app.test_client().get("/api/me").json
    assert me["user"].startswith("local:") and me["local"] and me["can_write"] and not me["auth_proxy"]


def test_without_proxy_in_a_pod_nobody_writes(monkeypatch):
    monkeypatch.setattr(auth, "IN_CLUSTER", True)
    me = app.test_client().get("/api/me").json
    assert me["user"] is None and not me["can_write"]


def test_proxy_requires_the_header(proxy):
    c = app.test_client()
    r = c.get("/api/workloads")
    assert r.status_code == 401 and r.json == {"error": "not signed in", "sign_in": "/oauth2/start"}
    assert c.get("/").status_code == 200 and c.get("/healthz").status_code == 200  # the page and probes still load
    me = c.get("/api/me", headers={"X-Auth-Request-Email": "ana@acme.io", "X-Auth-Request-Groups": "sre, devs"}).json
    assert me.items() >= {"user": "ana@acme.io", "groups": ["sre", "devs"], "local": False, "auth_proxy": True,
                          "can_write": False, "permissions": ["runbooks", "status", "view"]}.items()


def test_without_a_policy_or_write_allow_nobody_may_change_anything(proxy):
    """Signing in mustn't be enough to restart prod or open a shell: with a GitHub or Google provider that's anyone (#104)."""
    who = auth.identity({"X-Forwarded-Email": "random-person@gmail.com"})
    assert sorted(auth.permissions(who)) == ["runbooks", "status", "view"]
    assert not auth.can(who, "terminal") and not auth.can_write(who)


def test_custom_header(proxy):
    proxy.setattr(auth, "USER_HEADERS", ["X-Goog-Authenticated-User-Email"])
    c = app.test_client()
    assert c.get("/api/me", headers={"X-Forwarded-Email": "ana@acme.io"}).status_code == 401
    assert c.get("/api/me", headers={"X-Goog-Authenticated-User-Email": "ana@acme.io"}).json["user"] == "ana@acme.io"


def test_write_allowlist_matches_email_or_group(proxy):
    proxy.setattr(auth, "WRITE_ALLOW", {"sre", "boss@acme.io"})
    who = lambda user, groups=(): auth.identity({"X-Forwarded-Email": user, "X-Forwarded-Groups": ",".join(groups)})
    assert auth.can_write(who("ana@acme.io", ["SRE"]))
    assert auth.can_write(who("Boss@acme.io"))
    assert not auth.can_write(who("dev@acme.io", ["devs"]))
    assert not auth.can_write(None)


def test_audit_is_one_json_line(capsys):
    auth.audit({"user": "ana@acme.io", "groups": ["sre"]}, "restart", "prod", "shop", "Deployment", "checkout", replicas=3)
    entry = json.loads(capsys.readouterr().out)
    assert entry.pop("ts").endswith("+00:00")
    assert entry == {"audit": True, "user": "ana@acme.io", "groups": ["sre"], "action": "restart", "cluster": "prod",
                     "namespace": "shop", "kind": "Deployment", "name": "checkout", "result": "ok", "replicas": 3}


def policy(tmp_path, p):
    f = tmp_path / "access.json"
    f.write_text(json.dumps(p))
    return auth.load_policy(str(f))


ALL = ["access", "actions", "runbooks", "status", "terminal", "view"]
WORK = ["actions", "runbooks", "status", "terminal", "view"]  # developer, lead
ANA = {"X-Forwarded-Email": "Ana@acme.io", "X-Forwarded-Groups": "devs"}
BEN = {"X-Forwarded-Email": "ben@acme.io", "X-Forwarded-Groups": "SRE-Admins,devs"}
CY = {"X-Forwarded-Email": "cy@acme.io", "X-Forwarded-Groups": "devs"}


@pytest.fixture
def rbac(proxy, tmp_path):
    proxy.setattr(auth, "POLICY", policy(tmp_path, {"roles": {"viewer": ["view"]}, "bindings": [
        {"role": "admin", "users": ["ana@acme.io"]}, {"role": "admin", "groups": ["sre-admins"]},
        {"role": "viewer", "users": ["cy@acme.io"]}]}))
    return app.test_client()


def test_admin_by_user_or_group_can_do_everything(rbac):
    for who in (ANA, BEN):  # case doesn't matter, for users or groups
        me = rbac.get("/api/me", headers=who).json
        assert me["roles"] == ["admin"] and me["permissions"] == ALL and me["can_write"]
        assert rbac.get("/api/workloads", headers=who).status_code == 200


def test_a_lesser_role_gets_only_its_permissions(rbac):
    me = rbac.get("/api/me", headers=CY).json
    assert me["roles"] == ["viewer"] and me["permissions"] == ["view"] and not me["can_write"]
    assert rbac.get("/api/workloads", headers=CY).status_code == 200


def test_no_role_no_access_and_it_is_audited(rbac, capsys):
    who = {"X-Forwarded-Email": "eve@acme.io", "X-Forwarded-Groups": "devs"}
    me = rbac.get("/api/me", headers=who).json
    assert me["permissions"] == [] and me["roles"] == [] and me["sign_out"] == "/oauth2/sign_out"
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert line.items() >= {"user": "eve@acme.io", "action": "sign-in", "result": "denied"}.items()
    for path in ("/api/workloads", "/api/cost", "/api/runbooks"):
        r = rbac.get(path, headers=who)
        assert r.status_code == 403 and "no role" in r.json["error"]
    assert rbac.get("/", headers=who).status_code == 200  # the page loads, to say so


def test_actions_and_terminal_need_their_own_permissions(rbac, monkeypatch):
    from dashboard import actions, terminal
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(terminal, "ENABLED", True)
    body = {"cluster": "staging", "namespace": "shop", "kind": "Deployment", "name": "checkout"}
    r = rbac.post("/api/actions/restart", json=body, headers=CY)
    assert r.status_code == 403 and "permission to make changes" in r.json["message"]
    auth.POLICY["roles"]["operator"] = {"view", "actions"}
    auth.POLICY["bindings"].append({"role": "operator", "users": {"cy@acme.io"}, "groups": set(), "scope": None})
    assert rbac.post("/api/actions/restart", json=body, headers=CY).status_code == 200
    r = rbac.post("/api/terminal", json={**body, "name": "checkout-1"}, headers=CY)
    assert r.status_code == 403 and "terminal permission" in r.json["message"]
    assert rbac.get("/api/me", headers=CY).json["terminal"] is False and rbac.get("/api/me", headers=ANA).json["terminal"] is True


def test_on_a_laptop_you_are_admin_even_with_a_policy(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    monkeypatch.setattr(auth, "POLICY", policy(tmp_path, {"bindings": [{"role": "admin", "users": ["x@y.z"]}]}))
    me = app.test_client().get("/api/me").json
    assert me["permissions"] == ALL and me["sign_out"] is None


@pytest.mark.parametrize("bad, message", [
    ({"roles": {"viewer": ["view", "delete-everything"]}}, "unknown permissions ['delete-everything']"),
    ({"bindings": [{"role": "root", "users": ["a"]}]}, "unknown role 'root'"),
    ({"bindings": [{"role": "admin"}]}, "names no users or groups"),
])
def test_policy_mistakes_stop_the_app(tmp_path, bad, message):
    with pytest.raises(ValueError, match=message.replace("[", r"\[").replace("]", r"\]")):
        policy(tmp_path, bad)


def test_policy_from_the_environment_at_start(tmp_path, monkeypatch):
    import importlib
    f = tmp_path / "p.json"
    f.write_text('{"bindings": [{"role": "admin", "groups": ["ops"]}]}')
    monkeypatch.setenv("ACCESS_POLICY", str(f))
    try:
        assert importlib.reload(auth).POLICY["bindings"] == [{"role": "admin", "users": set(), "groups": {"ops"}, "scope": None, "teams": set(), "orgs": set()}]
    finally:
        monkeypatch.delenv("ACCESS_POLICY")
        importlib.reload(auth)


def test_the_user_name_when_there_is_no_email(proxy):
    # oauth2-proxy's htpasswd users have a name but no email
    me = app.test_client().get("/api/me", headers={"X-Forwarded-User": "ana"}).json
    assert me["user"] == "ana"
    me = app.test_client().get("/api/me", headers={"X-Forwarded-User": "ana", "X-Forwarded-Email": "ana@acme.io"}).json
    assert me["user"] == "ana@acme.io"


DEV = {"X-Forwarded-Email": "dee@acme.io", "X-Forwarded-Groups": "team-shop"}


@pytest.fixture
def dev(proxy, tmp_path):
    """dee is a developer in the shop namespace, on every cluster."""
    proxy.setattr(auth, "POLICY", policy(tmp_path, {"bindings": [
        {"role": "admin", "users": ["ana@acme.io"]}, {"role": "developer", "groups": ["team-shop"], "namespaces": ["shop"]}]}))
    c = app.test_client()
    return lambda method, path, **kw: getattr(c, method)(path, headers=DEV, **kw)


def test_a_developer_sees_only_their_namespace(dev):
    me = dev("get", "/api/me").json
    assert me["roles"] == ["developer"] and me["permissions"] == WORK and me["scope"] == ["*/shop"]
    ws = dev("get", "/api/workloads").json["workloads"]
    assert ws and {w["namespace"] for w in ws} == {"shop"}
    cost = dev("get", "/api/cost").json
    assert {n["namespace"] for n in cost["by_namespace"]} == {"shop"} and {w["namespace"] for w in cost["workloads"]} == {"shop"}
    shop_total = sum(n["monthly"] for n in cost["by_namespace"])
    assert abs(sum(c["monthly"] for c in cost["by_cluster"]) - shop_total) < 0.01
    vulns = dev("get", "/api/vulns").json
    assert {w["namespace"] for w in vulns["workloads"] + vulns["misconfig"] + vulns["exposed_secrets"]} <= {"shop"}
    assert all(w.split("/")[1] == "shop" for v in vulns["cves"] for w in v["workloads"])
    apps = dev("get", "/api/pipelines").json["apps"]
    assert apps and "postgres" not in {a["name"] for a in apps}  # deploys to data
    clusters = dev("get", "/api/clusters").json
    assert sum(c["workloads"] for c in clusters) == len(ws)


def test_a_developer_cant_open_other_namespaces(dev):
    for path in ("/api/workloads/staging/data/StatefulSet/postgres", "/api/logs/staging/data/postgres-0",
                 "/api/logs/staging/data/StatefulSet/postgres", "/api/traffic/staging/data"):
        r = dev("get", path)
        assert r.status_code == 403 and "view permission in staging/data" in r.json["error"], path
    assert dev("get", "/api/workloads/staging/shop/Deployment/checkout").status_code == 200
    assert dev("post", "/api/explain", json={"cluster": "staging", "namespace": "data", "kind": "StatefulSet", "name": "postgres"}).status_code in (403, 404)


def test_a_developer_has_the_cluster_pages(dev):
    assert dev("get", "/api/status").status_code == 200
    assert dev("get", "/api/runbooks").status_code == 200 and dev("get", "/api/runbooks/oomkilled").status_code == 200


def test_a_developer_acts_only_in_their_namespace(dev, monkeypatch):
    from dashboard import actions, demo, terminal
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(terminal, "ENABLED", True)
    r = dev("post", "/api/actions/restart", json={"cluster": "staging", "namespace": "data", "kind": "StatefulSet", "name": "postgres"})
    assert r.status_code == 403 and "staging/data" in r.json["message"]
    assert not any("/namespaces/data/" in w[2] for w in demo.WRITES)
    assert dev("post", "/api/actions/restart", json={"cluster": "staging", "namespace": "shop", "kind": "Deployment", "name": "checkout"}).status_code == 200
    r = dev("post", "/api/terminal", json={"cluster": "staging", "namespace": "data", "name": "postgres-0"})
    assert r.status_code == 403 and "staging/data" in r.json["message"]
    assert dev("get", "/api/me").json["terminal"] is True


def test_bindings_add_up_per_environment(proxy, tmp_path):
    proxy.setattr(auth, "POLICY", policy(tmp_path, {"bindings": [
        {"role": "developer", "groups": ["team-shop"], "namespaces": ["shop"], "clusters": ["staging*"]},
        {"role": "viewer", "groups": ["team-shop"], "namespaces": ["shop"], "clusters": ["prod-*"]},
        {"role": "developer", "users": ["dee@acme.io"], "namespaces": ["data-*"], "clusters": ["staging"]}]}))
    ident = auth.identity(DEV)
    assert auth.can(ident, "actions", "staging", "shop") and auth.can(ident, "terminal", "staging", "shop")
    assert auth.can(ident, "view", "prod-us-east-1", "shop") and auth.can(ident, "view", "prod-eu-west-1", "shop")
    assert not auth.can(ident, "actions", "prod-us-east-1", "shop") and not auth.can(ident, "terminal", "prod-eu-west-1", "shop")
    assert auth.can(ident, "view", "staging", "data-eu") and not auth.can(ident, "view", "prod-us-east-1", "data-eu")
    assert not auth.can(ident, "view", "prod-us-east-1", "data")
    assert auth.scope(ident, "status") is None  # cluster-wide pages aren't limited by namespaces
    proxy.setattr(auth, "POLICY", policy(tmp_path, {"bindings": [  # everywhere wins over somewhere
        {"role": "developer", "groups": ["team-shop"], "namespaces": ["shop"]}, {"role": "developer", "users": ["dee@acme.io"]}]}))
    assert auth.scope(ident) is None


def test_prod_is_read_only_for_a_developer_with_a_viewer_binding(proxy, tmp_path, monkeypatch):
    from dashboard import actions
    monkeypatch.setattr(actions, "ENABLED", True)
    proxy.setattr(auth, "POLICY", policy(tmp_path, {"bindings": [
        {"role": "developer", "groups": ["team-shop"], "namespaces": ["shop"], "clusters": ["staging"]},
        {"role": "viewer", "groups": ["team-shop"], "namespaces": ["shop"], "clusters": ["prod-*"]}]}))
    c = app.test_client()
    ws = c.get("/api/workloads", headers=DEV).json["workloads"]
    assert {(w["cluster"], w["namespace"]) for w in ws} == {(x, "shop") for x in ("staging", "prod-us-east-1", "prod-eu-west-1")}
    body = {"kind": "Deployment", "namespace": "shop", "name": "checkout"}
    r = c.post("/api/actions/restart", json={**body, "cluster": "prod-us-east-1", "confirm": "checkout"}, headers=DEV)
    assert r.status_code == 403 and "prod-us-east-1/shop" in r.json["message"]
    assert c.post("/api/actions/restart", json={**body, "cluster": "staging"}, headers=DEV).status_code == 200


def test_a_role_with_only_cluster_pages(proxy, tmp_path):
    proxy.setattr(auth, "POLICY", policy(tmp_path, {"roles": {"oncall-lite": ["status", "runbooks"]},
                                                    "bindings": [{"role": "oncall-lite", "groups": ["team-shop"]}]}))
    c = app.test_client()
    assert c.get("/api/status", headers=DEV).status_code == 200
    assert c.get("/api/workloads", headers=DEV).status_code == 403


def test_admin_cant_be_redefined(tmp_path):
    with pytest.raises(ValueError, match="admin is built in"):
        policy(tmp_path, {"roles": {"admin": ["view"]}})


ORG = {"teams": {"shop": ["shop"], "data": ["data"], "platform": ["observability", "kube-*"]},
       "orgs": {"commerce": ["shop", "data"], "infra": ["platform"]}}
LEAD = {"X-Forwarded-Email": "lea@acme.io", "X-Forwarded-Groups": "commerce-architects"}


@pytest.fixture
def org(proxy, tmp_path):
    proxy.setattr(auth, "POLICY", policy(tmp_path, {**ORG, "bindings": [
        {"role": "lead", "groups": ["commerce-architects"], "orgs": ["commerce"]},
        {"role": "developer", "groups": ["team-shop"], "teams": ["shop"], "clusters": ["staging"]}]}))
    return app.test_client()


def test_a_lead_sees_every_team_in_their_org(org):
    me = org.get("/api/me", headers=LEAD).json
    assert me["roles"] == ["lead"] and me["orgs"] == ["commerce"] and me["teams"] == ["data", "shop"]
    assert me["permissions"] == WORK and me["scope"] == ["*/data", "*/shop"]
    ws = org.get("/api/workloads", headers=LEAD).json["workloads"]
    assert {w["namespace"] for w in ws} == {"shop", "data"}
    assert org.get("/api/workloads/staging/data/StatefulSet/postgres", headers=LEAD).status_code == 200
    r = org.get("/api/logs/staging/observability/x", headers=LEAD)
    assert r.status_code == 403 and "staging/observability" in r.json["error"]


def test_a_teams_developer_sees_only_their_team(org):
    me = org.get("/api/me", headers=DEV).json
    assert me["teams"] == ["shop"] and me["orgs"] == [] and me["scope"] == ["staging/shop"]
    ws = org.get("/api/workloads", headers=DEV).json["workloads"]
    assert {(w["cluster"], w["namespace"]) for w in ws} == {("staging", "shop")}


def test_a_lead_can_act_across_the_org(org, monkeypatch):
    from dashboard import actions
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(actions, "PROD", __import__("re").compile("^$"))
    act = lambda ns, kind, name: org.post("/api/actions/restart", headers=LEAD,
                                          json={"cluster": "staging", "namespace": ns, "kind": kind, "name": name}).status_code
    assert act("shop", "Deployment", "checkout") == 200 and act("data", "StatefulSet", "postgres") == 200
    assert act("argocd", "Deployment", "argocd-server") == 403


def test_team_patterns_and_per_environment_leads(proxy, tmp_path):
    proxy.setattr(auth, "POLICY", policy(tmp_path, {**ORG, "bindings": [
        {"role": "lead", "groups": ["infra-architects"], "orgs": ["infra"], "clusters": ["staging"]},
        {"role": "viewer", "groups": ["infra-architects"], "orgs": ["infra"], "clusters": ["prod-*"]}]}))
    ident = auth.identity({"X-Forwarded-Email": "ira@acme.io", "X-Forwarded-Groups": "infra-architects"})
    assert auth.can(ident, "terminal", "staging", "kube-system") and auth.can(ident, "view", "prod-eu-west-1", "kube-public")
    assert not auth.can(ident, "terminal", "prod-eu-west-1", "kube-system") and not auth.can(ident, "view", "staging", "shop")


@pytest.mark.parametrize("bad, message", [
    ({"teams": {"shop": []}}, "team shop needs a list of namespaces"),
    ({"teams": {"shop": ["shop"]}, "orgs": {"commerce": ["shop", "nope"]}}, r"org commerce needs a list of teams; unknown: \['nope'\]"),
    ({"teams": {"shop": ["shop"]}, "bindings": [{"role": "lead", "groups": ["g"], "orgs": ["commerse"]}]}, "unknown teams or orgs"),
    ({"bindings": [{"role": "developer", "groups": ["g"], "teams": ["shop"]}]}, "unknown teams or orgs"),
])
def test_team_and_org_mistakes_stop_the_app(tmp_path, bad, message):
    with pytest.raises(ValueError, match=message):
        policy(tmp_path, bad)


def test_an_observer_sees_only_cluster_pages(proxy, tmp_path):
    proxy.setattr(auth, "POLICY", policy(tmp_path, {"bindings": [{"role": "observer", "groups": ["finance"]}]}))
    c, who = app.test_client(), {"X-Forwarded-Email": "fin@acme.io", "X-Forwarded-Groups": "finance"}
    me = c.get("/api/me", headers=who).json
    assert me["roles"] == ["observer"] and me["permissions"] == ["runbooks", "status"] and me["chat"] is False
    assert c.get("/api/status", headers=who).status_code == 200 and c.get("/api/runbooks", headers=who).status_code == 200
    for path in ("/api/workloads", "/api/cost", "/api/clusters", "/api/vulns", "/api/pipelines", "/api/logs/staging/shop/x"):
        assert c.get(path, headers=who).status_code == 403, path


def test_a_viewer_bound_to_an_org_reads_its_namespaces_only(proxy, tmp_path, monkeypatch):
    from dashboard import actions, terminal
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(terminal, "ENABLED", True)
    proxy.setattr(auth, "POLICY", policy(tmp_path, {**ORG, "bindings": [{"role": "viewer", "groups": ["pm"], "orgs": ["commerce"]}]}))
    c, who = app.test_client(), {"X-Forwarded-Email": "pat@acme.io", "X-Forwarded-Groups": "pm"}
    me = c.get("/api/me", headers=who).json
    assert me["permissions"] == ["runbooks", "status", "view"] and me["scope"] == ["*/data", "*/shop"] and me["terminal"] is False
    assert {w["namespace"] for w in c.get("/api/workloads", headers=who).json["workloads"]} == {"shop", "data"}
    body = {"cluster": "staging", "namespace": "shop", "kind": "Deployment", "name": "checkout"}
    assert c.post("/api/actions/restart", json=body, headers=who).status_code == 403
    assert c.post("/api/terminal", json={**body, "name": "checkout-1"}, headers=who).status_code == 403


def test_a_change_is_also_an_event_on_the_object(monkeypatch):
    """Audit outlives stdout and shows on the object's Events tab (#117)."""
    from dashboard import kube
    monkeypatch.setattr(kube, "DEMO", False)
    posted = []
    monkeypatch.setattr(kube, "write", lambda c, m, path, body=None, patch="merge": posted.append((c, m, path, body)))
    e = auth.audit({"user": "ana@acme.io"}, "set-image", "prod", "shop", "Deployment", "checkout")
    auth._event(e)  # what audit() starts in the background
    c, m, path, body = posted[-1]
    assert (c, m, path) == ("prod", "POST", "/api/v1/namespaces/shop/events")
    assert body["involvedObject"] == {"kind": "Deployment", "name": "checkout", "namespace": "shop", "apiVersion": "apps/v1"}
    assert body["reason"] == "SreDashboardSetImage" and body["type"] == "Normal" and body["message"] == "sre-dashboard: ana@acme.io set-image"
    auth._event(auth.audit({"user": "dee"}, "scale", "prod", "data", "StatefulSet", "pg", result="denied", message="not in data"))
    assert posted[-1][3]["type"] == "Warning" and posted[-1][3]["message"] == "sre-dashboard: dee scale (denied) - not in data"
    monkeypatch.setattr(kube, "write", lambda *a, **k: (_ for _ in ()).throw(kube.ApiError(403, "forbidden")))
    auth._event(e)  # best effort: no raise


def test_default_headers_never_mix_two_families(proxy):
    """A proxy sets one family and may not strip the other: a client mustn't add groups or a user through it (#107)."""
    me = lambda h: auth.identity(h)
    assert me({"X-Forwarded-Email": "dev@acme.io", "X-Forwarded-Groups": "devs"})["groups"] == ["devs"]
    assert me({"X-Auth-Request-Email": "dev@acme.io", "X-Auth-Request-Groups": "devs"})["groups"] == ["devs"]
    assert me({"X-Forwarded-Email": "dev@acme.io", "X-Forwarded-Groups": "devs", "X-Auth-Request-Groups": "sre-admins"}) is None
    assert me({"X-Auth-Request-Email": "dev@acme.io", "X-Forwarded-Email": "admin@acme.io"}) is None
    assert me({"X-Forwarded-User": "dev"})["user"] == "dev"  # htpasswd users: the name, same family


def test_configured_group_headers_are_not_merged(proxy):
    proxy.setattr(auth, "USER_HEADERS", ["X-Goog-Authenticated-User-Email"])
    proxy.setattr(auth, "GROUP_HEADERS", ["X-Goog-Groups", "X-Other-Groups"])
    who = auth.identity({"X-Goog-Authenticated-User-Email": "dev@acme.io", "X-Goog-Groups": "devs", "X-Other-Groups": "sre-admins"})
    assert who["groups"] == ["devs"]
