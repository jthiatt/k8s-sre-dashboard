"""Workload cost estimates. Allocation follows OpenCost: each resource costs max(request, usage), and the
difference between request and usage is idle spend that rightsizing could recover.
Default prices are OpenCost's defaults (on-demand list prices); set them to your blended rates."""
import os

CPU_HOURLY = float(os.environ.get("COST_CPU_CORE_HOURLY", "0.031611"))
MEM_HOURLY = float(os.environ.get("COST_MEM_GB_HOURLY", "0.004237"))
HOURS_PER_MONTH = 730
HEADROOM = float(os.environ.get("RIGHTSIZE_HEADROOM", "1.3"))  # suggested request = usage x headroom
GIB = 2**30


def workload_cost(w, h=None, window=None, g=None):
    """Monthly cost. h: this workload's history (history.for_cluster) over `window`, if a source is configured.
    g: its GPU summary (gpu.for_cluster), added on top."""
    c = _cpu_mem_cost(w, h or {}, window)
    if g:  # OpenCost's own GPU cost when it has one, else ours; idle from 24h utilization
        oc_gpu = (h or {}).get("gpu_cost", 0) * HOURS_PER_MONTH / h["hours"] if (h or {}).get("hours") else 0
        gpu_monthly = oc_gpu or g["monthly"]
        gpu_idle = gpu_monthly * (1 - g["util_avg"]) if g["util_avg"] is not None else None
        c.update(monthly=c["monthly"] - oc_gpu + gpu_monthly, gpu_monthly=gpu_monthly, gpu_idle_monthly=gpu_idle,
                 idle_monthly=None if c["idle_monthly"] is None and gpu_idle is None else (c["idle_monthly"] or 0) + (gpu_idle or 0))
    return c


def _cpu_mem_cost(w, h, window):
    if h.get("hours"):  # OpenCost: real allocated cost over the window, as a monthly rate
        rate = HOURS_PER_MONTH / h["hours"]
        cpu_price = h["cpu_cost"] / h["cpu_core_hours"] if h["cpu_core_hours"] else CPU_HOURLY
        mem_price = h["mem_cost"] / h["mem_gib_hours"] if h["mem_gib_hours"] else MEM_HOURLY
        idle = (max(h["cpu_req_core_hours"] - h["cpu_used_core_hours"], 0) * cpu_price
                + max(h["mem_req_gib_hours"] - h["mem_used_gib_hours"], 0) * mem_price) * rate
        return {"monthly": h["cost"] * rate, "cpu_monthly": h["cpu_cost"] * rate, "mem_monthly": h["mem_cost"] * rate,
                "idle_monthly": idle, "source": "opencost", "window": window,
                "cpu_efficiency": h["cpu_used_core_hours"] / h["cpu_req_core_hours"] if h["cpu_req_core_hours"] else None,
                "mem_efficiency": h["mem_used_gib_hours"] / h["mem_req_gib_hours"] if h["mem_req_gib_hours"] else None}
    averaged = "cpu_avg" in h  # Prometheus: average usage over the window instead of one sample
    used_cpu, used_mem = (h["cpu_avg"], h.get("mem_avg", 0)) if averaged else (w["cpu"], w["memory"])
    has = averaged or w["has_metrics"]
    cpu, mem = max(w["cpu_request"], used_cpu), max(w["mem_request"], used_mem) / GIB
    cpu_cost, mem_cost = cpu * CPU_HOURLY * HOURS_PER_MONTH, mem * MEM_HOURLY * HOURS_PER_MONTH
    idle = (max(w["cpu_request"] - used_cpu, 0) * CPU_HOURLY
            + max(w["mem_request"] - used_mem, 0) / GIB * MEM_HOURLY) * HOURS_PER_MONTH
    return {
        "monthly": cpu_cost + mem_cost, "cpu_monthly": cpu_cost, "mem_monthly": mem_cost,
        "idle_monthly": idle if has else None, "source": "prometheus" if averaged else "sample",
        "window": window if averaged else None,
        "cpu_efficiency": used_cpu / w["cpu_request"] if w["cpu_request"] and has else None,
        "mem_efficiency": used_mem / w["mem_request"] if w["mem_request"] and has else None,
    }


def basis(w, h, window):
    """Per-pod CPU and memory to size requests from, and where those numbers came from."""
    pods = max(len(w["pods"]), 1)
    if "cpu_p95" in h:
        return h["cpu_p95"], h.get("mem_p95", 0), f"p95 over {window} (Prometheus)"
    if h.get("hours"):
        return h["cpu_used_core_hours"] / h["hours"] / pods, h["mem_used_gib_hours"] * GIB / h["hours"] / pods, f"{window} average (OpenCost)"
    if "cpu_avg" in h:
        return h["cpu_avg"] / pods, h.get("mem_avg", 0) / pods, f"{window} average (Prometheus)"
    return w["cpu"] / pods, w["memory"] / pods, "current usage (one metrics-server sample)"


def recommendation(w, c, h=None, window=None, g=None):
    """A rightsizing suggestion for over-requested workloads (per pod), or for ones with no requests at all.
    An idle or underused GPU comes first: it's the bigger bill."""
    if g and g["level"]:
        return {"kind": "gpu", "save_monthly": c["gpu_idle_monthly"], "text": g["text"]}
    h = h or {}
    pods = max(len(w["pods"]), 1)
    if not w["cpu_request"] and not w["mem_request"]:
        return {"kind": "no-requests", "text": "No resource requests set. The scheduler can't place it reliably and "
                "its cost lands on whoever shares the node. Set requests from observed usage."}
    if c["idle_monthly"] is None or c["idle_monthly"] < 5:
        return None
    cpu_used, mem_used, source = basis(w, h, window)
    cpu = max(cpu_used * HEADROOM, 0.01)
    mem = max(mem_used * HEADROOM, 16 * 2**20)
    save = (max(w["cpu_request"] - cpu * pods, 0) * CPU_HOURLY
            + max(w["mem_request"] - mem * pods, 0) / GIB * MEM_HOURLY) * HOURS_PER_MONTH
    if save < 5:
        return None
    check = "" if "p95" in source else ", then watch p95 before going lower"
    return {"kind": "rightsize", "save_monthly": save, "cpu_request": cpu, "mem_request": mem, "basis": source,
            "text": f"Requests are well above usage. Try cpu: {fmt_cpu(cpu)}, memory: {fmt_mem(mem)} per pod "
                    f"({source} plus {round((HEADROOM - 1) * 100)}% headroom){check}."}


def fmt_cpu(cores):
    return f"{round(cores * 1000)}m" if cores < 1 else f"{cores:.2g}"


def fmt_mem(b):
    return f"{round(b / 2**20)}Mi" if b < GIB else f"{b / GIB:.2g}Gi"


def summarize(ws, hist=None, gpus=None):
    """-> totals by cluster and namespace (with a cost trend when there's history), and the workloads by spend.
    hist: {cluster: history.for_cluster(...)}; gpus: {cluster: gpu.for_cluster(...)}."""
    hist, gpus = hist or {}, gpus or {}
    rows, by_cluster, by_ns = [], {}, {}
    for w in ws:
        hc = hist.get(w["cluster"]) or {}
        h = (hc.get("workloads") or {}).get((w["namespace"], w["kind"], w["name"]))
        g = (gpus.get(w["cluster"]) or {}).get("workloads", {}).get((w["namespace"], w["kind"], w["name"]))
        c = workload_cost(w, h, hc.get("window"), g)
        rows.append({**{k: w[k] for k in ("cluster", "namespace", "kind", "name", "cpu", "memory", "cpu_request", "mem_request", "gpu")},
                     **c, "recommendation": recommendation(w, c, h, hc.get("window"), g)})
        for bucket, key in ((by_cluster, w["cluster"]), (by_ns, (w["cluster"], w["namespace"]))):
            b = bucket.setdefault(key, {"monthly": 0.0, "idle_monthly": 0.0})
            b["monthly"] += c["monthly"]
            b["idle_monthly"] += c["idle_monthly"] or 0
    for cluster, b in by_cluster.items():
        b["trend"] = [p["total"] for p in (hist.get(cluster) or {}).get("trend", [])]
    for (cluster, ns), b in by_ns.items():
        b["trend"] = [p["namespaces"].get(ns, 0) for p in (hist.get(cluster) or {}).get("trend", [])]
    rows.sort(key=lambda r: -r["monthly"])
    return {
        "prices": {"cpu_core_hourly": CPU_HOURLY, "mem_gb_hourly": MEM_HOURLY},
        "history": {c: {**{k: v[k] for k in ("source", "usage_source", "window", "error")},
                        "steps": [p["start"] for p in v["trend"]]} for c, v in hist.items()},
        "total_monthly": sum(r["monthly"] for r in rows),
        "idle_monthly": sum(r["idle_monthly"] or 0 for r in rows),
        "gpu_monthly": sum(r.get("gpu_monthly", 0) for r in rows),
        "gpu_idle_monthly": sum(r.get("gpu_idle_monthly") or 0 for r in rows),
        "by_cluster": [{"cluster": k, **v} for k, v in sorted(by_cluster.items(), key=lambda kv: -kv[1]["monthly"])],
        "by_namespace": [{"cluster": k[0], "namespace": k[1], **v} for k, v in sorted(by_ns.items(), key=lambda kv: -kv[1]["monthly"])],
        "workloads": rows,
    }
