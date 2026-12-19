"""GPUs: what workloads reserve, DCGM utilization, cost, waste verdicts, and who sees what."""
from dashboard import auth, cost, gpu, workloads
from dashboard.app import app

POD = lambda gpus, node="n1", phase="Running": {"spec": {"nodeName": node, "containers": [
    {"name": "a", "resources": {"limits": {"nvidia.com/gpu": str(gpus), "cpu": "1"}}}, {"name": "b"}]}, "status": {"phase": phase}}
WL = {"cluster": "c", "namespace": "ml", "kind": "Deployment", "name": "llm", "gpu": 2,
      "pods": [{"name": "llm-1", "node": "n1", "gpu": 1}, {"name": "llm-2", "node": "n1", "gpu": 1}]}


def test_gpus_are_counted_from_limits_and_held_per_node():
    assert workloads.gpus(POD(2)["spec"]) == 2 and workloads.gpus({"containers": [{"name": "x"}]}) == 0
    assert workloads.requests_limits(POD(1)["spec"])["gpu"] == 1
    held = gpu.allocated([POD(2), POD(1), POD(4, phase="Succeeded"), POD(1, node=None), POD(1, node="n2", phase="Pending")])
    assert held == {"n1": 3, "n2": 1}  # finished and unscheduled pods hold nothing
    n = gpu.node_gpus({"metadata": {"name": "n1", "labels": {"nvidia.com/gpu.product": "NVIDIA-A100"}}, "status": {"allocatable": {"nvidia.com/gpu": "8", "cpu": "96"}}})
    assert n == {"name": "n1", "model": "NVIDIA-A100", "gpus": 8}


def test_dcgm_series_map_to_workloads_with_either_label_style():
    s = lambda pod, uuid, v, exported=True: {"metric": {**({"exported_namespace": "ml", "exported_pod": pod, "namespace": "gpu-operator", "pod": "dcgm"}
                                                           if exported else {"namespace": "ml", "pod": pod}), "UUID": uuid, "modelName": "A100"}, "value": [0, str(v)]}
    data = {"util": [s("llm-1", "g1", 80), s("llm-2", "g2", 40, exported=False), s("gone", "g3", 99)],
            "util_avg": [s("llm-1", "g1", 30), s("llm-2", "g2", 10, exported=False)],
            "mem_used": [s("llm-1", "g1", 1024)], "mem_free": [s("llm-1", "g1", 3072)]}
    out = gpu.parse(data, [WL])[("ml", "Deployment", "llm")]
    assert round(out["util"], 2) == 0.6 and round(out["util_avg"], 2) == 0.2 and out["measured"] == 2
    assert out["mem_used"] == 2**30 and out["mem_total"] == 4 * 2**30 and out["model"] == "A100"


def test_idle_gpus_are_priced_and_flagged(monkeypatch):
    monkeypatch.setattr(gpu, "BY_MODEL", [("a100", 3.0)])
    used = lambda avg: {"util": avg, "util_avg": avg, "measured": 2, "model": "A100"}
    idle = gpu.summary(WL, used(0.05), {"n1": "NVIDIA-A100-SXM4"})
    assert idle["hourly"] == 3.0 and idle["monthly"] == 2 * 3.0 * 730 and idle["level"] == "idle" and "scale it to 0" in idle["text"]
    assert round(idle["idle_monthly"]) == round(4380 * 0.95)
    assert gpu.summary(WL, used(0.3), {})["level"] == "low"
    busy = gpu.summary(WL, used(0.8), {})
    assert busy["level"] is None and busy["hourly"] == 3.0  # model from DCGM when the node has no label
    unknown = gpu.summary(WL, None, {})
    assert unknown["util_avg"] is None and unknown["idle_monthly"] is None and unknown["hourly"] == gpu.HOURLY


def test_gpu_cost_adds_to_the_workload_and_uses_opencosts_when_it_has_one():
    w = {**WL, "cpu": 1.0, "memory": 2**30, "cpu_request": 1.0, "mem_request": 2**30, "has_metrics": True}
    g = {"monthly": 1000.0, "util_avg": 0.1, "level": "idle", "text": "idle"}
    base = cost.workload_cost(w)
    c = cost.workload_cost(w, None, None, g)
    assert c["monthly"] == base["monthly"] + 1000 and c["gpu_monthly"] == 1000 and round(c["gpu_idle_monthly"]) == 900
    assert round(c["idle_monthly"]) == round(base["idle_monthly"] + 900)
    assert cost.recommendation(w, c, None, None, g) == {"kind": "gpu", "save_monthly": c["gpu_idle_monthly"], "text": "idle"}
    h = {"hours": 730, "cost": 1500.0, "cpu_cost": 20.0, "mem_cost": 10.0, "gpu_cost": 1470.0, "cpu_core_hours": 730, "mem_gib_hours": 730,
         "cpu_req_core_hours": 730, "cpu_used_core_hours": 730, "mem_req_gib_hours": 730, "mem_used_gib_hours": 730}
    oc = cost.workload_cost(w, h, "30d", g)
    assert oc["monthly"] == 1500 and oc["gpu_monthly"] == 1470  # OpenCost's GPU price, not counted twice


def test_gpu_page_in_the_demo():
    d = app.test_client().get("/api/gpu").json
    by = {(r["cluster"], r["name"]): r for r in d["workloads"]}
    nb = by[("prod-us-east-1", "research-notebook")]
    assert nb["level"] == "idle" and nb["model"].startswith("NVIDIA-A100") and nb["hourly"] == 2.93
    assert by[("prod-us-east-1", "embeddings")]["level"] == "low" and by[("prod-us-east-1", "llm-inference")]["level"] is None
    empty = [n for n in d["nodes"] if n["cluster"] == "prod-us-east-1" and n["allocated"] == 0]
    assert len(empty) == 1 and empty[0]["free_monthly"] == 4 * 2.93 * 730
    cst = app.test_client().get("/api/cost").json
    assert cst["gpu_monthly"] > 0 and cst["gpu_idle_monthly"] > 0
    w = app.test_client().get("/api/workloads/prod-us-east-1/ml/StatefulSet/research-notebook").json
    assert w["gpu"] == 1 and w["gpu_usage"]["level"] == "idle" and w["recommendation"]["kind"] == "gpu"


def test_developers_see_their_gpu_workloads_but_not_the_nodes(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "POLICY", auth.parse({"bindings": [{"role": "developer", "groups": ["ml"], "namespaces": ["ml"], "clusters": ["staging"]},
                                                                 {"role": "developer", "groups": ["shop"], "namespaces": ["shop"]}]}))
    get = lambda grp: app.test_client().get("/api/gpu", headers={"X-Forwarded-Email": "dee@acme.io", "X-Forwarded-Groups": grp}).json
    ml = get("ml")
    assert {(r["cluster"], r["namespace"]) for r in ml["workloads"]} == {("staging", "ml")} and ml["nodes"] is None
    assert get("shop")["workloads"] == []
    clusters = app.test_client().get("/api/clusters", headers={"X-Forwarded-Email": "dee@acme.io", "X-Forwarded-Groups": "ml"}).json
    assert [c["gpu_nodes"] for c in clusters] == [None]


def test_overview_clusters_carry_their_gpu_nodes():
    c = {c["name"]: c for c in app.test_client().get("/api/clusters").json}
    assert [(n["allocated"], n["gpus"]) for n in c["prod-us-east-1"]["gpu_nodes"] if n["name"].startswith("gpu-a100")] == [(4, 4), (0, 4)]
