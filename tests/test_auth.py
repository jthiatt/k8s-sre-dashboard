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
