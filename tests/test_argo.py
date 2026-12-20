"""The Argo CD app page: what Argo CD's UI shows, from the Application object, plus diffs from its API."""
import json

import pytest

from dashboard import actions, argocd, auth, kube, pipelines
from dashboard.app import app

APP = {"metadata": {"name": "web", "namespace": "argocd"},
       "spec": {"project": "shop", "source": {"repoURL": "https://github.com/acme/gitops.git", "path": "web", "targetRevision": "main"},
                "destination": {"namespace": "shop"}, "syncPolicy": {"automated": {"prune": True}}},
       "status": {"sync": {"status": "OutOfSync", "revision": "c" * 40}, "health": {"status": "Degraded"}, "reconciledAt": "2026-12-19T10:00:00Z",
                  "resources": [{"group": "apps", "kind": "Deployment", "namespace": "shop", "name": "web", "status": "OutOfSync",
                                 "health": {"status": "Degraded", "message": "0 of 2 available"}},
                                {"kind": "ConfigMap", "namespace": "shop", "name": "old", "status": "OutOfSync", "requiresPruning": True},
                                {"group": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "web", "status": "Synced"}],
                  "conditions": [{"type": "SyncError", "message": "boom", "lastTransitionTime": "2026-12-19T09:00:00Z"}],
                  "operationState": {"phase": "Failed", "message": "one or more objects failed to apply",
                                     "operation": {"initiatedBy": {"automated": True}},
                                     "syncResult": {"revision": "c" * 40, "resources": [
                                         {"kind": "Deployment", "namespace": "shop", "name": "web", "status": "SyncFailed", "message": "invalid"}]}}}}


def test_the_application_object_has_what_argo_cds_ui_shows():
    a = pipelines.parse_app("staging", APP)
    assert a["auto_prune"] is True and a["refreshed"] == "2026-12-19T10:00:00Z"
    assert [(r["kind"], r["sync"], r["health"], r["prune"]) for r in a["resources"]] == [
        ("Deployment", "OutOfSync", "Degraded", False), ("ConfigMap", "OutOfSync", None, True), ("ClusterRole", "Synced", None, False)]
    assert a["resources"][2]["namespace"] == "" and a["resources"][0]["health_message"] == "0 of 2 available"
    assert a["conditions"] == [{"type": "SyncError", "message": "boom", "time": "2026-12-19T09:00:00Z"}]
    assert a["operation"]["by"] == "auto-sync" and a["operation"]["resources"][0]["status"] == "SyncFailed"
    bare = pipelines.parse_app("staging", {"metadata": {"name": "x", "namespace": "argocd"}})
    assert bare["resources"] == [] and bare["conditions"] == [] and bare["operation"] is None


def state(**o):
    return json.dumps({"apiVersion": "v1", "metadata": {"name": "x", "namespace": "shop", "uid": "u", "resourceVersion": "9",
                                                         "managedFields": [{}], "annotations": {argocd.LAST_APPLIED: "{}"}}, **o})


def test_diffs_ignore_noise_hide_secrets_and_respect_scope(monkeypatch):
    items = [{"kind": "Deployment", "namespace": "shop", "name": "web", "normalizedLiveState": state(kind="Deployment", spec={"replicas": 2}, status={"x": 1}),
              "predictedLiveState": state(kind="Deployment", spec={"replicas": 3})},
             {"kind": "Deployment", "namespace": "shop", "name": "same", "liveState": state(kind="Deployment"), "targetState": state(kind="Deployment")},
             {"kind": "Secret", "namespace": "shop", "name": "db", "liveState": state(kind="Secret", data={"pw": "b2xk"}), "targetState": state(kind="Secret", data={"pw": "bmV3", "user": "dQ=="})},
             {"kind": "ConfigMap", "namespace": "shop", "name": "new", "liveState": "null", "targetState": state(kind="ConfigMap")},
             {"kind": "ClusterRole", "namespace": "", "name": "web", "liveState": state(kind="ClusterRole", rules=[]), "targetState": "null"},
             {"kind": "Deployment", "namespace": "data", "name": "other", "liveState": state(kind="Deployment", a=1), "targetState": state(kind="Deployment", a=2)}]
    monkeypatch.setattr(argocd, "DEMO", False)
    monkeypatch.setattr(argocd, "_api", lambda c, path, params: {"items": items})
    out = {f'{x["kind"]}/{x["name"]}': x for x in argocd.diffs("staging", {"name": "web", "namespace": "argocd"})}
    assert set(out) == {"Deployment/web", "Secret/db", "ConfigMap/new", "ClusterRole/web", "Deployment/other"}  # not the unchanged one
    assert (out["ConfigMap/new"]["change"], out["ClusterRole/web"]["change"]) == ("added", "removed")
    web = out["Deployment/web"]["diff"]
    assert "-  replicas: 2\n+  replicas: 3" in web
    assert "status" not in web and "managedFields" not in web and "last-applied" not in web and "uid" not in web
    db = out["Secret/db"]["diff"]
    assert "b2xk" not in db and "bmV3" not in db and "+  user: (hidden)" in db
    scoped = argocd.diffs("staging", {"name": "web", "namespace": "argocd"}, lambda ns: bool(ns) and ns == "shop")
    assert {x["name"] for x in scoped} == {"web", "db", "new"}  # not data/, not the cluster-scoped ClusterRole


@pytest.fixture
def dev(monkeypatch, tmp_path):
    """dee: developer in shop only."""
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "POLICY", auth.parse({"bindings": [{"role": "developer", "groups": ["team-shop"], "namespaces": ["shop"]},
                                                                 {"role": "admin", "groups": ["sre"]}]}))
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(argocd, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["staging"])
    only_shop = {**APP["status"], "resources": [r for r in APP["status"]["resources"] if r.get("namespace") == "shop"]}
    variant = lambda name, spec=None, resources=None: pipelines.parse_app("staging", {
        **APP, "metadata": {"name": name, "namespace": "argocd"}, "spec": {**APP["spec"], **(spec or {})},
        "status": {**only_shop, **({"resources": resources} if resources is not None else {})}})
    apps = [variant("web"), variant("pg", {"destination": {"namespace": "data"}}),
            variant("crds", resources=APP["status"]["resources"]),  # also a cluster-scoped object
            variant("spill", resources=[*only_shop["resources"], {"kind": "Service", "namespace": "data", "name": "db"}]),
            variant("remote", {"destination": {"namespace": "shop", "server": "https://prod.example:6443"}})]
    monkeypatch.setattr(pipelines, "apps", lambda c: apps)
    real_get = kube.get
    monkeypatch.setattr(kube, "get", lambda c, path, **q: {} if "/appprojects/" in path else real_get(c, path, **q))  # no sync windows
    writes = []
    monkeypatch.setattr(kube, "write", lambda c, m, path, body=None, patch="merge": writes.append((path, body)) or {})
    monkeypatch.setattr(kube, "items", lambda c, path, **q: [
        {"type": "Warning", "reason": "OperationCompleted", "message": "failed", "involvedObject": {"kind": "Application", "name": "web"}, "metadata": {}, "lastTimestamp": "2026-12-19T09:00:00Z"},
        {"type": "Normal", "reason": "Other", "involvedObject": {"kind": "Application", "name": "pg"}, "metadata": {}},
        {"type": "Normal", "reason": "Pod", "involvedObject": {"kind": "Pod", "name": "web"}, "metadata": {}}])
    return app.test_client(), writes, {"X-Forwarded-Email": "dee@acme.io", "X-Forwarded-Groups": "team-shop"}


def test_a_developer_syncs_and_refreshes_their_own_app_but_no_one_elses(dev):
    c, writes, who = dev
    body = {"cluster": "staging", "namespace": "argocd", "name": "web"}
    r = c.post("/api/actions/argo-sync", json={**body, "prune": True}, headers=who)
    assert r.status_code == 200 and "deleting what's no longer in Git" in r.json["message"]
    assert writes[-1][1]["operation"]["sync"] == {"revision": "main", "prune": True}
    r = c.post("/api/actions/argo-refresh", json={**body, "hard": True}, headers=who)
    assert r.status_code == 200 and writes[-1] == ("/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/web",
                                                   {"metadata": {"annotations": {"argocd.argoproj.io/refresh": "hard"}}})
    c.post("/api/actions/argo-refresh", json=body, headers=who)
    assert writes[-1][1]["metadata"]["annotations"]["argocd.argoproj.io/refresh"] == "normal"
    n = len(writes)
    for action in ("argo-sync", "argo-refresh"):
        r = c.post(f"/api/actions/{action}", json={**body, "name": "pg"}, headers=who)
        assert r.status_code == 403 and "staging/data" in r.json["message"]
    # destination shop, but a sync changes more than shop (#110)
    for name, why in (("crds", "cluster-scoped"), ("spill", "staging/data"), ("remote", "another cluster")):
        r = c.post("/api/actions/argo-sync", json={**body, "name": name}, headers=who)
        assert r.status_code == 403 and why in r.json["message"], name
    admin = {"X-Forwarded-Email": "ana@acme.io", "X-Forwarded-Groups": "sre"}
    for name in ("crds", "spill", "remote", "pg"):
        assert c.post("/api/actions/argo-refresh", json={**body, "name": name}, headers=admin).status_code == 200, name
    r = c.post("/api/actions/argo-refresh", json={**body, "name": "ghost"}, headers=who)
    assert r.status_code == 403  # an unknown app is decided in argocd's namespace: not theirs
    assert len(writes) == n + 4  # only the admin's refreshes


def test_app_page_live_events_and_diffs(dev, monkeypatch):
    c, _, who = dev
    r = c.get("/api/pipelines/staging/web/live", headers=who)
    assert r.status_code == 200 and [e["reason"] for e in r.json["events"]] == ["OperationCompleted"]
    assert r.json["diff_configured"] is False and r.json["diffs"] is None
    assert c.get("/api/pipelines/staging/pg/live", headers=who).status_code == 404  # deploys to data
    assert c.get("/api/pipelines/nowhere/web/live", headers=who).status_code == 404

    monkeypatch.setenv("ARGOCD_URL", "https://argocd.example")
    monkeypatch.setenv("ARGOCD_TOKEN", "t")
    seen = []
    monkeypatch.setattr(argocd, "_api", lambda cl, path, params: seen.append((path, params)) or {"items": [
        {"kind": "ClusterRole", "namespace": "", "name": "web", "liveState": state(kind="ClusterRole", a=1), "targetState": state(kind="ClusterRole", a=2)},
        {"kind": "Deployment", "namespace": "shop", "name": "web", "liveState": state(kind="Deployment", a=1), "targetState": state(kind="Deployment", a=2)}]})
    r = c.get("/api/pipelines/staging/web/live", headers=who).json
    assert seen == [("/api/v1/applications/web/managed-resources", {"appNamespace": "argocd"})]
    assert [x["kind"] for x in r["diffs"]] == ["Deployment"]  # the developer doesn't see the cluster-scoped one
    admin = c.get("/api/pipelines/staging/web/live", headers={"X-Forwarded-Email": "root@acme.io", "X-Forwarded-Groups": "sre"}).json
    assert [x["kind"] for x in admin["diffs"]] == ["ClusterRole", "Deployment"]

    def down(*a):
        raise ConnectionError("refused")
    monkeypatch.setattr(argocd, "_api", down)
    assert "refused" in c.get("/api/pipelines/staging/web/live", headers=who).json["diff_error"]


def test_demo_shows_a_drifted_app():
    from dashboard import demo
    apps = [pipelines.parse_app("prod-us-east-1", x) for x in demo._world("prod-us-east-1")["apps"]]
    pg = next(x for x in apps if x["name"] == "postgres")
    assert pg["sync"] == "OutOfSync" and pg["conditions"] and any(r["prune"] for r in pg["resources"])
    ds = argocd.diffs("prod-us-east-1", pg)
    assert {d["change"] for d in ds} == {"changed", "removed"} and "+" in ds[0]["diff"]


def test_sync_windows_are_honoured(dev, monkeypatch):
    """Patching the Application's operation gets past Argo CD's sync windows: check them first (#110)."""
    c, writes, _ = dev
    admin = {"X-Forwarded-Email": "ana@acme.io", "X-Forwarded-Groups": "sre"}
    body = {"cluster": "staging", "namespace": "argocd", "name": "web"}
    sync = lambda: c.post("/api/actions/argo-sync", json=body, headers=admin)
    n = len(writes)
    # with Argo CD's API: it decides
    monkeypatch.setattr(argocd, "api_configured", lambda cluster: True)
    verdict = {"canSync": False, "activeWindows": [{"kind": "deny", "schedule": "0 22 * * *", "duration": "8h"}]}
    monkeypatch.setattr(argocd, "sync_windows", lambda cluster, app: verdict)
    r = sync()
    assert r.status_code == 409 and "sync window doesn't allow syncing web now (deny 0 22 * * * for 8h)" in r.json["message"]
    verdict.update(canSync=True, activeWindows=[{"kind": "deny", "schedule": "0 22 * * *", "duration": "8h", "manualSync": True}])
    assert sync().status_code == 200  # a deny window that allows manual syncs
    monkeypatch.setattr(argocd, "sync_windows", lambda cluster, app: (_ for _ in ()).throw(OSError("unreachable")))
    assert sync().status_code == 409  # can't tell: don't sync
    # without it: a project with windows is left to Argo CD
    monkeypatch.setattr(argocd, "api_configured", lambda cluster: False)
    monkeypatch.setattr(kube, "get", lambda cl, path, **q: {"spec": {"syncWindows": [{"kind": "allow"}]}} if path.endswith("/appprojects/shop") else {})
    r = sync()
    assert r.status_code == 409 and "ARGOCD_URL" in r.json["message"]
    assert c.post("/api/actions/argo-refresh", json=body, headers=admin).status_code == 200  # refresh changes nothing
    assert len(writes) == n + 2  # the allowed sync and the refresh
