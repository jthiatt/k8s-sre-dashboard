---
title: Container OOMKilled
triggers: oomkilled
tags: memory, pods, resources, jvm
---
# Container OOMKilled

The container used more memory than its `limits.memory` and the kernel killed it (exit code 137).
If the **node** ran out of memory instead, you'll see pods **evicted** rather than OOMKilled.

## Confirm

```bash
kubectl -n <ns> get pod <pod> -o jsonpath='{range .status.containerStatuses[*]}{.name}{"\t"}{.lastState.terminated.reason}{"\n"}{end}'
kubectl -n <ns> top pod <pod> --containers
```

The workload page shows memory usage against its request; if usage sits near the limit, the limit is too low
or the app is leaking.

## Fix

1. **Stop the bleeding**: raise the memory limit (and request) in Git and let Argo sync. Keep request equal to limit
    for memory on critical services, so they're never the first chosen under node pressure.
2. **JVM apps**: make sure the heap is sized from the container limit, not the node:
    `-XX:MaxRAMPercentage=75 -XX:+ExitOnOutOfMemoryError`. A large cache warmed at startup is a classic cause.
3. **Leak or real growth?** If memory climbs steadily until the kill, it's a leak: take a heap profile.
    If it spikes on specific requests, cap the work per request (batch size, page size).
4. Watch restarts for an hour after the change.
