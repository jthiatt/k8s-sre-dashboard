"""SLOs for APM-instrumented workloads (#143): which workloads, their targets, the error budget math, and the SignalFlow
job that gets the numbers from Splunk."""
import io
import json

import pytest

from dashboard import auth, kube, slo
from dashboard.app import app


def tmpl(env=None, ann=None):
    return {"metadata": {"annotations": ann or {}}, "spec": {"containers": [{"name": "app", "env": env or []}]}}


@pytest.mark.parametrize("md, template, want", [
    ({"name": "web"}, tmpl([{"name": "OTEL_SERVICE_NAME", "value": "web-svc"}]), ("web-svc", None, "OTEL_SERVICE_NAME")),
    ({"name": "web"}, tmpl([{"name": "OTEL_RESOURCE_ATTRIBUTES", "value": "service.name=shop-web,deployment.environment=prod"}]),
     ("shop-web", "prod", "OTEL_SERVICE_NAME")),
    ({"name": "web"}, tmpl(ann={"instrumentation.opentelemetry.io/inject-java": "true"}), ("web", None, "OpenTelemetry operator")),
    ({"name": "web", "annotations": {"slo.sre-dashboard/service": "frontend", "slo.sre-dashboard/environment": "eu"}},
     tmpl([{"name": "OTEL_SERVICE_NAME", "value": "x"}]), ("frontend", "eu", "annotation")),
    ({"name": "web"}, tmpl(ann={"instrumentation.opentelemetry.io/inject-java": "false"}), None),
    ({"name": "web"}, tmpl([{"name": "OTEL_SERVICE_NAME", "valueFrom": {"fieldRef": {}}}]), None),  # can't resolve it
])
def test_which_workloads_are_instrumented(md, template, want):
    got = slo.service(md, template)
    assert (got and (got["service"], got["environment"], got["source"])) == want


def test_targets_come_from_annotations_else_defaults_and_typos_are_reported():
    t = slo.targets({"slo.sre-dashboard/availability": "99.95", "slo.sre-dashboard/latency-threshold": "p90 1.5s",
                     "slo.sre-dashboard/success-rate": "100", "slo.sre-dashboard/latency": "fast"})
    assert t["availability"] == {"value": 99.95, "default": False}
    assert t["latency-threshold"] == {"value": ("p90", 1500.0), "default": False}
    assert t["success-rate"]["default"] and t["success-rate"]["value"] == float(slo.DEFAULTS["success-rate"])  # 100 leaves no budget
    assert t["latency"]["default"] and len(t["errors"]) == 2 and "no error budget" in t["errors"][0] and "like 99.9" in t["errors"][1]


@pytest.mark.parametrize("text, want", [("300ms", ("p99", 300.0)), ("p50 2s", ("p50", 2000.0)), (" p90  250 ms ", ("p90", 250.0))])
def test_latency_threshold(text, want):
    assert slo.threshold(text) == want


@pytest.mark.parametrize("text", ["p95 300ms", "300", "0ms", "fast"])
def test_bad_latency_threshold(text):
    with pytest.raises(ValueError):
        slo.threshold(text)


def test_error_budget_math():
    tg = slo.targets({"slo.sre-dashboard/success-rate": "99.5", "slo.sre-dashboard/availability": "99.9",
                      "slo.sre-dashboard/latency": "99"})
    c = {"28d": {"requests": 10_000, "errors": 30, "minutes": 2_000, "down": 4, "slow": 30, "resolution_ms": 300_000}}
    s = slo.evaluate(c, tg)
    ok = s["success-rate"]["28d"]  # 50 failures allowed, 30 happened: 20 left, 40% of the budget
    assert (ok["sli"], ok["allowed"], ok["left"], ok["unit"]) == (0.997, pytest.approx(50), pytest.approx(20), "requests")
    assert ok["budget_left"] == pytest.approx(0.4)
    # minutes: the budget is the target's share of the whole window (99.9% of 28 days: 40.32 minutes), not of the
    # 2,000 points with traffic; 5-minute points count 5 minutes each
    av = s["availability"]["28d"]  # 4 points down = 20 minutes of 40.32
    assert av["allowed"] == pytest.approx(40.32) and av["bad"] == 20 and av["left"] == pytest.approx(20.32) and av["unit"] == "minutes"
    assert av["budget_left"] == pytest.approx(1 - 20 / 40.32) and av["sli"] == pytest.approx(0.998)
    assert s["latency"]["28d"]["budget_left"] == pytest.approx(1 - 150 / 403.2)  # 99%: 403.2 minutes, 150 slow
    # a new service: 10 minutes of traffic, one down. Over 7 days (99.9%: 10.08 minutes) that's 1 of 10.08, not breached
    new = slo.evaluate({"7d": {"requests": 100, "errors": 10, "minutes": 10, "down": 1, "slow": 0}}, tg)["availability"]["7d"]
    assert new["sli"] == pytest.approx(0.9) and new["budget_left"] == pytest.approx(1 - 1 / 10.08)
    assert slo.evaluate({"7d": {"requests": 0, "errors": 0, "minutes": 0, "down": 0, "slow": 0}}, tg)["latency"]["7d"]["sli"] is None


@pytest.mark.parametrize("lefts, want", [((0.9, 0.5), "ok"), ((0.9, 0.2), "at-risk"), ((0.9, -0.1), "breached"), ((), "no-data")])
def test_state_is_the_worst_budget(lefts, want):
    slos = {"availability": {w: {"sli": 0.99, "budget_left": x} for w, x in zip(("7d", "28d"), lefts)}}
    assert slo.state(slos) == want


def test_program_quotes_names_and_reads_the_histogram():
    p = slo.program('we"ird', "prod", "p90")
    assert "filter('sf_service', \"we\\\"ird\")" in p and "filter('sf_environment', \"prod\")" in p
    assert p.count("histogram('service.request'") == 3 and ".percentile(90)" in p and "over=" not in p
    assert all(f"publish('{k}')" in p for k in ("req", "err", "lat"))
    assert "sf_environment" not in slo.program("web", None, "p99")


def sse(*events):
    """Server-sent events as Splunk sends them: pretty-printed JSON, every line with its own "data:" prefix."""
    return io.BytesIO("".join(f"event: {e}\n" + "".join(f"data: {ln}\n" for ln in json.dumps(d, indent=1).splitlines()) + "\n"
                              for e, d in events).encode())


def test_signalflow_reads_the_stream(monkeypatch):
    sent = {}

    def urlopen(req, timeout):
        sent.update(url=req.full_url, body=req.data.decode(), token=req.headers.get("X-sf-token"))
        return sse(("control-message", {"event": "STREAM_START"}),
                   ("message", {"message": {"messageCode": "JOB_RUNNING_RESOLUTION", "contents": {"resolutionMs": 60000}}}),
                   *[("metadata", {"tsId": t, "properties": {"sf_streamLabel": t}}) for t in ("req", "err", "lat")],
                   ("data", {"data": [{"tsId": "req", "value": 10.0}, {"tsId": "err", "value": 1.0}, {"tsId": "lat", "value": 2e8}], "logicalTimestampMs": 60000}),
                   ("data", {"data": [{"tsId": "req", "value": 4.0}, {"tsId": "lat", "value": None}], "logicalTimestampMs": 120000}))
    monkeypatch.setattr(slo.urllib.request, "urlopen", urlopen)
    got = dict(slo.signalflow("checkout", None, "p99", 0, 180000))
    assert got == {60000: {"req": 10.0, "err": 1.0, "lat": 2e8}, 120000: {"req": 4.0}}
    assert sent["url"] == slo.STREAM + "?start=0&stop=180000&resolution=60000&immediate=true"
    assert "checkout" in sent["body"] and sent["token"] == slo.status.TOKEN


def test_coarse_data_is_refused(monkeypatch):
    """Minutes are the unit of availability and latency: data at another resolution would silently change them."""
    monkeypatch.setattr(slo.urllib.request, "urlopen", lambda req, timeout: sse(
        ("message", {"message": {"messageCode": "JOB_RUNNING_RESOLUTION", "contents": {"resolutionMs": 3600000}}})))
    with pytest.raises(RuntimeError, match="1-minute"):
        list(slo.signalflow("x", None, "p99", 0, 1))


def test_minutes_fold_into_hours_and_refreshes_read_only_whats_new(monkeypatch):
    H, M = slo.HOUR, slo.MINUTE
    now = 1000 * H + 30 * M
    reads = []
    def fake(svc, env, pct, start, stop):
        reads.append((start, stop))
        # every minute 100 requests; one bad minute (60% failed) 2 hours ago, one slow minute (900 ms) just now
        return {t: {"req": 100, "err": 60 if t == now - 2 * H else 0, "lat": 9e8 if t == now - 5 * M else 1e8}
                for t in range(start // M * M, stop + M, M)}.items()  # Splunk includes stop
    monkeypatch.setattr(slo, "signalflow", fake)
    monkeypatch.setattr(slo, "_series", {})
    w = slo.refresh("svc", None, "p99", 500, now_ms=now + slo.LAG + 59_999)  # reads up to LAG before now
    assert reads == [(now - 28 * 24 * H, now)]
    assert w["1h"] == {"requests": 6000, "errors": 0, "minutes": 60, "down": 0, "slow": 1, "resolution_ms": M}
    assert w["7d"]["down"] == 1 and w["7d"]["errors"] == 60 and w["28d"]["minutes"] == 28 * 24 * 60
    assert len(slo._series[("svc", None, "p99", 500)]["hours"]) <= 28 * 24 + 1  # hours kept, not 40,000 minutes
    w2 = slo.refresh("svc", None, "p99", 500, now_ms=now + 10 * M + slo.LAG)
    assert reads[1] == (1000 * H - H, now + 10 * M)  # from the start of the previous hour
    assert 28 * 24 * 60 <= w2["28d"]["minutes"] <= 28 * 24 * 60 + 60 and w2["1h"]["slow"] == 1  # rolls by the hour; nothing counted twice
    assert w2["7d"]["down"] == 1 and w2["7d"]["errors"] == 60


def test_signalflow_error_is_raised(monkeypatch):
    monkeypatch.setattr(slo.urllib.request, "urlopen", lambda req, timeout: sse(("error", {"error": 400, "message": "bad program"})))
    with pytest.raises(RuntimeError, match="bad program"):
        list(slo.signalflow("x", None, "p99", 0, 1))


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(slo, "DEMO", False)
    kube._cache.clear()
    yield
    kube._cache.clear()


W = {"apm": {"service": "checkout", "environment": None, "source": "annotation"}, "annotations": {}}


def test_for_workload_failures_stay_per_workload(live, monkeypatch):
    assert slo.for_workload({"apm": None}) is None
    monkeypatch.setattr(slo, "_series", {})
    monkeypatch.setattr(slo, "signalflow", lambda *a: (_ for _ in ()).throw(TimeoutError("slow")))
    assert slo.for_workload(W)["error"] == "Splunk: TimeoutError: slow"
    monkeypatch.setattr(slo, "signalflow", lambda *a: iter(()))
    kube._cache.clear()
    assert slo.for_workload(W)["state"] == "no-data" and "No APM data" in slo.for_workload(W)["error"]
    bad = {**W, "apm": {"service": "a'); data('x", "environment": None, "source": "annotation"}}
    assert "characters" in slo.for_workload(bad)["error"]
    monkeypatch.setattr(slo.status, "TOKEN", "")
    assert "SPLUNK_API_TOKEN" in slo.for_workload(W)["error"]


def test_slos_api_lists_instrumented_workloads_worst_first_in_the_ui():
    c = app.test_client()
    d = c.get("/api/slos?cluster=prod-us-east-1").get_json()
    names = {r["name"]: r["slo"] for r in d["workloads"]}
    assert set(names) == {"web-frontend", "api-gateway", "checkout", "payments", "catalog"}
    assert names["checkout"]["state"] == "breached" and names["payments"]["state"] == "at-risk"
    assert names["catalog"]["errors"] and d["configured"] and d["windows"] == ["1h", "7d", "28d"]
    one = c.get("/api/slos/prod-us-east-1/shop/Deployment/checkout").get_json()
    assert one["slo"]["targets"]["latency-threshold"]["value"] == ["p99", 800.0]
    assert c.get("/api/slos/prod-us-east-1/shop/Deployment/search").status_code == 404  # not instrumented


def test_slos_only_show_namespaces_you_may_view(monkeypatch):
    policy = {"teams": {"data": ["data"]}, "bindings": [{"role": "developer", "groups": ["team-data"], "teams": ["data"]}]}
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "POLICY", auth.parse(policy))
    h = {"X-Forwarded-Email": "dee@acme.io", "X-Forwarded-Groups": "team-data"}
    c = app.test_client()
    assert c.get("/api/slos", headers=h).get_json()["workloads"] == []
    assert c.get("/api/slos/prod-us-east-1/shop/Deployment/checkout", headers=h).status_code == 403


def test_a_failed_read_changes_nothing_and_reads_are_limited(monkeypatch):
    """A stream that breaks halfway leaves the hours as they were; at most 4 Splunk jobs run at once."""
    H, M = slo.HOUR, slo.MINUTE
    now = 1000 * H
    monkeypatch.setattr(slo, "_series", {})
    monkeypatch.setattr(slo, "signalflow", lambda svc, env, pct, start, stop: ((t, {"req": 1}) for t in range(start, stop, M)))
    before = slo.refresh("svc", None, "p99", 500, now_ms=now + slo.LAG)

    def broken(svc, env, pct, start, stop):
        yield start, {"req": 1000}
        raise TimeoutError("cut off")
    monkeypatch.setattr(slo, "signalflow", broken)
    with pytest.raises(TimeoutError):
        slo.refresh("svc", None, "p99", 500, now_ms=now + 5 * M + slo.LAG)
    assert slo.windows(slo._series[("svc", None, "p99", 500)], now) == before
    assert slo._reads._initial_value == 4
