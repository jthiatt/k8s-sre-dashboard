"""Cost history from responses recorded from a real OpenCost (1.x) and Prometheus on minikube (tests/fixtures)."""
import json
from pathlib import Path

import pytest

from dashboard import cost, history

FIX = Path(__file__).parent / "fixtures"
load = lambda name: json.loads((FIX / name).read_text())
PRICES = (cost.CPU_HOURLY, cost.MEM_HOURLY)


def test_urls_one_for_all_or_per_cluster(monkeypatch):
    monkeypatch.setenv("OPENCOST_URL", "http://opencost.monitoring:9003/")
    assert history.urls("OPENCOST_URL", "any") == "http://opencost.monitoring:9003"
    monkeypatch.setenv("OPENCOST_URL", "prod=http://oc.prod:9003,staging=https://oc.staging")
    assert history.urls("OPENCOST_URL", "staging") == "https://oc.staging"
    assert history.urls("OPENCOST_URL", "dev") is None
    monkeypatch.delenv("OPENCOST_URL")
    assert history.urls("OPENCOST_URL", "prod") is None


def test_parse_recorded_opencost():
    p = history.parse_opencost(load("opencost_allocation_1d.json"), "1d")
    kindnet = p["workloads"][("kube-system", "DaemonSet", "kindnet")]
    assert kindnet["cost"] > 0 and kindnet["hours"] > 0  # the step still filling (negative minutes) is skipped
    assert ("trivy-system", "Job", "scan-vulnerabilityreport-6c87f48ff6") in p["workloads"]
    assert not any(name.startswith("__") for _, _, name in p["workloads"])  # unallocated isn't a workload...
    # 24 hourly steps, but OpenCost was installed this hour: one point, and its unallocated spend still counts
    assert len(p["trend"]) == 1 and p["trend"][0]["namespaces"]["kube-system"] > p["trend"][0]["namespaces"].get("monitoring", 0)


def test_parse_recorded_prometheus():
    ws = load("minikube_workloads.json")
    p = history.parse_prometheus(load("prometheus_1d.json"), "1d", ws, PRICES)
    prom = p["workloads"][("monitoring", "Deployment", "prom-prometheus-server")]
    live = next(w for w in ws if w["name"] == "prom-prometheus-server")
    # averaged over the 10 minutes Prometheus had data, not the whole day: close to the live sample
    assert 0.3 < prom["cpu_avg"] / live["cpu"] < 3 and 0.8 < prom["mem_avg"] / live["memory"] < 1.2
    assert prom["cpu_p95"] > 0 and prom["mem_p95"] > 300 * 2**20
    agent = p["workloads"][("k8s-health", "Deployment", "k8s-health-agent")]
    assert agent["mem_p95"] < agent["mem_avg"]  # p95 is per pod (3 replicas), the average is the workload's total
    assert p["trend"] and all(t["total"] >= 0 for t in p["trend"])


def test_pods_map_to_workloads_by_longest_name():
    names = {"shop": [("Deployment", "api"), ("Deployment", "api-gateway")]}
    assert history.owner_of("shop", "api-gateway-7d9f-abcde", names) == ("Deployment", "api-gateway")
    assert history.owner_of("shop", "api-5c6d-xyz12", names) == ("Deployment", "api")
    assert history.owner_of("shop", "etcd-minikube", names) is None


def test_young_workloads_are_averaged_over_their_age():
    raw = {"step": 300, "span": {"data": {"result": [{"value": [0, "288"]}]}},  # a full day of data
           "cpu_sum": {"data": {"result": [{"metric": {"namespace": "a", "pod": "new-1"}, "value": [0, "12"]}]}},
           "mem_sum": {"data": {"result": []}}, "cpu_p95": {"data": {"result": []}}, "mem_p95": {"data": {"result": []}},
           "cpu_trend": {"data": {"result": []}}, "mem_trend": {"data": {"result": []}}}
    ws = [{"namespace": "a", "kind": "Deployment", "name": "new", "age": 3600}]
    got = history.parse_prometheus(raw, "1d", ws, PRICES)["workloads"][("a", "Deployment", "new")]
    assert got["cpu_avg"] == pytest.approx(12 * 300 / 3600)  # 1 core for its one hour, not 1/24 core


@pytest.fixture
def recorded(monkeypatch):
    """Serve the recorded responses for whatever the live code asks."""
    pr, oc = load("prometheus_1d.json"), load("opencost_allocation_1d.json")

    def get(url, params):
        if "/allocation/compute" in url:
            assert params["aggregate"] == "namespace,controllerKind,controller" and params["step"] == "1h"
            return oc
        q = params["query"]
        key = ("span" if "count(up)" in q else "cpu_trend" if "query_range" in url and "cpu" in q else
               "mem_trend" if "query_range" in url else ("cpu_" if "cpu" in q else "mem_") + ("p95" if "quantile" in q else "sum"))
        return pr[key]
    monkeypatch.setattr(history, "_get", get)
    monkeypatch.setattr(history, "DEMO", False)
    history.cached.__globals__["_cache"].clear()


def test_both_sources_merge(recorded, monkeypatch):
    monkeypatch.setenv("OPENCOST_URL", "http://oc")
    monkeypatch.setenv("PROMETHEUS_URL", "http://prom")
    h = history.for_cluster("minikube", "1d", load("minikube_workloads.json"), PRICES)
    assert (h["source"], h["usage_source"], h["error"]) == ("opencost", "prometheus", None)
    kindnet = h["workloads"][("kube-system", "DaemonSet", "kindnet")]
    assert "cost" in kindnet and "cpu_p95" in kindnet  # OpenCost's cost, Prometheus' p95


def test_prometheus_only(recorded, monkeypatch):
    monkeypatch.delenv("OPENCOST_URL", raising=False)
    monkeypatch.setenv("PROMETHEUS_URL", "http://prom")
    h = history.for_cluster("minikube", "1d", load("minikube_workloads.json"), PRICES)
    assert h["source"] == "prometheus" and h["trend"]


def test_unreachable_source_falls_back_with_the_reason(monkeypatch):
    monkeypatch.setattr(history, "DEMO", False)
    monkeypatch.setenv("OPENCOST_URL", "http://oc")
    monkeypatch.delenv("PROMETHEUS_URL", raising=False)
    monkeypatch.setattr(history, "_get", lambda *a: (_ for _ in ()).throw(ConnectionRefusedError("refused")))
    history.cached.__globals__["_cache"].clear()
    h = history.for_cluster("c9", "30d", [], PRICES)
    assert h["source"] is None and h["error"] == "opencost: ConnectionRefusedError: refused"


def test_nothing_configured(monkeypatch):
    monkeypatch.setattr(history, "DEMO", False)
    monkeypatch.delenv("OPENCOST_URL", raising=False)
    monkeypatch.delenv("PROMETHEUS_URL", raising=False)
    assert history.for_cluster("c", "bogus", [], PRICES) == {"source": None, "usage_source": None, "window": "7d",
                                                           "workloads": {}, "trend": [], "error": None}


W = {"cpu_request": 2.0, "mem_request": 4 * 2**30, "cpu": 0.1, "memory": 2**30, "has_metrics": True, "pods": [{}, {}]}


def test_cost_from_opencost_history():
    h = {"cost": 7.0, "cpu_cost": 5.0, "mem_cost": 2.0, "hours": 168, "cpu_core_hours": 336, "cpu_used_core_hours": 84,
         "cpu_req_core_hours": 336, "mem_gib_hours": 672, "mem_used_gib_hours": 336, "mem_req_gib_hours": 672}
    c = cost.workload_cost(W, h, "7d")
    assert c["source"] == "opencost" and c["monthly"] == pytest.approx(7.0 * 730 / 168)
    assert c["cpu_efficiency"] == 0.25 and c["mem_efficiency"] == 0.5
    rec = cost.recommendation({**W, "cpu_request": 20.0}, {**c, "idle_monthly": 50}, h, "7d")
    assert rec["basis"] == "7d average (OpenCost)" and "watch p95" in rec["text"]


def test_rightsizing_from_prometheus_p95():
    h = {"cpu_avg": 0.2, "mem_avg": 2 * 2**30, "cpu_p95": 0.3, "mem_p95": 1.5 * 2**30}
    c = cost.workload_cost(W, h, "30d")
    assert c["source"] == "prometheus" and c["cpu_efficiency"] == pytest.approx(0.1)
    rec = cost.recommendation(W, c, h, "30d")
    assert rec["basis"] == "p95 over 30d (Prometheus)" and rec["cpu_request"] == pytest.approx(0.3 * cost.HEADROOM)
    assert "watch p95" not in rec["text"]


def test_point_in_time_fallback_says_so():
    c = cost.workload_cost(W)
    assert c["source"] == "sample"
    assert cost.recommendation(W, c)["basis"] == "current usage (one metrics-server sample)"


def test_cost_api_window_and_trend():
    from dashboard.app import app
    d = app.test_client().get("/api/cost?window=30d").json
    assert d["window"] == "30d" and d["windows"] == ["1d", "7d", "30d"]
    assert d["history"]["staging"]["source"] == "opencost" and len(d["history"]["staging"]["steps"]) == 30
    assert len(d["by_cluster"][0]["trend"]) == 30 and len(d["by_namespace"][0]["trend"]) == 30
    assert app.test_client().get("/api/cost?window=99y").json["window"] == "7d"
