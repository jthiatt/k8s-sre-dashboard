---
title: Cilium
services: cilium
triggers: networkunavailable
tags: cni, networking, ebpf
---
# Cilium

The CNI: pod networking, network policy and (optionally) kube-proxy replacement. If the agent on a node is down,
new pods there can't get networking, and existing ones may lose policy enforcement.

## Triage

```bash
kubectl -n kube-system get ds cilium
kubectl -n kube-system exec ds/cilium -- cilium-dbg status --verbose
```

- **Agent not ready on one node**: read its logs (open the pod's logs in this dashboard). Often an API server
  connectivity problem or a kernel feature missing after a node image change.
- **eBPF map over 90% full** (a k8s-health rule): new connections or policy entries start failing. Raise the map size
  (`bpf.mapDynamicSizeRatio` or the specific map's size in the Helm values) and roll the agents.
- **Drops**: find out what's being dropped and why:
  ```bash
  kubectl -n kube-system exec ds/cilium -- cilium-dbg monitor --type drop
  ```
  `Policy denied` means a NetworkPolicy blocks it; check recent policy changes in Git.
- **Operator down**: IP allocation for new nodes stops. Restart it; it's stateless.
