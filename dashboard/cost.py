"""Workload cost estimates. Allocation follows OpenCost: each resource costs max(request, usage), and the
difference between request and usage is idle spend that rightsizing could recover.
Default prices are OpenCost's defaults (on-demand list prices); set them to your blended rates."""
import os

CPU_HOURLY = float(os.environ.get("COST_CPU_CORE_HOURLY", "0.031611"))
MEM_HOURLY = float(os.environ.get("COST_MEM_GB_HOURLY", "0.004237"))
HOURS_PER_MONTH = 730
HEADROOM = float(os.environ.get("RIGHTSIZE_HEADROOM", "1.3"))  # suggested request = usage x headroom
GIB = 2**30


def workload_cost(w):
    cpu, mem = max(w["cpu_request"], w["cpu"]), max(w["mem_request"], w["memory"]) / GIB
    cpu_cost, mem_cost = cpu * CPU_HOURLY * HOURS_PER_MONTH, mem * MEM_HOURLY * HOURS_PER_MONTH
    idle = (max(w["cpu_request"] - w["cpu"], 0) * CPU_HOURLY
            + max(w["mem_request"] - w["memory"], 0) / GIB * MEM_HOURLY) * HOURS_PER_MONTH
    return {
        "monthly": cpu_cost + mem_cost, "cpu_monthly": cpu_cost, "mem_monthly": mem_cost,
        "idle_monthly": idle if w["has_metrics"] else None,
        "cpu_efficiency": w["cpu"] / w["cpu_request"] if w["cpu_request"] and w["has_metrics"] else None,
        "mem_efficiency": w["memory"] / w["mem_request"] if w["mem_request"] and w["has_metrics"] else None,
    }


def recommendation(w, c):
    """A rightsizing suggestion for over-requested workloads (per pod), or for ones with no requests at all."""
    pods = max(len(w["pods"]), 1)
    if not w["cpu_request"] and not w["mem_request"]:
        return {"kind": "no-requests", "text": "No resource requests set. The scheduler can't place it reliably and "
                "its cost lands on whoever shares the node. Set requests from observed usage."}
    if c["idle_monthly"] is None or c["idle_monthly"] < 5:
        return None
    cpu = max(w["cpu"] / pods * HEADROOM, 0.01)
    mem = max(w["memory"] / pods * HEADROOM, 16 * 2**20)
    save = (max(w["cpu_request"] - cpu * pods, 0) * CPU_HOURLY
            + max(w["mem_request"] - mem * pods, 0) / GIB * MEM_HOURLY) * HOURS_PER_MONTH
    if save < 5:
        return None
    return {"kind": "rightsize", "save_monthly": save, "cpu_request": cpu, "mem_request": mem,
            "text": f"Requests are well above usage. Try cpu: {fmt_cpu(cpu)}, memory: {fmt_mem(mem)} per pod "
                    f"(current usage plus {round((HEADROOM - 1) * 100)}% headroom), then watch p95 before going lower."}


def fmt_cpu(cores):
    return f"{round(cores * 1000)}m" if cores < 1 else f"{cores:.2g}"


def fmt_mem(b):
    return f"{round(b / 2**20)}Mi" if b < GIB else f"{b / GIB:.2g}Gi"


def summarize(ws):
    """-> totals by cluster and namespace, plus the workloads sorted by spend."""
    rows, by_cluster, by_ns = [], {}, {}
    for w in ws:
        c = workload_cost(w)
        rows.append({**{k: w[k] for k in ("cluster", "namespace", "kind", "name", "cpu", "memory", "cpu_request", "mem_request")},
                     **c, "recommendation": recommendation(w, c)})
        for bucket, key in ((by_cluster, w["cluster"]), (by_ns, (w["cluster"], w["namespace"]))):
            b = bucket.setdefault(key, {"monthly": 0.0, "idle_monthly": 0.0})
            b["monthly"] += c["monthly"]
            b["idle_monthly"] += c["idle_monthly"] or 0
    rows.sort(key=lambda r: -r["monthly"])
    return {
        "prices": {"cpu_core_hourly": CPU_HOURLY, "mem_gb_hourly": MEM_HOURLY},
        "total_monthly": sum(r["monthly"] for r in rows),
        "idle_monthly": sum(r["idle_monthly"] or 0 for r in rows),
        "by_cluster": [{"cluster": k, **v} for k, v in sorted(by_cluster.items(), key=lambda kv: -kv[1]["monthly"])],
        "by_namespace": [{"cluster": k[0], "namespace": k[1], **v} for k, v in sorted(by_ns.items(), key=lambda kv: -kv[1]["monthly"])],
        "workloads": rows,
    }
