---
title: Argo CD
services: argocd
tags: gitops, deploys, cd
---
# Argo CD

Deploys everything from Git. When it's unhealthy, deploys stall but running workloads are unaffected.

## Work queue over 100 (k8s-health rule)

The application controller can't keep up with reconciliations.

```bash
kubectl -n argocd logs sts/argocd-application-controller --tail=200 | grep -i -E 'error|timeout|slow'
```

- Raise `controller.status.processors` / `controller.operation.processors`, or **shard** the controller
  (`controller.replicas` > 1) on big installs.
- A single huge app (thousands of resources) or a repo-server that's slow to render (big Helm charts, Kustomize
  with remote bases) backs everything up. Check repo-server latency and give it more CPU or replicas.

## An app is OutOfSync or Degraded

- **OutOfSync with auto-sync off**: someone needs to sync, or a manual change in the cluster is drifting from Git. Diff it:
  ```bash
  argocd app diff <app>
  ```
- **Degraded**: Argo is reporting the health of the app's resources. Open the workload in this dashboard; the cause
  (crash loop, failed pull, unready pods) is on the workload page.
- **Sync failed**: the operation message is on the **Pipelines** view. Usually an invalid manifest or a webhook rejecting it.

## Roll back

Prefer reverting the commit in Git. For an emergency with auto-sync off: `argocd app rollback <app> <history-id>`.
