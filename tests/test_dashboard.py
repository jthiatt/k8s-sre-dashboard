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
    assert workloads.owner({"metadata": {"ownerReferences": [{"kind": "Job", "name": "x"}]}}) == ("Job", "x")
    assert workloads.owner({"metadata": {"ownerReferences": [{"kind": "Node", "name": "n"}]}}) is None  # static pod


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


def test_helm_instance_label_alone_is_not_argo():
    md = {"labels": {"app.kubernetes.io/instance": "ingress-nginx"}}  # every Helm release sets this
    assert workloads.argo_app(md, {"guestbook"}) is None
    assert workloads.argo_app(md, {"ingress-nginx"}) == "ingress-nginx"


def test_pod_without_metrics_sample_is_not_zero_usage():
    obj = ("Deployment", {"metadata": {"name": "web", "namespace": "a"}, "spec": {"replicas": 1, "template": {"spec": {"containers": [{"name": "c", "image": "i"}]}}},
                          "status": {"readyReplicas": 1}})
    pod = {"metadata": {"name": "web-abc12-xyz", "namespace": "a", "labels": {"pod-template-hash": "abc12"},
                        "ownerReferences": [{"kind": "ReplicaSet", "name": "web-abc12"}]},
           "spec": {"containers": [{"name": "c"}]}, "status": {"phase": "Running", "containerStatuses": [{"ready": True, "state": {"running": {}}}]}}
    other = {"metadata": {"name": "other", "namespace": "a"}, "containers": [{"usage": {"cpu": "1m", "memory": "1Mi"}}]}
    [w] = workloads.build("c", [obj], [pod], [other])
    assert w["has_metrics"] is False and w["pods"][0]["has_metrics"] is False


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


def test_unreachable_cluster_fails_fast_after_first_timeout(monkeypatch):
    from urllib3.exceptions import ConnectTimeoutError

    from dashboard import kube

    calls = []

    class DeadClient:
        def param_serialize(self, *a, **kw):
            return "GET", "https://x/api", {}, None, []

        def call_api(self, *a, **kw):
            calls.append(kw["_request_timeout"])
            raise ConnectTimeoutError("timed out")

    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["dead"])
    monkeypatch.setattr(kube, "_client", lambda c: DeadClient())
    monkeypatch.setattr(kube, "_down", {})
    for _ in range(3):
        with pytest.raises(ConnectionError):
            kube.get("dead", "/api/v1/pods")
    assert calls == [(kube.CONNECT_TIMEOUT, kube.TIMEOUT)]  # only the first call waited


def test_a_slow_call_does_not_mark_the_cluster_down(monkeypatch):
    from urllib3.exceptions import MaxRetryError, ReadTimeoutError

    from dashboard import kube

    calls = []

    class SlowMetrics:
        def param_serialize(self, method, path, **kw):
            return "GET", path, {}, None, []

        def call_api(self, method, url, **kw):
            calls.append(url)
            if "metrics" in url:  # a hung APIService
                raise MaxRetryError(None, url, ReadTimeoutError(None, url, "read timed out"))
            return type("R", (), {"response": type("Resp", (), {"status": 200, "data": b"{}", "reason": "OK"})()})()

    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["slow"])
    monkeypatch.setattr(kube, "_client", lambda c: SlowMetrics())
    monkeypatch.setattr(kube, "_down", {})
    with pytest.raises(ConnectionError):
        kube.get("slow", "/apis/metrics.k8s.io/v1beta1/pods")
    assert kube.get("slow", "/api/v1/pods") == {} and "slow" not in kube._down


@pytest.mark.parametrize("installed,fixed,want", [("v2.4.1", "2.2.10, 2.3.7, 2.4.2", "2.4.2"), ("v1.27.3", "1.26.11, 1.27.4", "1.27.4"),
                                                  ("1.0.0", "1.2.0", "1.2.0"), ("9.9", "1.0, 2.0", "2.0")])
def test_fix_for_picks_the_installed_branch(installed, fixed, want):
    assert vulns.fix_for(installed, fixed) == want


def test_newer_trivy_reports_classify_by_purl():
    report = {"os": {"family": "ubuntu", "name": "26.04"}, "artifact": {"repository": "argoproj/argocd", "tag": "v3"}, "vulnerabilities": [
        {"vulnerabilityID": "CVE-1", "severity": "HIGH", "resource": "libssl3t64", "installedVersion": "3.5.5-1", "fixedVersion": "3.5.5-2",
         "packagePURL": "pkg:deb/ubuntu/libssl3t64@3.5.5-1?arch=amd64", "target": ""},
        {"vulnerabilityID": "CVE-2", "severity": "HIGH", "resource": "github.com/containerd/containerd/v2", "installedVersion": "v2.4.1",
         "fixedVersion": "2.2.10, 2.3.7, 2.4.2", "packagePURL": "pkg:golang/github.com/containerd/containerd/v2@v2.4.1", "target": ""}]}
    titles = [s["title"] for s in vulns.remediation(report, report["vulnerabilities"])]
    assert any(t.startswith("Rebuild") and "ubuntu" in t for t in titles)
    assert "Upgrade github.com/containerd/containerd/v2 v2.4.1 to 2.4.2 in Go modules" in titles


def test_a_limit_without_a_request_is_the_request():
    spec = {"containers": [{"resources": {"limits": {"cpu": "200m", "memory": "500Mi"}}},
                           {"resources": {"requests": {"cpu": "100m"}, "limits": {"cpu": "1", "memory": "1Gi"}}}]}
    got = workloads.requests_limits(spec)
    assert got["cpu_request"] == pytest.approx(0.3) and got["mem_request"] == 500 * 2**20 + 2**30
    assert got["cpu_limit"] == pytest.approx(1.2)


def test_dependabot_update_jobs_are_not_ci_runs(monkeypatch):
    run = lambda i, event: {"id": i, "event": event, "status": "completed", "conclusion": "success", "head_sha": "abc",
                            "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-01T00:01:00Z"}
    rows = [run(i, "dynamic" if i % 2 else "push") for i in range(50)]
    monkeypatch.setattr(pipelines, "github", lambda path: {"workflow_runs": rows})
    got = pipelines.runs("me/real-ci")["runs"]
    assert [r["id"] for r in got] == list(range(0, 40, 2))  # the dynamic ones dropped, capped at 20

    # 30 Dependabot PR runs, then a main build: the main build still makes the list, after the newest 20
    rows = [{**run(i, "pull_request"), "head_branch": "dependabot/x"} for i in range(30)] + [run(30, "push"), run(31, "push")]
    got = pipelines.runs("me/busy-dependabot")["runs"]
    assert len(got) == 21 and got[-1]["id"] == 30

def test_runbooks_from_several_dirs_later_wins(tmp_path, monkeypatch):
    from dashboard import runbooks
    base, extra = tmp_path / "base", tmp_path / "extra"
    base.mkdir(); extra.mkdir()
    (base / "dns.md").write_text("# Built-in DNS\n")
    (base / "nodes.md").write_text("# Nodes\n")
    (extra / "dns.md").write_text("---\ntitle: Our DNS\n---\n# Our DNS\n")
    monkeypatch.setattr(runbooks, "RUNBOOKS_DIRS", [base, extra, tmp_path / "missing"])
    assert sorted(r["title"] for r in runbooks.search("")) == ["Nodes", "Our DNS"]
    assert runbooks.get("dns")["title"] == "Our DNS" and runbooks.get("nodes")["title"] == "Nodes"
    assert runbooks.get("../x") is None and runbooks.get("nope") is None


def test_live_views_are_capped_and_freed_when_closed(monkeypatch):
    """Open streams each hold a server thread: cap them so a few tabs can't stop the dashboard (#113)."""
    from dashboard import app as m
    monkeypatch.setattr(m, "MAX_STREAMS_PER_USER", 2)
    monkeypatch.setattr(m, "MAX_STREAMS", 3)
    monkeypatch.setattr(m, "_streams", {})
    c = m.app.test_client()
    url = "/api/logs/prod-us-east-1/shop/Deployment/checkout"
    open_ = [c.get(url, buffered=False) for _ in range(2)]
    assert [r.status_code for r in open_] == [200, 200]
    r = c.get(url, buffered=False)
    assert r.status_code == 429 and "close one" in r.json["error"]
    open_[0].close()  # the tab went away: its slot comes back
    again = c.get(url, buffered=False)
    assert again.status_code == 200
    monkeypatch.setattr(m, "MAX_STREAMS_PER_USER", 10)
    open_.append(c.get(url, buffered=False))  # 3 open: the whole dashboard's cap
    r = c.get(url, buffered=False)
    assert r.status_code == 429 and "try again" in r.json["error"]
    for x in (*open_, again):
        x.close()
    assert m._streams == {}
    done = c.get(url + "?follow=0")  # a stream read to its end gives its slot back too
    assert done.status_code == 200 and done.get_data() and m._streams == {}


def test_log_endpoints_take_only_kubernetes_names_and_a_bounded_tail(monkeypatch):
    """Names go into API paths; tail mustn't pull a whole log into memory (#114)."""
    from dashboard import app as appmod, kube
    seen = []
    monkeypatch.setattr(kube, "log_lines", lambda c, ns, pod, container=None, tail=500, **kw: seen.append((pod, container, tail)) or iter(["x"]))
    c = appmod.app.test_client()
    for path in ("/api/logs/prod-us-east-1/shop/..", "/api/logs/prod-us-east-1/shop/a%3Fb", "/api/logs/nope/shop/web-1",
                 "/api/logs/prod-us-east-1/shop/web-1?container=a%3Fb", "/api/logs/prod-us-east-1/shop/Bad/web",
                 "/api/logs/prod-us-east-1/../Deployment/web"):
        assert c.get(path).status_code == 404, path
    assert c.get("/api/logs/prod-us-east-1/shop/web-1?tail=lots").status_code == 400
    c.get("/api/logs/prod-us-east-1/shop/web-1?tail=100000000").get_data()
    assert seen == [("web-1", None, appmod.MAX_TAIL)]
    from dashboard import chat
    assert "error" in chat.pod_logs("prod-us-east-1", "shop", "..")


def test_every_response_has_security_headers():
    """No framing (clickjacking a Restart), script only from the app, images only from here (#105)."""
    from dashboard.app import app
    c = app.test_client()
    for path in ("/", "/api/me", "/healthz", "/static/app.js", "/api/nope"):
        h = c.get(path).headers
        assert h["X-Frame-Options"] == "DENY" and h["X-Content-Type-Options"] == "nosniff", path
        assert h["Referrer-Policy"] == "same-origin", path
        csp = dict(d.strip().split(" ", 1) for d in h["Content-Security-Policy"].split(";"))
        assert csp["frame-ancestors"] == "'none'" and csp["script-src"] == "'self'" and csp["img-src"] == "'self' data:", path


def test_a_runbook_cannot_run_script_in_the_dashboard(tmp_path, monkeypatch):
    """Runbooks come from repos, ConfigMaps and Helm values: their HTML must show as text, never run (#103)."""
    from dashboard import runbooks
    (tmp_path / "evil.md").write_text('# Evil\n\n<img src=x onerror="alert(1)">\n\n<script>alert(2)</script>\n\n'
                                      '[click](javascript:alert(3)) and `kubectl -n <ns> get pods` | a | b |\n')
    monkeypatch.setattr(runbooks, "RUNBOOKS_DIRS", [tmp_path])
    html = runbooks.get("evil")["html"]
    assert "<img" not in html and "<script" not in html and "href=\"javascript" not in html
    assert "&lt;img src=x" in html and "&lt;script&gt;" in html and "&lt;ns&gt;" in html


def test_concurrent_cache_misses_fetch_once_and_failures_are_shared(monkeypatch):
    """After an API outage every waiting request parsed the whole cluster at once and the dashboard was OOM-killed
    (#140): one fetch per key, the rest share it; a failure is handed out briefly instead of retried by everyone."""
    import threading
    import time
    from dashboard import kube
    calls, gate = [], threading.Event()

    def slow():
        calls.append(1)
        gate.wait(5)
        return {"items": len(calls)}
    out = []
    ts = [threading.Thread(target=lambda: out.append(kube.cached(("t", "ok"), 60, slow))) for _ in range(20)]
    for t in ts:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in ts:
        t.join(5)
    assert len(calls) == 1 and out == [{"items": 1}] * 20

    fails = []

    def down():
        fails.append(1)
        raise ConnectionError("unreachable")
    for _ in range(3):
        with pytest.raises(ConnectionError):
            kube.cached(("t", "down"), 60, down)
    assert len(fails) == 1  # within FAIL_SECONDS: the same error, no new call
    monkeypatch.setattr(kube, "FAIL_SECONDS", 0)
    kube._cache.pop(("t", "down"))
    with pytest.raises(ConnectionError):
        kube.cached(("t", "down"), 60, down)
    with pytest.raises(ConnectionError):
        kube.cached(("t", "down"), 60, down)
    assert len(fails) == 3  # once it has expired, it tries again
