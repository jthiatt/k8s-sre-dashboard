"""Each action against a fake Kubernetes API (kube.write recorded), through the HTTP endpoint."""
import json

import pytest

from dashboard import actions, auth, kube
from dashboard.app import app

APPS = [{"cluster": "staging", "namespace": "argocd", "name": "web", "auto_sync": False, "target_revision": "main",
         "revision": "c" * 40, "operation": {"phase": "Succeeded"},
         "history": [{"id": 7, "revision": "c" * 40}, {"id": 6, "revision": "b" * 40}]},
        {"cluster": "staging", "namespace": "argocd", "name": "auto", "auto_sync": True, "target_revision": "HEAD",
         "revision": "a" * 40, "operation": None, "history": [{"id": 1, "revision": "9" * 40}]},
        {"cluster": "staging", "namespace": "argocd", "name": "busy", "auto_sync": False, "target_revision": "HEAD",
         "revision": "a" * 40, "operation": {"phase": "Running"}, "history": []}]


@pytest.fixture
def api(monkeypatch):
    """POST an action; returns (status, json, writes, audit lines)."""
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["staging", "prod-us"])
    monkeypatch.setattr(actions.pipelines, "apps", lambda c: APPS)
    real_get = kube.get
    monkeypatch.setattr(kube, "get", lambda c, path, **q: {} if "/appprojects/" in path else real_get(c, path, **q))  # no sync windows
    monkeypatch.setattr(actions.resources, "hpa_for", lambda c, ns, k, n: None)
    writes = []
    monkeypatch.setattr(kube, "write", lambda c, method, path, body=None, patch="merge": writes.append((c, method, path, body, patch)) or {})
    client = app.test_client()

    def post(action, capsys=None, **body):
        r = client.post(f"/api/actions/{action}", json={"cluster": "staging", "namespace": "shop", **body})
        return r.status_code, r.json, writes
    return post


def test_restart_patches_the_pod_template(api):
    status, body, writes = api("restart", kind="Deployment", name="checkout")
    assert status == 200 and body == {"ok": True, "message": "Restarting Deployment shop/checkout"}
    (c, method, path, patch_body, patch), = writes
    assert (c, method, path, patch) == ("staging", "PATCH", "/apis/apps/v1/namespaces/shop/deployments/checkout", "strategic")
    assert "kubectl.kubernetes.io/restartedAt" in patch_body["spec"]["template"]["metadata"]["annotations"]


def test_restart_refuses_kinds_without_a_rollout(api):
    status, body, writes = api("restart", kind="CronJob", name="nightly")
    assert status == 409 and "only Deployment, StatefulSet, DaemonSet" in body["message"] and writes == []


def test_scale(api):
    status, body, writes = api("scale", kind="StatefulSet", name="postgres", replicas=3)
    assert status == 200 and writes == [("staging", "PATCH", "/apis/apps/v1/namespaces/shop/statefulsets/postgres/scale",
                                         {"spec": {"replicas": 3}}, "merge")]


@pytest.mark.parametrize("replicas", [-1, 101, "3", 2.5, True, None])
def test_scale_rejects_bad_counts(api, replicas):
    status, body, writes = api("scale", kind="Deployment", name="checkout", replicas=replicas)
    assert status == 409 and "0 to 100" in body["message"] and writes == []


def test_scale_refuses_daemonsets(api):
    assert api("scale", kind="DaemonSet", name="cilium", replicas=2)[0] == 409


def test_delete_pod(api):
    status, body, writes = api("delete-pod", name="checkout-abc12")
    assert status == 200 and writes == [("staging", "DELETE", "/api/v1/namespaces/shop/pods/checkout-abc12", None, "merge")]


def test_argo_sync_sets_the_operation(api):
    status, body, writes = api("argo-sync", namespace="argocd", name="web")
    assert status == 200 and body["message"] == "Syncing web to main"
    (_, method, path, patch_body, _), = writes
    assert path == "/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/web"
    assert patch_body == {"operation": {"initiatedBy": {"username": patch_body["operation"]["initiatedBy"]["username"]},
                                        "sync": {"revision": "main"}}}
    assert patch_body["operation"]["initiatedBy"]["username"].startswith("local:")


def test_argo_sync_refused_while_running(api):
    status, body, _ = api("argo-sync", namespace="argocd", name="busy")
    assert status == 409 and "already running" in body["message"]


def test_argo_rollback(api):
    status, body, writes = api("argo-rollback", namespace="argocd", name="web", history_id=6)
    assert status == 200 and body["message"] == "Rolling web back to bbbbbbb"
    assert writes[0][3]["operation"]["sync"] == {"revision": "b" * 40}


@pytest.mark.parametrize("name,history_id,why", [("auto", 1, "auto-sync on"), ("web", 7, "already deployed"),
                                                 ("web", 99, "No history entry"), ("nope", 1, "No Argo CD application")])
def test_argo_rollback_refusals(api, name, history_id, why):
    status, body, writes = api("argo-rollback", namespace="argocd", name=name, history_id=history_id)
    assert status == 409 and why in body["message"] and writes == []


def test_prod_needs_the_name_typed(api):
    status, body, writes = api("delete-pod", cluster="prod-us", name="checkout-abc12")
    assert status == 400 and "type the name (checkout-abc12)" in body["message"] and writes == []
    status, _, writes = api("delete-pod", cluster="prod-us", name="checkout-abc12", confirm="checkout-abc12")
    assert status == 200 and len(writes) == 1


def test_off_by_default_and_audited(api, monkeypatch, capsys):
    monkeypatch.setattr(actions, "ENABLED", False)
    status, body, writes = api("restart", kind="Deployment", name="checkout")
    assert status == 403 and "turned off" in body["message"] and writes == []
    entry = json.loads(capsys.readouterr().out)
    assert entry["result"] == "denied" and entry["action"] == "restart" and entry["name"] == "checkout"


def test_users_outside_the_allowlist_cannot_act(api, monkeypatch, capsys):
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "WRITE_ALLOW", {"sre"})
    c = app.test_client()
    r = c.post("/api/actions/delete-pod", json={"cluster": "staging", "namespace": "shop", "name": "p"},
               headers={"X-Forwarded-Email": "dev@acme.io"})
    assert r.status_code == 403
    assert json.loads(capsys.readouterr().out)["user"] == "dev@acme.io"
    r = c.post("/api/actions/delete-pod", json={"cluster": "staging", "namespace": "shop", "name": "p"},
               headers={"X-Forwarded-Email": "ana@acme.io", "X-Forwarded-Groups": "sre"})
    assert r.status_code == 200


def test_every_success_is_audited(api, capsys):
    api("scale", kind="Deployment", name="checkout", replicas=0)
    entry = json.loads(capsys.readouterr().out)
    assert entry | {"ts": None} == {"ts": None, "audit": True, "user": entry["user"], "groups": [], "action": "scale",
                                    "cluster": "staging", "namespace": "shop", "kind": "Deployment", "name": "checkout",
                                    "result": "ok", "message": "Scaled Deployment shop/checkout to 0", "replicas": 0}


def test_bad_requests(api, monkeypatch):
    c = app.test_client()
    assert c.post("/api/actions/explode", json={}).status_code == 404
    assert c.post("/api/actions/restart", data="cluster=staging", content_type="text/plain").status_code == 415
    assert c.post("/api/actions/restart", json={"cluster": "staging"}, headers={"Origin": "https://evil.example"}).status_code == 403
    # behind a TLS ingress the browser says https:// and the app sees http://: same site, so not refused as CSRF
    assert c.post("/api/actions/restart", json={"cluster": "nowhere"}, headers={"Origin": "https://localhost"}).status_code == 400
    assert api("restart", cluster="nowhere", kind="Deployment", name="x")[0] == 400
    assert api("restart", kind="Deployment", name="")[0] == 400


def test_rbac_errors_are_passed_on(api, monkeypatch):
    def forbidden(*a, **k):
        raise kube.ApiError(403, "Forbidden", b'deployments.apps "checkout" is forbidden')
    monkeypatch.setattr(kube, "write", forbidden)
    status, body, _ = api("restart", kind="Deployment", name="checkout")
    assert status == 403 and "forbidden" in body["message"]


def test_names_that_are_not_kubernetes_names_are_refused(api):
    for name in ("x/../../../kube-system/pods/coredns-abc", "x?dryRun=All", "..", "Checkout"):
        status, body, writes = api("delete-pod", kind="Pod", name=name)
        assert status == 400 and "Kubernetes names" in body["message"] and writes == []
    assert api("delete-pod", kind="Pod", name="x", namespace="../kube-system")[0] == 400


def test_unexpected_errors_are_audited_as_502(api, monkeypatch, capsys):
    def timeout(*a, **k):
        raise ConnectionError("ReadTimeoutError: read timed out")
    monkeypatch.setattr(kube, "write", timeout)
    status, body, _ = api("restart", kind="Deployment", name="checkout")
    assert status == 502 and "timed out" in body["message"]
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["result"] == "error"


def test_demo_records_instead_of_changing(monkeypatch):
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    r = app.test_client().post("/api/actions/restart", json={"cluster": "staging", "namespace": "shop", "kind": "Deployment", "name": "checkout"})
    assert r.status_code == 200 and r.json["message"].endswith("(demo data: nothing was changed)")
    assert kube.demo.WRITES[-1][:3] == ("staging", "PATCH", "/apis/apps/v1/namespaces/shop/deployments/checkout")


# ---------- set-image (#27) ----------

WLS = {("shop", "legacy-web"): {"containers": [{"name": "web", "image": "nginx:1.16.0"}], "argo_app": None},
       ("shop", "two"): {"containers": [{"name": "app", "image": "a:1"}, {"name": "proxy", "image": "envoy:1.20"}], "argo_app": "web"},
       ("shop", "gitops"): {"containers": [{"name": "app", "image": "a:1"}], "argo_app": "auto"}}


@pytest.fixture
def wl(monkeypatch):
    monkeypatch.setattr(actions.workloads, "find", lambda c, ns, kind, name: WLS.get((ns, name)))


@pytest.mark.parametrize("kind,plural", [("Deployment", "deployments"), ("StatefulSet", "statefulsets"), ("DaemonSet", "daemonsets")])
def test_set_image_patches_one_container(api, wl, kind, plural):
    status, body, writes = api("set-image", kind=kind, name="legacy-web", image="nginx:1.27-alpine")
    assert status == 200 and "from nginx:1.16.0 to nginx:1.27-alpine" in body["message"]
    assert writes == [("staging", "PATCH", f"/apis/apps/v1/namespaces/shop/{plural}/legacy-web",
                       {"spec": {"template": {"spec": {"containers": [{"name": "web", "image": "nginx:1.27-alpine"}]}}}}, "strategic")]


def test_set_image_non_root_and_container_choice(api, wl):
    status, body, writes = api("set-image", kind="Deployment", name="two", image="envoy:1.31.2", container="proxy", run_as_non_root=True, run_as_user=101)
    assert status == 200 and writes[0][3]["spec"]["template"]["spec"]["containers"] == [
        {"name": "proxy", "image": "envoy:1.31.2", "securityContext": {"runAsNonRoot": True, "runAsUser": 101}}]
    status, body, _ = api("set-image", kind="Deployment", name="two", image="envoy:1.31.2")
    assert status == 409 and "Say which container: app, proxy" in body["message"]


@pytest.mark.parametrize("image", ["", "nginx 1.27", "nginx:1.27; rm -rf /", "nginx:$(id)", "NGINX:{x}", None, 5, "a" * 300])
def test_set_image_rejects_bad_images(api, wl, image):
    status, body, writes = api("set-image", kind="Deployment", name="legacy-web", image=image)
    assert status == 409 and writes == []


def test_set_image_accepts_registry_ports_and_digests(api, wl):
    for image in ("registry.local:5000/team/web:2.0.1", "ghcr.io/acme/app@sha256:" + "a" * 64, "nginxinc/nginx-unprivileged:1.27-alpine"):
        assert api("set-image", kind="Deployment", name="legacy-web", image=image)[0] == 200


def test_set_image_refused_where_argo_would_revert(api, wl):
    status, body, writes = api("set-image", kind="Deployment", name="gitops", image="a:2")
    assert status == 409 and "auto-sync" in body["message"] and "pull request" in body["message"] and writes == []


def test_set_image_refuses_no_ops_unknowns_and_jobs(api, wl):
    assert "already runs" in api("set-image", kind="Deployment", name="legacy-web", image="nginx:1.16.0")[1]["message"]
    assert "No Deployment" in api("set-image", kind="Deployment", name="nope", image="a:1")[1]["message"]
    assert api("set-image", kind="CronJob", name="legacy-web", image="a:1")[0] == 409


def test_set_image_is_audited_with_old_and_new(api, wl, capsys):
    api("set-image", kind="Deployment", name="legacy-web", image="nginx:1.27-alpine")
    line = json.loads([l for l in capsys.readouterr().out.splitlines() if '"set-image"' in l][-1])
    assert line["image"] == "nginx:1.27-alpine" and "from nginx:1.16.0" in line["message"] and line["result"] == "ok"


def test_images_only_from_allowed_registries(monkeypatch):
    """Update image, fix PRs, New workload and chat proposals all go through _image (#112)."""
    from dashboard import builds
    check = lambda img: actions._image(img) is None
    assert check("evil.example/miner:1")  # unset: any
    monkeypatch.setattr(actions, "ALLOWED_REGISTRIES", ["ghcr.io/acme", "registry.internal:5000", "docker.io/library"])
    monkeypatch.setattr(builds, "PULL", "localhost:5000")
    for ok in ("ghcr.io/acme/app:1.2", "registry.internal:5000/shop/web:3", "nginx:1.27", "docker.io/library/nginx:1.27",
               "localhost:5000/ml/train:261219"):  # Docker Hub official images, and builds
        assert check(ok), ok
    for bad in ("ghcr.io/acme-evil/app:1", "ghcr.io/other/app:1", "evil.example/ghcr.io/acme/x:1", "bitnami/redis:7", "docker.io/attacker/nginx:1"):
        with pytest.raises(actions.Refused, match="ALLOWED_IMAGE_REGISTRIES"):
            actions._image(bad)
