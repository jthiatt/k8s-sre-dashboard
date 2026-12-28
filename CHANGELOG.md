# Changelog

## 0.3.1

Upgrade with your values file (`helm upgrade ... -f my-values.yaml`). Nothing to change before you upgrade.

### Fixes

- The SLOs page said it refreshes from Splunk every 5 minutes; it's every 2 (#154, #155).

### Dependencies

- anthropic 2.25.0, markdown-it-py 4.4.0, protobuf 7.37.1; fakeredis 2.42.0 for the tests (#156).

## 0.3.0

Upgrade with your values file (`helm upgrade ... -f my-values.yaml`). Nothing to change before you upgrade.

### New

- **SLOs** for workloads instrumented with Splunk Observability APM (#143, #144): availability, latency and success
  rate, with the SLI now and over rolling 7 and 28 days and the error budget left in each window. A new SLOs page
  (key `o`), worst budget first, and an SLOs tab on each instrumented workload.
  - Teams set their own targets with `slo.sre-dashboard/*` annotations on the workload; missing ones use the chart's
    `slo.*` values (99.9% availability, 99.5% success rate, 99% of minutes with p99 at or under 500 ms).
  - Workloads are found by `OTEL_SERVICE_NAME`, `service.name` in `OTEL_RESOURCE_ATTRIBUTES`, an OpenTelemetry
    operator inject annotation, or `slo.sre-dashboard/service`.
  - Needs `SPLUNK_REALM` and `SPLUNK_API_TOKEN` (already used by the Status page), and traces reaching APM: in the
    Splunk OTel Collector chart, `splunkObservability.tracesEnabled: true`.
  - Availability and latency budgets are a share of the whole window (99.9% of 28 days: about 40 minutes), so a new
    or quiet service isn't breached by its first bad minute (#147, #148).
  - Reads per-minute data from APM's `service.request` histogram and keeps hourly totals. The first read takes about
    9 seconds per service, at most 4 at once, and adds about 5 MB of memory; refreshes read only the last hour or two
    (#145, #146).
  - `examples/slo-lab.yaml` runs the demo app with a load generator that spends its budgets slowly.

## 0.2.1

Upgrade with your values file (`helm upgrade ... -f my-values.yaml`).

### Before you upgrade

- **Sync windows** (#110, #138): an Argo CD sync or rollback the app's sync windows don't allow now is refused. With
  `ARGOCD_URL` and `ARGOCD_TOKEN` set, Argo CD decides; without them, apps whose AppProject has any sync windows can't
  be synced from the dashboard (sync them in Argo CD, or set the token; read-only is enough). The read role gains
  `get` on `appprojects`; apply `deploy/rbac.yaml` again if you don't use the chart.

### Fixes

- **An API server outage could OOM-kill the dashboard** (#140, #141). Requests waiting on a hung API server each
  fetched the whole cluster when it came back; now one request fetches and the rest share its result, and a failure
  is shared for 5 seconds. Peak memory after a 40-second outage, in a test with a 7.6 MB pod list: 339–499 MB before,
  153–168 MB after.
- Argo CD sync and rollback honour AppProject sync windows (#110, #138).

### New

- **Recent changes** on the Access page, for admins (#117, #139): every change tried, allowed or not, newest first.
  Shared across replicas through Redis when it's set.

## 0.2.0

The first tagged release. Earlier installs came from `main` (the `edge` image, or the chart from Git, which always
said 0.1.0). This release fixes security problems found in a review of the whole dashboard (#102–#118). **Upgrade if
you run an earlier build**, and read *Before you upgrade* first.

Upgrade with your values file (`helm upgrade ... -f my-values.yaml`), not `--reuse-values`: that skips new defaults,
such as the NetworkPolicy below.

### Before you upgrade

These can stop the chart rendering, or change who may do what, until you set them:

- **No access policy now means no one may make changes** (#104, #121). With sign-in on and actions on, set
  `access.bindings`, `access.editable`, or `actions.writeAllow` (users and groups who may act). Before, everyone who
  could sign in got actions and the terminal. The chart refuses to render until one is set.
- **Open sign-in is refused** (#104, #121). With `auth.provider` github, google or gitlab, the chart now requires
  `auth.emailDomains` or a `--github-org`, `--github-team`, `--github-user`, `--gitlab-group` or `--google-group` in
  `auth.extraArgs`. Before, anyone with an account on that provider could sign in.
- **A NetworkPolicy is on by default** (#115, #130). Without an ingress, nothing in the cluster may reach the
  dashboard (port-forward still works). With `ingress.enabled`, set `networkPolicy.ingressNamespace` to your ingress
  controller's namespace, or the chart refuses to render. `networkPolicy.enabled: false` turns it off.
- **LDAP** (#108, #125): the default user filter is now `(|(mail={user})(userPrincipalName={user})(uid={user}))`. If
  you use `sAMAccountName={local}`, list the email domains it's for in `ldap.domains`.
- **Identity headers** (#107, #124): with the default header settings, a request that carries both
  `X-Forwarded-*` and `X-Auth-Request-*` identity headers is refused, and groups come from one header only.
- **Upgrades roll** instead of recreating the pod.

### Security fixes

- **Build Jobs could make the dashboard create any workload** (#102, critical). With Git builds on
  (`actions.createWorkloads` and a build registry), anyone allowed to create a Job in any namespace could have the
  dashboard's service account create a privileged workload, audited under a user they named. The dashboard now
  deploys only build Jobs it signed (`BUILD_SIGNING_KEY`, generated by the chart), and only workloads shaped like the
  ones New workload makes.
- **Runbooks could run script in the dashboard** (#103, high). Raw HTML in a runbook was rendered, so whoever could
  edit a runbook (a repo, a ConfigMap, Helm values) could act as anyone who opened it. HTML in runbooks now shows as
  text.
- **Without a policy, every signed-in user could act** (#104, high); see *Before you upgrade*.
- Security headers on every response: a Content-Security-Policy, no framing, `nosniff`, a same-origin referrer
  (#105).
- Images in Claude's answers aren't shown, so text planted in logs can't make the browser send data elsewhere (#106).
- Identity headers from one source only; groups are never merged (#107).
- LDAP's `{local}` filter matched any domain's user of the same name (#108).
- Build pods: `BUILD_NAMESPACE` runs every build in one namespace, fenced off by a NetworkPolicy (no API server,
  cluster services or cloud metadata), and `BUILD_RUNTIME_CLASS` sandboxes them (#109).
- Argo CD sync, rollback and refresh: a namespace-scoped user needs every namespace the app touches; apps with
  cluster-scoped objects or another cluster need someone who may act everywhere (#110, part).
- `actions.namespaces` grants write access only in the namespaces listed, instead of the whole cluster (#111).
- `ALLOWED_IMAGE_REGISTRIES` limits where images may come from (#112).
- Long-lived views (logs, terminals, traffic, chat) are capped in all and per user, so they can't take every server
  thread (#113).
- Log endpoints take only Kubernetes names and a bounded tail (#114).
- CI actions and base images are pinned by digest (#116).

### New

- **More than one replica** (#118): set `replicaCount` and `redis.enabled` (or `redis.existingSecret`). Chat,
  terminals, sign-ins, Claude's answers and build deploys are shared through Redis; updates roll one pod at a time
  behind a PodDisruptionBudget.
- **Audit Events** (#117, part): each change is also a Kubernetes Event on the object, shown on its Events tab.
- Git builds use rootless Podman.
