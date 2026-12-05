import json

import pytest

from dashboard import cost, pipelines, runbooks, vulns, workloads
from dashboard.app import app


@pytest.fixture
def client():
    return app.test_client()


@pytest.mark.parametrize("s,want", [("250m", 0.25), ("2", 2), ("1500000n", 0.0015), ("128Mi", 128 * 2**20),
                                    ("1Gi", 2**30), ("500M", 5e8), ("1024Ki", 2**20), ("", 0), (None, 0)])
def test_qty(s, want):
    assert workloads.qty(s) == pytest.approx(want)


def test_owner_strips_pod_template_hash():
    pod = {"metadata": {"labels": {"pod-template-hash": "7d9f8b6c5"},
                        "ownerReferences": [{"kind": "ReplicaSet", "name": "my-app-v2-7d9f8b6c5"}]}}
    assert workloads.owner(pod) == ("Deployment", "my-app-v2")
    assert workloads.owner({"metadata": {"ownerReferences": [{"kind": "StatefulSet", "name": "pg"}]}}) == ("StatefulSet", "pg")
    assert workloads.owner({"metadata": {"ownerReferences": [{"kind": "Job", "name": "x"}]}}) is None


def test_workloads_join_pods_metrics_and_health():
    ws = {w["name"]: w for w in workloads.workloads("prod-us-east-1")}
    co = ws["checkout"]
    assert (co["health"], co["ready"], co["desired"]) == ("degraded", 2, 3)
    assert co["cpu_request"] == pytest.approx(1.5) and co["cpu"] > 0
    crash = [p for p in co["pods"] if p["status"] == "CrashLoopBackOff"]
    assert crash and crash[0]["last_termination"] == "OOMKilled" and crash[0]["restarts"] == 47
    assert ws["cilium"]["kind"] == "DaemonSet" and ws["cilium"]["desired"] == 6
    assert co["argo_app"] == "checkout"


def test_argo_app_tracking_annotation_wins():
    md = {"annotations": {"argocd.argoproj.io/tracking-id": "web:apps/Deployment:shop/web"}, "labels": {"app.kubernetes.io/instance": "x"}}
    assert workloads.argo_app(md) == "web"


def test_cost_bills_max_of_request_and_usage():
    w = {"cpu_request": 1.0, "cpu": 0.25, "mem_request": 2**30, "memory": 2 * 2**30, "has_metrics": True, "pods": [{}]}
    c = cost.workload_cost(w)
    assert c["cpu_monthly"] == pytest.approx(cost.CPU_HOURLY * 730)
    assert c["mem_monthly"] == pytest.approx(2 * cost.MEM_HOURLY * 730)  # usage over request: billed on usage
    assert c["idle_monthly"] == pytest.approx(0.75 * cost.CPU_HOURLY * 730)
    assert c["cpu_efficiency"] == 0.25


def test_rightsizing_recommendation():
    w = {"cpu_request": 8.0, "cpu": 0.5, "mem_request": 16 * 2**30, "memory": 2 * 2**30, "has_metrics": True, "pods": [{}, {}]}
    r = cost.recommendation(w, cost.workload_cost(w))
    assert r["kind"] == "rightsize" and r["cpu_request"] == pytest.approx(0.25 * cost.HEADROOM) and r["save_monthly"] > 100
    none = {**w, "cpu_request": 0, "mem_request": 0}
    assert cost.recommendation(none, cost.workload_cost(none))["kind"] == "no-requests"


def test_vuln_remediation_order_and_mapping():
    reports = vulns.reports("prod-eu-west-1")
    r = reports[("shop", "Deployment", "notifications")][0]
    titles = [s["title"] for s in r["remediation"]]
    assert titles[0].startswith("Move off debian 10.13")  # end of life first
    assert "no fix yet" in titles[-1]                      # unfixable last
    assert any(t.startswith("Upgrade cryptography") for t in titles)
    assert r["vulnerabilities"][0]["severity"] in ("CRITICAL", "HIGH")


def test_vuln_workload_of_replicaset():
    assert vulns.workload_of({"trivy-operator.resource.kind": "ReplicaSet", "trivy-operator.resource.name": "api-5d8f9",
                              "trivy-operator.resource.namespace": "shop"}) == ("shop", "Deployment", "api")


@pytest.mark.parametrize("url,want", [("https://github.com/acme/gitops.git", "acme/gitops"), ("git@github.com:acme/app.git", "acme/app"),
                                      ("https://github.com/acme/app/", "acme/app"), ("https://gitlab.com/acme/app", None)])
def test_github_repo(url, want):
    assert pipelines.github_repo(url) == want


def test_pipeline_links_deployed_build_by_image_tag():
    app_ = next(a for a in pipelines.apps("prod-eu-west-1") if a["name"] == "notifications")
    p = pipelines.pipeline(app_)
    deployed = [r for r in p["runs"] if r["deployed"]]
    assert len(deployed) == 1 and deployed[0]["conclusion"] == "failure"  # the scenario: a failed build got deployed
    assert p["health"] == "Degraded" and p["dora"]["deploys_7d"] >= 1


def test_runbook_search_and_related():
    hits = runbooks.search("dns timeout")
    assert hits[0]["slug"] == "coredns"
    assert {r["slug"] for r in runbooks.related(["checkout"], ["CrashLoopBackOff", "OOMKilled"])} >= {"crashloopbackoff", "oomkilled"}
    assert runbooks.get("../etc/passwd") is None
    assert "<table>" in runbooks.get("crashloopbackoff")["html"]


@pytest.mark.parametrize("path", ["/", "/healthz", "/api/clusters", "/api/workloads", "/api/cost", "/api/vulns",
                                  "/api/pipelines", "/api/status", "/api/runbooks?q=argo", "/api/runbooks/argocd",
                                  "/api/workloads/prod-us-east-1/shop/Deployment/checkout", "/api/workloads?cluster=staging"])
def test_endpoints(client, path):
    assert client.get(path).status_code == 200


def test_workload_detail(client):
    d = client.get("/api/workloads/prod-us-east-1/shop/Deployment/checkout").json
    assert d["pipeline"]["name"] == "checkout" and d["events"][0]["reason"] == "BackOff"
    assert {r["slug"] for r in d["runbooks"]} >= {"crashloopbackoff", "oomkilled"}
    assert client.get("/api/workloads/prod-us-east-1/shop/Deployment/nope").status_code == 404


def test_unreachable_cluster_is_reported_not_fatal(client, monkeypatch):
    real = workloads.workloads
    monkeypatch.setattr(workloads, "workloads", lambda c: (_ for _ in ()).throw(ConnectionError("no route")) if c == "staging" else real(c))
    d = client.get("/api/workloads").json
    assert "staging" in d["errors"] and d["workloads"]


def test_logs_stream_sse(client):
    pod = next(p for p in workloads.find("prod-us-east-1", "shop", "Deployment", "checkout")["pods"] if p["status"] == "CrashLoopBackOff")
    body = client.get(f"/api/logs/prod-us-east-1/shop/{pod['name']}?tail=10").data.decode()
    lines = [json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: ")]
    assert any("OutOfMemoryError" in l for l in lines) and body.rstrip().endswith('data: ""')
