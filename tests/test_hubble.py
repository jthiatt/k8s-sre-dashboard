"""Traffic: Hubble flow normalization, edges, metrics, the stream (cap, cleanup), the SSE endpoint and the chat tool."""
import json

import pytest

from dashboard import chat, hubble, kube
from dashboard.app import app
from dashboard.hubble_pb.flow import flow_pb2 as pb


def ep(ns="", pod="", workload=None, labels=()):
    e = pb.Endpoint(namespace=ns, pod_name=pod, labels=list(labels))
    if workload:
        e.workloads.add(name=workload, kind="Deployment")
    return e


def flow(src, dst, sport=40000, dport=8080, verdict=pb.FORWARDED, reply=None, **kw):
    f = pb.Flow(verdict=verdict, source=src, destination=dst, **kw)
    f.time.seconds = 1_700_000_000
    f.IP.source, f.IP.destination = "10.0.0.1", "10.0.0.2"
    f.l4.TCP.source_port, f.l4.TCP.destination_port = sport, dport
    f.l4.TCP.flags.SYN = True
    if reply is not None:
        f.is_reply.value = reply
    return f


WEB, API = ep("shop", "web-1", "web"), ep("shop", "api-1", "api")


def test_normalize_pods_world_host_and_proxied():
    n = hubble.normalize(flow(WEB, ep(labels=["reserved:world"]), dport=443, destination_names=["api.stripe.com"]))
    assert n["src"] == {"ns": "shop", "name": "web", "kind": "Deployment", "pod": "web-1"}
    assert n["dst"]["ext"] == "world" and n["dst"]["name"] == "api.stripe.com" and n["port"] == 443 and n["flags"] == ["SYN"]
    assert hubble.normalize(flow(ep(labels=["reserved:host"]), API))["src"]["name"] == "host"
    proxied = ep(labels=["k8s:app=api", "k8s:io.kubernetes.pod.namespace=shop"])  # Envoy's side: labels only
    assert hubble.normalize(flow(proxied, WEB))["src"] == {"ns": "shop", "name": "api", "kind": None, "pod": None}


def test_normalize_reply_uses_the_server_port_and_l7():
    f = flow(API, WEB, sport=8080, dport=51234, reply=True)
    f.l7.type, f.l7.latency_ns = pb.RESPONSE, 41_500_000
    f.l7.http.code, f.l7.http.method, f.l7.http.url = 503, "GET", "http://api/broken"
    n = hubble.normalize(f)
    assert n["reply"] and n["port"] == 8080 and n["http"] == {"method": "GET", "url": "http://api/broken", "code": 503, "ms": 41.5, "type": "RESPONSE"}
    d = flow(WEB, API, verdict=pb.DROPPED, drop_reason_desc=pb.POLICY_DENIED)
    assert hubble.normalize(d)["drop"] == "POLICY_DENIED"
    q = flow(WEB, ep("kube-system", "coredns-1", "coredns"), dport=53)
    q.l7.dns.query, q.l7.dns.rcode = "nope.local.", 3
    assert hubble.normalize(q)["dns"]["rcode"] == 3


def test_dedupe_and_summarize():
    req = hubble.normalize(flow(WEB, API))
    resp = hubble.normalize(flow(API, WEB, sport=8080, dport=40000, reply=True))
    resp["http"] = {"code": 503}
    drop = hubble.normalize(flow(WEB, API, verdict=pb.DROPPED, drop_reason_desc=pb.POLICY_DENIED))
    flows = hubble.dedupe([req, dict(req), resp, drop])  # the same packet seen at two points counts once
    assert len(flows) == 3
    (e,) = hubble.summarize(flows)  # the reply folds into web -> api
    assert (e["from"], e["to"], e["flows"], e["dropped"], e["drop_reasons"], e["http"], e["ports"]) == (
        "shop/web", "shop/api", 3, 1, {"POLICY_DENIED": 1}, {"5xx": 1}, ["8080/TCP"])
    assert hubble.summarize(flows, "payments") == []


def test_summarize_ports_come_from_requests():
    """Seen at the client after the Service's NAT is undone, a reply comes from the Service port (80)."""
    req = hubble.normalize(flow(WEB, API, dport=8080))
    via_svc = hubble.normalize(flow(API, WEB, sport=80, dport=40000, reply=True))
    assert hubble.summarize([req, via_svc, via_svc])[0]["ports"] == ["8080/TCP"]
    assert hubble.summarize([via_svc])[0]["ports"] == ["80/TCP"]  # only replies seen: the best there is


def test_relay_url(monkeypatch):
    monkeypatch.setenv("HUBBLE_RELAY_URL", "a=localhost:4245,b=relay.b:80")
    assert (hubble.relay("a"), hubble.relay("b"), hubble.relay("c")) == ("localhost:4245", "relay.b:80", None)
    monkeypatch.delenv("HUBBLE_RELAY_URL")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    assert hubble.relay("x") == "hubble-relay.kube-system.svc:80"


def test_metrics_from_prometheus(monkeypatch):
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setenv("PROMETHEUS_URL", "http://prom")
    m = lambda **kw: {"metric": {"source_namespace": "shop", "source_workload": "web", "destination_namespace": "shop", "destination_workload": "api", **kw}}
    answers = {"hubble_http_requests_total": [{**m(status="200"), "value": [0, "9"]}, {**m(status="503"), "value": [0, "1"]}],
               "histogram_quantile": [{**m(), "value": [0, "0.25"]}],
               "hubble_drop_total": [{"metric": {"source": "web", "destination": "payments", "reason": "POLICY_DENIED"}, "value": [0, "0.5"]}]}
    asked = []

    def get(url, params):
        q = params["query"]
        asked.append(q)
        return {"data": {"result": answers["histogram_quantile" if "histogram" in q else "hubble_drop_total" if "drop" in q else "hubble_http_requests_total"]}}
    monkeypatch.setattr(hubble, "_get", get)
    by = {(r["from"], r["to"]): r for r in hubble.metrics("staging", "shop")}
    assert by[("shop/web", "shop/api")] == {"from": "shop/web", "to": "shop/api", "rps": 10.0, "errors_rps": 1.0, "p95_ms": 250.0, "drops_ps": 0.0, "drop_reasons": {}}
    assert by[("shop/web", "shop/payments")]["drop_reasons"] == {"POLICY_DENIED": 0.5}
    assert all('source_namespace="shop"' in q or "hubble_drop_total" in q for q in asked)
    monkeypatch.delenv("PROMETHEUS_URL")
    assert hubble.metrics("staging", "shop") is None


class FakeCall:
    def __init__(self, flows, fail=None):
        self.flows, self.fail, self.cancelled = flows, fail, False

    def __iter__(self):
        for f in self.flows:
            yield type("R", (), {"flow": f, "HasField": lambda s, n: True})()
        if self.fail:
            raise self.fail

    def cancel(self):
        self.cancelled = True


def test_stream_batches_releases_and_caps(monkeypatch):
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(hubble, "BATCH_SECONDS", 0.01)
    monkeypatch.setenv("HUBBLE_RELAY_URL", "localhost:4245")
    call, requests = FakeCall([flow(WEB, API), flow(API, WEB, sport=8080, reply=True)]), []
    monkeypatch.setattr(hubble, "_call", lambda c, r, timeout=None: requests.append(r) or (type("Ch", (), {"close": lambda s: None})(), call))
    g = hubble.stream("staging", "shop", "web", history=50)
    got = []
    while len(got) < 2:
        got += next(g)
    g.close()
    assert call.cancelled and hubble._streams._value == hubble.MAX_STREAMS
    (r,) = requests
    assert r.number == 50 and r.follow and [f.source_pod for f in r.whitelist][0] == ["shop/"] and r.whitelist[1].destination_workload[0].name == "web"
    held = [hubble._streams.acquire(blocking=False) for _ in range(hubble.MAX_STREAMS)]
    with pytest.raises(hubble.Busy):
        next(hubble.stream("staging", "shop"))
    for _ in held:
        hubble._streams.release()


def test_stream_reports_a_dead_relay(monkeypatch):
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(hubble, "BATCH_SECONDS", 0.01)
    monkeypatch.setenv("HUBBLE_RELAY_URL", "localhost:1")
    monkeypatch.setattr(hubble, "_call", lambda c, r, timeout=None: (type("Ch", (), {"close": lambda s: None})(), FakeCall([], fail=RuntimeError("connection refused"))))
    with pytest.raises(ConnectionError, match="localhost:1.*connection refused"):
        for _ in hubble.stream("staging", "shop"):
            pass
    assert hubble._streams._value == hubble.MAX_STREAMS


def events(body):
    out = []
    for block in body.split("\n\n"):
        lines = dict(l.split(": ", 1) for l in block.splitlines() if ": " in l)
        if "data" in lines:
            out.append((lines.get("event", "message"), json.loads(lines["data"])))
    return out


def test_endpoint_streams_demo_flows_and_metrics(monkeypatch):
    monkeypatch.setattr(hubble, "BATCH_SECONDS", 0.01)
    r = app.test_client().get("/api/traffic/prod-us-east-1/shop", buffered=False)
    chunks = iter(r.response)
    body = "".join(next(chunks).decode() for _ in range(40))
    r.close()
    ev = events(body)
    assert ev[0] == ("hello", {"cluster": "prod-us-east-1", "namespace": "shop", "workload": None, "demo": True})
    flows = [f for k, d in ev if k == "flows" for f in d]
    assert any(f["verdict"] == "DROPPED" and f["drop"] == "POLICY_DENIED" for f in flows) and any(k == "metrics" for k, _ in ev)
    assert hubble._streams._value == hubble.MAX_STREAMS
    c = app.test_client()
    assert c.get("/api/traffic/nope/shop").status_code == 404 and c.get("/api/traffic/prod-us-east-1/Bad_NS").status_code == 404
    assert c.get("/api/traffic/prod-us-east-1/shop?workload=a;b").status_code == 404
    assert c.get("/api/me").json["traffic"] == kube.clusters()


def test_endpoint_without_a_relay(monkeypatch):
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["staging"])
    monkeypatch.delenv("HUBBLE_RELAY_URL", raising=False)
    r = app.test_client().get("/api/traffic/staging/shop")
    assert r.status_code == 404 and "HUBBLE_RELAY_URL" in r.json["error"]


def test_chat_traffic_tool():
    r = chat.run_tool("traffic", {"cluster": "prod-us-east-1", "namespace": "shop", "workload": "payments"})
    drop = next(e for e in r["edges"] if e["dropped"])
    assert (drop["from"], drop["to"], drop["drop_reasons"]) == ("shop/search", "shop/payments", {"POLICY_DENIED": drop["flows"]})
    assert all("payments" in (m["from"] + m["to"]) for m in r["metrics_5m"])


def test_demo_history_has_every_edge_even_quiet_ones():
    from dashboard import demo
    for _ in range(30):
        fl = demo.flows("prod-us-east-1", "shop", history=300)
        assert any(f["verdict"] == "DROPPED" and f["src"]["name"] == "search" for f in fl)  # 0.3 flows/s
