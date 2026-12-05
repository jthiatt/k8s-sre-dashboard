---
title: Pod in CrashLoopBackOff
triggers: crashloopbackoff, error
tags: pods, restarts, troubleshooting
---
# Pod in CrashLoopBackOff

The container starts, exits, and the kubelet restarts it with an increasing back-off (up to 5 minutes).
The cause is almost always in the container's own output or its last exit code.

## Triage

1. **Read the previous container's logs.** The current container may not have logged anything yet.
    In the dashboard: open the pod's logs and turn on **Previous container**. Or:
    ```bash
    kubectl -n <ns> logs <pod> -c <container> --previous
    ```
2. **Check the exit code and reason.**
    ```bash
    kubectl -n <ns> get pod <pod> -o jsonpath='{.status.containerStatuses[*].lastState.terminated}'
    ```

    | Exit code | Usually means |
    |---|---|
    | 137 with reason `OOMKilled` | Out of memory. See [OOMKilled](#/runbooks/oomkilled). |
    | 137 without `OOMKilled` | Killed by SIGKILL: failed liveness probe, or eviction. |
    | 1 / 2 | The app exited with an error: config, missing secret, bad flag. Read the logs. |
    | 126 / 127 | Command not executable / not found: wrong entrypoint or image. |
    | 143 | SIGTERM: something asked it to stop (often a liveness probe). |
3. **Check events** for probe failures and mount errors: the workload's **Events** panel, or
    `kubectl -n <ns> describe pod <pod>`.

## Common causes

- **Config or secret missing**: a renamed ConfigMap key, an External Secret that hasn't synced. The logs say so in the first lines.
- **Liveness probe too aggressive**: the app is killed before it finishes starting. Add a `startupProbe`, or raise `initialDelaySeconds`.
- **Dependency unreachable at startup**: the app exits instead of retrying. Check the dependency, then fix the app to retry.
- **A bad release**: if it started with a deploy, roll back first and debug after. With Argo CD:
  ```bash
  argocd app history <app>
  argocd app rollback <app> <history-id>
  ```
  Auto-sync must be off for a rollback to stick; otherwise revert the commit in Git.
