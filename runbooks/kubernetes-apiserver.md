---
title: Kubernetes API server
services: kubernetes
tags: control-plane, apiserver, etcd
---
# Kubernetes API server

k8s-health's `kubernetes` service covers `apiserver/readyz`, the API server's metrics, DNS, node readiness and pod scheduling.
This runbook is for the API server itself.

## readyz failing

The check's error lists the failing readiness checks:

```bash
kubectl get --raw='/readyz?verbose' | grep -v '+'
```

- **`etcd`**: the API server can't reach etcd or etcd is slow. On a managed control plane (EKS, GKE, AKS), open a
  support case; you can't fix etcd yourself. Self-managed: check etcd member health and disk latency.
- **`informer-sync` / `poststarthook/*`**: the API server is still starting; usually clears within minutes.

## Slow or erroring API

Look at the dashboard's request rate by code and the latency SLI histogram:

- **Many 429s**: API Priority and Fairness is throttling. Find the noisy client:
  ```bash
  kubectl get --raw /metrics | grep apiserver_flowcontrol_rejected_requests_total
  ```
  Usual suspects are controllers stuck in a hot loop, or a CI job listing every pod in the cluster.
- **5xx**: often admission webhooks timing out. Check `apiserver_admission_webhook_rejection_count` and the webhook's pods.
  A webhook with `failurePolicy: Fail` and no healthy pods blocks every matching write.
