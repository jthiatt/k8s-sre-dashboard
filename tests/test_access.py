"""The admin panel's API: reading, checking and saving the access policy, and where it's stored."""
import json

import pytest

from dashboard import access, auth, kube
from dashboard.app import app

ANA = {"X-Forwarded-Email": "ana@acme.io", "X-Forwarded-Groups": "sre-admins"}
DEE = {"X-Forwarded-Email": "dee@acme.io", "X-Forwarded-Groups": "team-shop"}
POLICY = {"teams": {"shop": ["shop"]}, "bindings": [
    {"role": "admin", "groups": ["sre-admins"]}, {"role": "developer", "groups": ["team-shop"], "teams": ["shop"]}]}


@pytest.fixture
def store(monkeypatch, tmp_path):
    """The policy in a writable file, as ACCESS_POLICY=... on a laptop."""
    f = tmp_path / "access.json"
    f.write_text(json.dumps(POLICY))
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(access, "FILE", str(f))
    monkeypatch.setattr(access, "CONFIGMAP", "")
    monkeypatch.setattr(access, "_state", {"version": None, "checked": 0.0, "error": None})
    monkeypatch.setattr(access, "_seen", {})
    monkeypatch.setattr(auth, "POLICY", auth.parse(POLICY))
    c = app.test_client()
    c.file = f
    return c


def test_only_admins_open_the_panel(store):
    assert store.get("/api/access", headers=DEE).status_code == 403
    assert "access" not in store.get("/api/me", headers=DEE).json["permissions"]
    assert "access" in store.get("/api/me", headers=ANA).json["permissions"]
    page = store.get("/api/access", headers=ANA).json
    assert page["policy"] == POLICY and page["editable"] and page["source"].startswith("file ")
    assert page["builtin_roles"]["lead"] and "shop" in page["namespaces"] and page["clusters"] == kube.clusters()
    assert {u["user"] for u in page["users"]} == {"dee@acme.io", "ana@acme.io"}  # seen via /api/me
    dee = next(u for u in page["users"] if u["user"] == "dee@acme.io")
    assert dee["roles"] == ["developer"] and dee["where"]["view"] == ["*/shop"] and dee["where"]["status"] is None


def test_save_reloads_and_audits(store, capsys):
    page = store.get("/api/access", headers=ANA).json
    new = {**POLICY, "bindings": [*POLICY["bindings"], {"role": "viewer", "users": ["eve@acme.io"]}]}
    r = store.put("/api/access", json={"policy": new, "version": page["version"]}, headers=ANA)
    assert r.status_code == 200 and r.json["policy"] == new and r.json["version"] != page["version"]
    assert json.loads(store.file.read_text()) == new
    assert store.get("/api/me", headers={"X-Forwarded-Email": "eve@acme.io"}).json["roles"] == ["viewer"]  # live now
    line = json.loads([l for l in capsys.readouterr().out.splitlines() if "access-update" in l][-1])
    assert line["user"] == "ana@acme.io" and line["added"] == ["viewer: eve@acme.io"] and line["removed"] == []


def test_a_stale_edit_is_refused(store):
    v = store.get("/api/access", headers=ANA).json["version"]
    store.file.write_text(json.dumps({**POLICY, "orgs": {"commerce": ["shop"]}}))  # someone else, meanwhile
    r = store.put("/api/access", json={"policy": POLICY, "version": v}, headers=ANA)
    assert r.status_code == 409 and "changed since you loaded it" in r.json["error"]
    assert "commerce" in store.file.read_text()


def test_mistakes_and_lockouts_are_refused(store):
    v = store.get("/api/access", headers=ANA).json["version"]
    put = lambda p: store.put("/api/access", json={"policy": p, "version": v}, headers=ANA)
    r = put({"bindings": [{"role": "admin", "groups": ["sre-admins"], "teams": ["nope"]}]})
    assert r.status_code == 400 and "unknown teams or orgs" in r.json["error"]
    assert put({"bindings": [{"role": "admin", "groups": ["sre-admins"], "namspaces": ["x"]}]}).json["error"].count("unknown keys")
    r = put({"bindings": [{"role": "admin", "groups": ["someone-else"]}]})
    assert r.status_code == 400 and "your own access" in r.json["error"]
    assert put("not a policy").status_code == 400
    assert json.loads(store.file.read_text()) == POLICY


def test_check_shows_what_a_user_would_get(store):
    r = store.post("/api/access/check", json={"user": "lea@acme.io", "groups": "commerce-architects, x"}, headers=ANA)
    assert r.json["roles"] == [] and r.json["permissions"] == []
    draft = {**POLICY, "orgs": {"commerce": ["shop"]},
             "bindings": [*POLICY["bindings"], {"role": "lead", "groups": ["commerce-architects"], "orgs": ["commerce"], "clusters": ["prod-*"]}]}
    r = store.post("/api/access/check", json={"user": "lea@acme.io", "groups": ["commerce-architects"], "policy": draft}, headers=ANA)
    assert r.json["roles"] == ["lead"] and r.json["orgs"] == ["commerce"] and r.json["where"]["terminal"] == ["prod-*/shop"]
    assert store.post("/api/access/check", json={"user": "x", "policy": {"bindings": 3}}, headers=ANA).status_code == 400
    assert store.post("/api/access/check", json={"groups": []}, headers=ANA).status_code == 400
    assert store.post("/api/access/check", json={"user": "x"}, headers=DEE).status_code == 403


def test_edits_made_elsewhere_are_picked_up_and_bad_ones_ignored(store):
    store.file.write_text(json.dumps({"bindings": [{"role": "admin", "groups": ["sre-admins"]}, {"role": "viewer", "users": ["zed@acme.io"]}]}))
    access.refresh(force=True)
    assert auth.roles({"user": "zed@acme.io", "groups": [], "local": False}) == ["viewer"]
    store.file.write_text("{oops")
    access.refresh(force=True)
    assert auth.roles({"user": "zed@acme.io", "groups": [], "local": False}) == ["viewer"]  # last good policy
    assert "JSONDecodeError" in store.get("/api/access", headers=ANA).json["error"]


def test_a_read_only_policy_shows_but_cant_be_saved(store, monkeypatch):
    monkeypatch.setattr(access, "editable", lambda: False)
    page = store.get("/api/access", headers=ANA).json
    assert page["editable"] is False
    r = store.put("/api/access", json={"policy": POLICY, "version": page["version"]}, headers=ANA)
    assert r.status_code == 409 and "read-only" in r.json["error"]


def test_without_a_policy_nobody_signed_in_gets_the_panel(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "POLICY", None)
    assert "access" not in app.test_client().get("/api/me", headers=ANA).json["permissions"]


def test_the_configmap_store(monkeypatch):
    """ACCESS_POLICY_CONFIGMAP: read with its resourceVersion, PUT with it, a 409 from the API is a conflict."""
    meta = {"name": "sre-access", "labels": {"app.kubernetes.io/managed-by": "Helm"}, "annotations": {"sre-dashboard/editable": "true"}}
    cm = {"metadata": {**meta, "resourceVersion": "7"}, "data": {"access.json": json.dumps(POLICY)}}
    puts = []

    def write(cluster, method, path, body=None, patch="merge"):
        puts.append((method, path, body))
        if body["metadata"]["resourceVersion"] != cm["metadata"]["resourceVersion"]:
            raise kube.ApiError(409, "Conflict")
        cm.update({"metadata": {**body["metadata"], "resourceVersion": "8"}, "data": body["data"]})
        return cm
    monkeypatch.setattr(access, "CONFIGMAP", "sre/sre-access")
    monkeypatch.setattr(access, "_state", {"version": None, "checked": 0.0, "error": None})
    monkeypatch.setattr(kube, "get", lambda cluster, path, **q: cm if path == "/api/v1/namespaces/sre/configmaps/sre-access" else {})
    monkeypatch.setattr(kube, "write", write)
    monkeypatch.setattr(auth, "POLICY", None)
    assert access.source() == ("configmap", "sre", "sre-access") and access.editable() and access.describe() == "ConfigMap sre/sre-access"
    assert access.read() == (POLICY, "7")
    access.refresh(force=True)
    assert auth.roles({"user": "x", "groups": ["sre-admins"], "local": False}) == ["admin"]
    new = {"bindings": [{"role": "admin", "groups": ["sre-admins"]}]}
    assert access.save(new, "7") == "8" and puts[-1][0] == "PUT" and json.loads(cm["data"]["access.json"]) == new
    assert puts[-1][2]["metadata"]["annotations"] == meta["annotations"] and puts[-1][2]["metadata"]["labels"] == meta["labels"]
    with pytest.raises(access.Conflict):
        access.save(POLICY, "7")
    monkeypatch.setattr(kube, "get", lambda cluster, path, **q: {})
    with pytest.raises(FileNotFoundError):
        access.read()
    with pytest.raises(FileNotFoundError):
        access.save(new, "8")


def test_seen_users_are_capped(monkeypatch):
    monkeypatch.setattr(access, "_seen", {})
    monkeypatch.setattr(access, "SEEN_MAX", 3)
    for i in range(5):
        access.seen({"user": f"u{i}", "groups": [], "local": False})
    access.seen({"user": "local:me", "groups": [], "local": True})
    assert [u["user"] for u in access.seen_users()] == ["u4", "u3", "u2"]


def test_admins_see_recent_changes(store, monkeypatch):
    """Who changed what, without leaving the dashboard (#117): newest first, denials too, admins only."""
    monkeypatch.setattr(auth, "_recent", __import__("collections").deque(maxlen=3))
    for i in range(4):
        auth.audit({"user": "dee@acme.io"}, "scale", "staging", "shop", "Deployment", f"web{i}", result="ok" if i < 3 else "denied")
    changes = store.get("/api/access", headers=ANA).json["changes"]
    assert [(c["name"], c["result"]) for c in changes] == [("web3", "denied"), ("web2", "ok"), ("web1", "ok")]  # capped
    assert store.get("/api/access", headers=DEE).status_code == 403
