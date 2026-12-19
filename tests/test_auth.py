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
                          "can_write": True}.items()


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
        assert me["roles"] == ["admin"] and me["permissions"] == ["actions", "terminal", "view"] and me["can_write"]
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
    auth.POLICY["bindings"].append({"role": "operator", "users": {"cy@acme.io"}, "groups": set()})
    assert rbac.post("/api/actions/restart", json=body, headers=CY).status_code == 200
    r = rbac.post("/api/terminal", json={**body, "name": "checkout-1"}, headers=CY)
    assert r.status_code == 403 and "terminal permission" in r.json["message"]
    assert rbac.get("/api/me", headers=CY).json["terminal"] is False and rbac.get("/api/me", headers=ANA).json["terminal"] is True


def test_on_a_laptop_you_are_admin_even_with_a_policy(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    monkeypatch.setattr(auth, "POLICY", policy(tmp_path, {"bindings": [{"role": "admin", "users": ["x@y.z"]}]}))
    me = app.test_client().get("/api/me").json
    assert me["permissions"] == ["actions", "terminal", "view"] and me["sign_out"] is None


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
        assert importlib.reload(auth).POLICY["bindings"] == [{"role": "admin", "users": set(), "groups": {"ops"}}]
    finally:
        monkeypatch.delenv("ACCESS_POLICY")
        importlib.reload(auth)


def test_the_user_name_when_there_is_no_email(proxy):
    # oauth2-proxy's htpasswd users have a name but no email
    me = app.test_client().get("/api/me", headers={"X-Forwarded-User": "ana"}).json
    assert me["user"] == "ana"
    me = app.test_client().get("/api/me", headers={"X-Forwarded-User": "ana", "X-Forwarded-Email": "ana@acme.io"}).json
    assert me["user"] == "ana@acme.io"
