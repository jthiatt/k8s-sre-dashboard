---
title: CoreDNS
services: coredns, kube-dns
tags: dns, networking
---
# CoreDNS

Cluster DNS. When it's down, almost everything that talks to another service fails with `no such host` or timeouts.

## Is DNS actually broken?

k8s-health resolves `kubernetes.default.svc.<clusterDomain>.` from its own pod every minute. To test from anywhere:

```bash
kubectl run dnstest --rm -it --restart=Never --image=busybox:1.36 -- nslookup kubernetes.default
```

## Triage

```bash
kubectl -n kube-system get deploy coredns
kubectl -n kube-system logs -l k8s-app=kube-dns --tail=100
```

- **Pods not ready / crash-looping**: check the logs for a bad `Corefile` (after an edit to the `coredns` ConfigMap)
  or a `loop` plugin error (the node's `/etc/resolv.conf` points back at CoreDNS).
- **Panics** (k8s-health fails on any `coredns_panics_total` increase): capture the logs and restart the pods.
- **Timeouts under load**: scale CoreDNS up (or enable the proportional autoscaler), and consider NodeLocal DNSCache.
  High query volume is often `ndots:5` making every external lookup try 5 search domains first.
- **Upstream failures** (`SERVFAIL` for external names only): the upstream resolver (VPC resolver) is the problem.
  On AWS, check you aren't hitting the per-ENI packet limit of the VPC resolver.
