# k8s-sre-dashboard

[![ci](https://github.com/jthiatt/k8s-sre-dashboard/actions/workflows/ci.yaml/badge.svg)](https://github.com/jthiatt/k8s-sre-dashboard/actions/workflows/ci.yaml)

One place to run Kubernetes on a bad day, keyboard-first like k9s, in a browser. It shows every cluster's workloads,
what they cost (GPUs included), what they're vulnerable to, how they were built and deployed, their logs, live traffic,
service status, SLOs and error budgets, and the runbook for what's broken. It can also fix things: restart, scale, resize, roll back, sync
Argo CD, open a fix pull request, open a shell, or deploy a new workload from a Git repo with tests. Sign-in with
roles, teams and LDAP groups decides who sees and changes what, and every change is audited.

## What it does

| | |
|---|---|
| **Overview** | What needs attention now: degraded workloads, incidents, critical CVEs, CPU throttling, idle GPUs; health, usage and cost per cluster |
| **Workloads** | Deployments, StatefulSets, DaemonSets, CronJobs and Jobs: readiness, restarts, usage against requests, throttling, cost, CVEs; pods, events, spec |
| **Resources** | Requests and limits against peak use per container, CPU throttling, a recommendation to apply, HPA and VPA |
| **Logs** | One pod, or every pod of a workload merged by timestamp, live; regex filter, errors only, previous container, download |
| **Terminal** | A shell in a running pod, in the page (opt-in) |
| **Cost** | Monthly cost per workload, namespace and cluster over 1, 7 or 30 days, with trends, idle spend and rightsizing (OpenCost, Prometheus, or requests × your prices) |
| **GPUs** | GPU workloads with model, utilization (DCGM) and cost; idle and underused GPUs flagged; GPU nodes nobody is using |
| **Security** | Trivy Operator CVEs ranked by risk with the fix that clears the most, failed security checks, secrets baked into images |
| **Pipelines** | Argo CD apps joined to the GitHub Actions runs that built them; an app page that replaces Argo CD's UI (resources, diff from Git, errors, refresh, sync, rollback) |
| **Traffic** | Live Hubble flows and a service map: rates, errors, latency, policy drops |
| **Status** | The [k8s-health](https://github.com/jthiatt/k8s-health) status page: service state, 30-day uptime, incidents |
| **SLOs** | Availability, success rate and latency for workloads instrumented with Splunk APM: the SLI now and over 7 and 28 days, and the error budget left. Teams set their own targets with annotations |
| **Runbooks** | Markdown runbooks, linked from failing pods and status services |
| **Explain and chat** | Claude reads a failing workload's logs, events and last deploy and says what's wrong; a chat investigates with read-only tools and proposes fixes you approve |
| **Actions** | Restart, scale, delete pod, update image, resize, autoscale, Argo CD sync and rollback, fix pull requests. Confirmed, name typed on production, audited |
| **New workload** | A Deployment or Job, with or without GPUs, from an image or a Git repo. A repo needs a Dockerfile `test` stage and unit tests: rootless Podman runs them first and nothing deploys if they fail |
| **Access** | Sign-in (OIDC, basic auth), roles (admin, lead, developer, viewer, observer, custom), teams and orgs scoped to namespaces, LDAP groups; edited on the Access page |

## Screenshots

**Overview**: what needs attention, across clusters.
![Overview: problems, critical vulnerabilities, CPU throttling, idle GPUs and clusters](docs/img/overview.png)

**Workloads**: health, usage, cost and vulnerabilities for every workload.
![Workloads](docs/img/workloads.png)

**A workload**: pods with logs, terminal and delete; tabs for events, resources, cost, security, pipeline and more.
![A workload's Pods tab](docs/img/workload-pods.png)

**Resources**: a CPU-throttled container and the fix to apply.
![Resources](docs/img/resources.png)

**Logs**: a workload's pods merged and followed.
![Logs](docs/img/logs.png)

**Terminal**: a shell in a pod.
![Terminal](docs/img/terminal.png)

**Cost**: totals, by namespace and per workload, with rightsizing.
![Cost](docs/img/cost.png)

**GPUs**: cost and utilization per GPU workload, idle notebooks first, and empty GPU nodes.
![GPUs](docs/img/gpu.png)

**New workload**: from a Git repo, checked for a test stage and unit tests before anything builds.
![New workload from a Git repo](docs/img/new-workload.png)

**Security**: CVEs ranked by risk, with the fix that clears the most.
![Security](docs/img/security.png)

**Pipelines**: Argo CD apps joined to their CI runs.
![Pipelines](docs/img/pipelines.png)

**An Argo CD app**: errors, resources and the diff from Git, without Argo CD's UI.
![An Argo CD app](docs/img/argo-app.png)

**Traffic**: a live service map; amber is errors, red and dashed is a policy drop.
![Traffic](docs/img/traffic.png)

**Status**: services per cluster with 30-day uptime.
![Status](docs/img/status.png)

**SLOs**: every APM-instrumented workload, worst error budget first.
![SLOs](docs/img/slos.png)

**A workload's SLOs**: the SLI now, over 7 and 28 days, and the budget left, against the targets its team set.
![A workload's SLOs tab](docs/img/workload-slos.png)

**Runbooks**: the OOMKilled runbook.
![Runbooks](docs/img/runbook.png)

**Access**: bindings, teams, orgs and roles, with a check of what any user gets.
![Access](docs/img/access.png)

Overview, GPUs, New workload, Pipelines, the Argo CD app, Status and SLOs use the `DEMO=1` data; the rest come from a local
Cilium cluster running the labs in `examples/`. Explain and chat need a Claude API key and aren't shown.

## Try it

```bash
uv sync
DEMO=1 uv run python -m dashboard.app        # http://localhost:8080
```

`DEMO=1` serves a seeded fake platform on three clusters, with a crash-looping service, a bad deploy, an
over-provisioned service, an idle GPU notebook and an Argo CD app that drifted from Git.

## Install

```bash
uv run python -m dashboard.app               # on a laptop: every context in your kubeconfig

helm install sre oci://ghcr.io/jthiatt/charts/k8s-sre-dashboard -n sre --create-namespace \
  --set clusterName=prod-us-east-1           # in a cluster: read-only, no Secrets, non-root
```

It can read every pod's logs, so turn on sign-in (`auth.enabled`) or keep it on localhost. Actions, the terminal and
creating workloads are off until you turn them on.

## Docs

The [guide](docs/GUIDE.md) covers setup and each feature:
[running it](docs/GUIDE.md#run-it-against-your-clusters) ·
[Helm](docs/GUIDE.md#in-the-cluster-with-helm) ·
[what each section needs](docs/GUIDE.md#what-each-section-needs) ·
[configuration](docs/GUIDE.md#configuration) ·
[sign-in and roles](docs/GUIDE.md#sign-in-and-roles) ·
[actions](docs/GUIDE.md#actions) ·
[new workloads](docs/GUIDE.md#new-workloads) ·
[terminal](docs/GUIDE.md#terminal) ·
[resizing](docs/GUIDE.md#resizing) ·
[CPU throttling](docs/GUIDE.md#cpu-throttling) ·
[GPUs](docs/GUIDE.md#gpus) ·
[SLOs](docs/GUIDE.md#slos) ·
[autoscaling](docs/GUIDE.md#autoscaling) ·
[Argo CD without its UI](docs/GUIDE.md#argo-cd-without-its-ui) ·
[fix pull requests](docs/GUIDE.md#fix-pull-requests) ·
[Explain](docs/GUIDE.md#explain-with-claude) ·
[chat](docs/GUIDE.md#troubleshooting-chat) ·
[traffic](docs/GUIDE.md#traffic) ·
[logs](docs/GUIDE.md#merged-logs) ·
[CI links](docs/GUIDE.md#linking-ci-to-deploys) ·
[cost](docs/GUIDE.md#how-cost-is-estimated) ·
[runbooks](docs/GUIDE.md#runbooks)

## Keyboard

`:` command line (`wl checkout`, `logs payments`, `rb dns`, `ctx staging`, `ns shop`, `gpu`) · `/` filter ·
`0`–`9` sections · `j`/`k` move · `Enter` open · `l` logs · `Esc` back · `?` help

## Development

```bash
uv run pytest --cov=dashboard   # CI requires 90% coverage
uv run pytest -m ui --browser-channel chrome   # browser tests on the demo data, using your Chrome
helm unittest charts/k8s-sre-dashboard   # chart tests (helm-unittest plugin)
```

Labs for trying features on a real cluster, in `examples/` (each one is a namespace; `kubectl delete ns` removes it):
- [`troubleshooting-lab.yaml`](examples/troubleshooting-lab.yaml): workloads broken in different ways (OOMKilled,
  missing configuration, a bad image tag, Pending, a failed Job, a pod that wedges, an image full of CVEs) for
  Explain, the troubleshooting chat and image fixes.
- [`traffic-lab.yaml`](examples/traffic-lab.yaml): services with HTTP errors and a policy drop, for Traffic (Cilium).
- [`pod-service-external.yaml`](examples/pod-service-external.yaml): one pod calling a Service in the cluster and two
  sites outside it, with the Cilium policy that makes HTTP paths and DNS names visible in Traffic.
- [`throttle-lab.yaml`](examples/throttle-lab.yaml): a busy container, a bursty one and one without a CPU limit, for
  CPU throttling (needs Prometheus scraping cAdvisor).

The browser tests (`tests/ui/`) load every view, the workload tabs, the `:` commands, keyboard navigation, log
streaming and filtering, and check that no page scrolls sideways at phone width. They fail on any console error.
Without Chrome, run `uv run playwright install chromium` once and drop `--browser-channel`. On failure in CI, the
Playwright traces are uploaded as an artifact (open one with `uv run playwright show-trace`).

The whole Kubernetes side goes through `kube.get(cluster, path)`, which returns the API's JSON. The demo source
fakes only that function, so every parser runs the same code in demo and live mode.
