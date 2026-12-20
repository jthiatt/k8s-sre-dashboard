"""DEMO=1: a fake platform on three clusters, served as raw Kubernetes/GitHub/Splunk-shaped JSON so every parser
runs exactly as it does live. Seeded, so it's the same on every run (timestamps are relative to now).

Scenarios baked in: checkout is crash-looping (OOMKilled) in prod-us-east-1, notifications is stuck in
ImagePullBackOff in prod-eu-west-1 after a failed CI run was deployed anyway, search is heavily over-provisioned."""
import json
import hashlib
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache

CLUSTERS = ["prod-us-east-1", "prod-eu-west-1", "staging"]
NODES = {"prod-us-east-1": 6, "prod-eu-west-1": 5, "staging": 3}

# (namespace, name, kind, prod replicas, cpu request, memory request Mi, stack)
CATALOG = [
    ("shop", "web-frontend", "Deployment", 4, "250m", 256, "node"),
    ("shop", "api-gateway", "Deployment", 3, "500m", 512, "go"),
    ("shop", "checkout", "Deployment", 3, "500m", 768, "java"),
    ("shop", "payments", "Deployment", 2, "1", 1024, "java"),
    ("shop", "catalog", "Deployment", 3, "250m", 512, "python"),
    ("shop", "search", "Deployment", 2, "2", 4096, "java"),
    ("shop", "notifications", "Deployment", 2, "100m", 128, "python-old"),
    ("shop", "auth", "Deployment", 2, "250m", 256, "go"),
    ("data", "postgres", "StatefulSet", 3, "2", 8192, "postgres"),
    ("data", "redis", "StatefulSet", 3, "500m", 2048, "redis"),
    ("data", "kafka", "StatefulSet", 3, "2", 6144, "java"),
    ("kube-system", "coredns", "Deployment", 2, "100m", 70, "coredns"),
    ("kube-system", "cilium", "DaemonSet", 0, "100m", 512, "cilium"),
    ("kube-system", "cilium-operator", "Deployment", 1, "100m", 128, "cilium"),
    ("argocd", "argocd-server", "Deployment", 2, "250m", 256, "argocd"),
    ("argocd", "argocd-repo-server", "Deployment", 2, "500m", 512, "argocd"),
    ("argocd", "argocd-application-controller", "StatefulSet", 1, "1", 2048, "argocd"),
    ("observability", "splunk-otel-collector-agent", "DaemonSet", 0, "200m", 500, "otel"),
    ("observability", "k8s-health-agent", "Deployment", 3, "50m", 64, "python"),
    ("ml", "llm-inference", "Deployment", 3, "4", 32768, "python"),
    ("ml", "embeddings", "Deployment", 2, "2", 8192, "python"),
    ("ml", "research-notebook", "StatefulSet", 1, "4", 65536, "python"),
]
# GPU workloads: (node type, GPUs per pod, 24h average utilization). The notebook sits idle, embeddings is underused.
GPU_WORKLOADS = {"llm-inference": ("a100", 1, 0.72), "embeddings": ("t4", 1, 0.23), "research-notebook": ("a100", 1, 0.02)}
# GPU nodes per cluster: (type, product label, count, GPUs each). prod-us-east-1 has a whole A100 node nobody uses.
GPU_NODES = {"prod-us-east-1": [("a100", "NVIDIA-A100-SXM4-80GB", 2, 4), ("t4", "Tesla-T4", 1, 4)],
             "prod-eu-west-1": [("a100", "NVIDIA-A100-SXM4-80GB", 1, 4), ("t4", "Tesla-T4", 1, 4)],
             "staging": [("a100", "NVIDIA-A100-SXM4-80GB", 1, 4), ("t4", "Tesla-T4", 1, 4)]}
GPU_MEM_MIB = {"a100": 81920, "t4": 15360}
GPU_PRICES = "A100=2.93,T4=0.53"  # COST_GPU_HOURLY_BY_MODEL for the demo
APP_NAMESPACES = {"shop", "data"}
# APM-instrumented services (#143): how each is instrumented, the team's SLO annotations, and what the last 28 days
# looked like: requests/min, error share, an incident (minutes down, days ago), and the share of slow minutes.
APM = {
    "web-frontend": {"env": True, "ann": {}, "rpm": 900, "err": 0.0008, "incident": None, "slow": 0.002},
    "api-gateway": {"env": True, "ann": {"slo.sre-dashboard/availability": "99.95", "slo.sre-dashboard/latency-threshold": "p99 250ms"},
                    "rpm": 2400, "err": 0.0004, "incident": None, "slow": 0.004},
    "checkout": {"env": True, "ann": {"slo.sre-dashboard/availability": "99.9", "slo.sre-dashboard/success-rate": "99.5",
                                      "slo.sre-dashboard/latency": "99", "slo.sre-dashboard/latency-threshold": "p99 800ms"},
                 "rpm": 300, "err": 0.002, "incident": (42, 3), "slow": 0.003},
    "payments": {"env": False, "ann": {"slo.sre-dashboard/success-rate": "99.9", "slo.sre-dashboard/latency-threshold": "p90 400ms"},
                 "rpm": 120, "err": 0.0006, "incident": None, "slow": 0.0085},
    "catalog": {"env": False, "ann": {"slo.sre-dashboard/latency": "nope"}, "rpm": 600, "err": 0.0001, "incident": None, "slow": 0.0005},
}
# workloads with a CPU limit, and how throttled they are: (now, peak) share of CFS periods, CPU-seconds lost per second
THROTTLED = {"api-gateway": (0.22, 0.38, 0.41), "notifications": (0.04, 0.12, 0.03), "k8s-health-agent": (0.09, 0.27, 0.02),
             "auth": (0.003, 0.01, 0.002)}
IMAGES = {
    "coredns": "registry.k8s.io/coredns/coredns:v1.11.1", "cilium": "quay.io/cilium/cilium:v1.15.3",
    "argocd": "quay.io/argoproj/argocd:v2.10.4", "otel": "quay.io/signalfx/splunk-otel-collector:0.96.0",
    "postgres": "ghcr.io/cloudnative-pg/postgresql:16.2", "redis": "docker.io/library/redis:7.2.4-alpine",
}

# (id, severity, package, installed, fixed, class, title, score)
VULNS = {
    "node": ("alpine", "3.18.4", [
        ("CVE-2024-37890", "HIGH", "ws", "8.11.0", "8.17.1", "lang-pkgs", "ws: denial of service when handling a request with many HTTP headers", 7.5),
        ("CVE-2024-4068", "HIGH", "braces", "3.0.2", "3.0.3", "lang-pkgs", "braces: fails to limit the number of characters it can handle", 7.5),
        ("CVE-2024-29041", "MEDIUM", "express", "4.18.2", "4.19.2", "lang-pkgs", "express: cause malformed URLs to be evaluated", 6.1),
        ("CVE-2023-5363", "HIGH", "libcrypto3", "3.1.3-r0", "3.1.4-r0", "os-pkgs", "openssl: incorrect cipher key and IV length processing", 7.5),
        ("CVE-2023-5678", "MEDIUM", "libssl3", "3.1.3-r0", "3.1.4-r1", "os-pkgs", "openssl: generating excessively long X9.42 DH keys may be slow", 5.3)]),
    "java": ("debian", "12.2", [
        ("CVE-2023-45853", "CRITICAL", "zlib1g", "1:1.2.13.dfsg-1", "", "os-pkgs", "zlib: integer overflow and heap overflow in minizip", 9.8),
        ("CVE-2023-4911", "HIGH", "libc6", "2.36-9+deb12u1", "2.36-9+deb12u3", "os-pkgs", "glibc: buffer overflow in ld.so leading to privilege escalation", 7.8),
        ("CVE-2024-22243", "HIGH", "org.springframework:spring-web", "6.0.13", "6.1.4, 6.0.17", "lang-pkgs", "spring-web: open redirect or SSRF via UriComponentsBuilder", 8.1),
        ("CVE-2023-6378", "HIGH", "ch.qos.logback:logback-classic", "1.4.11", "1.4.12", "lang-pkgs", "logback: serialization vulnerability in logback receiver", 7.5),
        ("CVE-2024-29025", "MEDIUM", "io.netty:netty-codec-http", "4.1.100.Final", "4.1.108.Final", "lang-pkgs", "netty: unbounded accumulation of HttpPostRequestDecoder data", 5.3),
        ("CVE-2023-50495", "MEDIUM", "libncursesw6", "6.4-4", "", "os-pkgs", "ncurses: segmentation fault via _nc_wrap_entry()", 6.5),
        ("CVE-2024-28182", "MEDIUM", "libnghttp2-14", "1.52.0-1", "1.52.0-1+deb12u1", "os-pkgs", "nghttp2: CONTINUATION frames DoS", 5.3)]),
    "python": ("debian", "12.4", [
        ("CVE-2024-26130", "HIGH", "cryptography", "41.0.7", "42.0.4", "lang-pkgs", "cryptography: NULL pointer dereference with pkcs12.serialize_key_and_certificates", 7.5),
        ("CVE-2024-35195", "MEDIUM", "requests", "2.31.0", "2.32.0", "lang-pkgs", "requests: subsequent requests to the same host ignore cert verification", 5.6),
        ("CVE-2024-37891", "MEDIUM", "urllib3", "2.0.7", "2.2.2", "lang-pkgs", "urllib3: proxy-authorization request header isn't stripped during cross-origin redirects", 4.4),
        ("CVE-2024-22195", "MEDIUM", "jinja2", "3.1.2", "3.1.3", "lang-pkgs", "jinja2: HTML attribute injection when passing user input as keys to xmlattr filter", 5.4),
        ("CVE-2023-45853", "CRITICAL", "zlib1g", "1:1.2.13.dfsg-1", "", "os-pkgs", "zlib: integer overflow and heap overflow in minizip", 9.8)]),
    "python-old": ("debian", "10.13", [
        ("CVE-2023-38545", "CRITICAL", "curl", "7.64.0-4+deb10u6", "7.64.0-4+deb10u7", "os-pkgs", "curl: heap based buffer overflow in the SOCKS5 proxy handshake", 9.8),
        ("CVE-2023-4911", "HIGH", "libc6", "2.28-10+deb10u2", "", "os-pkgs", "glibc: buffer overflow in ld.so leading to privilege escalation", 7.8),
        ("CVE-2024-26130", "HIGH", "cryptography", "39.0.0", "42.0.4", "lang-pkgs", "cryptography: NULL pointer dereference with pkcs12.serialize_key_and_certificates", 7.5),
        ("CVE-2023-0286", "HIGH", "openssl", "1.1.1n-0+deb10u4", "1.1.1n-0+deb10u5", "os-pkgs", "openssl: X.400 address type confusion in X.509 GeneralName", 7.4),
        ("CVE-2024-35195", "MEDIUM", "requests", "2.28.1", "2.32.0", "lang-pkgs", "requests: subsequent requests to the same host ignore cert verification", 5.6)]),
    "go": ("", "", [
        ("CVE-2024-24790", "CRITICAL", "stdlib", "v1.21.5", "1.21.11, 1.22.4", "lang-pkgs", "golang: net/netip: unexpected behavior from Is methods for IPv4-mapped IPv6 addresses", 9.8),
        ("CVE-2023-45288", "HIGH", "golang.org/x/net", "v0.19.0", "0.23.0", "lang-pkgs", "golang: net/http, x/net/http2: unlimited CONTINUATION frames causing DoS", 7.5),
        ("CVE-2023-44487", "HIGH", "google.golang.org/grpc", "v1.58.2", "1.58.3, 1.57.1", "lang-pkgs", "HTTP/2: multiple HTTP/2 enabled web servers are vulnerable to a DDoS attack (Rapid Reset)", 7.5)]),
    "postgres": ("debian", "12.5", [
        ("CVE-2024-0985", "HIGH", "postgresql-16", "16.1-1.pgdg120+1", "16.2-1.pgdg120+1", "os-pkgs", "postgresql: non-owner REFRESH MATERIALIZED VIEW CONCURRENTLY executes arbitrary SQL", 8.0),
        ("CVE-2023-50495", "MEDIUM", "libncursesw6", "6.4-4", "", "os-pkgs", "ncurses: segmentation fault via _nc_wrap_entry()", 6.5)]),
    "redis": ("alpine", "3.19.1", [("CVE-2024-2511", "LOW", "libssl3", "3.1.4-r5", "3.1.4-r6", "os-pkgs", "openssl: unbounded memory growth with session handling in TLSv1.3", 3.7)]),
    "coredns": ("", "", [("CVE-2023-45288", "HIGH", "golang.org/x/net", "v0.17.0", "0.23.0", "lang-pkgs", "golang: net/http, x/net/http2: unlimited CONTINUATION frames causing DoS", 7.5)]),
    "cilium": ("ubuntu", "22.04", [("CVE-2024-28182", "MEDIUM", "libnghttp2-14", "1.43.0-1build3", "1.43.0-1ubuntu0.2", "os-pkgs", "nghttp2: CONTINUATION frames DoS", 5.3)]),
    "argocd": ("ubuntu", "22.04", [
        ("CVE-2024-31989", "CRITICAL", "github.com/argoproj/argo-cd/v2", "v2.10.4", "2.10.10", "lang-pkgs", "argo-cd: use of unsecured Redis allows privilege escalation", 9.1),
        ("CVE-2023-45288", "HIGH", "golang.org/x/net", "v0.21.0", "0.23.0", "lang-pkgs", "golang: net/http, x/net/http2: unlimited CONTINUATION frames causing DoS", 7.5)]),
    "otel": ("", "", []),
}


def _rng(*key):
    return random.Random(hashlib.sha256("/".join(map(str, key)).encode()).digest())


def _sha(*key):
    return hashlib.sha1("/".join(map(str, key)).encode()).hexdigest()


def _ts(seconds_ago):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _image(cluster, name, stack):
    if stack in IMAGES:
        return IMAGES[stack]
    return f"ghcr.io/acme/{name}:{_sha('commit', name, _deployed_build(cluster, name))[:7]}"


def _deployed_build(cluster, name):
    """Which CI build (0 = newest) is running: staging runs the newest, prod lags by one."""
    return 0 if cluster == "staging" or (cluster, name) == ("prod-eu-west-1", "notifications") else 1


def _replicas(cluster, kind, n):
    if kind == "DaemonSet":
        return NODES[cluster]
    return max(1, n // 2) if cluster == "staging" else n


def _broken(cluster, name):
    return {("prod-us-east-1", "checkout"): "crash", ("prod-eu-west-1", "notifications"): "pull",
            ("prod-us-east-1", "search"): "unready"}.get((cluster, name))


@lru_cache(maxsize=None)
def _world(cluster):
    w = {k: [] for k in ("deployments", "statefulsets", "daemonsets", "cronjobs", "jobs", "pods", "metrics", "vulns", "audits", "secrets", "apps")}
    plural = {"Deployment": "deployments", "StatefulSet": "statefulsets", "DaemonSet": "daemonsets"}
    for ns, name, kind, n, cpu, mem, stack in CATALOG:
        if cluster == "staging" and name in ("payments",):
            continue
        r = _rng(cluster, name)
        replicas, image, broken = _replicas(cluster, kind, n), _image(cluster, name, stack), _broken(cluster, name)
        pod_hash = _sha(cluster, name, image)[:10]
        labels = {"app.kubernetes.io/name": name}
        if ns in APP_NAMESPACES:
            labels["app.kubernetes.io/instance"] = name
        created = r.randint(20, 400) * 86400
        bad = {"crash": 1, "pull": replicas, "unready": 1}.get(broken, 0)
        if (cluster, name) == ("staging", "kafka"):
            replicas = 0
        ready = replicas - bad
        apm = APM.get(name) if ns == "shop" else None
        otel = {"env": [{"name": "OTEL_SERVICE_NAME", "value": name},
                        {"name": "OTEL_RESOURCE_ATTRIBUTES", "value": f"deployment.environment={cluster}"}]} if apm and apm["env"] else {}
        obj = {"metadata": {"name": name, "namespace": ns, "labels": labels, "creationTimestamp": _ts(created),
                            **({"annotations": apm["ann"]} if apm and apm["ann"] else {})},
               "spec": {"replicas": replicas, "template": {
                   **({"metadata": {"annotations": {"instrumentation.opentelemetry.io/inject-java": "true"}}} if apm and not apm["env"] else {}),
                   "spec": {"containers": [{
                   "name": name, "image": image, **otel,
                   "resources": {"requests": {"cpu": cpu, "memory": f"{mem}Mi"},
                                 "limits": {**({"memory": f"{mem}Mi"} if stack in ("java", "python", "go") else {}),
                                            **({"cpu": cpu} if name in THROTTLED else {}),
                                            **({"nvidia.com/gpu": str(GPU_WORKLOADS[name][1])} if name in GPU_WORKLOADS else {})}}}]}}},
               "status": {"readyReplicas": ready, "replicas": replicas, "availableReplicas": ready}}
        if kind == "DaemonSet":
            obj["status"] = {"desiredNumberScheduled": replicas, "numberReady": ready, "currentNumberScheduled": replicas}
        if kind == "Deployment":
            obj["status"]["conditions"] = [
                {"type": "Available", "status": "True" if ready else "False",
                 "message": "Deployment has minimum availability." if ready else "Deployment does not have minimum availability."},
                {"type": "Progressing", "status": "True", "message": f'ReplicaSet "{name}-{pod_hash}" has successfully progressed.'}]
        w[plural[kind]].append(obj)
        cpu_req = float(cpu[:-1]) / 1000 if cpu.endswith("m") else float(cpu)
        for i in range(replicas):
            suffix = str(i) if kind == "StatefulSet" else "".join(r.choice("bcdfghjklmnpqrstvwxz2456789") for _ in range(5))
            pname = f"{name}-{pod_hash}-{suffix}" if kind == "Deployment" else f"{name}-{suffix}"
            owner = {"kind": "ReplicaSet", "name": f"{name}-{pod_hash}"} if kind == "Deployment" else {"kind": kind, "name": name}
            state, last, restarts, cs_ready = {"running": {"startedAt": _ts(r.randint(3600, 9 * 86400))}}, {}, r.choice([0, 0, 0, 1]), True
            if broken == "crash" and i == 0:
                state = {"waiting": {"reason": "CrashLoopBackOff", "message": f"back-off 5m0s restarting failed container={name}"}}
                last, restarts, cs_ready = {"terminated": {"reason": "OOMKilled", "exitCode": 137}}, 47, False
            elif broken == "pull":
                state = {"waiting": {"reason": "ImagePullBackOff", "message": f'Back-off pulling image "{image}"'}}
                restarts, cs_ready = 0, False
            elif broken == "unready" and i == 0:
                cs_ready = False
            w["pods"].append({
                "metadata": {"name": pname, "namespace": ns, "labels": {**labels, "pod-template-hash": pod_hash},
                             "ownerReferences": [owner], "creationTimestamp": _ts(r.randint(3600, 9 * 86400))},
                "spec": {"nodeName": _gpu_node(cluster, name, i) if name in GPU_WORKLOADS else f"ip-10-{r.randint(0, 3)}-{r.randint(1, 250)}-{r.randint(1, 250)}.ec2.internal",
                         "containers": [{"name": name, "image": image, **({"resources": {"limits": {"nvidia.com/gpu": str(GPU_WORKLOADS[name][1])}}} if name in GPU_WORKLOADS else {})}]},
                "status": {"phase": "Running" if broken != "pull" else "Pending", "podIP": f"10.{r.randint(0, 3)}.{r.randint(0, 255)}.{r.randint(2, 254)}",
                           "containerStatuses": [{"name": name, "ready": cs_ready, "restartCount": restarts,
                                                  "state": state, "lastState": last, "image": image}]}})
            if broken != "pull":
                load = 0.12 if name == "search" else 0.95 if broken == "crash" else r.uniform(0.25, 0.85)
                w["metrics"].append({"metadata": {"name": pname, "namespace": ns}, "containers": [{
                    "name": name, "usage": {"cpu": f"{int(cpu_req * load * r.uniform(0.7, 1.2) * 1e9)}n",
                                            "memory": f"{int(mem * min(load * r.uniform(0.9, 1.3), 0.99) * 1024)}Ki"}}]})
        w["vulns"].append(_vuln_report(cluster, ns, name, kind, pod_hash, image, stack))
        w["audits"].append(_audit_report(ns, name, kind, pod_hash))
        w["secrets"].append(_secret_report(cluster, ns, name, kind, pod_hash, image))
        if ns in APP_NAMESPACES:
            w["apps"].append(_argo_app(cluster, ns, name, image, broken, kind))
    _batch(cluster, w)
    return w


def _gpu_nodes(cluster):
    return [{"metadata": {"name": f"gpu-{t}-{i}.ec2.internal", "labels": {"nvidia.com/gpu.product": product, "nvidia.com/gpu.count": str(per)}},
             "status": {"allocatable": {"cpu": "48", "memory": "374Gi", "nvidia.com/gpu": str(per)}}}
            for t, product, n, per in GPU_NODES[cluster] for i in range(n)]


def _gpu_node(cluster, name, replica):
    """Pack GPU pods onto the first nodes of their type, in catalog order, so later nodes stay empty."""
    t = GPU_WORKLOADS[name][0]
    before = sum(_replicas(cluster, k, n) for _, w, k, n, *_ in CATALOG if w in GPU_WORKLOADS and GPU_WORKLOADS[w][0] == t
                 and [c[1] for c in CATALOG].index(w) < [c[1] for c in CATALOG].index(name))
    per = next(p for tt, _, _, p in GPU_NODES[cluster] if tt == t)
    return f"gpu-{t}-{(before + replica) // per}.ec2.internal"


def dcgm(cluster):
    """DCGM exporter series in Prometheus's instant-query shape, labelled as a default ServiceMonitor leaves them."""
    out = {"util": [], "util_avg": [], "mem_used": [], "mem_free": []}
    for p in _world(cluster)["pods"]:
        name = (p["metadata"].get("labels") or {}).get("app.kubernetes.io/name")
        if name not in GPU_WORKLOADS:
            continue
        t, _, avg = GPU_WORKLOADS[name]
        r = random.Random(p["metadata"]["name"])
        m = {"__name__": "DCGM_FI_DEV_GPU_UTIL", "gpu": "0", "UUID": f"GPU-{_sha(p['metadata']['name'])[:8]}",
             "modelName": {"a100": "NVIDIA A100-SXM4-80GB", "t4": "Tesla T4"}[t], "Hostname": p["spec"]["nodeName"],
             "namespace": "gpu-operator", "pod": "nvidia-dcgm-exporter-x7k2p",
             "exported_namespace": p["metadata"]["namespace"], "exported_pod": p["metadata"]["name"], "exported_container": name}
        now = min(100, max(0, avg * 100 * random.uniform(0.6, 1.4)))
        used = GPU_MEM_MIB[t] * (0.08 if avg < 0.1 else r.uniform(0.55, 0.9))
        for k, v in (("util", now), ("util_avg", avg * 100 * r.uniform(0.9, 1.1)), ("mem_used", used), ("mem_free", GPU_MEM_MIB[t] - used)):
            out[k].append({"metric": m, "value": [time.time(), str(v)]})
    return out


# (namespace, name, schedule, minutes between runs, cpu, memory Mi)
CRONJOBS = [("shop", "nightly-report", "0 2 * * *", 1440, "500m", 1024), ("data", "db-backup", "*/30 * * * *", 30, "250m", 256)]


def _batch(cluster, w):
    """CronJobs with their recent Jobs and pods, plus a finished one-off Job. nightly-report's last run failed in prod-us-east-1."""
    def job(ns, name, image, cpu, mem, ago, took, failed, owner=None):
        cond = {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded",
                "message": "Job has reached the specified backoff limit"} if failed else {"type": "Complete", "status": "True"}
        md = {"name": name, "namespace": ns, "creationTimestamp": _ts(ago), "labels": {"app.kubernetes.io/name": name.rsplit("-", 1)[0]}}
        if owner:
            md["ownerReferences"] = [{"kind": "CronJob", "name": owner}]
        w["jobs"].append({"metadata": md, "spec": {"completions": 1, "backoffLimit": 2, "template": {"spec": {"containers": [
            {"name": "main", "image": image, "resources": {"requests": {"cpu": cpu, "memory": f"{mem}Mi"}}}]}}},
            "status": {"startTime": _ts(ago), "completionTime": None if failed else _ts(ago - took),
                       "succeeded": 0 if failed else 1, "failed": 3 if failed else 0, "conditions": [cond]}})
        state = {"terminated": {"reason": "Error" if failed else "Completed", "exitCode": 1 if failed else 0,
                                "finishedAt": _ts(ago - took)}}
        w["pods"].append({"metadata": {"name": f"{name}-{_sha(cluster, name)[:5]}", "namespace": ns,
                                       "ownerReferences": [{"kind": "Job", "name": name}], "creationTimestamp": _ts(ago)},
                          "spec": {"nodeName": "ip-10-0-12-40.ec2.internal", "containers": [{"name": "main", "image": image}]},
                          "status": {"phase": "Failed" if failed else "Succeeded",
                                     "containerStatuses": [{"name": "main", "ready": False, "restartCount": 0, "state": state, "image": image}]}})

    for ns, name, schedule, every, cpu, mem in CRONJOBS:
        image = f"ghcr.io/acme/{name}:{_sha('commit', name, 0)[:7]}"
        broken = (cluster, name) == ("prod-us-east-1", "nightly-report")
        runs = [(i * every * 60 + 600, i == 0 and broken) for i in range(3)]
        last_ok = next(ago for ago, failed in runs if not failed)
        w["cronjobs"].append({"metadata": {"name": name, "namespace": ns, "creationTimestamp": _ts(90 * 86400)},
                              "spec": {"schedule": schedule, "suspend": False, "jobTemplate": {"spec": {"template": {"spec": {"containers": [
                                  {"name": "main", "image": image, "resources": {"requests": {"cpu": cpu, "memory": f"{mem}Mi"}}}]}}}}},
                              "status": {"lastScheduleTime": _ts(runs[0][0]), "lastSuccessfulTime": _ts(last_ok)}})
        for ago, failed in runs:
            job(ns, f"{name}-{29000000 - ago // 60}", image, cpu, mem, ago, 240 if name == "nightly-report" else 45, failed, owner=name)
    job("shop", "migrate-orders-v42", f"ghcr.io/acme/checkout:{_sha('commit', 'checkout', 0)[:7]}", "250m", 512, 3 * 86400, 95, False)


# (checkID, severity, title, remediation, message template). Every demo workload fails a seeded subset.
AUDIT_CHECKS = [
    ("KSV001", "MEDIUM", "Process can elevate its own privileges", "Set 'containers[].securityContext.allowPrivilegeEscalation' to 'false'.",
     "Container '{c}' of {k} '{n}' should set 'securityContext.allowPrivilegeEscalation' to false"),
    ("KSV003", "LOW", "Default capabilities: some containers do not drop all", "Add 'ALL' to containers[].securityContext.capabilities.drop.",
     "Container '{c}' of {k} '{n}' should add 'ALL' to 'securityContext.capabilities.drop'"),
    ("KSV011", "LOW", "CPU not limited", "Set a limit value under 'containers[].resources.limits.cpu'.",
     "Container '{c}' of {k} '{n}' should set 'resources.limits.cpu'"),
    ("KSV012", "MEDIUM", "Runs as root user", "Set 'containers[].securityContext.runAsNonRoot' to true.",
     "Container '{c}' of {k} '{n}' should set 'securityContext.runAsNonRoot' to true"),
    ("KSV014", "HIGH", "Root file system is not read-only", "Change 'containers[].securityContext.readOnlyRootFilesystem' to 'true'.",
     "Container '{c}' of {k} '{n}' should set 'securityContext.readOnlyRootFilesystem' to true"),
    ("KSV104", "MEDIUM", "Seccomp policies disabled", "Specify seccomp either by annotation or by seccomp profile type having allowed values as per pod security standards",
     "container \"{c}\" of {k} \"{n}\" in \"{ns}\" namespace should specify a seccomp profile"),
]
PRIVILEGED = {"cilium", "splunk-otel-collector-agent"}  # DaemonSets that legitimately need the host, and get flagged for it


def _audit_report(ns, name, kind, pod_hash):
    r = _rng("audit", name)
    picked = [c for c in AUDIT_CHECKS if r.random() < 0.6]
    if name in PRIVILEGED:
        picked += [("KSV017", "HIGH", "Privileged container", "Change 'containers[].securityContext.privileged' to 'false'.",
                    "Container '{c}' of {k} '{n}' should set 'securityContext.privileged' to false"),
                   ("KSV023", "MEDIUM", "hostPath volumes mounted", "Do not set 'spec.volumes[*].hostPath'.",
                    "{k} '{n}' should not set 'spec.template.volumes.hostPath'")]
    owner = ("ReplicaSet", f"{name}-{pod_hash}") if kind == "Deployment" else (kind, name)
    checks = [{"checkID": i, "severity": sv, "title": t, "remediation": fix, "success": False, "category": "Kubernetes Security Check",
               "description": t + ".", "messages": [msg.format(c=name, k=owner[0], n=owner[1], ns=ns)]} for i, sv, t, fix, msg in picked]
    checks.append({"checkID": "KSV020", "severity": "LOW", "title": "Runs with UID <= 10000", "success": True})
    return {"metadata": {"name": f"{owner[0].lower()}-{owner[1]}", "namespace": ns,
                         "labels": {"trivy-operator.resource.kind": owner[0], "trivy-operator.resource.name": owner[1],
                                    "trivy-operator.resource.namespace": ns}},
            "report": {"updateTimestamp": _ts(r.randint(3600, 86400)), "checks": checks}}


def _secret_report(cluster, ns, name, kind, pod_hash, image):
    """payments shipped a .env with live-looking AWS keys in its image."""
    found = [{"target": "/app/.env", "ruleID": "aws-access-key-id", "category": "AWS", "severity": "CRITICAL", "title": "AWS Access Key ID",
              "match": "AWS_ACCESS_KEY_ID=********************"},
             {"target": "/app/.env", "ruleID": "aws-secret-access-key", "category": "AWS", "severity": "CRITICAL", "title": "AWS Secret Access Key",
              "match": "AWS_SECRET_ACCESS_KEY=****************************************"}] if name == "payments" else []
    owner = ("ReplicaSet", f"{name}-{pod_hash}") if kind == "Deployment" else (kind, name)
    registry, _, rest = image.partition("/")
    repo, _, tag = rest.rpartition(":")
    return {"metadata": {"name": f"{owner[0].lower()}-{owner[1]}-{name}", "namespace": ns,
                         "labels": {"trivy-operator.resource.kind": owner[0], "trivy-operator.resource.name": owner[1],
                                    "trivy-operator.resource.namespace": ns, "trivy-operator.container.name": name}},
            "report": {"registry": {"server": registry}, "artifact": {"repository": repo, "tag": tag}, "secrets": found}}


def _vuln_report(cluster, ns, name, kind, pod_hash, image, stack):
    family, os_name, vulns = VULNS[stack]
    r = _rng("vuln", name)
    picked = [v for v in vulns if r.random() < 0.85] or vulns[:1]
    repo, _, tag = image.partition("/")[2].rpartition(":")
    return {"metadata": {"name": f"{kind.lower()}-{name}", "namespace": ns, "creationTimestamp": _ts(r.randint(3600, 86400)),
                         "labels": {"trivy-operator.resource.kind": "ReplicaSet" if kind == "Deployment" else kind,
                                    "trivy-operator.resource.name": f"{name}-{pod_hash}" if kind == "Deployment" else name,
                                    "trivy-operator.resource.namespace": ns, "trivy-operator.container.name": name}},
            "report": {"registry": {"server": image.split("/")[0]}, "artifact": {"repository": repo, "tag": tag},
                       "os": {"family": family, "name": os_name, "eosl": stack == "python-old"} if family else {},
                       "updateTimestamp": _ts(r.randint(3600, 86400)),
                       "vulnerabilities": [{"vulnerabilityID": i, "severity": s, "resource": p, "installedVersion": iv,
                                            "fixedVersion": fv, "class": c, "title": t, "score": sc,
                                            "target": "" if c == "os-pkgs" else ("app.jar" if stack == "java" else "requirements.txt" if "python" in stack else "package-lock.json" if stack == "node" else "app"),
                                            "primaryLink": f"https://avd.aquasec.com/nvd/{i.lower()}"}
                                           for i, s, p, iv, fv, c, t, sc in picked]}}


def _argo_app(cluster, ns, name, image, broken, kind="Deployment"):
    r = _rng("argo", cluster, name)
    gitops_rev = _sha("gitops", cluster, name, _deployed_build(cluster, name))
    history = []
    t = r.randint(2, 30) * 3600
    for i in range(r.randint(3, 7)):
        history.append({"id": 10 - i, "revision": _sha("gitops", cluster, name, i + _deployed_build(cluster, name)), "deployedAt": _ts(t)})
        t += r.randint(8, 60) * 3600
    health = {"crash": "Degraded", "pull": "Degraded", "unready": "Progressing"}.get(broken, "Healthy")
    if name == "kafka" and cluster == "staging":
        health = "Suspended"
    drift = (cluster, name) == ("prod-us-east-1", "postgres")
    msg = {"crash": "Deployment has not progressed: 0 of 3 replicas available (CrashLoopBackOff)",
           "pull": "Deployment has not progressed: ImagePullBackOff", "unready": "Waiting for rollout to finish: 1 of 3 updated replicas are available..."}.get(broken)
    group = "apps" if kind in ("Deployment", "StatefulSet", "DaemonSet") else "batch"
    resources = [
        {"group": group, "version": "v1", "kind": kind, "namespace": ns, "name": name, "status": "OutOfSync" if drift else "Synced",
         "health": {"status": health, **({"message": msg} if msg else {})}},
        {"version": "v1", "kind": "Service", "namespace": ns, "name": name, "status": "Synced", "health": {"status": "Healthy"}},
        {"version": "v1", "kind": "ConfigMap", "namespace": ns, "name": f"{name}-config", "status": "Synced"},
        {"version": "v1", "kind": "ServiceAccount", "namespace": ns, "name": name, "status": "Synced"},
        {"group": "networking.k8s.io", "version": "v1", "kind": "NetworkPolicy", "namespace": ns, "name": f"{name}-ingress", "status": "Synced"}]
    if drift:
        resources.append({"version": "v1", "kind": "ConfigMap", "namespace": ns, "name": "postgres-tuning-old", "status": "OutOfSync", "requiresPruning": True})
    if r.random() < 0.4:
        resources.append({"group": "autoscaling", "version": "v2", "kind": "HorizontalPodAutoscaler", "namespace": ns, "name": name,
                          "status": "Synced", "health": {"status": "Healthy"}})
    conditions = [{"type": "SyncError", "message": "one or more objects failed to apply, reason: StatefulSet.apps \"postgres\" is invalid: "
                   "spec: Forbidden: updates to statefulset spec for fields other than 'replicas', 'ordinals', 'template', 'updateStrategy', "
                   "'persistentVolumeClaimRetentionPolicy' and 'minReadySeconds' are forbidden", "lastTransitionTime": _ts(5400)}] if drift else []
    sync_result = [{"group": x.get("group", ""), "kind": x["kind"], "namespace": ns, "name": x["name"],
                    "status": "SyncFailed" if drift and x["kind"] == kind else "Synced",
                    "message": "StatefulSet.apps \"postgres\" is invalid: spec: Forbidden: updates to statefulset spec for fields other than 'replicas'... are forbidden"
                    if drift and x["kind"] == kind else f"{x['kind'].lower()}/{x['name']} {'configured' if x['kind'] == kind else 'unchanged'}"}
                   for x in resources if not x.get("requiresPruning")]
    return {"metadata": {"name": name, "namespace": "argocd", "annotations": {"sre-dashboard/ci-repo": f"acme/{name}"}},
            "spec": {"project": "platform" if ns == "data" else "shop",
                     "source": {"repoURL": "https://github.com/acme/gitops.git", "path": f"apps/{name}/overlays/{cluster}", "targetRevision": "main"},
                     "destination": {"server": "https://kubernetes.default.svc", "namespace": ns},
                     "syncPolicy": {"automated": {"prune": True, "selfHeal": True}} if cluster == "staging" or ns == "shop" else {}},
            "status": {"sync": {"status": "OutOfSync" if drift else "Synced", "revision": gitops_rev},
                       "health": {"status": health},
                       "summary": {"images": [image]},
                       "resources": resources, "conditions": conditions, "reconciledAt": _ts(r.randint(20, 170)),
                       "operationState": {"phase": "Failed" if drift else "Succeeded",
                                          "message": "one or more objects failed to apply" if drift else "successfully synced (all tasks run)",
                                          "operation": {"initiatedBy": {"automated": True} if cluster == "staging" or ns == "shop" else {"username": "dee@acme.io"}},
                                          "syncResult": {"revision": gitops_rev, "resources": sync_result},
                                          "startedAt": _ts(5460) if drift else history[0]["deployedAt"], "finishedAt": _ts(5400) if drift else history[0]["deployedAt"]},
                       "history": list(reversed(history))}}


WRITES = []  # demo actions are recorded, not applied: the demo world is generated, not stored


def write(cluster, method, path, body=None):
    if cluster not in CLUSTERS:
        raise KeyError(cluster)
    WRITES.append((cluster, method, path, body))
    return {}


def get(cluster, path, **query):
    if cluster not in CLUSTERS:
        raise KeyError(cluster)
    w = _world(cluster)
    if path.startswith(("/apis/apps/v1/", "/apis/batch/v1/")):
        return {"items": w[path.rsplit("/", 1)[1]]}
    if path == "/api/v1/pods":
        return {"items": w["pods"]}
    if path == "/api/v1/nodes":
        return {"items": _gpu_nodes(cluster)}
    if path.startswith("/api/v1/namespaces/") and "/pods/" in path:
        _, ns, _, name = path.rsplit("/", 3)
        return next((p for p in w["pods"] if p["metadata"]["name"] == name and p["metadata"]["namespace"] == ns), {})
    if path == "/apis/metrics.k8s.io/v1beta1/pods":
        return {"items": w["metrics"]}
    if path.endswith("/configauditreports"):
        return {"items": w["audits"]}
    if path.endswith("/exposedsecretreports"):
        return {"items": w["secrets"]}
    if path.endswith("/vulnerabilityreports"):
        return {"items": w["vulns"]}
    if path.endswith("/applications"):
        return {"items": w["apps"]}
    if path.endswith("/events"):
        return {"items": _events(cluster, path.split("/")[4])}
    if path == "/apis/autoscaling.k8s.io/v1":
        return {"resources": [{"name": "verticalpodautoscalers"}]}
    if path.endswith("/verticalpodautoscalers"):
        return {"items": _vpas(cluster)}
    if path.endswith("/horizontalpodautoscalers"):
        return {"items": _hpas(cluster)}
    return {}


def _hpas(cluster):
    """web-frontend scales on CPU with room to spare; api-gateway is pinned at its maximum."""
    out = []
    for name, mn, mx, util, at_max in (("web-frontend", 2, 8, 64, False), ("api-gateway", 1, 3, 96, True)):
        d = next((d for d in _world(cluster)["deployments"] if d["metadata"]["name"] == name), None)
        if not d:
            continue
        n = mx if at_max else d["spec"]["replicas"]
        conds = [{"type": "AbleToScale", "status": "True", "reason": "ReadyForNewScale"},
                 {"type": "ScalingActive", "status": "True", "reason": "ValidMetricFound"},
                 {"type": "ScalingLimited", "status": "True" if at_max else "False", "reason": "TooManyReplicas" if at_max else "DesiredWithinRange",
                  "message": "the desired replica count is more than the maximum replica count" if at_max else ""}]
        out.append({"metadata": {"name": name, "namespace": "shop"},
                    "spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": name}, "minReplicas": mn, "maxReplicas": mx,
                             "metrics": [{"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": 70}}}]},
                    "status": {"currentReplicas": n, "desiredReplicas": n,
                               "currentMetrics": [{"type": "Resource", "resource": {"name": "cpu", "current": {"averageUtilization": util}}}], "conditions": conds}})
    return out


def _vpas(cluster):
    """VPAs in recommend-only mode for a few services, with targets from their usage (catalog: well under its requests)."""
    out = []
    for name, cpu, mem in (("catalog", "180m", "310Mi"), ("search", "420m", "1100Mi"), ("checkout", "650m", "1.2Gi")):
        if not any(d["metadata"]["name"] == name for d in _world(cluster)["deployments"]):
            continue
        rec = {"containerName": name, "target": {"cpu": cpu, "memory": mem}, "lowerBound": {"cpu": "100m", "memory": "200Mi"},
               "upperBound": {"cpu": "1", "memory": "2Gi"}, "uncappedTarget": {"cpu": cpu, "memory": mem}}
        out.append({"metadata": {"name": name, "namespace": "shop"},
                    "spec": {"targetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": name}, "updatePolicy": {"updateMode": "Off"}},
                    "status": {"recommendation": {"containerRecommendations": [rec]},
                               "conditions": [{"type": "RecommendationProvided", "status": "True"}]}})
    return out


def _events(cluster, ns):
    out = []
    if ns == "argocd":  # what the application controller records on each Application
        for a in _world(cluster)["apps"]:
            st, name = a["status"], a["metadata"]["name"]
            ev = lambda t, rsn, msg, ago: out.append({"type": t, "reason": rsn, "message": msg, "count": 1, "metadata": {},
                                                       "involvedObject": {"kind": "Application", "name": name}, "lastTimestamp": _ts(ago)})
            failed = st["operationState"]["phase"] == "Failed"
            by = st["operationState"]["operation"]["initiatedBy"]
            ev("Normal", "OperationStarted", f"Initiated {'automated sync' if by.get('automated') else 'sync by ' + by.get('username', '?')} to '{st['sync']['revision'][:7]}'", 5460 if failed else 7200)
            ev("Warning" if failed else "Normal", "OperationCompleted", f"Sync operation to {st['sync']['revision'][:7]} {'failed: one or more objects failed to apply' if failed else 'succeeded'}", 5400 if failed else 7180)
            if st["health"]["status"] != "Healthy":
                ev("Normal", "ResourceUpdated", f"Updated health status: Healthy -> {st['health']['status']}", 3000)
    for p in _world(cluster)["pods"]:
        if p["metadata"]["namespace"] != ns:
            continue
        cs = p["status"]["containerStatuses"][0]
        reason = (cs["state"].get("waiting") or {}).get("reason")
        obj = {"kind": "Pod", "name": p["metadata"]["name"]}
        if "terminated" in cs["state"]:  # batch pods: the Job records why it gave up
            if cs["state"]["terminated"]["reason"] == "Error":
                job = p["metadata"]["ownerReferences"][0]["name"]
                out.append({"type": "Warning", "reason": "BackoffLimitExceeded", "message": "Job has reached the specified backoff limit",
                            "count": 1, "involvedObject": {"kind": "Job", "name": job}, "lastTimestamp": cs["state"]["terminated"]["finishedAt"], "metadata": {}})
            continue
        ev = lambda t, rsn, msg, n, ago: out.append({"type": t, "reason": rsn, "message": msg, "count": n,
                                                      "involvedObject": obj, "lastTimestamp": _ts(ago), "metadata": {}})
        if reason == "CrashLoopBackOff":
            ev("Warning", "BackOff", "Back-off restarting failed container in pod", 212, 40)
            ev("Warning", "OOMKilling", "Memory cgroup out of memory: Killed process 1 (java) total-vm:3214332kB, anon-rss:786432kB", 47, 95)
            ev("Normal", "Pulled", f"Container image \"{cs['image']}\" already present on machine", 48, 95)
        elif reason == "ImagePullBackOff":
            ev("Warning", "Failed", f"Failed to pull image \"{cs['image']}\": rpc error: code = NotFound desc = failed to pull and unpack image: not found", 31, 25)
            ev("Normal", "BackOff", f"Back-off pulling image \"{cs['image']}\"", 118, 12)
        elif not cs["ready"]:
            ev("Warning", "Unhealthy", "Readiness probe failed: HTTP probe failed with statuscode: 503", 64, 30)
    return out


# Repos for New workload → Git repo: one that qualifies, one without a test stage or tests
DEMO_REPOS = {"acme/hello-api": {"Dockerfile": "FROM python:3.13-slim AS base\nCOPY . /app\n\nFROM base AS test\nRUN python -m unittest\n\nFROM base\nCMD [\"python\", \"/app/app.py\"]\n",
                                 "app.py": "", "test_app.py": "", "README.md": ""},
              "acme/legacy-api": {"Dockerfile": "FROM python:3.13-slim\nCOPY . /app\nCMD [\"python\", \"/app/app.py\"]\n", "app.py": ""}}


def github(path):
    repo = path.split("/")[2] + "/" + path.split("/")[3]
    if "/git/trees/" in path or "/contents/" in path:
        files = DEMO_REPOS.get(repo)
        if files is None:
            return {"error": "GitHub 404: Not Found"}
        if "/git/trees/" in path:
            return {"tree": [{"path": p, "type": "blob"} for p in files]}
        f = path.split("/contents/", 1)[1].split("?")[0]
        return {"content": __import__("base64").b64encode(files.get(f, "").encode()).decode()}
    name = repo.split("/")[1]
    r = _rng("gh", repo)
    runs, t = [], r.randint(600, 7200)
    for i in range(14):
        is_main = i % 3 != 2
        sha = _sha("pr", name, i)  # main runs get their build's commit below
        conclusion = "failure" if (name == "notifications" and i == 0) or r.random() < 0.08 else "success"
        status = "in_progress" if i == 0 and name == "web-frontend" else "completed"
        dur = r.randint(180, 720)
        runs.append({"id": 9_000_000_000 + i + r.randint(0, 10_000) * 100, "name": "build-and-push" if is_main else "pull-request",
                     "display_title": r.choice(["Bump dependencies", "Fix retry on timeout", "Add tracing to handler", "Tune pool sizes",
                                                "Refactor config loading", "Handle empty cart", "Upgrade base image", "Add metrics endpoint"]),
                     "status": status, "conclusion": None if status != "completed" else conclusion,
                     "head_branch": "main" if is_main else f"feature/{r.choice(['retry', 'tracing', 'perf', 'deps'])}",
                     "head_sha": sha, "event": "push" if is_main else "pull_request",
                     "html_url": f"https://github.com/{repo}/actions/runs/{9_000_000_000 + i}",
                     "actor": {"login": r.choice(["mchen", "priya-sre", "dlopez", "renovate[bot]", "akim"])},
                     "created_at": _ts(t + dur), "run_started_at": _ts(t + dur), "updated_at": _ts(t)})
        t += r.randint(3, 30) * 3600
    # main builds are numbered by order among main runs, matching _deployed_build/_image
    main = [x for x in runs if x["event"] == "push"]
    for n, x in enumerate(main):
        x["head_sha"] = _sha("commit", name, n)
    return {"workflow_runs": runs}


def status():
    now = int(time.time() * 1000)
    day = 86_400_000
    days = [now // day * day - i * day for i in reversed(range(30))]
    services = {"kubernetes": [], "coredns": [], "cilium": [], "argocd": [], "prometheus": [], "external-secrets": []}
    clusters = {}
    for c in CLUSTERS:
        clusters[c] = {}
        for s in services:
            r = _rng("status", c, s)
            hist = [1.0 if r.random() > 0.06 else round(r.uniform(0.985, 0.9995), 4) for _ in days]
            state = "up"
            checks = [{"check": "workloads/ready", "state": "up", "last_ms": now - 20_000}]
            if (c, s) == ("prod-eu-west-1", "argocd"):
                hist[-1], state = 0.97, "down"
                checks.append({"check": "metrics/argocd-application-controller/workqueue_depth", "state": "down", "last_ms": now - 30_000})
            if (c, s) == ("staging", "external-secrets"):
                state = "stale"
                checks = [{"check": "clustersecretstores/ready", "state": "stale", "last_ms": now - 900_000}]
            known = [h for h in hist if h is not None]
            clusters[c][s] = {"state": state, "checks": checks, "history": hist, "uptime": sum(known) / len(known)}
    return {"configured": True, "demo": True, "generated_ms": now, "interval": 60, "stale_after": 180,
            "overall": "down", "headline": "1 service down", "days": days, "clusters": clusters,
            "incidents": [
                {"detector": "k8s-health core services", "rule": "argocd work queue over 100", "severity": "Major",
                 "active": True, "started_ms": now - 47 * 60_000, "updated_ms": now - 5 * 60_000, "url": "#"},
                {"detector": "k8s-health core services", "rule": "coredns is down", "severity": "Critical",
                 "active": False, "started_ms": now - 3 * day, "updated_ms": now - 3 * day + 14 * 60_000, "url": "#"},
                {"detector": "k8s-health agent deadman", "rule": "Agent silent for 5 minutes", "severity": "Critical",
                 "active": False, "started_ms": now - 6 * day, "updated_ms": now - 6 * day + 7 * 60_000, "url": "#"}]}


LOG_TEMPLATES = {
    "java": ['{ts} INFO  [http-nio-8080-exec-{n}] c.a.{svc}.OrderController : POST /api/orders 201 {ms}ms',
             '{ts} INFO  [http-nio-8080-exec-{n}] c.a.{svc}.CartService : cart {id} priced items={n} total={ms}.99',
             '{ts} WARN  [pool-2-thread-{n}] c.a.{svc}.InventoryClient : inventory lookup retried once, took {ms}ms',
             '{ts} DEBUG [kafka-producer-network-thread] o.a.k.c.p.KafkaProducer : sent record to orders-{n}'],
    "go": ['{ts} level=info msg="request" method=GET path=/v1/products/{id} status=200 duration={ms}ms',
           '{ts} level=info msg="request" method=POST path=/v1/session status=200 duration={ms}ms',
           '{ts} level=warn msg="upstream slow" upstream=catalog duration={ms}ms',
           '{ts} level=debug msg="token validated" sub=user-{id}'],
    "default": ['{ts} INFO GET /healthz 200 {ms}ms', '{ts} INFO processed job id={id} in {ms}ms',
                '{ts} WARN retrying request to downstream (attempt {n}/3)', '{ts} INFO GET /api/items?page={n} 200 {ms}ms'],
}
OOM = ["{ts} WARN  [main] c.a.checkout.CacheWarmer : warming price cache: 2,400,000 entries",
       "{ts} ERROR [main] o.s.boot.SpringApplication : Application run failed",
       "java.lang.OutOfMemoryError: Java heap space",
       "\tat java.base/java.util.HashMap.resize(HashMap.java:702)",
       "\tat com.acme.checkout.cache.PriceCache.warm(PriceCache.java:88)",
       "\tat com.acme.checkout.CheckoutApplication.main(CheckoutApplication.java:21)",
       "{ts} INFO  [main] Terminating due to java.lang.OutOfMemoryError (-XX:+ExitOnOutOfMemoryError)"]


def r_count(pod):
    return _rng("rows", pod).randint(1_000, 90_000)


def log_lines(cluster, namespace, pod, container=None, tail=500, follow=False, since_time=None):
    stack = next((s for ns, n, *_, s in CATALOG if pod.startswith(n + "-") and ns == namespace), "default")
    svc = pod.split("-")[0]
    p = next((p for p in _world(cluster)["pods"] if p["metadata"]["name"] == pod), None)
    if p and (p["status"]["containerStatuses"][0]["state"].get("waiting") or {}).get("reason") == "ImagePullBackOff":
        yield f'Error from server (BadRequest): container "{svc}" in pod "{pod}" is waiting to start: trying and failing to pull image'
        return
    crash = p and (p["status"]["containerStatuses"][0]["state"].get("waiting") or {}).get("reason") == "CrashLoopBackOff"
    done = p and p["status"]["containerStatuses"][0]["state"].get("terminated")
    if since_time and (crash or done):  # nothing new after the backlog: the container isn't running
        return
    if done:  # a finished batch pod: a short, complete log
        end = datetime.fromisoformat(done["finishedAt"].replace("Z", "+00:00"))
        stamp = lambda s: (end - timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        yield f"{stamp(240)} INFO starting {svc} job"
        yield f"{stamp(200)} INFO connecting to postgres.data.svc:5432"
        if done["reason"] == "Error":
            yield f"{stamp(31)} ERROR query canceled: statement timeout after 30000ms (daily_orders_rollup)"
            yield f"{stamp(30)} ERROR {svc} failed: exit status 1"
        else:
            yield f"{stamp(5)} INFO wrote {r_count(pod)} rows"
            yield f"{stamp(0)} INFO done"
        return
    r = _rng("logs", pod)
    templates = LOG_TEMPLATES.get(stack, LOG_TEMPLATES["default"])
    line = lambda t, ts: t.format(ts=ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z", svc=svc,
                                  n=r.randint(1, 12), ms=r.randint(3, 900 if r.random() < 0.1 else 120), id=r.randint(1000, 99999))
    now = datetime.now(timezone.utc)
    count = 0 if since_time else min(int(tail or 500), 2000)
    gaps = [r.uniform(0.2, 3) for _ in range(count)]
    for i in range(count):
        ts = now - timedelta(seconds=sum(gaps[i:]))
        if r.random() < 0.02:
            yield line("{ts} ERROR request failed: upstream connect error or disconnect/reset before headers (id={id})", ts)
        else:
            yield line(r.choice(templates), ts)
    if crash:
        for t in OOM:
            yield line(t, now)
        return
    while follow:
        time.sleep(r.uniform(0.3, 1.5))
        yield line(r.choice(templates) if r.random() > 0.03 else "{ts} ERROR timeout after {ms}ms calling payments", datetime.now(timezone.utc))


class FakeShell:
    """kube.exec_ws in the demo: a prompt that echoes what's typed and runs nothing."""

    def __init__(self, pod, container):
        self.prompt = f"{container}@{pod}:/$ ".encode()
        self.out, self.line, self.open, self.status = b"demo: a pretend shell; nothing runs.\r\n" + self.prompt, b"", True, b""
        self.lock = threading.Condition()

    def is_open(self):
        return self.open

    def update(self, timeout=0):
        with self.lock:
            if not self.out and self.open:
                self.lock.wait(timeout)

    def read_channel(self, channel):
        with self.lock:
            if channel == 3:
                return self.status
            out, self.out = (self.out, b"") if channel == 1 else (b"", self.out)
            return out

    def write_channel(self, channel, data):
        if channel != 0:
            return
        with self.lock:
            for ch in data:
                ch = bytes([ch])
                if ch == b"\r":
                    cmd, self.line = self.line.decode(errors="replace").strip(), b""
                    if cmd == "exit":
                        self.open, self.status = False, b'{"status":"Success"}'
                    else:
                        self.out += b"\r\n" + (f"{cmd.split()[0]}: not run (demo)\r\n".encode() if cmd else b"") + self.prompt
                elif ch == b"\x7f":
                    if self.line:
                        self.line, self.out = self.line[:-1], self.out + b"\b \b"
                elif ch == b"\x03":
                    self.line, self.out = b"", self.out + b"^C\r\n" + self.prompt
                elif ch >= b" ":
                    self.line, self.out = self.line + ch, self.out + ch
            self.lock.notify_all()

    def close(self):
        with self.lock:
            self.open = False
            self.lock.notify_all()


def exec_ws(cluster, namespace, pod, container, command):
    return FakeShell(pod, container)


def opencost(cluster, window):
    """OpenCost /allocation/compute (aggregate=namespace,controllerKind,controller, accumulate=false) for the demo
    world: usage swings with the time of day and week around today's sample, so the trend and averages look real."""
    import math
    from dashboard import cost, workloads  # here, not at the top: kube imports demo
    hourly, n = window == "1d", {"1d": 24, "7d": 7, "30d": 30}[window]
    hours = 1 if hourly else 24
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    if not hourly:
        now = now.replace(hour=0)
    steps = []
    for i in range(n):
        start = now - timedelta(hours=hours * (n - i))
        step = {}
        for w in workloads.workloads(cluster):
            if w["kind"] in ("CronJob", "Job"):
                continue
            r = _rng("oc", cluster, w["name"], i)
            swing = 1 + 0.35 * math.sin((start.hour if hourly else start.weekday()) / (24 if hourly else 7) * 2 * math.pi) + r.uniform(-0.1, 0.1)
            growth = 0.85 + 0.15 * i / max(n - 1, 1)
            cpu_used, mem_used = w["cpu"] * swing * growth, w["memory"] * (0.9 + 0.1 * swing) * growth
            cpu, mem = max(w["cpu_request"], cpu_used), max(w["mem_request"], mem_used)
            cpu_cost, ram_cost = cpu * hours * cost.CPU_HOURLY, mem / 2**30 * hours * cost.MEM_HOURLY
            step[f'{w["namespace"]}/{w["kind"].lower()}/{w["name"]}'] = {
                "properties": {"cluster": cluster, "namespace": w["namespace"], "controllerKind": w["kind"].lower(), "controller": w["name"]},
                "window": {"start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": (start + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")},
                "minutes": hours * 60, "cpuCores": cpu, "cpuCoreHours": cpu * hours, "cpuCoreRequestAverage": w["cpu_request"],
                "cpuCoreUsageAverage": cpu_used, "cpuCost": cpu_cost, "ramBytes": mem, "ramByteHours": mem * hours,
                "ramByteRequestAverage": w["mem_request"], "ramByteUsageAverage": mem_used, "ramCost": ram_cost,
                "totalCost": cpu_cost + ram_cost}
        steps.append(step)
    return {"code": 200, "data": steps}


# ---------- a GitOps repo for fix pull requests (acme/gitops): one Kustomize overlay per app and cluster ----------
GITOPS = {"branches": {}, "prs": []}


def _gitops_files():
    files = {}
    for c in CLUSTERS:
        for a in _world(c)["apps"]:
            src, imgs = a["spec"].get("source") or {}, (a.get("status") or {}).get("summary", {}).get("images") or []
            entries = "".join(f"  - name: {i.rsplit(':', 1)[0]}\n    newTag: \"{i.rsplit(':', 1)[1]}\"\n" for i in imgs if ":" in i.rsplit("/", 1)[-1])
            files[src.get("path", "").strip("/") + "/kustomization.yaml"] = (
                "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n  - ../../base\n"
                f"images:\n{entries}")
    return files


def gitops(method, path, body=None):
    """Enough of the GitHub API for gitops.py: contents, refs, pulls. Writes are recorded, nothing leaves the process."""
    import base64
    route, _, query = path.partition("?")
    ref = dict(p.split("=", 1) for p in query.split("&") if "=" in p).get("ref", "main")
    main = GITOPS["branches"].setdefault("main", _gitops_files())
    if method == "GET" and route.endswith("/gitops"):
        return {"default_branch": "main"}
    if method == "GET" and "/git/ref/heads/" in route:
        b = route.rsplit("/heads/", 1)[1]
        return {"object": {"sha": f"{b}-head"}} if b in GITOPS["branches"] else None
    if method == "GET" and "/contents/" in route:
        files, p = GITOPS["branches"].get(ref, main), route.split("/contents/", 1)[1].strip("/")
        if p in files:
            return {"path": p, "sha": f"blob-{abs(hash(files[p]))}", "content": base64.b64encode(files[p].encode()).decode()}
        kids = sorted({f[len(p) + 1:].split("/")[0] for f in files if f.startswith(p + "/")})
        return [{"name": n, "type": "file" if f"{p}/{n}" in files else "dir"} for n in kids] or None
    if method == "POST" and route.endswith("/git/refs"):
        GITOPS["branches"][body["ref"].removeprefix("refs/heads/")] = dict(main)
        return {}
    if method == "PUT" and "/contents/" in route:
        GITOPS["branches"][body["branch"]][route.split("/contents/", 1)[1]] = base64.b64decode(body["content"]).decode()
        return {}
    if method == "POST" and route.endswith("/pulls"):
        n = 100 + len(GITOPS["prs"])
        GITOPS["prs"].insert(0, {"number": n, "title": body["title"], "html_url": f"https://github.com/acme/gitops/pull/{n}", "body": body["body"],
                                 "created_at": datetime.now(timezone.utc).isoformat(), "state": "open", "merged_at": None,
                                 "merge_commit_sha": None, "head": {"ref": body["head"]}, "base": {"ref": body["base"]}})
        return GITOPS["prs"][0]
    if method == "GET" and route.endswith("/pulls"):
        return GITOPS["prs"]
    raise KeyError(f"demo GitHub doesn't do {method} {route}")


# ---------- traffic (Hubble) ----------
# (source, destination, port, requests/s, 5xx ratio, latency ms, drop reason) inside namespace shop; "world:host" is outside
TRAFFIC = [("world:203.0.113.7", "web-frontend", 443, 18, 0, 0, None), ("web-frontend", "api-gateway", 8080, 20, 0.003, 25, None),
           ("api-gateway", "catalog", 8080, 12, 0, 40, None), ("api-gateway", "search", 8080, 6, 0, 120, None),
           ("api-gateway", "checkout", 8080, 3, 0.02, 180, None), ("api-gateway", "auth", 8080, 8, 0, 10, None),
           ("checkout", "payments", 8080, 1.5, 0.04, 300, None), ("payments", "world:api.stripe.com", 443, 1.5, 0, 0, None),
           ("search", "payments", 8080, 0.3, 0, 0, "POLICY_DENIED"), ("notifications", "world:smtp.sendgrid.net", 587, 0.4, 0, 0, None)]


def _traffic_edges(cluster):
    have = {d["metadata"]["name"] for d in _world(cluster)["deployments"] if d["metadata"]["namespace"] == "shop"}
    ok = lambda n: n.startswith("world:") or n in have
    edges = [e for e in TRAFFIC if ok(e[0]) and ok(e[1])]
    return edges + [(n, "kube-system/coredns", 53, 0.5, 0, 2, None) for n in sorted(have) if n != "coredns"]


def _ep(n, pod_seq):
    if n.startswith("world:"):
        return {"ext": "world", "name": n[6:] if not n[6].isdigit() else "world", "ip": n[6:] if n[6].isdigit() else "198.51.100.20"}
    ns, name = n.split("/") if "/" in n else ("shop", n)
    return {"ns": ns, "name": name, "kind": "Deployment", "pod": f"{name}-7d9f8-{'abcde'[pod_seq % 5]}x{pod_seq % 7}"}


def flows(cluster, namespace, workload=None, history=0, now=None):
    """One second of made-up flows (or `history` flows spread over the past) in the shape hubble.normalize gives."""
    now = now or time.time()
    edges = [e for e in _traffic_edges(cluster) if namespace in ("shop" if "/" not in e[0] else e[0].split("/")[0],
                                                                   "shop" if "/" not in e[1] else e[1].split("/")[0])]
    if workload:
        edges = [e for e in edges if workload in (e[0].split("/")[-1], e[1].split("/")[-1])]
    total = sum(e[3] for e in edges) or 1
    span = max(1.0, history / total / 2) if history else 1.0
    out = []
    for src, dst, port, rps, err, ms, drop in edges:
        n = int(rps * span) + (random.random() < rps * span % 1)
        for i in range(max(n, 1) if history else n):  # history: every edge at least once, so quiet ones are on the map
            t, seq = now - random.random() * (span if i else 1.0), random.randrange(100)
            s, d = _ep(src, seq), _ep(dst, seq // 3)
            proto = "UDP" if port == 53 else "TCP"
            base = {"t": t, "src": s, "dst": d, "proto": proto, "port": port, "reply": False}
            if drop:
                out.append({**base, "verdict": "DROPPED", "drop": drop, "summary": "TCP Flags: SYN", "flags": ["SYN"]})
                continue
            if port == 53:
                q = f"{'smtp.internal.acme' if src == 'notifications' and random.random() < 0.3 else 'payments.shop.svc.cluster.local'}."
                rcode = 3 if q.startswith("smtp.internal") else 0
                out.append({**base, "verdict": "FORWARDED", "summary": f"DNS Query {q} A", "dns": {"query": q, "rcode": 0, "type": "REQUEST"}})
                out.append({**base, "t": t + 0.002, "src": d, "dst": s, "reply": True, "verdict": "FORWARDED",
                            "summary": f"DNS Answer {'NXDOMAIN' if rcode else 'A'} {q}", "dns": {"query": q, "rcode": rcode, "type": "RESPONSE"}})
            elif port == 8080:
                path = random.choice(["/api/v1/items", "/api/v1/cart", "/healthz", "/api/v1/orders"])
                code = 503 if random.random() < err else 200
                lat = round(random.expovariate(1 / ms), 1)
                out.append({**base, "verdict": "FORWARDED", "summary": f"HTTP/1.1 GET http://{d['name']}{path}",
                            "http": {"method": "GET", "url": f"http://{d['name']}{path}", "code": None, "ms": None, "type": "REQUEST"}})
                out.append({**base, "t": t + lat / 1000, "src": d, "dst": s, "reply": True, "verdict": "FORWARDED",
                            "summary": f"HTTP/1.1 {code} {lat:.0f}ms (GET http://{d['name']}{path})",
                            "http": {"method": "GET", "url": f"http://{d['name']}{path}", "code": code, "ms": lat, "type": "RESPONSE"}})
            else:
                out.append({**base, "verdict": "FORWARDED", "summary": "TCP Flags: ACK, PSH", "flags": ["ACK"]})
    out.sort(key=lambda f: f["t"])
    return out[-history:] if history else out


def traffic_metrics(cluster, namespace):
    if namespace != "shop":
        return []
    key = lambda n: _ep(n, 0)["name"] if n.startswith("world:") else n if "/" in n else f"shop/{n}"
    return [{"from": key(s), "to": key(d), "rps": rps if port == 8080 else 0.0, "errors_rps": round(rps * err, 3) if port == 8080 else 0.0,
             "p95_ms": round(ms * 3, 1) if port == 8080 else None, "drops_ps": rps if drop else 0.0, "drop_reasons": {drop: rps} if drop else {}}
            for s, d, port, rps, err, ms, drop in _traffic_edges(cluster)]


def throttling(cluster):
    """In the shape throttling.parse gives: the THROTTLED workloads, a little noise per refresh."""
    out = {}
    for ns, name, kind, *_ in CATALOG:
        if name in THROTTLED:
            now, peak, secs = THROTTLED[name]
            now = min(peak, now * random.uniform(0.8, 1.2))
            c = {"now": now, "peak": peak, "secs": secs}
            out[(ns, kind, name)] = {**c, "containers": {name: dict(c)}}
    return out


def argo_managed(cluster, app):
    """Argo CD's managed-resources answer for the drifted app: live and desired states as JSON strings."""
    if (cluster, app["name"]) != ("prod-us-east-1", "postgres"):
        return []
    ns = app["destination"]
    sts = lambda mem, tuning: {"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": {"name": "postgres", "namespace": ns, "labels": {"app": "postgres"}},
                               "spec": {"replicas": 1, "serviceName": "postgres", "template": {"spec": {"containers": [{
                                   "name": "postgres", "image": "postgres:16.2", "resources": {"requests": {"memory": mem}, "limits": {"memory": mem}},
                                   "env": [{"name": "POSTGRES_SHARED_BUFFERS", "value": tuning}]}]}},
                                   "volumeClaimTemplates": [{"metadata": {"name": "data"}, "spec": {"resources": {"requests": {"storage": "50Gi" if mem == "2Gi" else "100Gi"}}}}]}}
    old = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "postgres-tuning-old", "namespace": ns}, "data": {"shared_buffers": "512MB"}}
    j = json.dumps
    return [{"kind": "StatefulSet", "namespace": ns, "name": "postgres", "modified": True,
             "normalizedLiveState": j(sts("2Gi", "512MB")), "predictedLiveState": j(sts("4Gi", "1GB"))},
            {"kind": "ConfigMap", "namespace": ns, "name": "postgres-tuning-old", "modified": True, "normalizedLiveState": j(old), "predictedLiveState": "null"},
            {"kind": "Service", "namespace": ns, "name": "postgres", "modified": False, "liveState": j({"kind": "Service"}), "targetState": j({"kind": "Service"})}]


def apm(service, environment, pct, ms):
    """slo.counts() in demo mode: per window, requests, errors, and minutes with traffic, down and slow."""
    a = APM.get(service)
    if not a:
        return {w: {"requests": 0, "errors": 0, "minutes": 0, "down": 0, "slow": 0, "resolution_ms": 60000} for w in ("1h", "7d", "28d")}
    r = _rng("apm", service, environment)
    out = {}
    for w, secs in (("1h", 3600), ("7d", 7 * 86400), ("28d", 28 * 86400)):
        minutes = int(secs / 60 * (1 if w == "1h" else r.uniform(0.97, 0.995)))
        down_mins, days_ago = a["incident"] or (0, 99)
        incident = down_mins if secs >= days_ago * 86400 else 0
        requests = int(minutes * a["rpm"] * r.uniform(0.9, 1.1))
        out[w] = {"requests": requests, "errors": int(requests * a["err"] * r.uniform(0.8, 1.2)) + incident * a["rpm"] // 2,
                  "minutes": minutes, "down": incident + int(minutes * a["err"] * 0.2),
                  "slow": int(minutes * a["slow"] * r.uniform(0.85, 1.15)) + incident // 2, "resolution_ms": 60000}
    return out
