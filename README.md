# k8s-sre-dashboard

[![ci](https://github.com/jthiatt/k8s-sre-dashboard/actions/workflows/ci.yaml/badge.svg)](https://github.com/jthiatt/k8s-sre-dashboard/actions/workflows/ci.yaml)

One place to run Kubernetes on a bad day: every cluster's workloads, what they cost, what they're vulnerable to,
how they were built and deployed, their logs, service status, and the runbook for what's broken. Keyboard-first,
like k9s, in a browser.

| Section | Shows | Source |
|---|---|---|
| **Overview** | What needs attention now: degraded workloads, active incidents, critical CVEs; per-cluster health, usage and cost | everything below |
| **Workloads** | Deployments, StatefulSets, DaemonSets, CronJobs and Jobs per cluster: readiness, restarts, CPU/memory used vs requested, pods, events; a CronJob's recent runs and whether it's overdue | Kubernetes API, metrics-server |
| **Cost** | Monthly estimate per workload, namespace and cluster; idle spend; rightsizing suggestions | requests + live usage × your prices |
| **Security** | Image CVEs per workload, ranked by risk, with remediation steps ordered by what each one clears | [Trivy Operator](https://aquasecurity.github.io/trivy-operator/) `VulnerabilityReport`s |
| **Pipelines** | Argo CD sync/health/history per app, joined to the GitHub Actions runs that built what's deployed | Argo CD `Application`s, GitHub API |
| **Status** | The [k8s-health](https://github.com/jthiatt/k8s-health) status page: each service's state, 30-day uptime, incidents | Splunk Observability Cloud |
| **Runbooks** | Searchable Markdown runbooks, linked from status services and from pod failure states | `runbooks/*.md` |
| **Logs** | Live-tailing pod logs with regex filter, errors-only, previous container, download | Kubernetes API |

## Try it

```bash
uv sync
DEMO=1 uv run python -m dashboard.app        # http://localhost:8080
```

`DEMO=1` serves a seeded fake platform on three clusters, so you can try every view without a cluster.
It includes a crash-looping (OOMKilled) service, a bad deploy stuck in ImagePullBackOff that came from a failed CI run,
and an over-provisioned search service.

## Run it against your clusters

```bash
uv run python -m dashboard.app               # every context in your kubeconfig
KUBE_CONTEXTS=prod-us,prod-eu uv run python -m dashboard.app
```

Each kubeconfig context is a cluster. An unreachable cluster shows a banner; the rest still load.
In a pod, it uses its ServiceAccount: apply [`deploy/rbac.yaml`](deploy/rbac.yaml) (read-only, no Secrets) and set `CLUSTER_NAME`.

```bash
docker run -p 127.0.0.1:8080:8080 -v ~/.kube/config:/kube/config:ro -e KUBECONFIG=/kube/config ghcr.io/jthiatt/k8s-sre-dashboard:edge
```

### In the cluster, with Helm

```bash
helm install sre oci://ghcr.io/jthiatt/charts/k8s-sre-dashboard -n sre --create-namespace \
  --set clusterName=prod-us-east-1
kubectl -n sre port-forward svc/sre-k8s-sre-dashboard 8080:80
```

One replica with a read-only ClusterRole (no Secrets), non-root and a read-only filesystem. Common values:

| Value | |
|---|---|
| `clusterName` | required; the name shown for this cluster |
| `cost.cpuCoreHourly`, `cost.memGbHourly` | your prices |
| `existingSecret` | Secret with `github-token` and/or `splunk-api-token` (or set `github.token` / `splunk.apiToken` inline) |
| `splunk.realm` | turns on the Status page |
| `runbooks.files` | your runbooks as `name.md: <markdown>`; a built-in with the same name is replaced |
| `runbooks.existingConfigMap` | or a ConfigMap of `*.md` files |
| `runbooks.gitSync.enabled`, `.repo`, `.subPath` | or keep a runbook repo synced by a git-sync sidecar |
| `ingress.enabled` | off by default; [`values.yaml`](charts/k8s-sre-dashboard/values.yaml) has an oauth2-proxy example. Don't expose it without SSO |

See [`values.yaml`](charts/k8s-sre-dashboard/values.yaml) for the rest. The chart shows the cluster it runs in;
for several clusters, run it on a laptop with your kubeconfig (above) or install it in each cluster.

Contexts that authenticate with an exec plugin (`aws eks get-token`, `gke-gcloud-auth-plugin`) need that CLI in the
image, so on a laptop running it with `uv` is simpler.

**The dashboard has no login.** It can read every pod's logs, so put it behind your SSO (for example oauth2-proxy) or keep it on localhost.

### What each section needs

| Section | Needs | If it's missing |
|---|---|---|
| Workloads | read access to pods, events, apps/v1 | – |
| Usage, efficiency | [metrics-server](https://github.com/kubernetes-sigs/metrics-server) | shows "no metrics"; cost uses requests only |
| Security | Trivy Operator in the cluster | "not scanned" |
| Pipelines | Argo CD Applications in the cluster; `GITHUB_TOKEN` for CI runs | apps without CI history |
| Status | `SPLUNK_REALM`, `SPLUNK_API_TOKEN` (API, read) and the k8s-health agents | a setup note |

### Configuration

| Variable | Default | |
|---|---|---|
| `DEMO` | off | `1` for demo data |
| `KUBE_CONTEXTS` | all contexts | comma-separated kubeconfig contexts to show |
| `KUBE_CONNECT_TIMEOUT_SECONDS` / `KUBE_TIMEOUT_SECONDS` | `3` / `10` | per API call; a cluster that fails to connect is skipped for 30s so it can't slow every page |
| `HOST`, `PORT` | `127.0.0.1`, `8080` | dev server bind address; set `HOST=0.0.0.0` only behind auth |
| `COST_CPU_CORE_HOURLY` | `0.031611` | your blended price per core-hour (default: OpenCost's) |
| `COST_MEM_GB_HOURLY` | `0.004237` | price per GiB-hour |
| `RIGHTSIZE_HEADROOM` | `1.3` | suggested request = usage × this |
| `GITHUB_TOKEN` | – | read access to Actions on your repos; without it, public repos only at 60 requests/hour |
| `SPLUNK_REALM`, `SPLUNK_API_TOKEN` | – | turns on Status; the other k8s-health status variables (`DETECTOR_MATCH`, `HISTORY_DAYS`, …) work too |
| `RUNBOOKS_DIR` | `./runbooks` | one or more directories separated by `:`; a later directory's file replaces an earlier one's with the same name |

### CronJobs and Jobs

A CronJob is **degraded** when its last finished run failed, or when it hasn't succeeded for more than twice its
usual interval (estimated from the gaps between its recent runs, plus 5 minutes). Its Jobs appear as runs on the
CronJob, not as separate workloads. Batch pods only count toward cost while they're running.

### Linking CI to deploys

An Argo CD Application's CI repo is its `sre-dashboard/ci-repo: owner/repo` annotation, or its GitHub source repo.
In GitOps the source is usually a config repo, so set the annotation to the **app** repo. A run is marked
**deployed** when its commit is the synced revision, or its short SHA appears in a deployed image tag
(tag images with the commit SHA and this just works).

### How cost is estimated

Each resource is billed at the larger of its request and its current usage, the OpenCost allocation model.
The difference between request and usage is idle spend. Usage is a point-in-time sample from metrics-server,
so treat rightsizing suggestions as a starting point and check p95 usage before cutting requests.

## Keyboard

`:` command line (`wl checkout`, `logs payments`, `rb dns`, `ctx staging`, `ns shop`) · `/` filter ·
`0`–`6` sections · `j`/`k` move · `Enter` open · `l` logs for the selected row · `Esc` back · `?` help

## Runbooks

Add a Markdown file to `runbooks/`. Optional front matter links it into the dashboard:

```markdown
---
title: CoreDNS
services: coredns, kube-dns     # matches status services and workload names
triggers: CrashLoopBackOff      # pod states that should suggest it
tags: dns, networking
---
```

## Development

```bash
uv run pytest --cov=dashboard   # CI requires 90% coverage
helm unittest charts/k8s-sre-dashboard   # chart tests (helm-unittest plugin)
```

The whole Kubernetes side goes through `kube.get(cluster, path)`, which returns the API's JSON. The demo source
fakes only that function, so every parser runs the same code in demo and live mode.
