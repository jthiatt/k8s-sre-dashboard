"""CPU throttling per workload, from cAdvisor's CFS counters in Prometheus (PROMETHEUS_URL).

A container with a CPU limit gets a quota per 100ms period; when it uses the quota up early it's paused until the next
period. That's latency the average CPU number never shows. Per container:
  now   share of periods throttled over the last 5 minutes
  peak  p95 of that share over the last hour, so a burst a few minutes ago still shows
  secs  CPU-seconds of pausing per second, summed over the pods
A workload takes its worst container (and that container's worst pod) for now and peak. Only its current pods count:
after a rollout that removed a CPU limit, the old pods' history mustn't keep it on the list for another hour.

Some runtimes (cri-dockerd, e.g. minikube's Docker driver) label only the pod's cgroup with namespace and pod, not each
container. Then the pod-level numbers stand in (container ""): the pod's quota is the sum of its containers' limits.

Without Prometheus there's no measurement: the kubelet has the same counters at /metrics/cadvisor, but reading them
needs nodes/proxy, which is far more than a read-only dashboard should hold."""
from dashboard import demo, kube
from dashboard.history import _get, urls

WARN, SERIOUS = 0.05, 0.25  # share of periods throttled
BY = "namespace, pod, container"
RATIO = (f'sum by ({BY}) (rate(container_cpu_cfs_throttled_periods_total{{pod!=""}}[5m]))'
         f' / sum by ({BY}) (rate(container_cpu_cfs_periods_total{{pod!=""}}[5m]))')
SECS = f'sum by ({BY}) (rate(container_cpu_cfs_throttled_seconds_total{{pod!=""}}[5m]))'


def level(share):
    return None if share is None else "serious" if share >= SERIOUS else "warn" if share >= WARN else "ok"


def raw(cluster):
    q = lambda expr: _get(urls("PROMETHEUS_URL", cluster) + "/api/v1/query", {"query": expr})["data"]["result"]
    return {"now": q(RATIO), "peak": q(f"quantile_over_time(0.95, ({RATIO})[1h:1m])"), "secs": q(SECS)}


def parse(data, workloads):
    """Prometheus results -> {(ns, Kind, name): {"now", "peak", "secs", "containers": {name: {"now", "peak", "secs"}}}}."""
    owner = {(w["namespace"], p["name"]): (w["kind"], w["name"]) for w in workloads for p in w["pods"]}
    out = {}
    per_container = {(r["metric"].get("namespace"), r["metric"].get("pod")) for rs in data.values() for r in rs or [] if r["metric"].get("container")}
    for key in ("now", "peak", "secs"):
        for r in data.get(key) or []:
            m, v = r["metric"], float(r["value"][1])
            if not m.get("container") and (m.get("namespace"), m.get("pod")) in per_container:
                continue  # the pod's own cgroup: already counted through its containers
            o = owner.get((m.get("namespace"), m.get("pod")))
            if not o or v != v:  # a pod that's gone (or no workload's); NaN: no periods at all (an idle container)
                continue
            w = out.setdefault((m["namespace"], *o), {"now": 0.0, "peak": 0.0, "secs": 0.0, "containers": {}})
            c = w["containers"].setdefault(m.get("container", ""), {"now": 0.0, "peak": 0.0, "secs": 0.0})
            c[key] = c[key] + v if key == "secs" else max(c[key], v)  # time lost adds up over pods; shares take the worst pod
    for w in out.values():
        for key in ("now", "peak"):
            w[key] = max(c[key] for c in w["containers"].values())
        w["secs"] = sum(c["secs"] for c in w["containers"].values())
    return out


def for_cluster(cluster, workloads):
    """{"source": "prometheus" | None, "workloads": {...}, "error"}. Cached for a minute."""
    if kube.DEMO:
        return {"source": "prometheus", "workloads": demo.throttling(cluster), "error": None}
    if not urls("PROMETHEUS_URL", cluster):
        return {"source": None, "workloads": {}, "error": None}

    def fetch():
        try:
            return {"source": "prometheus", "workloads": parse(raw(cluster), workloads), "error": None}
        except Exception as e:  # Prometheus down: show no numbers rather than fail the page
            return {"source": None, "workloads": {}, "error": f"Prometheus: {type(e).__name__}: {e}"[:300]}
    return kube.cached(("throttling", cluster), 60, fetch)


def brief(t):
    """A workload's numbers for the list, rounded."""
    return {k: round(t[k], 4) for k in ("now", "peak", "secs")} if t else None
