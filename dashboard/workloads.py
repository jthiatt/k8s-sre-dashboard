"""Workloads (Deployments, StatefulSets, DaemonSets) per cluster, with their pods, live usage from metrics-server
and requests/limits from the pod template."""
import os
import re
from datetime import datetime, timezone

from dashboard import slo
from dashboard.kube import cached, items

CACHE_SECONDS = int(os.environ.get("WORKLOAD_CACHE_SECONDS", "15"))
KINDS = {"Deployment": "/apis/apps/v1/deployments", "StatefulSet": "/apis/apps/v1/statefulsets",
         "DaemonSet": "/apis/apps/v1/daemonsets", "CronJob": "/apis/batch/v1/cronjobs", "Job": "/apis/batch/v1/jobs"}
BATCH = ("CronJob", "Job")
_SUFFIX = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18,
           "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60}


def qty(s):
    """Kubernetes quantity -> float (cores for CPU, bytes for memory). '250m' -> 0.25, '1Gi' -> 1073741824."""
    if not s:
        return 0.0
    m = re.fullmatch(r"([0-9.e+-]+?)([a-zA-Z]*)", str(s))
    return float(m.group(1)) * _SUFFIX[m.group(2)] if m else 0.0


def age_seconds(ts, now=None):
    if not ts:
        return None
    now = now or datetime.now(timezone.utc)
    return int((now - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds())


def owner(pod):
    """-> (kind, name) of the workload that owns a pod, or None for bare pods. Job pods map to their Job;
    build() then folds a CronJob's Jobs into the CronJob."""
    labels = pod["metadata"].get("labels") or {}
    for ref in pod["metadata"].get("ownerReferences") or []:
        if ref["kind"] == "ReplicaSet":
            h = labels.get("pod-template-hash")
            return "Deployment", ref["name"][: -len(h) - 1] if h and ref["name"].endswith("-" + h) else ref["name"].rsplit("-", 1)[0]
        if ref["kind"] in KINDS:
            return ref["kind"], ref["name"]
    return None


def pod_summary(pod, usage):
    st = pod.get("status") or {}
    statuses = st.get("containerStatuses") or []
    reason = st.get("reason") or st.get("phase", "Unknown")
    for cs in statuses:  # the most telling container state wins, as in `kubectl get pods`
        state, last = cs.get("state") or {}, cs.get("lastState") or {}
        if "waiting" in state and state["waiting"].get("reason"):
            reason = state["waiting"]["reason"]
            break
        if "terminated" in state:
            reason = state["terminated"].get("reason", "Terminated")
            break
        if not cs.get("ready") and "terminated" in last:
            reason = f"NotReady ({last['terminated'].get('reason', 'Error')})"
    if pod["metadata"].get("deletionTimestamp"):
        reason = "Terminating"
    last_term = next((cs["lastState"]["terminated"].get("reason") for cs in statuses
                      if (cs.get("lastState") or {}).get("terminated")), None)
    u = usage.get((pod["metadata"]["namespace"], pod["metadata"]["name"]))
    return {
        "name": pod["metadata"]["name"],
        "namespace": pod["metadata"]["namespace"],
        "status": reason,
        "ready": f"{sum(bool(cs.get('ready')) for cs in statuses)}/{len(pod['spec']['containers'])}",
        "restarts": sum(cs.get("restartCount", 0) for cs in statuses),
        "last_termination": last_term,
        "node": pod["spec"].get("nodeName"),
        "ip": st.get("podIP"),
        "age": age_seconds(pod["metadata"].get("creationTimestamp")),
        "containers": [c["name"] for c in pod["spec"]["containers"]],
        "gpu": gpus(pod["spec"]),
        "cpu": (u or {}).get("cpu", 0.0),
        "memory": (u or {}).get("memory", 0.0),
        "has_metrics": u is not None,  # metrics-server hasn't sampled a new pod for up to a minute
    }


def requests_limits(template_spec):
    out = {"cpu_request": 0.0, "cpu_limit": 0.0, "mem_request": 0.0, "mem_limit": 0.0, "gpu": gpus(template_spec)}
    for c in template_spec.get("containers", []):
        r = c.get("resources") or {}
        req, lim = r.get("requests") or {}, r.get("limits") or {}
        # a limit without a request: Kubernetes sets the request to the limit
        out["cpu_request"] += qty(req.get("cpu") or lim.get("cpu"))
        out["mem_request"] += qty(req.get("memory") or lim.get("memory"))
        out["cpu_limit"] += qty(lim.get("cpu"))
        out["mem_limit"] += qty(lim.get("memory"))
    return out


def gpus(spec):
    """GPUs a pod spec asks for: any `<vendor>/gpu` extended resource (nvidia.com/gpu, amd.com/gpu). Extended
    resources can't be overcommitted, so the limit is the request and each GPU is reserved whole."""
    return sum(int(qty(v)) for c in spec.get("containers", [])
               for k, v in ((c.get("resources") or {}).get("limits") or {}).items() if k.endswith("/gpu"))


def health(desired, ready, pods):
    if desired == 0:
        return "scaled-down"
    if ready == 0:
        return "down"
    bad = any(p["status"] not in ("Running", "Completed", "Succeeded") for p in pods)
    return "degraded" if ready < desired or bad else "healthy"


def job_state(job):
    """-> (state, reason): Complete, Failed or Running."""
    st = job.get("status") or {}
    for c in st.get("conditions") or []:
        if c.get("status") == "True" and c["type"] in ("Complete", "SuccessCriteriaMet"):
            return "Complete", None
        if c.get("status") == "True" and c["type"] in ("Failed", "FailureTarget"):
            return "Failed", c.get("reason")
    return "Running", None


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def batch_info(kind, obj, jobs, now=None):
    """Health of a Job or CronJob -> (health, reason, info for the UI). jobs: a CronJob's child Jobs."""
    now = now or datetime.now(timezone.utc)
    spec, st = obj.get("spec") or {}, obj.get("status") or {}
    if kind == "Job":
        state, why = job_state(obj)
        health_ = {"Complete": "healthy", "Failed": "down"}.get(state, "healthy")
        return health_, f"failed: {why}" if why else state.lower(), {
            "state": state, "started": st.get("startTime"), "finished": st.get("completionTime"),
            "succeeded": st.get("succeeded", 0), "failed": st.get("failed", 0), "active": st.get("active", 0)}
    runs = []
    for j in sorted(jobs, key=lambda j: j["metadata"].get("creationTimestamp") or "", reverse=True):
        state, why = job_state(j)
        js = j.get("status") or {}
        start, end = _ts(js.get("startTime")), _ts(js.get("completionTime"))
        runs.append({"name": j["metadata"]["name"], "state": state, "reason": why, "started": js.get("startTime"),
                     "duration": int((end - start).total_seconds()) if start and end else None})
    info = {"schedule": spec.get("schedule"), "suspended": bool(spec.get("suspend")),
            "last_schedule": st.get("lastScheduleTime"), "last_success": st.get("lastSuccessfulTime"),
            "active": len(st.get("active") or []), "runs": runs}
    finished = [r for r in runs if r["state"] != "Running"]
    if info["suspended"]:
        return "suspended", "suspended", info
    if finished and finished[0]["state"] == "Failed":
        why = finished[0]["reason"]
        return "degraded", f"last run failed ({why})" if why else "last run failed", info
    # No cron parser: estimate the period from the gaps between recent runs; overdue past twice that, plus slack
    starts = sorted(t for t in (_ts(j["metadata"].get("creationTimestamp")) for j in jobs) if t)
    gaps = sorted((b - a).total_seconds() for a, b in zip(starts, starts[1:]))
    last_ok = _ts(info["last_success"])
    if gaps and last_ok and (now - last_ok).total_seconds() > 2 * gaps[len(gaps) // 2] + 300:
        return "degraded", f"no successful run in {int((now - last_ok).total_seconds() // 3600)}h", info
    return "healthy", f"last run {finished[0]['state'].lower()}" if finished else "not run yet", info


def build(cluster, objs, pods, metrics, argo_apps=None):
    """Raw API lists -> [workload]. Kept separate from fetching so it can be tested on fixtures.
    argo_apps: names of the cluster's Argo CD Applications, to confirm label-based tracking."""
    usage, cusage = {}, {}
    for m in metrics:
        for c in m.get("containers", []):
            cusage[(m["metadata"]["namespace"], m["metadata"]["name"], c.get("name"))] = (qty(c["usage"].get("cpu")), qty(c["usage"].get("memory")))
        key = (m["metadata"]["namespace"], m["metadata"]["name"])
        usage[key] = {"cpu": sum(qty(c["usage"].get("cpu")) for c in m.get("containers", [])),
                      "memory": sum(qty(c["usage"].get("memory")) for c in m.get("containers", []))}
    by_owner = {}
    for p in pods:
        o = owner(p)
        if o:
            by_owner.setdefault((p["metadata"]["namespace"], *o), []).append(pod_summary(p, usage))
    # A CronJob's Jobs are its runs, not workloads of their own: fold their pods into the CronJob
    cron_of = {(o["metadata"]["namespace"], o["metadata"]["name"]): ref["name"] for k, o in objs if k == "Job"
               for ref in o["metadata"].get("ownerReferences") or [] if ref["kind"] == "CronJob"}
    jobs_of = {}
    for (ns, job), cron in cron_of.items():
        jobs_of.setdefault((ns, cron), []).append(next(o for k, o in objs if k == "Job" and (o["metadata"]["namespace"], o["metadata"]["name"]) == (ns, job)))
        by_owner.setdefault((ns, "CronJob", cron), []).extend(by_owner.pop((ns, "Job", job), []))
    out = []
    for kind, obj in objs:
        md, spec, st = obj["metadata"], obj.get("spec") or {}, obj.get("status") or {}
        if kind == "Job" and (md["namespace"], md["name"]) in cron_of:
            continue
        wpods = by_owner.get((md["namespace"], kind, md["name"]), [])
        batch, reason = None, None
        if kind in BATCH:
            tmpl_owner = ((spec.get("jobTemplate") or {}).get("spec") or {}) if kind == "CronJob" else spec
            health_, reason, batch = batch_info(kind, obj, jobs_of.get((md["namespace"], md["name"]), []))
            running = [p for p in wpods if p["status"] in ("Running", "Pending", "ContainerCreating")]
            desired, ready, replicas = len(running), len(running), len(running)  # batch pods only cost while they run
        else:
            tmpl_owner = spec
            if kind == "DaemonSet":
                desired, ready = st.get("desiredNumberScheduled", 0), st.get("numberReady", 0)
            else:
                desired, ready = spec.get("replicas", 1), st.get("readyReplicas", 0)
            health_, replicas = health(desired, ready, wpods), max(desired, len(wpods))
        tmpl = (tmpl_owner.get("template") or {}).get("spec") or {}
        per_pod = requests_limits(tmpl)
        labels = md.get("labels") or {}
        out.append({
            "cluster": cluster, "namespace": md["namespace"], "kind": kind, "name": md["name"],
            "desired": desired, "ready": ready, "health": health_, "health_reason": reason, "batch": batch,
            "images": [c["image"] for c in tmpl.get("containers", [])],
            "containers": [container_info(c, [cusage[k] for p in wpods if (k := (md["namespace"], p["name"], c["name"])) in cusage])
                           for c in tmpl.get("containers", [])],
            "age": age_seconds(md.get("creationTimestamp")),
            "labels": labels,
            "annotations": {k: v for k, v in (md.get("annotations") or {}).items() if k.startswith(slo.PREFIX)},
            "apm": slo.service(md, tmpl_owner.get("template") or {}),
            "argo_app": argo_app(md, argo_apps),
            "restarts": sum(p["restarts"] for p in wpods),
            "cpu": sum(p["cpu"] for p in wpods), "memory": sum(p["memory"] for p in wpods),
            **{k: v * replicas for k, v in per_pod.items()},
            "has_metrics": any(p["has_metrics"] for p in wpods),
            "conditions": [{"type": c["type"], "status": c["status"], "message": c.get("message", "")}
                           for c in st.get("conditions") or []],
            "pods": sorted(wpods, key=lambda p: p["name"]),
        })
    return out


def container_info(c, samples):
    """Name, image, what's set (raw), effective request (a limit alone is the request) and peak usage across pods."""
    res = c.get("resources") or {}
    req, lim = res.get("requests") or {}, res.get("limits") or {}
    num = lambda v: qty(v) if v not in (None, "") else None
    return {"name": c["name"], "image": c["image"], "set": {"requests": req, "limits": lim},
            "cpu_request": num(req.get("cpu") or lim.get("cpu")), "cpu_limit": num(lim.get("cpu")),
            "mem_request": num(req.get("memory") or lim.get("memory")), "mem_limit": num(lim.get("memory")),
            "cpu_used": max((s[0] for s in samples), default=None), "mem_used": max((s[1] for s in samples), default=None)}


def argo_app(metadata, argo_apps=None):
    """The Argo CD Application managing this object: annotation tracking (`app:group/kind:ns/name`) or label tracking.
    Every Helm release also sets `app.kubernetes.io/instance`, so the label only counts if an Application has that name."""
    tid = (metadata.get("annotations") or {}).get("argocd.argoproj.io/tracking-id", "")
    if ":" in tid:
        return tid.split(":", 1)[0]
    name = (metadata.get("labels") or {}).get("app.kubernetes.io/instance")
    return name if argo_apps is not None and name in argo_apps else None


def workloads(cluster):
    def fetch():
        objs = [(kind, o) for kind, path in KINDS.items() for o in items(cluster, path)]
        apps = {a["metadata"]["name"] for a in items(cluster, "/apis/argoproj.io/v1alpha1/applications")}
        return build(cluster, objs, items(cluster, "/api/v1/pods"), items(cluster, "/apis/metrics.k8s.io/v1beta1/pods"), apps)
    return cached(("workloads", cluster), CACHE_SECONDS, fetch)


def find(cluster, namespace, kind, name):
    return next((w for w in workloads(cluster) if (w["namespace"], w["kind"], w["name"]) == (namespace, kind, name)), None)


def events(cluster, namespace, name):
    """Recent events for the workload and its pods/ReplicaSets (matched by name prefix), newest first."""
    evs = [e for e in items(cluster, f"/api/v1/namespaces/{namespace}/events")
           if (e.get("involvedObject") or {}).get("name", "").startswith(name)]
    out = [{"type": e.get("type"), "reason": e.get("reason"), "message": e.get("message"),
            "object": f"{e['involvedObject'].get('kind')}/{e['involvedObject'].get('name')}",
            "count": e.get("count") or 1,
            "last": e.get("lastTimestamp") or e.get("eventTime") or e["metadata"].get("creationTimestamp")} for e in evs]
    return sorted(out, key=lambda e: e["last"] or "", reverse=True)[:50]
