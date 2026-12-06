"""Autoscaling: HPA parsing, the list's at-max marker, autoscale / autoscale-off, and the Scale warning."""
import pytest

from dashboard import actions, auth, chat, kube, resources
from dashboard.app import app

HPA = {"metadata": {"name": "web", "namespace": "a"},
       "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "web"}, "minReplicas": 2, "maxReplicas": 5,
                "metrics": [{"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": 70}}}]},
       "status": {"currentReplicas": 5, "desiredReplicas": 5, "currentMetrics": [{"type": "Resource", "resource": {"name": "cpu", "current": {"averageUtilization": 140}}}],
                  "conditions": [{"type": "ScalingLimited", "status": "True", "reason": "TooManyReplicas"}]}}


def test_parse_hpa():
    h = resources.parse_hpa(HPA)
    assert (h["min"], h["max"], h["current"], h["at_max"], h["target"]) == (2, 5, 5, True, ("Deployment", "web"))
    assert h["metrics"] == [{"type": "Resource", "resource": "cpu", "target": 70, "current": 140}] and not h["managed"]


def test_demo_list_marks_hpa_at_max_and_detail_has_it():
    rows = app.test_client().get("/api/workloads?cluster=prod-us-east-1").json["workloads"]
    by = {r["name"]: r["hpa"] for r in rows if r["namespace"] == "shop"}
    assert by["api-gateway"]["at_max"] and by["web-frontend"] == {"min": 2, "max": 8, "current": 4, "at_max": False} and by["payments"] is None
    d = app.test_client().get("/api/workloads/prod-us-east-1/shop/Deployment/api-gateway").json
    assert d["resources"]["hpa"]["metrics"][0]["current"] == 96


def wl(cpu=0.25, mem=None, argo=None):
    return {"containers": [{"name": "app", "cpu_request": cpu, "mem_request": mem}], "argo_app": argo}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["staging"])
    state = {"w": wl(), "hpa": None, "vpa": None}
    monkeypatch.setattr(actions.workloads, "find", lambda c, ns, k, n: state["w"])
    monkeypatch.setattr(resources, "hpa_for", lambda c, ns, k, n: state["hpa"])
    monkeypatch.setattr(resources, "vpa_for", lambda c, ns, k, n: state["vpa"])
    writes = []
    monkeypatch.setattr(kube, "write", lambda c, method, path, body=None, patch="merge": writes.append((method, path, body)) or {})

    def post(action, **body):
        r = app.test_client().post(f"/api/actions/{action}", json={"cluster": "staging", "namespace": "shop", "kind": "Deployment", "name": "web", **body})
        return r.status_code, r.json["message"], writes
    post.state = state
    return post


def test_autoscale_creates_an_hpa(api):
    status, msg, writes = api("autoscale", min_replicas=2, max_replicas=6, cpu_percent=70)
    ((method, path, body),) = writes
    assert status == 200 and msg == "Created HPA web: 2–6 replicas on cpu 70%"
    assert (method, path) == ("POST", "/apis/autoscaling/v2/namespaces/shop/horizontalpodautoscalers")
    assert body["spec"] == {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": "web"}, "minReplicas": 2, "maxReplicas": 6,
                            "metrics": [{"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": 70}}}]}
    assert body["metadata"]["labels"] == {"app.kubernetes.io/managed-by": "sre-dashboard"}


def test_autoscale_updates_the_existing_hpa_and_warns_about_argo(api):
    api.state.update(hpa=resources.parse_hpa(HPA), w=wl(mem=2**28, argo="web"))
    status, msg, writes = api("autoscale", min_replicas=2, max_replicas=10, cpu_percent=70, memory_percent=80)
    assert status == 200 and writes[-1][:2] == ("PATCH", "/apis/autoscaling/v2/namespaces/shop/horizontalpodautoscalers/web")
    assert [m["resource"]["name"] for m in writes[-1][2]["spec"]["metrics"]] == ["cpu", "memory"] and "Argo CD app web" in msg


@pytest.mark.parametrize("body,why", [({"min_replicas": 0, "max_replicas": 3, "cpu_percent": 70}, "Minimum replicas"),
                                      ({"min_replicas": 4, "max_replicas": 3, "cpu_percent": 70}, "Maximum replicas"),
                                      ({"min_replicas": 1, "max_replicas": 1000, "cpu_percent": 70}, "MAX_REPLICAS"),
                                      ({"min_replicas": 1, "max_replicas": 3}, "target utilization"),
                                      ({"min_replicas": 1, "max_replicas": 3, "cpu_percent": 5}, "CPU target"),
                                      ({"min_replicas": 1, "max_replicas": 3, "memory_percent": 80}, "no memory request"),
                                      ({"min_replicas": "2", "max_replicas": 3, "cpu_percent": 70}, "Minimum replicas"),
                                      ({"kind": "DaemonSet", "min_replicas": 1, "max_replicas": 3, "cpu_percent": 70}, "only Deployment")])
def test_autoscale_validation(api, body, why):
    status, msg, writes = api("autoscale", **body)
    assert status == 409 and why in msg and writes == []


def test_autoscale_refused_beside_a_vpa_in_auto_mode(api):
    api.state["vpa"] = {"name": "web", "mode": "Auto"}
    status, msg, writes = api("autoscale", min_replicas=2, max_replicas=4, cpu_percent=70)
    assert status == 409 and "fight" in msg and writes == []
    api.state["vpa"]["mode"] = "Off"
    assert api("autoscale", min_replicas=2, max_replicas=4, cpu_percent=70)[0] == 200


def test_autoscale_off_and_scale_warning(api):
    assert "has no HPA" in api("autoscale-off")[1]
    api.state["hpa"] = resources.parse_hpa(HPA)
    status, msg, writes = api("scale", replicas=3)
    assert status == 200 and "HPA web manages replicas (2–5) and will change this back" in msg
    status, msg, writes = api("autoscale-off")
    assert status == 200 and writes[-1][:2] == ("DELETE", "/apis/autoscaling/v2/namespaces/shop/horizontalpodautoscalers/web") and "stays at 5" in msg


def test_chat_sees_the_hpa():
    snap = chat.describe_workload("prod-us-east-1", "shop", "Deployment", "api-gateway")
    assert snap["resources"]["hpa"]["at_max"] and snap["resources"]["hpa"]["max"] == 3
