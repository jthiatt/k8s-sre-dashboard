---
title: Node NotReady
services: kubernetes
triggers: nodelost, nodenotready
tags: nodes, kubelet, capacity
---
# Node NotReady

A node has stopped reporting healthy. k8s-health's `nodes/ready` check fails when more than `maxNotReady` nodes
(older than 5 minutes) aren't Ready.

## Triage

```bash
kubectl get nodes -o wide | grep -v ' Ready'
kubectl describe node <node> | sed -n '/Conditions/,/Addresses/p'
```

| Condition | Meaning |
|---|---|
| `Ready=Unknown` | The kubelet stopped posting status: node down, network partition, or kubelet crashed. |
| `MemoryPressure` / `DiskPressure` / `PIDPressure` | The node is evicting pods to protect itself. |
| `NetworkUnavailable` | The CNI isn't ready on this node; see [Cilium](#/runbooks/cilium). |

## Fix

- On a managed node group, **replace the node** rather than repairing it: cordon, drain, terminate.
  ```bash
  kubectl cordon <node>
  kubectl drain <node> --ignore-daemonsets --delete-emptydir-data
  ```
- For disk pressure, find what's filling the disk (images, container logs, emptyDir volumes) before the next node fills too.
- If several nodes go NotReady together, suspect something shared: the control plane, the CNI, or an AZ.
