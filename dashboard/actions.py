"""Changes the dashboard can make, k9s-style. Off unless ACTIONS_ENABLED=true, and only for users auth.can_write allows.

Each action takes (cluster, namespace, name, user, **params) and returns a message, or raises Refused with why not."""
import os
import re
from datetime import datetime, timezone

from dashboard import argocd, auth, builds, gitops, gpu, kube, pipelines, resources, vulns, workloads

ENABLED = os.environ.get("ACTIONS_ENABLED", "").lower() in ("1", "true", "yes")
# Clusters whose actions need the object's name typed to confirm, not just a click
PROD = re.compile(os.environ.get("PROD_CONTEXT_PATTERN", r"prod"), re.I)
MAX_REPLICAS = int(os.environ.get("MAX_REPLICAS", "100"))
MAX_CPU = workloads.qty(os.environ.get("MAX_CPU", "16"))         # per container, for set-resources
MAX_MEMORY = workloads.qty(os.environ.get("MAX_MEMORY", "64Gi"))
CREATE = os.environ.get("CREATE_WORKLOADS_ENABLED", "").lower() in ("1", "true", "yes")
MAX_GPUS = int(os.environ.get("MAX_GPUS", "8"))  # per created workload, all replicas together
MAX_JOB_HOURS = int(os.environ.get("MAX_JOB_HOURS", "72"))
# Registries images may come from (prefixes: ghcr.io/acme, registry.internal:5000). Empty: any (#112)
ALLOWED_REGISTRIES = [r.strip().rstrip("/") for r in os.environ.get("ALLOWED_IMAGE_REGISTRIES", "").split(",") if r.strip()]
PLURAL = {"Deployment": "deployments", "StatefulSet": "statefulsets", "DaemonSet": "daemonsets"}


class Refused(Exception):
    pass


def needs_typed_name(cluster):
    return bool(PROD.search(cluster or ""))


def _workload(kind, kinds):
    if kind not in kinds:
        raise Refused(f"{kind} can't do that; only {', '.join(kinds)}")
    return PLURAL[kind]


def restart(cluster, namespace, name, user, kind=None, **_):
    """kubectl rollout restart: bump a pod-template annotation so the controller replaces every pod."""
    plural = _workload(kind, ("Deployment", "StatefulSet", "DaemonSet"))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    kube.write(cluster, "PATCH", f"/apis/apps/v1/namespaces/{namespace}/{plural}/{name}",
               {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": now}}}}}, "strategic")
    return f"Restarting {kind} {namespace}/{name}"


def scale(cluster, namespace, name, user, kind=None, replicas=None, **_):
    plural = _workload(kind, ("Deployment", "StatefulSet"))
    if not isinstance(replicas, int) or isinstance(replicas, bool) or not 0 <= replicas <= MAX_REPLICAS:
        raise Refused(f"Replicas must be a whole number from 0 to {MAX_REPLICAS} (MAX_REPLICAS)")
    kube.write(cluster, "PATCH", f"/apis/apps/v1/namespaces/{namespace}/{plural}/{name}/scale", {"spec": {"replicas": replicas}})
    h = resources.hpa_for(cluster, namespace, kind, name)
    return f"Scaled {kind} {namespace}/{name} to {replicas}" + (
        f". HPA {h['name']} manages replicas ({h['min']}–{h['max']}) and will change this back; change the autoscaler instead" if h else "")


def delete_pod(cluster, namespace, name, user, **_):
    kube.write(cluster, "DELETE", f"/api/v1/namespaces/{namespace}/pods/{name}")
    return f"Deleted pod {namespace}/{name}; its controller will replace it"


def _app(cluster, namespace, name):
    app = next((a for a in pipelines.apps(cluster) if (a["namespace"], a["name"]) == (namespace, name)), None)
    if not app:
        raise Refused(f"No Argo CD application {namespace}/{name}")
    if (app["operation"] or {}).get("phase") == "Running":
        raise Refused("A sync is already running for this application")
    return app


def _window(cluster, app):
    """Refuse a sync or rollback that the app's sync windows forbid now (#110). Patching the Application directly
    would get past them: Argo CD checks windows in its API, not on the operation field."""
    if kube.DEMO:
        return
    name = app["name"]
    if argocd.api_configured(cluster):  # Argo CD decides: allow and deny windows, manualSync, time zones
        try:
            w = argocd.sync_windows(cluster, app)
        except Exception as e:
            raise Refused(f"Couldn't ask Argo CD whether a sync window allows syncing {name}: {type(e).__name__}: {e}"[:300])
        if w.get("canSync") is False:
            active = "; ".join(f"{x.get('kind')} {x.get('schedule')} for {x.get('duration')}" for x in w.get("activeWindows") or [])
            raise Refused(f"A sync window doesn't allow syncing {name} now" + (f" ({active})" if active else " (no allow window is open)") + ".")
        return
    project, proj = app.get("project") or "default", {}
    for ns in dict.fromkeys((app["namespace"], "argocd")):  # projects live in Argo CD's namespace
        try:
            proj = kube.get(cluster, f"/apis/argoproj.io/v1alpha1/namespaces/{ns}/appprojects/{project}")
        except kube.ApiError as e:
            raise Refused(f"Couldn't read Argo CD project {project} to check its sync windows ({e.status}).")
        if proj:
            break
    if (proj.get("spec") or {}).get("syncWindows"):
        raise Refused(f"Project {project} has sync windows, which only Argo CD can evaluate: set ARGOCD_URL and ARGOCD_TOKEN "
                      f"so the dashboard can ask it, or sync {name} in Argo CD.")


def _operate(cluster, app, user, revision, prune=False):
    """Start a sync by setting the Application's operation field, as the Argo CD API does."""
    _window(cluster, app)
    kube.write(cluster, "PATCH", f"/apis/argoproj.io/v1alpha1/namespaces/{app['namespace']}/applications/{app['name']}",
               {"operation": {"initiatedBy": {"username": user or "sre-dashboard"},
                              "sync": {"revision": revision, **({"prune": True} if prune else {})}}})


def argo_sync(cluster, namespace, name, user, prune=False, **_):
    app = _app(cluster, namespace, name)
    _operate(cluster, app, user, app["target_revision"], prune is True)
    return f"Syncing {name} to {app['target_revision']}" + (", deleting what's no longer in Git" if prune is True else "")


def argo_refresh(cluster, namespace, name, user, hard=False, **_):
    """Compare with Git now instead of at the next poll; hard also regenerates the manifests (Argo CD's Hard refresh)."""
    if not any((a["namespace"], a["name"]) == (namespace, name) for a in pipelines.apps(cluster)):
        raise Refused(f"No Argo CD application {namespace}/{name}")
    kube.write(cluster, "PATCH", f"/apis/argoproj.io/v1alpha1/namespaces/{namespace}/applications/{name}",
               {"metadata": {"annotations": {"argocd.argoproj.io/refresh": "hard" if hard is True else "normal"}}})
    return f"{'Hard r' if hard is True else 'R'}efreshing {name}: Argo CD compares it with Git now"


def app_out_of_scope(ident, permission, cluster, namespace, name):
    """Why this user may not sync, roll back or refresh an Argo CD app -> a reason, or None (#110). A sync changes
    everything the app manages, so a namespace-scoped user needs every namespace it touches: its destination and each
    managed object's. Cluster-scoped objects and other clusters need someone who may act everywhere."""
    sc = auth.scope(ident, permission)
    if sc is None:
        return None
    app = next((a for a in pipelines.apps(cluster) if (a["namespace"], a["name"]) == (namespace, name)), None)
    if not app:  # decided in argocd's namespace: not yours unless that is
        return None if auth.allows(sc, cluster, namespace) else f"You may not do that in {cluster}/{namespace}."
    if app["remote"]:
        return f"{name} deploys to another cluster: only someone who may act everywhere can sync it."
    touched = {app["destination"] or "", *(r["namespace"] for r in app["resources"])}
    if "" in touched:
        return f"{name} manages cluster-scoped objects: only someone who may act everywhere can sync it."
    if outside := sorted(n for n in touched if not auth.allows(sc, cluster, n)):
        return f"{name} also manages objects in {', '.join(f'{cluster}/{n}' for n in outside)}, where you may not act."
    return None


def argo_rollback(cluster, namespace, name, user, history_id=None, **_):
    app = _app(cluster, namespace, name)
    if app["auto_sync"]:
        raise Refused(f"{name} has auto-sync on, so Argo CD would sync it straight back to {app['target_revision']}. "
                      "Revert the change in Git, or turn off auto-sync first.")
    entry = next((h for h in app["history"] if h["id"] == history_id), None)
    if not entry:
        raise Refused(f"No history entry {history_id} for {name}")
    if entry["revision"] == app["revision"]:
        raise Refused(f"{entry['revision'][:7]} is already deployed")
    _operate(cluster, app, user, entry["revision"])
    return f"Rolling {name} back to {entry['revision'][:7]}"


# registry/name[:tag][@sha256:digest]; no spaces, shell or YAML characters
IMAGE = re.compile(r"^[a-z0-9]([a-z0-9._/:-]*[a-z0-9])?(:[\w][\w.-]{0,127})?(@sha256:[a-f0-9]{64})?$", re.I)


def full_name(image):
    """nginx:1.27 -> docker.io/library/nginx:1.27, acme/app -> docker.io/acme/app; others as they are."""
    first = image.split("/", 1)[0]
    if "/" in image and ("." in first or ":" in first or first == "localhost"):
        return image
    return f"docker.io/{image if '/' in image else 'library/' + image}"


def _image(image):
    if not isinstance(image, str) or not IMAGE.match(image) or len(image) > 255:
        raise Refused("Give an image like nginx:1.27-alpine or ghcr.io/acme/app:1.4.2")
    allowed = [*ALLOWED_REGISTRIES, *([builds.PULL] if ALLOWED_REGISTRIES and builds.PULL else [])]  # builds always pass
    if allowed and not any(full_name(image).startswith(full_name(r) + "/") or image.startswith(r + "/") for r in allowed):
        raise Refused(f"Images here come from {', '.join(ALLOWED_REGISTRIES)} only (ALLOWED_IMAGE_REGISTRIES)")


def _container(w, name):
    cs = w["containers"]
    c = next((c for c in cs if c["name"] == name), None) if name else (cs[0] if len(cs) == 1 else None)
    if not c:
        raise Refused(f"Say which container: {', '.join(x['name'] for x in cs)}")
    return c


def cve_summary(cluster, namespace, kind, name):
    """Critical/high counts and IDs Trivy reports for a workload's current images."""
    reports = vulns.reports(cluster).get((namespace, kind, name), [])
    ids = sorted({v["vulnerabilityID"] for r in reports for v in r.get("vulnerabilities", []) if v.get("severity") in ("CRITICAL", "HIGH")})
    return {**vulns.summary(reports)["counts"], "ids": ids} if reports else None


def gitops_pr(cluster, namespace, name, user, kind=None, image=None, container=None, **_):
    """Open a pull request in the Argo CD app's Git repo that changes this workload's image (gitops.py)."""
    _workload(kind, ("Deployment", "StatefulSet", "DaemonSet"))
    _image(image)
    w = workloads.find(cluster, namespace, kind, name)
    if not w:
        raise Refused(f"No {kind} {namespace}/{name}")
    c = _container(w, container)
    app = next((a for a in pipelines.apps(cluster) if a["name"] == w["argo_app"]), None) if w["argo_app"] else None
    if not app:
        raise Refused(f"No Argo CD app manages {name}, so there's no Git repo to change: use Update image instead")
    if c["image"] == image:
        raise Refused(f"{c['name']} already runs {image}")
    try:
        pr = gitops.open_pr(app, {**w, "cluster": cluster}, c["name"], c["image"], image, user, cve_summary(cluster, namespace, kind, name))
    except gitops.Problem as e:
        raise Refused(str(e))
    return f"Opened {pr['url']} ({pr['repo']}, {pr['file']}): {c['image']} → {image}. Argo CD deploys it once it's merged"


def _not_auto_synced(cluster, w, consequence):
    app = next((a for a in pipelines.apps(cluster) if a["name"] == w["argo_app"]), None) if w["argo_app"] else None
    if app and app["auto_sync"]:
        raise Refused(f"Argo CD app {app['name']} has auto-sync on and would {consequence}.")


CPU_QTY = re.compile(r"^(\d+(\.\d+)?|\.\d+)m?$")
MEM_QTY = re.compile(r"^(\d+(\.\d+)?|\.\d+)(Ki|Mi|Gi|Ti|K|M|G|T)?$")
FIELDS = {"cpu_request": ("requests", "cpu", CPU_QTY), "cpu_limit": ("limits", "cpu", CPU_QTY),
          "mem_request": ("requests", "memory", MEM_QTY), "mem_limit": ("limits", "memory", MEM_QTY)}


def set_resources(cluster, namespace, name, user, kind=None, container=None, **values):
    """Set or remove one container's requests and limits. A field left out stays; "" removes it."""
    plural = _workload(kind, ("Deployment", "StatefulSet", "DaemonSet"))
    w = workloads.find(cluster, namespace, kind, name)
    if not w:
        raise Refused(f"No {kind} {namespace}/{name}")
    c = _container(w, container)
    given = {k: values[k] for k in FIELDS if values.get(k) is not None}
    if not given:
        raise Refused("Nothing to change: give a CPU or memory request or limit")
    for k, v in given.items():
        if not isinstance(v, str) or (v and not FIELDS[k][2].match(v)):
            raise Refused(f"{k.replace('_', ' ')} {v!r} isn't a Kubernetes quantity (e.g. {'250m or 1.5' if 'cpu' in k else '256Mi or 2Gi'})")
    _not_auto_synced(cluster, w, "put the old values straight back. Change them in Git instead")
    after = {k: (given[k] if k in given else c["set"][sec].get(res)) or None for k, (sec, res, _) in FIELDS.items()}
    for res, top in (("cpu", MAX_CPU), ("mem", MAX_MEMORY)):
        req, lim = after[f"{res}_request"], after[f"{res}_limit"]
        rq, lm = workloads.qty(req) if req else None, workloads.qty(lim) if lim else None
        label = "CPU" if res == "cpu" else "memory"
        if (rq is not None and rq <= 0) or (lm is not None and lm <= 0):
            raise Refused(f"{label} must be more than 0")
        if max(rq or 0, lm or 0) > top:
            raise Refused(f"{label} above the per-container ceiling ({'MAX_CPU' if res == 'cpu' else 'MAX_MEMORY'})")
        if rq is not None and lm is not None and lm < rq:
            raise Refused(f"{label} limit ({lim}) is below the request ({req})")
    patch = {}
    for k, v in given.items():
        sec, res, _ = FIELDS[k]
        patch.setdefault(sec, {})[res] = v or None  # null removes it in a strategic merge patch
    kube.write(cluster, "PATCH", f"/apis/apps/v1/namespaces/{namespace}/{plural}/{name}",
               {"spec": {"template": {"spec": {"containers": [{"name": c["name"], "resources": patch}]}}}}, "strategic")
    changes = ", ".join(f"{FIELDS[k][1]} {FIELDS[k][0][:-1]} {c['set'][FIELDS[k][0]].get(FIELDS[k][1]) or 'none'} → {v or 'none'}"
                        for k, v in given.items())
    return f"Resizing {c['name']} in {kind} {namespace}/{name}: {changes}"


def _hpa_on_resources(cluster, namespace, kind, name):
    """An HPA scaling this workload on CPU or memory utilization (fights a VPA that changes those requests)."""
    h = resources.hpa_for(cluster, namespace, kind, name)
    return h["name"] if h and any(m["type"] in ("Resource", "ContainerResource") for m in h["metrics"]) else None


def _whole(v, lo, hi, label):
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise Refused(f"{label} must be a whole number from {lo} to {hi}")
    return v


def autoscale(cluster, namespace, name, user, kind=None, min_replicas=None, max_replicas=None, cpu_percent=None, memory_percent=None, **_):
    """Create or update the workload's HorizontalPodAutoscaler (autoscaling/v2) on CPU and/or memory utilization."""
    _workload(kind, ("Deployment", "StatefulSet"))
    mn = _whole(min_replicas, 1, MAX_REPLICAS, "Minimum replicas")
    mx = _whole(max_replicas, mn, MAX_REPLICAS, f"Maximum replicas (MAX_REPLICAS {MAX_REPLICAS})")
    targets = {r: _whole(v, 10, 500, f"{r.upper() if r == 'cpu' else r.title()} target %") for r, v in (("cpu", cpu_percent), ("memory", memory_percent)) if v is not None}
    if not targets:
        raise Refused("Give a CPU and/or memory target utilization (percent of the request)")
    w = workloads.find(cluster, namespace, kind, name)
    if not w:
        raise Refused(f"No {kind} {namespace}/{name}")
    for r in targets:  # utilization is usage / request: every container needs the request
        if missing := [c["name"] for c in w["containers"] if c[f"{'cpu' if r == 'cpu' else 'mem'}_request"] is None]:
            raise Refused(f"Container {', '.join(missing)} has no {r} request, so {r} utilization can't be measured. Resize it first")
    v = resources.vpa_for(cluster, namespace, kind, name)
    if v and v["mode"] in ("Auto", "Recreate"):
        raise Refused(f"VPA {v['name']} in {v['mode']} mode changes the requests this HPA measures against; they'd fight. Set the VPA to Off or Initial first")
    spec = {"minReplicas": mn, "maxReplicas": mx, "metrics": [
        {"type": "Resource", "resource": {"name": r, "target": {"type": "Utilization", "averageUtilization": t}}} for r, t in targets.items()]}
    h = resources.hpa_for(cluster, namespace, kind, name)
    base = f"{resources.HPA_API}/namespaces/{namespace}/horizontalpodautoscalers"
    if h:
        kube.write(cluster, "PATCH", f"{base}/{h['name']}", {"spec": spec})  # merge patch: the metrics list is replaced
        msg = f"HPA {h['name']} now scales {name} between {mn} and {mx}"
    else:
        kube.write(cluster, "POST", base, {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler",
                                           "metadata": {"name": name, "namespace": namespace, "labels": {"app.kubernetes.io/managed-by": "sre-dashboard"}},
                                           "spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": kind, "name": name}, **spec}})
        msg = f"Created HPA {name}: {mn}–{mx} replicas"
    msg += " on " + " and ".join(f"{r} {t}%" for r, t in targets.items())
    if w.get("argo_app"):
        msg += (f". Argo CD app {w['argo_app']} also sets replicas: remove spec.replicas from Git (or add an ignoreDifferences "
                "for /spec/replicas) so a sync doesn't fight the autoscaler")
    return msg


def autoscale_off(cluster, namespace, name, user, kind=None, **_):
    _workload(kind, ("Deployment", "StatefulSet"))
    h = resources.hpa_for(cluster, namespace, kind, name)
    if not h:
        raise Refused(f"{name} has no HPA")
    kube.write(cluster, "DELETE", f"{resources.HPA_API}/namespaces/{namespace}/horizontalpodautoscalers/{h['name']}")
    return f"Removed HPA {h['name']}; {name} stays at {h['current'] if h['current'] is not None else 'its current'} replicas"


def vpa(cluster, namespace, name, user, kind=None, mode=None, min_allowed=None, max_allowed=None, **_):
    """Create or update the workload's VerticalPodAutoscaler (mode Off/Initial/Recreate/Auto), or remove it."""
    _workload(kind, ("Deployment", "StatefulSet", "DaemonSet"))
    if not resources.vpa_supported(cluster):
        raise Refused(f"VPA isn't installed in {cluster} (no autoscaling.k8s.io API). Set requests and limits directly instead")
    if mode not in (*resources.MODES, "remove"):
        raise Refused(f"mode is one of {', '.join(resources.MODES)}, or remove")
    if not workloads.find(cluster, namespace, kind, name):
        raise Refused(f"No {kind} {namespace}/{name}")
    v = resources.vpa_for(cluster, namespace, kind, name)
    base = f"{resources.VPA_API}/namespaces/{namespace}/verticalpodautoscalers"
    if mode == "remove":
        if not v:
            raise Refused(f"{name} has no VPA")
        kube.write(cluster, "DELETE", f"{base}/{v['name']}")
        return f"Removed VPA {v['name']}; requests stay as they are now"
    if mode in ("Auto", "Recreate") and (hpa := _hpa_on_resources(cluster, namespace, kind, name)):
        raise Refused(f"HPA {hpa} scales {name} on CPU/memory; a VPA in {mode} mode changing those requests would fight it. Use Off or Initial")
    policy = {}
    for key, val in (("minAllowed", min_allowed), ("maxAllowed", max_allowed)):
        if val:
            if not isinstance(val, dict) or set(val) - {"cpu", "memory"} or not all(
                    isinstance(q, str) and (CPU_QTY if r == "cpu" else MEM_QTY).match(q) for r, q in val.items()):
                raise Refused(f"{key} is {{cpu, memory}} quantities, e.g. {{\"cpu\": \"100m\", \"memory\": \"128Mi\"}}")
            policy[key] = val
    spec = {"updatePolicy": {"updateMode": mode}, **({"resourcePolicy": {"containerPolicies": [{"containerName": "*", **policy}]}} if policy else {})}
    if v:
        kube.write(cluster, "PATCH", f"{base}/{v['name']}", {"spec": spec})
        return f"VPA {v['name']} now in {mode} mode" + (" (recommends only; nothing restarts)" if mode == "Off" else "")
    kube.write(cluster, "POST", base, {"apiVersion": "autoscaling.k8s.io/v1", "kind": "VerticalPodAutoscaler",
                                       "metadata": {"name": name, "namespace": namespace, "labels": {"app.kubernetes.io/managed-by": "sre-dashboard"}},
                                       "spec": {"targetRef": {"apiVersion": "apps/v1", "kind": kind, "name": name}, **spec}})
    return f"Created VPA {name} in {mode} mode" + (": it recommends only; recommendations appear after a few minutes of data" if mode == "Off" else "")


def set_image(cluster, namespace, name, user, kind=None, image=None, container=None, run_as_non_root=False, run_as_user=None, **_):
    """kubectl set image (one container), optionally requiring non-root. Refused where Argo CD would revert it."""
    plural = _workload(kind, ("Deployment", "StatefulSet", "DaemonSet"))
    _image(image)
    w = workloads.find(cluster, namespace, kind, name)
    if not w:
        raise Refused(f"No {kind} {namespace}/{name}")
    c = _container(w, container)
    _not_auto_synced(cluster, w, f"put {c['image']} straight back. Change the image in Git instead (open a fix pull request)")
    if c["image"] == image and not run_as_non_root:
        raise Refused(f"{c['name']} already runs {image}")
    patch = {"name": c["name"], "image": image}
    if run_as_non_root:
        if run_as_user is not None and (not isinstance(run_as_user, int) or isinstance(run_as_user, bool) or run_as_user < 1):
            raise Refused("run_as_user must be a non-zero user id")
        patch["securityContext"] = {"runAsNonRoot": True, **({"runAsUser": run_as_user} if run_as_user else {})}
    kube.write(cluster, "PATCH", f"/apis/apps/v1/namespaces/{namespace}/{plural}/{name}",
               {"spec": {"template": {"spec": {"containers": [patch]}}}}, "strategic")
    return f"Updating {c['name']} in {kind} {namespace}/{name} from {c['image']} to {image}" + (" (as non-root)" if run_as_non_root else "")


def create_workload(cluster, namespace, name, user, kind=None, image=None, replicas=1, cpu=None, memory=None, gpus=0,
                    gpu_model=None, command=None, max_hours=24, repo=None, ref="main", dockerfile=None, **_):
    """Create a Deployment or Job from an image, or from a Git repo (builds.py: its unit tests must exist and pass
    before there's an image). Requests equal limits; GPUs are optional: a GPU workload gets the GPU taint's
    toleration and, if a model is picked, a node selector for it. A Job stops after max_hours and is cleaned up an
    hour after it finishes, so a forgotten run can't hold a GPU for days."""
    if not CREATE:
        raise Refused("Creating workloads is turned off (CREATE_WORKLOADS_ENABLED)")
    if kind not in ("Deployment", "Job"):
        raise Refused("Create a Deployment (a service that keeps running) or a Job (runs to completion)")
    if len(name) > 52:
        raise Refused("Keep the name to 52 characters or fewer")
    build_id = None
    if repo is not None:
        if not builds.enabled():
            raise Refused("Building from Git is off: set BUILD_REGISTRY to the registry builds push to")
        try:
            pre = builds.preflight(repo, ref, dockerfile)
        except builds.Problem as e:
            raise Refused(str(e))
        if not pre["ok"]:
            raise Refused(f"{repo} can't be built here: " + "; ".join(f"{c['name']}: {c['detail']}" for c in pre["checks"] if not c["ok"]))
        build_id = builds.stamp()
        image = builds.image_for(namespace, name, build_id)
    _image(image)
    replicas = _whole(replicas, 1, MAX_REPLICAS, "Replicas") if kind == "Deployment" else 1
    gpus = _whole(gpus, 0, MAX_GPUS, f"GPUs per pod (MAX_GPUS {MAX_GPUS})")
    if gpus * replicas > MAX_GPUS:
        raise Refused(f"{gpus * replicas} GPUs in all is more than MAX_GPUS ({MAX_GPUS})")
    for v, rx, top, label in ((cpu, CPU_QTY, MAX_CPU, "CPU"), (memory, MEM_QTY, MAX_MEMORY, "Memory")):
        if not isinstance(v, str) or not rx.match(v) or not 0 < workloads.qty(v) <= top:
            raise Refused(f"{label} must be a quantity above 0 and within {'MAX_CPU' if label == 'CPU' else 'MAX_MEMORY'} (e.g. {'4 or 500m' if label == 'CPU' else '16Gi'})")
    if command is not None and (not isinstance(command, list) or len(command) > 50
                                or not all(isinstance(a, str) and len(a) <= 2000 for a in command)):
        raise Refused("command is a list of up to 50 strings")
    nodes = gpu.for_cluster(cluster, workloads.workloads(cluster))["nodes"]
    if gpu_model:
        if not gpus:
            raise Refused("A GPU model without GPUs: set GPUs per pod")
        if gpu_model not in {n["model"] for n in nodes}:
            raise Refused(f"No node in {cluster} has {gpu_model} GPUs")
    hours = _whole(max_hours, 1, MAX_JOB_HOURS, f"Max run time in hours (MAX_JOB_HOURS {MAX_JOB_HOURS})") if kind == "Job" else None
    labels = {"app.kubernetes.io/name": name, "app.kubernetes.io/managed-by": "sre-dashboard"}
    container = {"name": name, "image": image, **({"command": command} if command else {}),
                 "resources": {"requests": {"cpu": cpu, "memory": memory}, "limits": {"cpu": cpu, "memory": memory, **({"nvidia.com/gpu": str(gpus)} if gpus else {})}},
                 "securityContext": {"allowPrivilegeEscalation": False, "privileged": False}}
    pod = {"containers": [container], "automountServiceAccountToken": False,
           **({"tolerations": [{"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}]} if gpus else {}),
           **({"nodeSelector": {"nvidia.com/gpu.product": gpu_model}} if gpu_model else {}),
           **({"restartPolicy": "Never"} if kind == "Job" else {})}
    template = {"metadata": {"labels": labels}, "spec": pod}
    meta = {"name": name, "namespace": namespace, "labels": labels, "annotations": {"sre-dashboard/created-by": user or "unknown"}}
    if repo is not None:
        meta["annotations"]["sre-dashboard/built-from"] = f"{repo}@{ref}"
    if kind == "Deployment":
        body = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta,
                "spec": {"replicas": replicas, "selector": {"matchLabels": {"app.kubernetes.io/name": name}}, "template": template}}
    else:
        body = {"apiVersion": "batch/v1", "kind": "Job", "metadata": meta,
                "spec": {"backoffLimit": 2, "activeDeadlineSeconds": hours * 3600, "ttlSecondsAfterFinished": 3600, "template": template}}
    cost = gpus * replicas * gpu.price(gpu_model) * gpu.HOURS_PER_MONTH if gpus else 0  # no model picked: the default price
    what = f"{plural_(gpus * replicas, 'GPU')}, about ${cost:,.0f} a month while it runs" if gpus else "no GPUs"
    after = (f". It stops after {hours}h and is deleted an hour after it finishes" if hours else
             ". Scale it to 0 when you're done" + ("" if repo else ", or move it to your app's Git repo to keep it"))
    if repo is not None:
        b = builds.job(namespace, name, build_id, repo, ref, dockerfile, body, user)
        kube.write(cluster, "POST", f"/apis/batch/v1/namespaces/{namespace}/jobs", b)
        return (f"Building {repo}@{ref} as Job {namespace}/{b['metadata']['name']}: unit tests first, then the image. "
                f"{kind} {name} ({what}) is created when it succeeds{after}")
    kube.write(cluster, "POST", builds.PATHS[kind].format(namespace), body)
    return f"Created {kind} {namespace}/{name} ({what}){after}"


def plural_(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


# action -> (kind of object it acts on, function)
ACTIONS = {"restart": (None, restart), "scale": (None, scale), "delete-pod": ("Pod", delete_pod),
           "argo-sync": ("Application", argo_sync), "argo-rollback": ("Application", argo_rollback),
           "argo-refresh": ("Application", argo_refresh),
           "set-image": (None, set_image), "gitops-pr": (None, gitops_pr), "set-resources": (None, set_resources), "vpa": (None, vpa),
           "autoscale": (None, autoscale), "autoscale-off": (None, autoscale_off), "create-workload": (None, create_workload)}
PARAMS = ("replicas", "cpu", "memory", "gpus", "gpu_model", "command", "max_hours", "repo", "ref", "dockerfile", "history_id", "prune", "hard", "image", "container", "run_as_non_root", "run_as_user", *FIELDS, "mode", "min_allowed", "max_allowed",
          "min_replicas", "max_replicas", "cpu_percent", "memory_percent")


HARMLESS = {"argo-refresh"}  # changes nothing in the cluster: no typed name in prod


def check(ident, b, permission="actions", kind=None, typed=True):
    """Why this user can't act on b's cluster/namespace/name -> (result, HTTP status, message), or None if they can."""
    cluster, namespace, name = b.get("cluster"), b.get("namespace"), b.get("name")
    if not ENABLED:
        return "denied", 403, "Actions are turned off (ACTIONS_ENABLED)."
    if not auth.can(ident, permission):
        return "denied", 403, "You don't have permission to make changes." if permission == "actions" else f"You don't have the {permission} permission."
    if not all(isinstance(v, str) and v for v in (cluster, namespace, name)) or cluster not in kube.clusters():
        return "refused", 400, "cluster, namespace and name are required"
    if not (kube.NAME.match(namespace) and kube.NAME.match(name)):  # they go into API paths: no "/", "..", "?"
        return "refused", 400, "namespace and name must be Kubernetes names"
    if kind == "Application":
        if why := app_out_of_scope(ident, permission, cluster, namespace, name):
            return "denied", 403, why
    elif not auth.can(ident, permission, cluster, namespace):
        return "denied", 403, f"You may not do that in {cluster}/{namespace}."
    if typed and needs_typed_name(cluster) and b.get("confirm") != name:
        return "refused", 400, f"{cluster} looks like production: type the name ({name}) to confirm."
    return None


def perform(ident, action, b, **audit):
    """Check, run and audit one action -> ({"ok", "message"}, HTTP status). The endpoint and chat approvals share it.
    b: cluster, namespace, kind, name, replicas / history_id, confirm. audit: extra fields for the audit line."""
    kind = ACTIONS[action][0] or b.get("kind")
    cluster, namespace, name = b.get("cluster"), b.get("namespace"), b.get("name")
    extra = {k: b[k] for k in PARAMS if k in b}

    def done(result, status, message):
        auth.audit(ident, action, cluster, namespace, kind, name, result=result, message=message, **extra, **audit)
        return {"ok": result == "ok", "message": message}, status

    if no := check(ident, b, kind=kind, typed=action not in HARMLESS):
        return done(*no)
    try:
        message = ACTIONS[action][1](cluster, namespace, name, ident["user"], kind=kind, **extra)
    except Refused as e:
        return done("refused", 409, str(e))
    except kube.ApiError as e:  # e.g. 403 from RBAC without deploy/rbac-actions.yaml
        return done("error", e.status if 400 <= e.status < 500 else 502, str(e))
    except Exception as e:  # unreachable, timeout, NotFound, GitHub down: still audited, the change may have happened
        return done("error", 502, f"{type(e).__name__}: {e}"[:400])
    return done("ok", 200, message + (" (demo data: nothing was changed)" if kube.DEMO else ""))
