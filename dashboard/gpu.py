"""GPUs: what each workload reserves, what it costs, and how busy the GPUs really are.

A GPU is an extended resource (nvidia.com/gpu, amd.com/gpu): it can't be shared or overcommitted, so a pod that asks
for one holds it whole whether it computes or not. A notebook left open over the weekend costs as much as training.

Utilization comes from NVIDIA's DCGM exporter in Prometheus (PROMETHEUS_URL), per GPU, labelled with the pod using it:
  util      DCGM_FI_DEV_GPU_UTIL, share of time a kernel was running, 5-minute average
  util_avg  the same over 24 hours: the number that decides whether a GPU is wasted
  memory    DCGM_FI_DEV_FB_USED / FB_USED + FB_FREE, MiB
With honorLabels off (the default ServiceMonitor), the pod's labels arrive as exported_namespace / exported_pod.
MIG slices don't report GPU_UTIL; they show as not measured.

Price: COST_GPU_HOURLY per GPU-hour (default OpenCost's 0.95), or per model with COST_GPU_HOURLY_BY_MODEL
(`A100=2.93,H100=4.10,T4=0.35`, matched against the node's nvidia.com/gpu.product label or DCGM's modelName)."""
import os

from dashboard import demo, kube
from dashboard.history import _get, urls

HOURLY = float(os.environ.get("COST_GPU_HOURLY") or 0.95)
BY_MODEL = [(k.strip().lower(), float(v)) for k, v in
            (p.split("=", 1) for p in (os.environ.get("COST_GPU_HOURLY_BY_MODEL") or (demo.GPU_PRICES if kube.DEMO else "")).split(",") if "=" in p)]
IDLE, LOW = 0.10, 0.40  # 24h average utilization: below IDLE the GPU is wasted, below LOW it's underused
HOURS_PER_MONTH = 730
QUERIES = {"util": "avg_over_time(DCGM_FI_DEV_GPU_UTIL[5m])", "util_avg": "avg_over_time(DCGM_FI_DEV_GPU_UTIL[24h])",
           "mem_used": "DCGM_FI_DEV_FB_USED", "mem_free": "DCGM_FI_DEV_FB_FREE"}
MODEL_LABELS = ("nvidia.com/gpu.product", "amd.com/gpu.product-name")


def price(model):
    m = (model or "").lower()
    return next((p for k, p in BY_MODEL if k and k in m), HOURLY)


def node_gpus(node):
    """-> {"name", "model", "gpus"}, gpus from allocatable `<vendor>/gpu`."""
    md, alloc = node["metadata"], (node.get("status") or {}).get("allocatable") or {}
    labels = md.get("labels") or {}
    return {"name": md["name"], "model": next((labels[k] for k in MODEL_LABELS if labels.get(k)), None),
            "gpus": sum(int(float(v)) for k, v in alloc.items() if k.endswith("/gpu"))}


def allocated(pods):
    """GPUs held per node by scheduled, unfinished pods: every pod, including bare ones that aren't a workload."""
    from dashboard.workloads import gpus
    out = {}
    for p in pods:
        node = (p.get("spec") or {}).get("nodeName")
        if node and (p.get("status") or {}).get("phase") in ("Pending", "Running"):
            out[node] = out.get(node, 0) + gpus(p["spec"])
    return out


def raw(cluster):
    if kube.DEMO:
        return demo.dcgm(cluster)
    base = urls("PROMETHEUS_URL", cluster) + "/api/v1/query"
    return {k: _get(base, {"query": q})["data"]["result"] for k, q in QUERIES.items()}


def parse(data, workloads):
    """Per-GPU series -> {(ns, Kind, name): {"util", "util_avg", "mem_used", "mem_total", "measured", "model"}}.
    util and util_avg are 0-1, averaged over the workload's GPUs; memory in bytes, summed. Current pods only."""
    owner = {(w["namespace"], p["name"]): (w["kind"], w["name"]) for w in workloads for p in w["pods"]}
    per_gpu = {}
    for key, rs in data.items():
        for r in rs or []:
            m, v = r["metric"], float(r["value"][1])
            ns, pod = m.get("exported_namespace") or m.get("namespace"), m.get("exported_pod") or m.get("pod")
            o = owner.get((ns, pod))
            if not o or v != v:
                continue
            g = per_gpu.setdefault((ns, *o, pod, m.get("UUID") or m.get("gpu")), {"model": m.get("modelName")})
            g[key] = v
    out = {}
    for (ns, kind, name, *_), g in per_gpu.items():
        w = out.setdefault((ns, kind, name), {"util": [], "util_avg": [], "mem_used": 0.0, "mem_total": 0.0, "model": g["model"]})
        for k in ("util", "util_avg"):
            if k in g:
                w[k].append(g[k] / 100)
        w["mem_used"] += g.get("mem_used", 0) * 2**20
        w["mem_total"] += (g.get("mem_used", 0) + g.get("mem_free", 0)) * 2**20
    for w in out.values():
        w["measured"] = len(w["util"])
        for k in ("util", "util_avg"):
            w[k] = sum(w[k]) / len(w[k]) if w[k] else None
    return out


def summary(w, used, node_model):
    """A GPU workload's numbers for the UI and cost: count, model, price, utilization, idle cost, and a verdict."""
    u = used or {}
    model = node_model.get(next((p["node"] for p in w["pods"] if p.get("gpu") and p.get("node")), None)) or u.get("model")
    hourly = price(model)
    monthly = w["gpu"] * hourly * HOURS_PER_MONTH
    avg = u.get("util_avg")
    idle = monthly * (1 - avg) if avg is not None else None
    n = f"{w['gpu']} GPU{'s' if w['gpu'] != 1 else ''}"
    level, text = None, None
    if avg is not None and avg < IDLE:
        level, text = "idle", (f"{n} averaged {avg:.0%} busy over 24 hours: about ${idle:,.0f} a month for nothing. "
                               "A notebook or finished experiment: scale it to 0 when it's not in use. Serving: share "
                               "the GPU (time-slicing or MIG) or move to a smaller one.")
    elif avg is not None and avg < LOW:
        level, text = "low", (f"{n} averaged {avg:.0%} busy over 24 hours. Batch more work per request, run fewer "
                              "replicas, or share the GPU (time-slicing or MIG).")
    return {"gpus": w["gpu"], "model": model, "hourly": hourly, "monthly": monthly, "util": u.get("util"),
            "util_avg": avg, "mem_used": u.get("mem_used"), "mem_total": u.get("mem_total"),
            "measured": u.get("measured", 0), "idle_monthly": idle, "level": level, "text": text}


def for_cluster(cluster, workloads):
    """{"source": "prometheus" | None, "error", "workloads": {(ns, Kind, name): summary}, "nodes": [GPU nodes]}.
    Cached for a minute. Prometheus is only asked when something holds a GPU."""
    def fetch():
        errors = []
        try:
            nodes = [n for n in map(node_gpus, kube.items(cluster, "/api/v1/nodes")) if n["gpus"]]
            held = allocated(kube.items(cluster, "/api/v1/pods")) if nodes else {}
        except Exception as e:  # no RBAC for nodes, say: workloads still show, priced at the default
            nodes, held = [], {}
            errors.append(f"nodes: {type(e).__name__}: {e}"[:300])
        for n in nodes:
            n["allocated"] = min(held.get(n["name"], 0), n["gpus"])
            n["free_monthly"] = (n["gpus"] - n["allocated"]) * price(n["model"]) * HOURS_PER_MONTH
        gw = [w for w in workloads if w.get("gpu")]
        used, source = {}, None
        if gw and (kube.DEMO or urls("PROMETHEUS_URL", cluster)):
            try:
                used, source = parse(raw(cluster), gw), "prometheus"
            except Exception as e:  # Prometheus down or no DCGM: show GPUs and cost, not utilization
                errors.append(f"Prometheus: {type(e).__name__}: {e}"[:300])
        model = {n["name"]: n["model"] for n in nodes}
        return {"source": source, "error": "; ".join(errors) or None, "nodes": nodes,
                "workloads": {(w["namespace"], w["kind"], w["name"]): summary(w, used.get((w["namespace"], w["kind"], w["name"])), model) for w in gw}}
    return kube.cached(("gpu", cluster), 60, fetch)
