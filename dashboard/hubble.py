"""Live traffic: flows from Hubble Relay (gRPC observer.Observer/GetFlows) and per-edge rates, errors and latency
from Hubble's metrics in Prometheus.

HUBBLE_RELAY_URL: host:port for every cluster, or ctx=host:port,ctx2=host:port (default in a pod:
hubble-relay.kube-system.svc:80). Plaintext gRPC, the relay's default; `kubectl port-forward -n kube-system
svc/hubble-relay 4245:80` for a laptop."""
import json
import os
import queue
import threading
import time
from collections import Counter, defaultdict

from dashboard import demo, kube
from dashboard.history import _get, urls

MAX_STREAMS = int(os.environ.get("TRAFFIC_MAX_STREAMS", "20"))
BATCH_SECONDS = 1.0
_streams = threading.BoundedSemaphore(MAX_STREAMS)
WORLD = {"reserved:world", "reserved:world-ipv4", "reserved:world-ipv6"}
RESERVED = {"reserved:host": "host", "reserved:remote-node": "remote node", "reserved:kube-apiserver": "kube-apiserver",
            "reserved:health": "cilium health", "reserved:ingress": "ingress"}


class Busy(Exception):
    pass


def relay(cluster):
    u = urls("HUBBLE_RELAY_URL", cluster)
    if not u and os.environ.get("KUBERNETES_SERVICE_HOST"):
        u = "hubble-relay.kube-system.svc:80"
    return u and u.removeprefix("http://").removeprefix("grpc://")


def enabled(cluster):
    return kube.DEMO or bool(relay(cluster))


# ---------- flows ----------

def _endpoint(e, names, ip):
    """A flow's source or destination -> {"ns", "name", "kind", "pod"}; outside the cluster -> {"ext": ...}."""
    if e.namespace:
        w = e.workloads[0] if e.workloads else None
        return {"ns": e.namespace, "name": w.name if w else e.pod_name or "unknown", "kind": w.kind if w else "Pod", "pod": e.pod_name}
    labels = set(e.labels)
    kv = dict(l.removeprefix("k8s:").split("=", 1) for l in labels if l.startswith("k8s:") and "=" in l)
    if ns := kv.get("io.kubernetes.pod.namespace"):  # a proxied connection: only the identity's labels, no pod
        name = kv.get("app.kubernetes.io/name") or kv.get("app") or kv.get("k8s-app") or ip or "unknown"
        return {"ns": ns, "name": name, "kind": None, "pod": None}
    if labels & WORLD:
        return {"ext": "world", "name": names[0] if names else "world", "ip": ip}
    label = next((v for k, v in RESERVED.items() if k in labels), None)
    return {"ext": "cluster", "name": label or ip or "unknown", "ip": ip}


def normalize(f):
    """A Hubble Flow message -> a small dict for the browser and the summaries."""
    from dashboard.hubble_pb.flow import flow_pb2 as pb
    l4 = f.l4.WhichOneof("protocol")
    p = getattr(f.l4, l4) if l4 else None
    out = {"t": f.time.seconds + f.time.nanos / 1e9, "verdict": pb.Verdict.Name(f.verdict),
           "src": _endpoint(f.source, list(f.source_names), f.IP.source), "dst": _endpoint(f.destination, list(f.destination_names), f.IP.destination),
           "proto": (l4 or "").upper().replace("ICMPV", "ICMPv"), "reply": f.is_reply.value if f.HasField("is_reply") else False, "summary": f.Summary}
    out["port"] = getattr(p, "source_port" if out["reply"] else "destination_port", 0) or None  # the server's port either way
    if f.verdict == pb.DROPPED:
        out["drop"] = pb.DropReason.Name(f.drop_reason_desc) if f.drop_reason_desc else "unknown"
    if l4 == "TCP":
        out["flags"] = [k for k in ("SYN", "ACK", "FIN", "RST") if getattr(p.flags, k)]
    if f.HasField("l7"):
        rec, l7 = f.l7.WhichOneof("record"), f.l7
        if rec == "http":
            out["http"] = {"method": l7.http.method, "url": l7.http.url, "code": l7.http.code or None,
                           "ms": round(l7.latency_ns / 1e6, 1) if l7.latency_ns else None, "type": pb.L7FlowType.Name(l7.type)}
        elif rec == "dns":
            out["dns"] = {"query": l7.dns.query, "rcode": l7.dns.rcode, "type": pb.L7FlowType.Name(l7.type)}
    return out


def _request(namespace, workload, number):
    from dashboard.hubble_pb.flow import flow_pb2 as fpb
    from dashboard.hubble_pb.observer import observer_pb2 as pb
    r = pb.GetFlowsRequest(number=number, follow=number == 0 or None)
    for side in ("source", "destination"):  # OR between filters, AND inside one
        flt = r.whitelist.add(**{f"{side}_pod": [f"{namespace}/"]})
        if workload:
            getattr(flt, f"{side}_workload").append(fpb.Workload(name=workload))
    return r


def _call(cluster, request, timeout=None):
    import grpc
    from dashboard.hubble_pb.observer import observer_pb2 as pb
    channel = grpc.insecure_channel(relay(cluster))
    rpc = channel.unary_stream("/observer.Observer/GetFlows", request_serializer=pb.GetFlowsRequest.SerializeToString,
                               response_deserializer=pb.GetFlowsResponse.FromString)
    return channel, rpc(request, timeout=timeout)


def stream(cluster, namespace, workload=None, history=300):
    """Yield lists of flows about once a second (empty lists keep the connection alive) until closed.
    The last `history` flows come first. Raises Busy past TRAFFIC_MAX_STREAMS."""
    if not _streams.acquire(blocking=False):
        raise Busy(f"{MAX_STREAMS} traffic streams are open already (TRAFFIC_MAX_STREAMS); try again shortly")
    try:
        if kube.DEMO:
            yield demo.flows(cluster, namespace, workload, history)
            while True:
                time.sleep(BATCH_SECONDS)
                yield demo.flows(cluster, namespace, workload)
        r = _request(namespace, workload, 0)
        r.number = history
        channel, call = _call(cluster, r)
        q, failed = queue.Queue(maxsize=20000), []

        def pump():
            try:
                for resp in call:
                    if resp.HasField("flow"):
                        try:
                            q.put_nowait(resp.flow)
                        except queue.Full:  # a slow browser: drop rather than buffer without limit
                            pass
            except Exception as e:  # cancelled when the browser goes away; otherwise relay down
                failed.append(e)
        threading.Thread(target=pump, daemon=True).start()
        try:
            while True:
                time.sleep(BATCH_SECONDS)
                batch = []
                while True:
                    try:
                        batch.append(q.get_nowait())
                    except queue.Empty:
                        break
                if failed and not batch:
                    e = failed[0]
                    raise ConnectionError(f"Hubble Relay {relay(cluster)}: {getattr(e, 'details', lambda: str(e))() or e}")
                yield dedupe([normalize(f) for f in batch])
        finally:
            call.cancel()
            channel.close()
    finally:
        _streams.release()


def dedupe(flows):
    """One packet is seen at several points (leaving the source, entering the destination, the proxy): keep one."""
    seen, out = set(), []
    for f in flows:
        k = (f["src"].get("pod") or f["src"].get("ip"), f["dst"].get("pod") or f["dst"].get("ip"), f["proto"], f["port"],
             f["verdict"], f["summary"], json.dumps(f.get("http") or f.get("dns"), sort_keys=True), round(f["t"], 2))
        if k not in seen:
            seen.add(k)
            out.append(f)
    return out


def recent(cluster, namespace, workload=None, number=1000):
    """The last `number` flows (not following), for the chat."""
    if kube.DEMO:
        return demo.flows(cluster, namespace, workload, number)
    channel, call = _call(cluster, _request(namespace, workload, number), timeout=10)
    try:
        return dedupe([normalize(r.flow) for r in call if r.HasField("flow")])
    finally:
        channel.close()


def node(e):
    return e["name"] if e.get("ns") is None else f"{e['ns']}/{e['name']}"


def summarize(flows, workload=None):
    """Edges client -> server with flow counts, drops by reason, HTTP status classes and DNS failures."""
    edges = defaultdict(lambda: {"flows": 0, "dropped": 0, "drops": Counter(), "http": Counter(), "dns_errors": Counter(), "ports": Counter(), "reply_ports": Counter()})
    for f in flows:
        src, dst = (f["dst"], f["src"]) if f["reply"] else (f["src"], f["dst"])
        e = edges[(node(src), node(dst))]
        e["flows"] += 1
        if f["port"]:  # a reply seen after the Service's NAT is undone carries the Service port: requests win
            e["reply_ports" if f["reply"] else "ports"][f"{f['port']}/{f['proto']}"] += 1
        if f["verdict"] == "DROPPED":
            e["dropped"] += 1
            e["drops"][f.get("drop", "unknown")] += 1
        if (h := f.get("http")) and h.get("code"):
            e["http"][f"{h['code'] // 100}xx"] += 1
        if (d := f.get("dns")) and d.get("rcode"):
            e["dns_errors"][d["query"]] += 1
    rows = [{"from": a, "to": b, "flows": e["flows"], "dropped": e["dropped"], "drop_reasons": dict(e["drops"]),
             "http": dict(e["http"]), "dns_failures": dict(e["dns_errors"]), "ports": [p for p, _ in (e["ports"] or e["reply_ports"]).most_common(3)]}
            for (a, b), e in edges.items()]
    if workload:
        rows = [r for r in rows if workload in (r["from"].split("/")[-1], r["to"].split("/")[-1])]
    return sorted(rows, key=lambda r: (-r["dropped"], -r["flows"]))


# ---------- metrics (Prometheus) ----------

def metrics(cluster, namespace):
    """Per edge over 5 minutes: HTTP requests/s, 5xx ratio, p95 latency; drops/s by reason. None without Prometheus."""
    if kube.DEMO:
        return demo.traffic_metrics(cluster, namespace)
    base = urls("PROMETHEUS_URL", cluster)
    if not base:
        return None

    def q(expr):
        try:
            return _get(base + "/api/v1/query", {"query": expr})["data"]["result"]
        except Exception:
            return []
    rate = lambda m: f'rate({m}{{source_namespace="{namespace}"}}[5m]) or rate({m}{{destination_namespace="{namespace}"}}[5m])'
    by = "source_namespace, source_workload, destination_namespace, destination_workload"
    # each request may be reported by the client and the server proxy: take the larger, don't add them
    reqs = q(f"max by ({by}, status) (sum by ({by}, status, reporter) ({rate('hubble_http_requests_total')}))")
    p95 = q(f"histogram_quantile(0.95, max by ({by}, le) (sum by ({by}, le, reporter) ({rate('hubble_http_request_duration_seconds_bucket')})))")
    drops = q('sum by (source, destination, reason) (rate(hubble_drop_total{source!="", destination!=""}[5m]))')
    edges = defaultdict(lambda: {"rps": 0.0, "errors_rps": 0.0, "p95_ms": None, "drops_ps": 0.0, "drop_reasons": {}})
    key = lambda m: (f"{m.get('source_namespace')}/{m.get('source_workload')}", f"{m.get('destination_namespace')}/{m.get('destination_workload')}")
    for r in reqs:
        e, v = edges[key(r["metric"])], float(r["value"][1])
        e["rps"] += v
        if r["metric"].get("status", "").startswith("5"):
            e["errors_rps"] += v
    for r in p95:
        v = float(r["value"][1])
        if v == v:  # NaN when there were no requests
            edges[key(r["metric"])]["p95_ms"] = round(v * 1000, 1)
    for r in drops:  # ponytail: drop metrics carry workload names only (sourceContext=workload-name), so a same-named
        # workload in another namespace counts here too; the map only draws edges between nodes it has seen in flows
        m, v = r["metric"], float(r["value"][1])
        e = edges[(f"{namespace}/{m['source']}", f"{namespace}/{m['destination']}")]
        e["drops_ps"] += v
        e["drop_reasons"][m.get("reason", "unknown")] = round(v, 3)
    return [{"from": a, "to": b, **{k: round(v, 3) if isinstance(v, float) else v for k, v in e.items()}} for (a, b), e in edges.items()]
