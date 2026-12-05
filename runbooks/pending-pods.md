---
title: Pods stuck Pending
triggers: pending, unschedulable
tags: scheduling, capacity, nodes
---
# Pods stuck Pending

The scheduler can't place the pod on any node. k8s-health reports this as `pods/scheduling` failing once a pod
waits longer than `podScheduling.maxPendingSeconds`.

## Find out why

```bash
kubectl -n <ns> describe pod <pod> | sed -n '/Events/,$p'
kubectl get events -A --field-selector reason=FailedScheduling --sort-by=.lastTimestamp | tail
```

The `FailedScheduling` message lists what each node failed on:

- **`Insufficient cpu` / `Insufficient memory`**: no node has room for the pod's **requests**. Check whether the
  autoscaler (Cluster Autoscaler or Karpenter) is scaling up and why not (max size, instance quotas). Over-requested
  workloads on the **Cost** view are often the real reason the cluster is "full".
- **`didn't match Pod's node affinity/selector`** or **`untolerated taint`**: the pod only fits nodes that don't exist.
- **`pod has unbound immediate PersistentVolumeClaims`**: the PVC can't be provisioned; check the StorageClass and CSI driver.
- **`node(s) didn't match pod topology spread constraints`**: too few zones or nodes for the spread rules.
