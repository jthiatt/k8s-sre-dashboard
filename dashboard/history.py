"""Cost and usage over a window (1d / 7d / 30d) instead of one metrics-server sample.

OPENCOST_URL: costs from OpenCost's allocation API, per controller, plus a daily (hourly for 1d) trend.
PROMETHEUS_URL (no OpenCost): usage from cAdvisor metrics. The average is total core-seconds / window, so pods
that came and went during the window count for the time they ran; p95 per pod drives rightsizing.

Either variable is one URL for every cluster, or `context=url,context=url` for one per cluster.
"""
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from dashboard import demo
from dashboard.kube import DEMO, cached

WINDOWS = {"1d": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
DEFAULT_WINDOW = "7d"
CACHE_SECONDS = int(os.environ.get("HISTORY_CACHE_SECONDS", "600"))
TIMEOUT = int(os.environ.get("HISTORY_TIMEOUT_SECONDS", "20"))
KIND = {"deployment": "Deployment", "statefulset": "StatefulSet", "daemonset": "DaemonSet", "job": "Job", "cronjob": "CronJob"}


def urls(var, cluster):
    """`http://x` for every cluster, or `ctx=http://x,ctx2=http://y`."""
    raw = os.environ.get(var, "").strip()
    if not raw:
        return None
    if not re.match(r"^[\w.:@/-]+=", raw) or raw.startswith(("http://", "https://")):
        return raw.rstrip("/")
    pairs = dict(p.split("=", 1) for p in raw.split(",") if "=" in p)
    return pairs.get(cluster, "").rstrip("/") or None


def _get(url, params):
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=TIMEOUT) as r:
        return json.load(r)


def window_or_default(w):
    return w if w in WINDOWS else DEFAULT_WINDOW


# ---------- OpenCost ----------

def opencost_raw(cluster, window):
    if DEMO:
        return demo.opencost(cluster, window)
    step = "1h" if window == "1d" else "1d"
    return _get(urls("OPENCOST_URL", cluster) + "/allocation/compute",
                {"window": window, "aggregate": "namespace,controllerKind,controller", "accumulate": "false", "step": step})


def parse_opencost(data, window):
    """OpenCost's per-step allocations -> {(ns, Kind, name): totals over the window} and the cost per step."""
    steps = [s for s in data.get("data") or [] if s]
    workloads, trend = {}, []
    for step in steps:
        start, step_ns, step_total = None, {}, 0.0
        for key, a in step.items():
            if key.startswith("__") or a.get("minutes", 0) <= 0:  # __idle__; a step still filling has negative minutes
                continue
            p = a.get("properties") or {}
            ns, kind, name = p.get("namespace"), KIND.get((p.get("controllerKind") or "").lower()), p.get("controller")
            start = start or (a.get("window") or {}).get("start")
            step_total += a.get("totalCost", 0)
            if ns:
                step_ns[ns] = step_ns.get(ns, 0) + a.get("totalCost", 0)
            if not (ns and kind and name):
                continue
            hours = a["minutes"] / 60
            w = workloads.setdefault((ns, kind, name), {"cost": 0.0, "cpu_cost": 0.0, "mem_cost": 0.0, "gpu_cost": 0.0, "hours": 0.0,
                                                        "cpu_core_hours": 0.0, "cpu_used_core_hours": 0.0,
                                                        "mem_gib_hours": 0.0, "mem_used_gib_hours": 0.0,
                                                        "cpu_req_core_hours": 0.0, "mem_req_gib_hours": 0.0})
            w["cost"] += a.get("totalCost", 0)
            w["cpu_cost"] += a.get("cpuCost", 0)
            w["mem_cost"] += a.get("ramCost", 0)
            w["gpu_cost"] += a.get("gpuCost", 0)
            w["hours"] += hours
            w["cpu_core_hours"] += a.get("cpuCoreHours", 0)
            w["cpu_used_core_hours"] += a.get("cpuCoreUsageAverage", 0) * hours
            w["cpu_req_core_hours"] += a.get("cpuCoreRequestAverage", 0) * hours
            w["mem_gib_hours"] += a.get("ramByteHours", 0) / 2**30
            w["mem_used_gib_hours"] += a.get("ramByteUsageAverage", 0) * hours / 2**30
            w["mem_req_gib_hours"] += a.get("ramByteRequestAverage", 0) * hours / 2**30
        if start:  # hours before OpenCost was installed come back empty: no point, rather than a misleading $0
            trend.append({"start": start, "total": step_total, "namespaces": step_ns})
    return {"workloads": workloads, "trend": trend}


# ---------- Prometheus ----------

STEP = {"1d": 300, "7d": 900, "30d": 3600}  # subquery resolution: finer for short windows
CPU = 'sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{container!="", image!=""}[5m]))'
MEM = 'sum by (namespace, pod) (container_memory_working_set_bytes{container!="", image!=""})'


def prometheus_raw(cluster, window):
    base, step = urls("PROMETHEUS_URL", cluster), STEP[window]
    query = lambda q: _get(base + "/api/v1/query", {"query": q})
    over = lambda fn, expr: query(f"{fn}(({expr})[{window}:{step}s])")  # a subquery over the whole window
    trend_step = "1h" if window == "1d" else "1d"
    end = int(datetime.now(timezone.utc).timestamp())
    rng = lambda q: _get(base + "/api/v1/query_range", {"query": q, "start": end - WINDOWS[window], "end": end, "step": trend_step})
    return {"cpu_sum": over("sum_over_time", CPU), "mem_sum": over("sum_over_time", MEM),
            "cpu_p95": query(f"quantile_over_time(0.95, ({CPU})[{window}:{step}s])"),
            "mem_p95": query(f"quantile_over_time(0.95, ({MEM})[{window}:{step}s])"),
            "cpu_trend": rng(f'sum by (namespace) (rate(container_cpu_usage_seconds_total{{container!="", image!=""}}[{trend_step}]))'),
            "mem_trend": rng(f'sum by (namespace) (avg_over_time(container_memory_working_set_bytes{{container!="", image!=""}}[{trend_step}]))'),
            # how much of the window Prometheus has data for: a new install has hours, not 30 days
            "span": query(f"count_over_time((count(up))[{window}:{step}s])"),
            "step": step}


def owner_of(ns, pod, names):
    """A pod's workload by name (pods of deleted ReplicaSets included): the longest workload name it starts with."""
    best = None
    for kind, name in names.get(ns, ()):
        if pod.startswith(name + "-") and (best is None or len(name) > len(best[1])):
            best = (kind, name)
    return best


def parse_prometheus(raw, window, workloads, prices):
    """-> {(ns, Kind, name): average and p95 usage} and a usage-cost trend per namespace."""
    names, ages = {}, {}
    for w in workloads:
        names.setdefault(w["namespace"], []).append((w["kind"], w["name"]))
        ages[(w["namespace"], w["kind"], w["name"])] = w.get("age") or 0
    step = raw["step"]
    span = [r for r in raw.get("span", {}).get("data", {}).get("result", [])]
    window_secs = min(WINDOWS[window], float(span[0]["value"][1]) * step) if span else WINDOWS[window]
    # average over the time the workload could have run: not before it was created or before Prometheus had data
    secs = lambda k: max(min(window_secs, ages.get(k) or window_secs), step)
    out = {}

    def each(key):
        for r in raw[key].get("data", {}).get("result", []):
            m = r["metric"]
            owner = owner_of(m.get("namespace"), m.get("pod", ""), names)
            if owner:
                yield (m["namespace"], *owner), float(r["value"][1])

    for k, v in each("cpu_sum"):
        out.setdefault(k, {}).setdefault("cpu_avg", 0.0)
        out[k]["cpu_avg"] += v * step / secs(k)  # core-seconds / seconds = average cores
    for k, v in each("mem_sum"):
        out.setdefault(k, {}).setdefault("mem_avg", 0.0)
        out[k]["mem_avg"] += v * step / secs(k)
    for k, v in each("cpu_p95"):
        out.setdefault(k, {})["cpu_p95"] = max(out[k].get("cpu_p95", 0), v)  # per pod: the busiest pod's p95
    for k, v in each("mem_p95"):
        out.setdefault(k, {})["mem_p95"] = max(out[k].get("mem_p95", 0), v)

    hours = 1 if window == "1d" else 24
    points = {}
    for key, price in (("cpu_trend", prices[0]), ("mem_trend", prices[1] / 2**30)):
        for r in raw[key].get("data", {}).get("result", []):
            ns = r["metric"].get("namespace")
            for ts, v in r["values"]:
                p = points.setdefault(ts, {"start": datetime.fromtimestamp(ts, timezone.utc).isoformat(), "total": 0.0, "namespaces": {}})
                cost = float(v) * price * hours
                p["total"] += cost
                if ns:
                    p["namespaces"][ns] = p["namespaces"].get(ns, 0) + cost
    return {"workloads": out, "trend": [points[t] for t in sorted(points)]}


def for_cluster(cluster, window, workloads, prices):
    """{"source", "usage_source", "window", "workloads", "trend", "error"}. source: where cost comes from (opencost,
    prometheus, or None for the point-in-time sample); usage_source: prometheus when p95 usage is available too."""
    window = window_or_default(window)
    oc, prom = DEMO or bool(urls("OPENCOST_URL", cluster)), not DEMO and bool(urls("PROMETHEUS_URL", cluster))
    if not (oc or prom):
        return {"source": None, "usage_source": None, "window": window, "workloads": {}, "trend": [], "error": None}

    def fetch():
        out = {"source": None, "usage_source": None, "window": window, "workloads": {}, "trend": [], "error": None}
        errors = []
        for name, enabled, load in (("opencost", oc, lambda: parse_opencost(opencost_raw(cluster, window), window)),
                                    ("prometheus", prom, lambda: parse_prometheus(prometheus_raw(cluster, window), window, workloads, prices))):
            if not enabled:
                continue
            try:
                parsed = load()
            except Exception as e:  # unreachable or unexpected: fall back, and say why
                errors.append(f"{name}: {type(e).__name__}: {e}"[:300])
                continue
            for k, v in parsed["workloads"].items():
                out["workloads"].setdefault(k, {}).update(v)
            if name == "prometheus":
                out["usage_source"] = "prometheus"
            if not out["source"]:
                out.update(source=name, trend=parsed["trend"])
        out["error"] = "; ".join(errors) or None
        return out
    return cached(("history", cluster, window), CACHE_SECONDS, fetch)
