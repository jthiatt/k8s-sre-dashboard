"""Sizing a workload: per-container requests, limits and usage, recommendations (the dashboard's own from usage, and
a VerticalPodAutoscaler's when there is one), and the VPA object itself.

The dashboard's recommendation per container:
  CPU request    = peak usage (p95 with Prometheus history) x RIGHTSIZE_HEADROOM, at least 10m; no CPU limit (throttling)
  memory request = peak usage x headroom, at least 32Mi; memory limit = the request (memory isn't compressible)
  OOMKilled lately: usage stops at the limit, so the real peak is unknown: raise the memory limit by half.
"""
import math

from dashboard import cost, kube, throttling
from dashboard.kube import cached, items
from dashboard.workloads import qty

VPA_API = "/apis/autoscaling.k8s.io/v1"
MIN_CPU, MIN_MEM = 0.01, 32 * 2**20
MODES = ("Off", "Initial", "Recreate", "Auto")


def vpa_supported(cluster):
    def check():
        try:
            return any(r.get("name") == "verticalpodautoscalers" for r in kube.get(cluster, VPA_API).get("resources", []))
        except Exception:  # 404 when VPA isn't installed
            return False
    return cached(("vpa-api", cluster), 300, check)


def parse_vpa(v):
    spec, st = v.get("spec") or {}, v.get("status") or {}
    t = spec.get("targetRef") or {}
    num = lambda d: {"cpu": qty(d["cpu"]) if d.get("cpu") else None, "memory": qty(d["memory"]) if d.get("memory") else None}
    recs = {r["containerName"]: {k: num(r.get(k) or {}) for k in ("target", "lowerBound", "upperBound", "uncappedTarget")}
            for r in (st.get("recommendation") or {}).get("containerRecommendations") or []}
    policies = {p.get("containerName"): {"min": p.get("minAllowed"), "max": p.get("maxAllowed")}
                for p in (spec.get("resourcePolicy") or {}).get("containerPolicies") or []}
    return {"name": v["metadata"]["name"], "namespace": v["metadata"]["namespace"], "target": (t.get("kind"), t.get("name")),
            "mode": (spec.get("updatePolicy") or {}).get("updateMode", "Auto"), "recommendations": recs, "policies": policies,
            "conditions": [{"type": c["type"], "status": c["status"], "message": c.get("message", "")} for c in st.get("conditions") or []]}


def vpas(cluster):
    if not vpa_supported(cluster):
        return {}
    return cached(("vpas", cluster), 60, lambda: {(v["namespace"], *v["target"]): v for v in map(parse_vpa, items(cluster, f"{VPA_API}/verticalpodautoscalers"))})


def vpa_for(cluster, namespace, kind, name):
    return vpas(cluster).get((namespace, kind, name))


def fmt_cpu(c):
    return f"{max(1, math.ceil(c * 1000))}m" if c < 1 else f"{math.ceil(c * 10) / 10:g}"


def fmt_mem(b):
    mi = math.ceil(b / 2**20)
    return f"{math.ceil(mi / 1024 * 10) / 10:g}Gi" if mi >= 1024 else f"{mi}Mi"


def recommend(c, h=None, oom=False, single=True):
    """-> {"cpu_request", "mem_request", "mem_limit" (quantity strings), "cpu_limit": "" (remove, when set), "why"} or None."""
    h = h if single else None  # Prometheus history is per pod: only use it when the pod has one container
    cpu = max((h or {}).get("cpu_p95") or 0, c["cpu_used"] or 0)
    mem = max((h or {}).get("mem_p95") or 0, c["mem_used"] or 0)
    if not (cpu or mem or oom):
        return None
    basis = "p95 over the window" if h and (h.get("cpu_p95") or h.get("mem_p95")) else "current usage"
    out = {"cpu_request": fmt_cpu(max(cpu * cost.HEADROOM, MIN_CPU)), "why": [f"{basis} × {cost.HEADROOM:g} headroom"]}
    mem_target = max(mem * cost.HEADROOM, MIN_MEM)
    if oom and c["mem_limit"]:
        mem_target = max(mem_target, c["mem_limit"] * 1.5)
        out["why"].append(f"OOMKilled at the {fmt_mem(c['mem_limit'])} limit, so the real peak is higher: +50%")
    out["mem_request"] = out["mem_limit"] = fmt_mem(mem_target)
    if c["cpu_limit"]:
        out["cpu_limit"] = ""
        out["why"].append("CPU limit removed: it throttles, and the request already reserves the CPU")
    return out


def vpa_recommendation(v, container):
    t = ((v or {}).get("recommendations") or {}).get(container, {}).get("target") or {}
    if not (t.get("cpu") or t.get("memory")):
        return None
    out = {"why": [f"VPA {v['name']} target ({v['mode']} mode)"]}
    if t.get("cpu"):
        out["cpu_request"] = fmt_cpu(t["cpu"])
    if t.get("memory"):
        out["mem_request"] = out["mem_limit"] = fmt_mem(t["memory"])
    return out


def panel(cluster, w, h=None, thr=None):
    """What the workload page's Resources tab and the chat need. thr: throttling.for_cluster's result."""
    oom = any(p.get("last_termination") == "OOMKilled" for p in w["pods"])
    v = vpa_for(cluster, w["namespace"], w["kind"], w["name"])
    single = len(w["containers"]) == 1
    t = ((thr or {}).get("workloads") or {}).get((w["namespace"], w["kind"], w["name"])) or {}
    measured = bool((thr or {}).get("source"))
    # per container: measured throttling ({} when it has a CPU limit and wasn't throttled), or None without a CPU limit
    # or without Prometheus
    cs = t.get("containers", {})  # "": measured for the whole pod only (see throttling.py): it applies to each limited container

    def throttle(c):
        if not (measured and c["cpu_limit"]):
            return None
        if c["name"] in cs:
            return throttling.brief(cs[c["name"]])
        return {**throttling.brief(cs[""]), "pod": True} if "" in cs else {"now": 0.0, "peak": 0.0, "secs": 0.0}
    containers = [{**c, "recommendation": recommend(c, h, oom, single), "vpa": vpa_recommendation(v, c["name"]),
                   "vpa_bounds": ((v or {}).get("recommendations") or {}).get(c["name"]), "throttle": throttle(c)} for c in w["containers"]]
    return {"containers": containers, "replicas": max(w["desired"], 1), "oom": oom,
            "throttle_measured": measured, "throttle_levels": {"warn": throttling.WARN, "serious": throttling.SERIOUS},
            "throttle_risk": not measured and any(c["cpu_limit"] and c["cpu_used"] and c["cpu_used"] > 0.8 * c["cpu_limit"] for c in w["containers"]),
            "vpa_supported": vpa_supported(cluster), "vpa": v, "hpa": hpa_for(cluster, w["namespace"], w["kind"], w["name"]),
            "argo_app": w.get("argo_app"),
            "prices": {"cpu_hourly": cost.CPU_HOURLY, "mem_gib_hourly": cost.MEM_HOURLY, "hours": cost.HOURS_PER_MONTH}}


# ---------- HorizontalPodAutoscalers (#32) ----------
HPA_API = "/apis/autoscaling/v2"


def parse_hpa(h):
    spec, st = h.get("spec") or {}, h.get("status") or {}
    ref = spec.get("scaleTargetRef") or {}
    current = {(m.get("resource") or {}).get("name"): (m.get("resource") or {}).get("current", {}).get("averageUtilization")
               for m in st.get("currentMetrics") or [] if m.get("type") == "Resource"}
    metrics = [{"type": m["type"], "resource": (m.get("resource") or {}).get("name"),
                "target": ((m.get("resource") or {}).get("target") or {}).get("averageUtilization"),
                "current": current.get((m.get("resource") or {}).get("name"))} for m in spec.get("metrics") or []]
    conds = [{"type": c["type"], "status": c["status"], "reason": c.get("reason", ""), "message": c.get("message", "")} for c in st.get("conditions") or []]
    mx, cur = spec.get("maxReplicas"), st.get("currentReplicas")
    return {"name": h["metadata"]["name"], "namespace": h["metadata"]["namespace"], "target": (ref.get("kind"), ref.get("name")),
            "min": spec.get("minReplicas", 1), "max": mx, "current": cur, "desired": st.get("desiredReplicas"), "metrics": metrics,
            "conditions": conds, "at_max": bool(mx and cur is not None and cur >= mx),
            "managed": (h["metadata"].get("labels") or {}).get("app.kubernetes.io/managed-by") == "sre-dashboard"}


def hpas(cluster):
    return cached(("hpas", cluster), 60, lambda: {(h["namespace"], *h["target"]): h for h in map(parse_hpa, items(cluster, f"{HPA_API}/horizontalpodautoscalers"))})


def hpa_for(cluster, namespace, kind, name):
    return hpas(cluster).get((namespace, kind, name))
