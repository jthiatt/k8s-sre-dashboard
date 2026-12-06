"""Resizing: per-container numbers, recommendations, VPA parsing, and the set-resources / vpa actions."""
import json

import pytest

from dashboard import actions, auth, chat, demo, kube, resources, workloads
from dashboard.app import app

GI, MI = 2**30, 2**20


def container(**kw):
    return {"name": "app", "image": "a:1", "set": {"requests": {}, "limits": {}}, "cpu_request": None, "cpu_limit": None,
            "mem_request": None, "mem_limit": None, "cpu_used": None, "mem_used": None, **kw}


def test_container_info_reads_what_is_set_and_peak_usage():
    c = workloads.container_info({"name": "app", "image": "a:1", "resources": {"limits": {"cpu": "1", "memory": "512Mi"}}},
                                 [(0.2, 100 * MI), (0.4, 300 * MI)])
    assert c["cpu_request"] == 1 and c["mem_request"] == 512 * MI  # a limit alone is the request
    assert c["set"] == {"requests": {}, "limits": {"cpu": "1", "memory": "512Mi"}} and (c["cpu_used"], c["mem_used"]) == (0.4, 300 * MI)


def test_recommend_from_usage_with_headroom_and_no_cpu_limit():
    r = resources.recommend(container(cpu_used=0.5, mem_used=400 * MI, cpu_limit=1.0))
    assert r["cpu_request"] == "650m" and r["mem_request"] == r["mem_limit"] == "520Mi" and r["cpu_limit"] == ""
    assert "cpu_limit" not in resources.recommend(container(cpu_used=0.5, mem_used=400 * MI))
    assert resources.recommend(container()) is None


def test_recommend_after_oom_raises_the_limit_by_half():
    r = resources.recommend(container(cpu_used=0.05, mem_used=127 * MI, mem_limit=128 * MI), oom=True)
    assert r["mem_limit"] == "192Mi" and any("OOMKilled" in w for w in r["why"])


def test_recommend_uses_p95_history_only_for_single_container_pods():
    c = container(cpu_used=0.1, mem_used=100 * MI)
    assert resources.recommend(c, {"cpu_p95": 1.0, "mem_p95": GI})["cpu_request"] == "1.3"
    assert resources.recommend(c, {"cpu_p95": 1.0}, single=False)["cpu_request"] == "130m"


def test_parse_vpa():
    v = resources.parse_vpa({"metadata": {"name": "web", "namespace": "a"}, "spec": {"targetRef": {"kind": "Deployment", "name": "web"}},
                             "status": {"recommendation": {"containerRecommendations": [{"containerName": "app", "target": {"cpu": "250m", "memory": "300Mi"}}]}}})
    assert v["mode"] == "Auto" and v["target"] == ("Deployment", "web") and v["recommendations"]["app"]["target"] == {"cpu": 0.25, "memory": 300 * MI}
    assert resources.vpa_recommendation(v, "app") == {"why": ["VPA web target (Auto mode)"], "cpu_request": "250m", "mem_request": "300Mi", "mem_limit": "300Mi"}


def test_demo_panel_for_an_oomkilled_workload_with_a_vpa():
    w = workloads.find("prod-us-east-1", "shop", "Deployment", "checkout")
    p = resources.panel("prod-us-east-1", w)
    (c,) = p["containers"]
    assert p["oom"] and p["vpa_supported"] and p["vpa"]["mode"] == "Off" and c["vpa"]["cpu_request"] == "650m"
    assert c["recommendation"]["mem_limit"] == "1.2Gi"  # 768Mi limit + 50%


# ---------- actions ----------

WL = {"containers": [container(set={"requests": {"cpu": "500m", "memory": "256Mi"}, "limits": {"cpu": "1", "memory": "256Mi"}})], "argo_app": None}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["staging"])
    monkeypatch.setattr(actions.pipelines, "apps", lambda c: [{"name": "gitops", "auto_sync": True}])
    monkeypatch.setattr(actions.workloads, "find", lambda c, ns, k, n: {**WL, "argo_app": "gitops"} if n == "synced" else WL if n == "web" else None)
    monkeypatch.setattr(resources, "vpa_supported", lambda c: True)
    state = {"vpa": None, "hpas": []}
    monkeypatch.setattr(resources, "vpa_for", lambda c, ns, k, n: state["vpa"])
    monkeypatch.setattr(kube, "items", lambda c, path: state["hpas"])
    writes = []
    monkeypatch.setattr(kube, "write", lambda c, method, path, body=None, patch="merge": writes.append((method, path, body, patch)) or {})

    def post(action, **body):
        r = app.test_client().post(f"/api/actions/{action}", json={"cluster": "staging", "namespace": "shop", "kind": "Deployment", "name": "web", **body})
        return r.status_code, r.json["message"], writes
    post.state = state
    return post


def test_set_resources_patches_and_removes(api):
    status, msg, writes = api("set-resources", mem_request="384Mi", mem_limit="384Mi", cpu_limit="")
    assert status == 200 and "memory limit 256Mi → 384Mi" in msg and "cpu limit 1 → none" in msg
    ((method, path, body, patch),) = writes
    assert (method, path, patch) == ("PATCH", "/apis/apps/v1/namespaces/shop/deployments/web", "strategic")
    assert body["spec"]["template"]["spec"]["containers"] == [{"name": "app", "resources": {"requests": {"memory": "384Mi"}, "limits": {"memory": "384Mi", "cpu": None}}}]


@pytest.mark.parametrize("fields,why", [({"mem_limit": "128Mi"}, "below the request"), ({"cpu_request": "2"}, "below the request"),
                                        ({"mem_limit": "1.5"}, None), ({"cpu_request": "1 core"}, "isn't a Kubernetes quantity"),
                                        ({"mem_request": "0Mi"}, "more than 0"), ({"cpu_request": "64"}, "ceiling"), ({}, "Nothing to change"),
                                        ({"mem_limit": 512}, "isn't a Kubernetes quantity")])
def test_set_resources_validation(api, fields, why):
    status, msg, writes = api("set-resources", **fields)
    if why is None:  # 1.5 bytes is a valid (silly) quantity but below the 256Mi request
        assert status == 409 and "below the request" in msg
    else:
        assert status == 409 and why in msg and writes == []


def test_set_resources_refused_under_auto_sync(api):
    status, msg, writes = api("set-resources", name="synced", mem_limit="1Gi")
    assert status == 409 and "auto-sync" in msg and writes == []


def test_set_resources_audited(api, capsys):
    api("set-resources", mem_limit="512Mi")
    line = json.loads([l for l in capsys.readouterr().out.splitlines() if '"set-resources"' in l][-1])
    assert line["mem_limit"] == "512Mi" and line["result"] == "ok" and "256Mi → 512Mi" in line["message"]


@pytest.mark.parametrize("mode", ["Off", "Initial", "Recreate", "Auto"])
def test_vpa_created_in_each_mode(api, mode):
    status, msg, writes = api("vpa", mode=mode)
    ((method, path, body, _),) = writes
    assert status == 200 and method == "POST" and path == "/apis/autoscaling.k8s.io/v1/namespaces/shop/verticalpodautoscalers"
    assert body["spec"] == {"targetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": "web"}, "updatePolicy": {"updateMode": mode}}
    assert body["metadata"]["labels"] == {"app.kubernetes.io/managed-by": "sre-dashboard"}


def test_vpa_bounds_update_and_remove(api):
    api.state["vpa"] = {"name": "web-vpa", "mode": "Off"}
    status, msg, writes = api("vpa", mode="Initial", min_allowed={"cpu": "100m"}, max_allowed={"memory": "2Gi"})
    assert status == 200 and writes[-1][:2] == ("PATCH", "/apis/autoscaling.k8s.io/v1/namespaces/shop/verticalpodautoscalers/web-vpa")
    assert writes[-1][2]["spec"]["resourcePolicy"]["containerPolicies"] == [{"containerName": "*", "minAllowed": {"cpu": "100m"}, "maxAllowed": {"memory": "2Gi"}}]
    assert api("vpa", mode="Off", max_allowed={"gpu": "1"})[0] == 409
    status, msg, writes = api("vpa", mode="remove")
    assert status == 200 and writes[-1][:2] == ("DELETE", "/apis/autoscaling.k8s.io/v1/namespaces/shop/verticalpodautoscalers/web-vpa")


def test_vpa_refusals(api, monkeypatch):
    assert "no VPA" in api("vpa", mode="remove")[1]
    assert "mode is one of" in api("vpa", mode="Sometimes")[1]
    api.state["hpas"] = [{"metadata": {"name": "web"}, "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "web"}, "metrics": [{"type": "Resource"}]}}]
    status, msg, writes = api("vpa", mode="Auto")
    assert status == 409 and "HPA web" in msg and writes == []
    assert api("vpa", mode="Off")[0] == 200  # recommend-only is fine beside an HPA
    monkeypatch.setattr(resources, "vpa_supported", lambda c: False)
    assert "isn't installed" in api("vpa", mode="Off")[1]


def test_workload_detail_has_resources():
    d = app.test_client().get("/api/workloads/prod-us-east-1/shop/Deployment/checkout").json
    assert d["resources"]["containers"][0]["recommendation"]["mem_limit"] == "1.2Gi"


def test_chat_sees_sizes():
    snap = chat.describe_workload("prod-us-east-1", "shop", "Deployment", "checkout")
    assert snap["resources"]["oom_killed_recently"] and snap["resources"]["containers"][0]["set"]["limits"]["memory"] == "768Mi"
