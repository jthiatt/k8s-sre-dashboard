# Guide

Setup, configuration and how each feature works. The [README](../README.md) has the summary.

## Run it against your clusters

```bash
uv run python -m dashboard.app               # every context in your kubeconfig
KUBE_CONTEXTS=prod-us,prod-eu uv run python -m dashboard.app
```

Each kubeconfig context is a cluster. An unreachable cluster shows a banner; the rest still load.
In a pod, it uses its ServiceAccount: apply [`deploy/rbac.yaml`](../deploy/rbac.yaml) (read-only, no Secrets) and set `CLUSTER_NAME`.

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
| `actions.namespaces`, `actions.argocdNamespace` | where the dashboard's service account may change things: RoleBindings in just those namespaces (plus patching Applications in `argocd`) instead of everywhere. Empty: everywhere, kube-system and the dashboard's own namespace included. Actions in other namespaces then fail with the API's 403, whatever the policy says |
| `networkPolicy.enabled`, `.ingressNamespace`, `.from` | on: only the ingress controller's namespace (required with an ingress) and the peers in `from` may reach the dashboard; without an ingress, nothing in the cluster (port-forward still works). Egress stays open |
| `ingress.enabled` | off by default; [`values.yaml`](../charts/k8s-sre-dashboard/values.yaml) has an oauth2-proxy example. Don't expose it without SSO |

See [`values.yaml`](../charts/k8s-sre-dashboard/values.yaml) for the rest. The chart shows the cluster it runs in;
for several clusters, run it on a laptop with your kubeconfig (above) or install it in each cluster.

Contexts that authenticate with an exec plugin (`aws eks get-token`, `gke-gcloud-auth-plugin`) need that CLI in the
image, so on a laptop running it with `uv` is simpler.

**It can read every pod's logs**, so turn on [sign-in](#sign-in-and-roles) (the chart's `auth.enabled`) or keep it
on localhost.

**Upgrade with your values file** (`-f my-values.yaml`), not `--reuse-values`: that reuses the last release's values
and skips the chart's new defaults, so settings that are on by default in a newer chart, such as `networkPolicy`,
stay off. With Helm 3.14 or later, `--reset-then-reuse-values` also picks them up.

### More than one replica

One replica means an upgrade or a node drain takes the dashboard down for a moment, and ends open terminals and chats.
For more, give it Redis:

```sh
helm upgrade sre charts/k8s-sre-dashboard -f my-values.yaml --set replicaCount=2 --set redis.enabled=true
```

`redis.enabled` runs a small Redis next to it: a generated password, no persistence, reachable only from the dashboard.
Or point `redis.existingSecret` at a Secret whose `url` key is your own (`redis://:password@host:6379/0`; `rediss://`
for TLS). The chart refuses `replicaCount` above 1 without one. With Redis (`REDIS_URL`), any replica serves any
request:

| Shared through Redis | |
|---|---|
| Chat conversations | the history, proposals and the "still answering" lock; kept 4 hours after the last message |
| Terminals | the shell stays on the replica that opened it; keystrokes and resizes sent to another reach it over pub/sub |
| Sign-ins | the list on the Access page |
| Explain answers | so a second replica doesn't ask Claude again (a day) |
| Builds | one replica creates each built workload |

Updates roll one pod at a time, and a PodDisruptionBudget keeps one up during drains. A terminal or chat answer
streaming from the pod being replaced still ends: reopen it (a chat keeps its history). API caches stay per replica,
so each replica reads the API server, GitHub and Splunk on its own, and so do the stream and terminal limits.

### What each section needs

| Section | Needs | If it's missing |
|---|---|---|
| Workloads | read access to pods, events, apps/v1 | – |
| Usage, efficiency | [metrics-server](https://github.com/kubernetes-sigs/metrics-server) | shows "no metrics"; cost uses requests only |
| Cost history, trends | `OPENCOST_URL` and/or `PROMETHEUS_URL` | one live sample, with a note saying so |
| Security | Trivy Operator in the cluster | "not scanned" |
| Pipelines | Argo CD Applications in the cluster; `GITHUB_TOKEN` for CI runs | apps without CI history |
| CPU throttling | `PROMETHEUS_URL` scraping the kubelet's cAdvisor metrics | "–", and an estimate on the Resources tab |
| Traffic | Cilium with Hubble Relay, `HUBBLE_RELAY_URL`; Hubble metrics in `PROMETHEUS_URL` for 5-minute rates | the section says how to configure it; edge details without 5-minute numbers |
| Status | `SPLUNK_REALM`, `SPLUNK_API_TOKEN` (API, read) and the k8s-health agents | a setup note |
| SLOs | `SPLUNK_REALM`, `SPLUNK_API_TOKEN` (API, read), and workloads sending traces to Splunk APM | a setup note |

### Configuration

| Variable | Default | |
|---|---|---|
| `DEMO` | off | `1` for demo data |
| `KUBE_CONTEXTS` | all contexts | comma-separated kubeconfig contexts to show |
| `KUBE_CONNECT_TIMEOUT_SECONDS` / `KUBE_TIMEOUT_SECONDS` | `3` / `10` | per API call; a cluster that fails to connect is skipped for 30s so it can't slow every page |
| `HOST`, `PORT` | `127.0.0.1`, `8080` | dev server bind address; set `HOST=0.0.0.0` only behind auth |
| `COST_CPU_CORE_HOURLY` | `0.031611` | your blended price per core-hour (default: OpenCost's) |
| `COST_MEM_GB_HOURLY` | `0.004237` | price per GiB-hour |
| `COST_GPU_HOURLY` | `0.95` | price per GPU-hour (default: OpenCost's) |
| `COST_GPU_HOURLY_BY_MODEL` | – | per model, matched against the node's GPU product label: `A100=2.93,H100=4.10,T4=0.53` |
| `RIGHTSIZE_HEADROOM` | `1.3` | suggested request = usage × this |
| `OPENCOST_URL` | – | OpenCost's API (`http://opencost.opencost:9003`), or `context=url,context=url` for one per cluster |
| `HUBBLE_RELAY_URL` | in a pod: `hubble-relay.kube-system.svc:80` | Hubble Relay's gRPC address (plaintext), same per-cluster form as `PROMETHEUS_URL` |
| `TRAFFIC_MAX_STREAMS` | `20` | live Traffic streams open at once (each holds a relay connection) |
| `PROMETHEUS_URL` | – | Prometheus with cAdvisor metrics (`http://prometheus-server.monitoring`), same per-cluster form |
| `HISTORY_CACHE_SECONDS` | `600` | how long OpenCost/Prometheus results are reused |
| `ARGOCD_URL`, `ARGOCD_TOKEN` | – | Argo CD's API and a read-only token, for diffs on an app's page (same per-cluster form as `PROMETHEUS_URL`) |
| `GITHUB_TOKEN` | – | read access to Actions on your repos; without it, public repos only at 60 requests/hour |
| `SPLUNK_REALM`, `SPLUNK_API_TOKEN` | – | turns on Status and SLOs; the other k8s-health status variables (`DETECTOR_MATCH`, `HISTORY_DAYS`, …) work too |
| `SLO_AVAILABILITY`, `SLO_SUCCESS_RATE`, `SLO_LATENCY`, `SLO_LATENCY_THRESHOLD` | `99.9`, `99.5`, `99`, `p99 500ms` | SLO targets for workloads without their own annotations (see [SLOs](#slos)) |
| `SLO_DOWN_ERROR_RATE` | `0.05` | a minute counts as down for availability when at least this share of its requests failed |
| `LOG_MAX_STREAMS` | `20` | most containers one merged log follows at once (one thread each) |
| `AUTH_PROXY` | off | `true`: trust the auth proxy's user header; requests without it get 401 |
| `AUTH_USER_HEADERS` / `AUTH_GROUPS_HEADERS` | `X-Forwarded-*` or `X-Auth-Request-*` (Email, User, Groups), one family per request | the headers your proxy sets **and strips from the client's request**; first present wins. With the defaults, a request carrying both families is refused (one came from the client). Set them to exactly your proxy's headers; the chart does |
| `AUTH_SIGN_IN_URL` / `AUTH_SIGN_OUT_URL` | `/oauth2/start` / `/oauth2/sign_out` | where the UI sends you to sign in (`?rd=` is added) and out |
| `ACCESS_POLICY` | – | JSON file of roles and bindings (see [Sign-in and roles](#sign-in-and-roles)); editable on the Access page if the app can write it |
| `LDAP_URL` (and `LDAP_*`) | – | look up groups in LDAP; see [Sign-in and roles](#sign-in-and-roles) and `dashboard/ldap.py` |
| `ACCESS_POLICY_CONFIGMAP` | – | `namespace/name` of a ConfigMap (key `access.json`) holding the policy instead, editable on the Access page; until it loads, nobody signed in has a role |
| `WRITE_ALLOW` | nobody | without `ACCESS_POLICY`: emails and groups allowed to make changes and open terminals, comma-separated (the chart's `actions.writeAllow`) |
| `ACTIONS_ENABLED` | off | `true`: restart, scale, delete pod, Argo CD sync and rollback (see [Actions](#actions)) |
| `TERMINAL_ENABLED` | off | `true` (with `ACTIONS_ENABLED`): shells in running pods (see [Terminal](#terminal)) |
| `TERMINAL_MAX_SESSIONS` | `10` | terminals open at once (each holds a server thread) |
| `PROD_CONTEXT_PATTERN` | `prod` | regex; on matching clusters an action needs the object's name typed |
| `MAX_REPLICAS` | `100` | the most a scale action may set |
| `MAX_STREAMS`, `MAX_STREAMS_PER_USER` | `40`, `8` | live views open at once (log follows, traffic, terminals, chat, Explain), in all and per user; each holds one of the 64 server threads, so the rest stay free for everything else. Past either: 429 |
| `ALLOWED_IMAGE_REGISTRIES` | any | comma-separated registry prefixes (`ghcr.io/acme,registry.internal:5000`) that Update image, fix pull requests, New workload and chat proposals may use; Docker Hub short names count as `docker.io/library/...`; images built from Git always pass (chart: `actions.allowedImageRegistries`) |
| `ANTHROPIC_API_KEY` | – | turns on **Explain this** (see [Explain with Claude](#explain-with-claude)) |
| `EXPLAIN_MODEL` / `EXPLAIN_LOG_LINES` | `claude-opus-5-5` / `120` | model, and log lines per container sent |
| `CHAT_MAX_TOOL_CALLS` / `CHAT_MAX_TOKENS` | `40` / `600000` | per-conversation limits for the troubleshooting chat |
| `MAX_CPU` / `MAX_MEMORY` | `16` / `64Gi` | per-container ceilings for Resize |
| `GITOPS_TOKEN` | `GITHUB_TOKEN` | token with contents and pull-request write access to your GitOps repos, for fix pull requests |
| `DASHBOARD_URL` | – | this dashboard's URL, linked from fix pull requests |
| `RUNBOOKS_DIR` | `./runbooks` | one or more directories separated by `:`; a later directory's file replaces an earlier one's with the same name |

### CronJobs and Jobs

A CronJob is **degraded** when its last finished run failed, or when it hasn't succeeded for more than twice its
usual interval (estimated from the gaps between its recent runs, plus 5 minutes). Its Jobs appear as runs on the
CronJob, not as separate workloads. Batch pods only count toward cost while they're running.

### Sign-in and roles

Turn on `auth.enabled` in the Helm chart and an [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/) sidecar
becomes the only way in: the dashboard listens on localhost in the pod and the Service points at the proxy. It
signs people in with a password (basic auth), OAuth (GitHub, Google, GitLab…) or any OIDC provider (Okta, Entra ID,
Keycloak, Dex…), and the top bar shows who's signed in, with a **Sign out** link.

```sh
# basic auth: bcrypt password lines and a cookie secret
htpasswd -nB ana > htpasswd
kubectl create secret generic sre-auth --from-file=htpasswd --from-literal=cookie-secret=$(openssl rand -hex 16)
```

```yaml
auth:
  enabled: true
  provider: htpasswd               # or oidc, github, google, ...
  existingSecret: sre-auth         # cookie-secret, plus client-secret for OAuth/OIDC or htpasswd for basic auth
  htpasswdGroups: [sre-admins]     # groups every htpasswd user is in
  # provider: oidc
  # oidcIssuerUrl: https://acme.okta.com
  # clientId: sre-dashboard
  # redirectUrl: https://sre.example.com/oauth2/callback
  # extraArgs: [--scope=openid email profile groups]   # GitHub: --github-org=acme
access:
  teams:                           # a team's namespaces (patterns allowed)
    shop: [shop, shop-*]
    payments: [payments]
  orgs:                            # an org's teams
    commerce: [shop, payments]
  bindings:
    - {role: admin, groups: [sre-admins]}
    - {role: admin, users: [ana@acme.io]}
    - {role: lead, groups: [commerce-architects], orgs: [commerce]}
    - {role: developer, groups: [team-shop], teams: [shop], clusters: [staging*]}
    - {role: viewer, groups: [team-shop], teams: [shop], clusters: [prod-*]}
```

**Roles.** Once someone is signed in, `access` decides what they may do. A role is a set of permissions:

| Permission | Lets you | Limited by a binding's namespaces |
|---|---|---|
| `view` | Overview, Workloads, logs, Cost, Security, Pipelines, Traffic, Explain | yes |
| `actions` | restart, scale, sync, rollback… (needs `actions.enabled`) | yes |
| `terminal` | shells in pods (needs `actions.terminal`) | yes |
| `status` | the Status page | no: it's about the whole cluster |
| `runbooks` | Runbooks | no |

Five roles are built in, from widest to narrowest:

| Role | Permissions | Usually bound to |
|---|---|---|
| `admin` | everything | everywhere (SRE, platform) |
| `lead` | `view`, `actions`, `terminal`, `status`, `runbooks` | an org: every namespace of every team in it (staff engineers, architects) |
| `developer` | the same | a team's namespaces |
| `viewer` | `view`, `status`, `runbooks` | read-only: a team's or an org's namespaces (`teams:`/`orgs:`), or prod |
| `observer` | `status`, `runbooks` | non-technical people (managers, support, product): the cluster pages, no objects |

`teams` name a team's namespaces and `orgs` name an org's teams, so bindings say `teams: [shop]` or `orgs: [commerce]`
instead of listing namespaces, and a new namespace only has to be added to its team. Add your own roles, or redefine
any but `admin`, under `roles`, e.g.
`oncall: [status, runbooks, view]`. Bindings give a role to users (their email, or their htpasswd name) and to groups (as
the IdP names them, or from LDAP, below).

**LDAP groups.** If your IdP already reads LDAP (Dex's or Keycloak's LDAP connector), its groups arrive with sign-in
and bindings can use them as they are. Otherwise (basic auth, GitHub, Google), the dashboard can look up each user's
groups in LDAP itself, and add them to the ones sign-in sent:

```yaml
ldap:
  enabled: true
  url: ldaps://ldap.acme.io
  bindDN: cn=sre-dashboard,ou=services,dc=acme,dc=io   # read-only service account
  existingSecret: sre-ldap                            # key bind-password
  userBase: ou=people,dc=acme,dc=io                   # found by mail, userPrincipalName or uid
  # AD logon names: userFilter: "(|(mail={user})(sAMAccountName={local}))" with domains: [acme.io]
  # groupBase: ou=groups,dc=acme,dc=io                # without memberOf: search groups that list the user
access:
  teams: {engineering: [eng-api, eng-web]}
  bindings:
    - {role: developer, groups: [ENG_DEVS], teams: [engineering]}
    - {role: observer, groups: [FINANCE, SUPPORT]}
```

`{local}` (the part before `@`) ignores the domain, so it's used only for sign-ins from `ldap.domains`
(`LDAP_DOMAINS`) and names without one: otherwise `ana@gmail.com` would get the directory's `ana`'s groups.

A group is known by its `cn`. Answers are cached for 5 minutes (`ldap.cacheSeconds`). If LDAP stops answering, a
user's last answer is used for up to an hour and then none, so access only ever narrows; the Access page shows the
error. Check access and the hover on your name show which groups came from LDAP. `ldap.caConfigMap` names a
ConfigMap with `ca.crt` for a private CA, and `ldap.startTLS` upgrades `ldap://`.

A binding with `namespaces`, `teams`, `orgs` and/or `clusters` (shell-style patterns: `prod-*`) limits its role to
them. Bind
per environment, as above: the shop team develops in `shop` on staging and can only look at it in prod. A developer
(or a lead) sees only their namespaces everywhere in the UI: workloads, logs, cost (cluster totals are their namespaces' sum),
findings, the Argo CD apps that deploy there, and traffic. They can act and open shells only where their binding
allows, and still read the cluster-wide Status and Runbooks pages. Chat (`c`) works too, scoped the same way: its tools
list only their namespaces and refuse others, and a proposal is checked against their permissions when approved.
Bindings add up, and one without namespaces or clusters applies everywhere.

Someone signed in with no role sees **No access**, and the denial is audited. Hover over the name in the top bar to
see your groups, roles, permissions and namespaces.

**The Access page** (`9`, for admins: the `access` permission, which only `admin` has unless a role of yours adds
it) shows the policy and, with `access.editable: true` in the chart, edits it:

```yaml
access:
  editable: true                   # a ConfigMap the dashboard updates (a Role lets it update just that one)
  bindings:                        # the seed, on install; afterwards the Access page is the source of truth
    - {role: admin, groups: [sre-admins]}
```

- Edit bindings, teams, orgs and your own roles in tables; **Check access** shows what a user and their groups
  would get, with your unsaved changes; **People seen** lists who has signed in since the app started, with their
  roles and namespaces (including people who see "No access", so you can add them).
- Saving validates the whole policy, refuses a change that would take away your own access to the page, and
  refuses a stale edit (someone saved since you loaded it). It applies at once and is audited (`access-update`,
  with the bindings added and removed).
- Helm upgrades keep the page's edits (the values only seed the ConfigMap); delete the ConfigMap to reseed from the
  values. Edits made with `kubectl edit` are picked up within 15 seconds, and one that doesn't parse is ignored,
  keeping the last good policy (the page shows why).
- Without `editable`, the page shows the policy from the values read-only. Outside the chart, point
  `ACCESS_POLICY` at a file the app can write, or `ACCESS_POLICY_CONFIGMAP` at a ConfigMap.

Without `access.bindings`, everyone signed in may view, and only the people and groups in `WRITE_ALLOW` (the
chart's `actions.writeAllow`) may act or open terminals. The chart refuses `actions.enabled` with sign-in and no
bindings, `access.editable` or `actions.writeAllow`, and refuses a `github`, `google` or `gitlab` provider that admits
any account (`auth.emailDomains: ["*"]` with no `--github-org`-style restriction in `auth.extraArgs`). Without sign-in on a laptop, you are admin with your kubeconfig's permissions (audited as
`local:<user>`). Without sign-in in a pod, everyone may view and nobody may act. Outside the chart, set
`ACCESS_POLICY` to a JSON file shaped like `access`; a mistake in it (an unknown role or permission) stops the app
at start.

Every change someone tries, allowed or denied, and every refused sign-in, is a JSON line on stdout:

```json
{"ts": "2026-12-05T21:40:31.286+00:00", "audit": true, "user": "ana@acme.io", "groups": ["sre"], "action": "restart",
 "cluster": "prod-us-east-1", "namespace": "shop", "kind": "Deployment", "name": "checkout", "result": "ok"}
```

Each change to an object is also a Kubernetes Event on it (`reason: SreDashboardRestart`, `sre-dashboard: ana@acme.io
restart`; a Warning when denied or failed), so it shows on the object's Events tab here and in `kubectl get events` (not `kubectl describe`, which matches by UID). Events
expire (an hour by default), so ship the stdout lines for a lasting record. `AUDIT_EVENTS=false` turns them off.

**Your own proxy instead.** If an ingress `auth-url`, Google IAP or another proxy already signs people in, set
`AUTH_PROXY=true` and the dashboard takes the user from its headers (`AUTH_USER_HEADERS`, `AUTH_GROUPS_HEADERS`).
Only do this when the proxy is the only way in: anyone who can reach the pod directly can send those headers. Limit
the pod's ingress to your ingress controller with a NetworkPolicy. With ingress-nginx:

```yaml
extraEnv:
  - {name: AUTH_PROXY, value: "true"}
  - {name: AUTH_SIGN_IN_URL, value: "https://auth.example.com/oauth2/start"}
ingress:
  enabled: true
  className: nginx
  hosts: [sre.example.com]
  annotations:
    nginx.ingress.kubernetes.io/auth-url: https://auth.example.com/oauth2/auth
    nginx.ingress.kubernetes.io/auth-signin: https://auth.example.com/oauth2/start?rd=$scheme://$host$escaped_request_uri
    nginx.ingress.kubernetes.io/auth-response-headers: X-Auth-Request-Email,X-Auth-Request-Groups
    nginx.ingress.kubernetes.io/proxy-buffering: "off"
```

oauth2-proxy only sends groups with `--set-xauthrequest` and a provider that returns them (`--oidc-groups-claim`).

### Actions

With `ACTIONS_ENABLED=true`, people [allowed to make changes](#sign-in-and-roles) can act on what they're looking at:

| Action | Where | Key | Does |
|---|---|---|---|
| Restart | Deployment, StatefulSet, DaemonSet | `r` | `kubectl rollout restart` (bumps the pod template's `restartedAt`) |
| Scale | Deployment, StatefulSet | `s` | sets replicas through the `scale` subresource |
| Delete pod | a workload's Pods tab | `d` | its controller replaces it |
| Sync | Argo CD app | | syncs to the target revision (sets the Application's `operation`, as the Argo CD API does) |
| Roll back | Argo CD app, a deploy-history entry | | syncs to that revision. Refused while auto-sync is on, since Argo CD would undo it |
| Update image | Deployment, StatefulSet, DaemonSet (workload page, Security) | | sets one container's image (`kubectl set image`), optionally requiring non-root; shows the rollout with a **Roll back** button. Refused when an Argo CD app with auto-sync manages it: change the image in Git instead |
| Resize | Deployment, StatefulSet, DaemonSet (Resources tab) | | sets one container's CPU and memory requests and limits; see [Resizing](#resizing) |
| Autoscale | Deployment, StatefulSet (Resources tab) | | creates or changes the workload's HPA, or removes it; see [Autoscaling](#autoscaling) |
| VPA | same | | creates, changes the mode of, or removes the workload's VerticalPodAutoscaler |
| Open fix PR | Argo CD-managed workload (workload page, Security) | | a pull request in the app's Git repo that changes the image; see [Fix pull requests](#fix-pull-requests) |
| Terminal | a running pod (Pods tab) | `t` | a shell in the pod, with `TERMINAL_ENABLED` too; see [Terminal](#terminal) |
| New workload | Workloads and GPUs pages | | a Deployment or Job from an image or a Git repo, with `CREATE_WORKLOADS_ENABLED` too; see [New workloads](#new-workloads) |

Every action asks first, naming the cluster, namespace and object. On clusters matching `PROD_CONTEXT_PATTERN` you
type the name to confirm (the API checks this too). Every attempt is written to the [audit log](#sign-in-and-roles).
In a cluster, also apply [`deploy/rbac-actions.yaml`](../deploy/rbac-actions.yaml): `patch` on workloads, their `scale`
and Argo CD Applications, `delete` on pods, create/patch/delete on HPAs and VPAs, nothing else. Bind it per namespace
with RoleBindings to limit where actions work. With the Helm chart, `--set actions.enabled=true` does both.

### New workloads

With `CREATE_WORKLOADS_ENABLED=true` as well as `ACTIONS_ENABLED` (chart: `actions.createWorkloads`), **New
workload…** on the Workloads and GPUs pages creates a Deployment (keeps running) or a Job (runs to completion) in a
namespace where you may make changes. Requests equal limits. GPUs are optional: ask for some and the pod gets the GPU
taint's toleration, and a node selector if you pick a model. The dialog shows what it will cost before you create it,
the free GPUs of each model, and warnings (more GPUs than are free, more than one node has). Guardrails:

- **Jobs stop** after a time limit you pick (at most `MAX_JOB_HOURS`, 72) and are deleted an hour after they
  finish, so a forgotten run can't hold a GPU for days.
- **At most `MAX_GPUS`** (8) GPUs per workload, CPU and memory within `MAX_CPU` and `MAX_MEMORY`.
- No privilege escalation, no ServiceAccount token, labelled `app.kubernetes.io/managed-by: sre-dashboard` and
  annotated with who created it. The namespace's Pod Security level still applies.
- Production clusters ask for the name typed, as every action does, and every attempt is audited.

**From an image:** any image reference with a tag.

**From a Git repo** (needs `BUILD_REGISTRY`): point it at a repo and a branch or tag. The repo must have:

1. a `Dockerfile` or `Containerfile` (at the root, or a path you give),
2. a stage named **`test`** that runs the unit tests (`FROM base AS test` then `RUN pytest`, `go test ./...`, ...),
3. unit test files (`test_*.py`, `*_test.go`, `*.test.ts`, `*Test.java`, `*_spec.rb`, ...).

For GitHub repos the dashboard checks these as you type and refuses a repo that fails them. For other Git hosts the
build checks them. The build is a Job in the same namespace (`build-<name>-<id>`, with its logs on the Workloads
page), or in `BUILD_NAMESPACE` when that's set. It clones the branch, builds the `test` stage with rootless [Podman](https://podman.io)
so the tests run, and stops there if any fail. Only then does it build the image and push it to
`BUILD_REGISTRY/<namespace>/<name>:<id>`. When the build succeeds, the dashboard creates your Deployment or Job with
that image (it checks every 15 seconds; a build that finished more than 10 minutes ago is left alone, so deleting
the workload sticks). [sre-dashboard-demo-app](https://github.com/jthiatt/sre-dashboard-demo-app) is a repo to try:
`main` passes, `failing-test` stops at the tests, `no-tests` is refused.

| Variable | |
|---|---|
| `BUILD_REGISTRY` | where builds push (`ghcr.io/acme/builds`); unset turns Git builds off |
| `BUILD_PULL_REGISTRY` | where nodes pull the same images from, if that differs |
| `BUILD_PUSH_SECRET` | a `kubernetes.io/dockerconfigjson` Secret, in the namespace(s) builds run in, for pushing |
| `BUILD_NAMESPACE` | run every build in this one namespace (chart: `actions.build.namespace`). **Recommended**: a build runs the repo's own code (its tests) in a pod that needs Pod Security `privileged`, so keep it away from your teams' namespaces. The chart adds a NetworkPolicy there: nothing may connect in, and builds may reach only DNS, public addresses (Git hosts, registries) and `actions.build.egressTo` (an in-cluster registry, matched by its pods' labels: NetworkPolicy never sees a Service IP) — not the API server, cluster services or cloud metadata |
| `BUILD_RUNTIME_CLASS` | a RuntimeClass for build pods, e.g. `gvisor` or `kata`, to sandbox them (chart: `actions.build.runtimeClass`) |
| `BUILD_INSECURE_REGISTRY` | `true` for a plain-HTTP registry |
| `BUILD_SIGNING_KEY` | signs the workload each build Job carries; the dashboard deploys only build Jobs it signed, shaped like the ones New workload makes. The chart generates it. Unset: a key per process, so a build still running across a restart isn't deployed |
| `BUILD_IMAGE`, `BUILD_GIT_IMAGE` | Podman (`quay.io/podman/stable:v6.2.1`, run as its `podman` user) and git |
| `BUILD_TIMEOUT_MINUTES` | `60` |

Podman runs as user 1000, not privileged, with vfs storage and chroot isolation (no `/dev/fuse`). Rootless Podman
needs seccomp and AppArmor `Unconfined` to create its own user namespace, so namespaces at Pod Security `baseline` or `restricted` reject the build pod. Private
repos aren't supported yet: the clone has no credentials. Creating needs `create` on deployments and jobs: the chart
adds it with `actions.createWorkloads`; without the chart apply [`deploy/rbac-create.yaml`](../deploy/rbac-create.yaml).
What you create isn't in Git: move it to your app's repo to keep it.

### Terminal

With `TERMINAL_ENABLED=true` as well as `ACTIONS_ENABLED`, a running pod's **Terminal** button (or `t` on its row)
opens a shell in it, like `kubectl exec -it <pod> -- sh`: a real terminal in the page (colors, cursor keys, tab
completion, Ctrl-C, vi), sized to the window. It runs `bash` when the image has it and `sh` otherwise, with
`TERM=xterm-256color`; pick the container for pods with more than one (the `kubectl.kubernetes.io/default-container`
annotation, else the first, is the default). An image without a shell (distroless) gets a hint to use
`kubectl debug` with an ephemeral container instead.

It's off by default even with actions on: a shell can read whatever the pod mounts, Secrets included, and reach
whatever the pod can. The same people who may make changes can open one, production clusters need the pod's name
typed, and opening and closing (with how long it lasted) go to the [audit log](#sign-in-and-roles). What's typed
isn't logged, since it can hold passwords and tokens. Only the person who opened a terminal can type into it; it
ends when the shell exits or the tab closes. In a cluster, also apply
[`deploy/rbac-terminal.yaml`](../deploy/rbac-terminal.yaml) (`pods/exec`); with the Helm chart,
`--set actions.enabled=true,actions.terminal=true` does both.

### Resizing

A workload's **Resources** tab shows, per container, the CPU and memory requests and limits next to peak usage, with
up to two recommendations:
- **From usage:** peak usage (p95 when Prometheus history is configured) × `RIGHTSIZE_HEADROOM`; memory limit equal to
  the request; no CPU limit, since it throttles. After an OOMKill, usage stops at the limit, so the memory limit goes
  up by half.
- **From the VPA:** its target, when a VerticalPodAutoscaler covers the workload.

**Apply…** opens Resize pre-filled; **Edit…** starts from the current values. The dialog shows the monthly cost change
and warns about a memory limit below peak use (OOM), a CPU limit close to peak use (throttling), and a limit below
its request. Afterwards a banner tracks the rollout, with **Roll back the sizes**. Resize is refused where Argo CD
auto-sync would revert it: change those in Git.

With the VPA installed (`autoscaling.k8s.io`), the tab can create one in **Off** mode (recommend only, the default),
switch it to Initial, Recreate or Auto, or remove it. Auto and Recreate are refused alongside an HPA on CPU or memory,
since the two would fight. Without the VPA, the tab says so and uses the dashboard's own numbers. The chat can
propose a resize (e.g. more memory for an OOMKilled container) or a VPA, and you can adjust the numbers when
approving.

### CPU throttling

A container with a CPU limit gets a quota every 100ms period. When it uses the quota up early, the kernel pauses it
until the next period. Requests wait, health checks time out, and average CPU use can still look low. The dashboard
measures this from cAdvisor's counters in Prometheus, per container:

- **Throttled:** the share of CPU periods the container was paused in. The list shows the p95 over the last hour, so a
  burst a few minutes ago still shows. "now" is the last 5 minutes.
  `rate(container_cpu_cfs_throttled_periods_total[5m]) / rate(container_cpu_cfs_periods_total[5m])`
- **CPU-seconds lost per second:** `rate(container_cpu_cfs_throttled_seconds_total[5m])`, summed over the pods.

A workload shows its worst container on its worst pod. Only current pods count, so after a rollout removes a limit,
the workload drops off the list. 5% of periods or more is a warning, 25% or more is serious.

Where it shows:
- **Overview:** the most throttled workloads.
- **Workloads:** a sortable **CPU throttled** column, and a **CPU throttled** filter.
- **Resources tab:** each container's numbers, with a warning and **Remove CPU limit…**, which keeps the request.
- **Chat:** Claude sees it when it looks into latency or timeouts.

A container without a CPU limit can't be throttled and shows "no limit". Some runtimes (cri-dockerd, for example
minikube with the Docker driver) label only the pod's cgroup, so there the numbers are for the whole pod.

Without Prometheus, throttling isn't measured, and the Resources tab falls back to an estimate (CPU use near the
limit). The kubelet serves the same counters at `/metrics/cadvisor`, but reading them takes `nodes/proxy`, which is
far more access than a read-only dashboard should have, so there's no fallback.

### GPUs

A pod that asks for a GPU (`nvidia.com/gpu`, `amd.com/gpu`) holds it whole, busy or not. A notebook left open over
the weekend costs as much as a training run. The **GPUs** page (`8`) shows every GPU workload you can see:

- **GPUs and model**, from the pod spec and the node's `nvidia.com/gpu.product` label.
- **Busy now and over 24 hours:** the share of time a kernel ran (`DCGM_FI_DEV_GPU_UTIL`), and GPU memory in use.
- **Cost and idle cost:** GPUs × price per GPU-hour, and the part of it the GPUs spent doing nothing.
- **A verdict:** under 10% busy over 24 hours is **Idle** (scale it to 0, or share or shrink the GPU), under 40% is
  **Underused**. The workload's page shows the same warning, and the Cost page puts it first among the suggestions.
- **GPU nodes** (for people who can see whole clusters): GPUs no pod holds, and what they cost. An empty GPU node is
  usually the biggest waste of all.

The **Overview** has an **Idle GPUs** panel: idle and underused GPU workloads by idle cost, then GPU nodes with
unallocated GPUs. It shows whenever something in your scope has a GPU.

GPU cost is part of every workload's cost, the Cost page totals and namespace totals. With OpenCost, its GPU cost is
used when it has one.

Utilization needs NVIDIA's [DCGM exporter](https://github.com/NVIDIA/dcgm-exporter) (the GPU Operator installs it)
scraped by the Prometheus in `PROMETHEUS_URL`. The dashboard reads the pod from `exported_namespace`/`exported_pod`,
as the default ServiceMonitor leaves it, or from `namespace`/`pod` with `honorLabels`. Without it, GPUs and cost
still show, marked "not measured". MIG slices don't report utilization. Listing GPU nodes needs `list` on nodes,
which the chart's ClusterRole includes.

### Autoscaling

The Resources tab also shows the workload's HorizontalPodAutoscaler: current replicas against min and max, each
metric's current and target utilization, and any condition that's failing. The Workloads list shows the HPA range
under Ready and marks one **at max**, which means it wants more replicas than it's allowed.

**Autoscale…** creates an `autoscaling/v2` HPA (min, max up to `MAX_REPLICAS`, a CPU target and an optional memory
target, as % of the request); **Change…** edits it and **Stop autoscaling…** removes it, leaving replicas where they
are. Autoscale is refused when a container has no request for the metric (utilization can't be measured) and beside
a VPA in Auto or Recreate mode. For an Argo CD app it reminds you to drop `spec.replicas` from Git (or ignore it), so a
sync doesn't fight the HPA. Scale still works on an autoscaled workload, but warns that the HPA will change it back.
The chat can propose autoscale, e.g. a higher max for an HPA stuck at its limit.

### Argo CD without its UI

Everyone works with Argo CD through the dashboard, with the roles above, so nobody needs an Argo CD account or Argo
CD RBAC of their own: a developer sees the apps that deploy to their namespaces, and syncs, rolls back or refreshes
one only if every object it manages is in their namespaces (an app with cluster-scoped objects, or deploying to
another cluster, needs someone who may act everywhere); a viewer only sees them. Argo CD's own RBAC can't tell these
people apart, since the dashboard talks to it as one account.

**Sync windows** are honoured: with `ARGOCD_URL` and `ARGOCD_TOKEN` set, the dashboard asks Argo CD whether a window
allows a sync now (allow and deny windows, `manualSync`, time zones) and refuses a sync or rollback it wouldn't
allow. Without them it can't evaluate the windows, so it refuses to sync apps whose project has any: sync those in
Argo CD, or set the token (read-only is enough).
An app's page (Pipelines, then the app) shows:

- **Resources:** every object the app manages, its sync status and health (with Argo CD's message), problems first.
  Objects no longer in Git are marked; workloads link to their page (pods, logs, events).
- **Errors:** the app's conditions (`SyncError`, `ComparisonError`, ...) and the **last sync**: who started it,
  the revision, and each object's result, failures first.
- **Differences from Git**, per object, as Argo CD's Diff tab shows them (Secret values are never shown).
- **Events**, and the existing deploy history, CI runs and fix PRs.
- **Refresh** (compare with Git now) and **Hard refresh** (render the manifests again), which don't need a typed name
  in production because they change nothing; **Sync**, optionally pruning what's no longer in Git; **Roll back**.
  All are checked against the namespace the app deploys to, and audited.

Everything but the diff comes from the Application objects, which the dashboard already reads. The diff needs
Argo CD's API, because only Argo CD renders Git into manifests. Give it one read-only account, once:

```sh
kubectl -n argocd patch cm argocd-cm --type merge -p '{"data":{"accounts.sre-dashboard":"apiKey"}}'
kubectl -n argocd patch cm argocd-rbac-cm --type merge -p '{"data":{"policy.csv":"g, sre-dashboard, role:readonly\n"}}'
argocd account generate-token --account sre-dashboard   # into your Secret as argocd-token
```

```yaml
argocd:
  url: http://argocd-server.argocd   # in-cluster; with server.insecure (TLS at the ingress), else its https URL
existingSecret: sre-dashboard        # with argocd-token (or argocd.token, for a quick try)
```

Then the Argo CD UI can be left without an ingress, for admins only.
If an existing `policy.csv` is set, add the `g, sre-dashboard, role:readonly` line to it instead of replacing it.

### Fix pull requests

For a workload deployed by Argo CD, the lasting fix for a vulnerable image is a change in Git: a patch on the cluster
would be reverted by auto-sync, or drift from Git otherwise. **Open fix PR…** finds where the image is set under the
Application's source path:
- **Kustomize:** the `images:` entry (`newTag`, `newName`, `digest`), in the overlay or the bases it pulls in
- **Helm:** `repository` and `tag` in the Application's value files (or `values.yaml`)
- **Plain manifests:** the container's `image:`

It only proceeds when there's exactly one place to change; otherwise it says where it looked. The confirmation
shows the repo, the file, the one-line diff and the CVEs fixed before anything is written. The dashboard then edits
that one value as text (comments and formatting stay), commits it to a new `sre-dashboard/…` branch from the
tracked branch, and opens a pull request listing the CVEs and who asked. It never pushes to the tracked branch and
never merges.

The workload's Pipeline tab and the Pipelines page list these pull requests: open, merged and waiting for a sync,
or deployed (Argo CD synced the merge commit). The troubleshooting chat proposes a fix PR instead of **Update image**
for Argo-managed workloads. Needs `GITOPS_TOKEN` (or `GITHUB_TOKEN`) with contents and pull-request write access to
the repo. GitHub only; a Helm chart installed from a chart repository can't be changed this way.

### Explain with Claude

With `ANTHROPIC_API_KEY` set, degraded or down workloads and pods that aren't running get an **Explain this** button.
The dashboard sends Claude one bounded snapshot:
- the workload's status, replicas, resources and conditions
- its pods' states and recent events
- the failing pod's last 120 log lines, for the current and the previous container
- its last Argo CD sync and CI run
- the runbooks that match

It never sends Secrets or environment variables (the dashboard doesn't read them), and log values that look like
credentials (`password=…`, `Authorization: Bearer …`) are masked. The answer streams in as likely cause, evidence
(quoted lines), next steps and runbook links. It's kept per pod and restart count, so clicking again costs nothing
until the pod restarts. The fixed instructions are marked for prompt caching. A request Claude's safety checks
decline is retried on Anthropic's recommended fallback model (`fallbacks: "default"`).

Explanations are a starting point; check the quoted evidence before acting.

### Troubleshooting chat

Press <kbd>c</kbd>, or type `:chat why is checkout restarting?`, to open a chat about whatever you're viewing (it
starts with that cluster, namespace and workload). Claude investigates with read-only tools:
- cluster overview and workload lists
- one workload's status, pods, events, cost, and its last Argo CD sync and CI run
- pod logs (bounded, credentials masked)
- recent deploys, Trivy findings, the status page
- runbook search and full runbooks

It looks for a matching runbook before proposing a fix, cites the log lines and events it relied on, and offers to
draft a runbook when none matches. No tool can read Secrets or environment variables.

With a definite root cause, Claude can **propose** one of the [actions](#actions) (restart, scale, delete pod, update image, Argo CD sync or
rollback), stating the cause, the evidence, the runbook step, and the expected effect and risk. Nothing runs until
you approve it. Approval opens the same confirmation as the buttons (prod-looking clusters need the name typed) and
goes through the same `ACTIONS_ENABLED` and write-allowlist checks. Proposals are only offered to people who can
make changes. Every proposal, approval, rejection and result is in the audit log with the conversation id. After an
action runs, Claude checks whether it worked.

Conversations are kept in memory for 4 hours, belong to the person who started them, and stop at
`CHAT_MAX_TOOL_CALLS` tool calls or `CHAT_MAX_TOKENS` tokens. The instructions and tool definitions are cached.

### Traffic

**Traffic** (`7`, or `:traffic checkout`) and each workload's **Traffic** tab show live flows from Hubble for a
namespace or one workload:
- **A service map:** workloads as nodes, with peers outside the namespace (other namespaces, DNS, the host, the
  internet by DNS name) as outlined nodes. Edges are drawn client → server, thicker for more flows, amber when 5xx
  responses reach 1% and red and dashed when flows are dropped. Dots travel along the edges as flows arrive (not with
  reduced motion). Hover or focus an edge or node for its numbers; click a workload to open its Traffic tab.
- **Flows/s, dropped/s, HTTP 5xx and p95 latency** over the last 60 seconds.
- **A live flow table** (pause, show only drops, HTTP errors or DNS failures, filter by text), and **Connections**,
  the map as a table, with 5-minute request rate, error rate, p95 latency and drops/s per edge from Hubble's
  Prometheus metrics when they exist.

![Traffic: the Connections tab with 5-minute Prometheus numbers](img/traffic-connections.png)

The chat has a `traffic` tool too, so it can tell a NetworkPolicy drop (`POLICY_DENIED`) from a failing service.

Hubble needs:
- **Relay:** `hubble.relay.enabled=true`. In a pod, the dashboard dials `hubble-relay.kube-system.svc:80`; allow that in
  any NetworkPolicy around the dashboard. From a laptop: `kubectl port-forward -n kube-system svc/hubble-relay 4245:80`
  and `HUBBLE_RELAY_URL=localhost:4245`.
- **HTTP details:** Hubble only sees requests that go through Cilium's proxy, which an L7 rule turns on (see
  [examples/traffic-lab.yaml](../examples/traffic-lab.yaml)). Note that Envoy retries some 5xx responses, so random
  failures can be hidden.
- **Metrics** (optional): `hubble.metrics.enabled` with
  `httpV2:labelsContext=source_namespace,source_workload,destination_namespace,destination_workload` and
  `drop:sourceContext=workload-name;destinationContext=workload-name`, scraped by the Prometheus in `PROMETHEUS_URL`.

The protobuf messages in `dashboard/hubble_pb` are generated from Cilium's API; `dashboard/hubble_pb/__init__.py`
says how to regenerate them.

### Merged logs

`logs <workload>` (or **All pods' logs** on a workload) streams every pod and container in one view, each line tagged
with its pod. History is fetched per pod and merged by timestamp; after that, lines interleave as they arrive. Pods
from a rollout or reschedule join within about 10 seconds, and deleted pods' streams end. Running pods are followed
first when there are more than `LOG_MAX_STREAMS` containers.

### Linking CI to deploys

An Argo CD Application's CI repo is its `sre-dashboard/ci-repo: owner/repo` annotation, or its GitHub source repo.
In GitOps the source is usually a config repo, so set the annotation to the **app** repo. A run is marked
**deployed** when its commit is the synced revision, or its short SHA appears in a deployed image tag
(tag images with the commit SHA and this just works).

### SLOs

The SLOs page (`o`, or `:slos`) covers workloads instrumented with Splunk Observability APM: three SLIs, each against
its target, with the error budget left over rolling 7 and 28 days. A workload's SLOs tab adds the last hour.

| SLI | Good ÷ total |
|---|---|
| Success rate | requests without an error ÷ all requests |
| Availability | minutes up ÷ minutes with traffic. A minute is down when at least 5% of its requests failed (`SLO_DOWN_ERROR_RATE`) |
| Latency | minutes whose p99 (or p90, p50) stayed at or under the threshold ÷ minutes with traffic |

Minutes without traffic don't count either way. The numbers come from APM's `service.request` histogram (counts split
by `sf_error`; latency percentiles from requests without an error), read per minute in one SignalFlow job per service.
The dashboard folds the minutes into hourly totals, so the 7- and 28-day windows roll by the hour. The first read covers
28 days (about 9 seconds per service, at most 4 services at once); after that, every 2 minutes it reads only the last
hour or two. The newest 2 minutes are left out because APM data arrives late. Orgs still on APM's older
`service.request.count` metrics aren't supported yet.

The error budget is what the target allows to go wrong: with a 99.5% success-rate target and 1,000,000 requests in 28
days, 5,000 may fail. For availability and latency it's minutes of the whole window: a 99.9% target allows about 10
minutes in 7 days and 40 in 28, however many minutes had traffic, so a new or quiet service isn't breached by its
first bad minute. The page shows how much is left, in requests or minutes, or how far it's overspent. A
workload is *at risk* when either window has under a quarter of its budget left, and *budget spent* when either is
overspent.

**Which workloads.** The APM service name comes from, first match: the `slo.sre-dashboard/service` annotation,
`OTEL_SERVICE_NAME` or `service.name` in `OTEL_RESOURCE_ATTRIBUTES` on a container, or an OpenTelemetry operator
`instrumentation.opentelemetry.io/inject-*` annotation (the service is then named after the workload).
`deployment.environment` in `OTEL_RESOURCE_ATTRIBUTES`, or `slo.sre-dashboard/environment`, picks one APM environment;
otherwise all of them count.

**Targets belong to the team that owns the workload.** They're annotations in its manifest, so they're reviewed and
versioned with the workload, and Argo CD deploys them:

```yaml
metadata:
  annotations:
    slo.sre-dashboard/availability: "99.9"
    slo.sre-dashboard/success-rate: "99.5"
    slo.sre-dashboard/latency: "99"                 # % of minutes under the threshold
    slo.sre-dashboard/latency-threshold: "p99 300ms" # p50, p90 or p99; ms or s
```

Targets are percentages from 50 to under 100 (100% leaves no budget). Missing ones use the chart's `slo.*` defaults
and are marked "default" on the page; a value that doesn't parse is ignored, with the reason shown on the workload.

### How cost is estimated

Pick a window (1d, 7d, 30d) on the Cost page. Each cluster uses the best source it has:

| Source | Cost | Rightsizing | Trend |
|---|---|---|---|
| **OpenCost** (`OPENCOST_URL`) | its allocations (`/allocation/compute`, per controller), as a monthly rate | the window's average usage | daily (hourly for 1d) per cluster and namespace |
| **Prometheus** (`PROMETHEUS_URL`) | max(request, average usage) × your prices | **p95** per pod over the window | daily usage cost |
| **both** | OpenCost, falling back to Prometheus for workloads OpenCost hasn't attributed | p95 from Prometheus | OpenCost |
| **neither** | max(request, current usage) × your prices, the OpenCost model on one metrics-server sample | current usage | – |

Average usage is total core-seconds (and byte-seconds) divided by the time the workload could have run: the window,
but no longer than it has existed or than Prometheus has data. So a Deployment created yesterday isn't averaged
over 30 days. Pods are matched to workloads by name, so pods from old ReplicaSets still count. Each suggestion says
which numbers it came from; one built on a single sample or an average says to check p95 before cutting requests.
A container with a limit and no request is counted at its limit, as Kubernetes schedules it.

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
