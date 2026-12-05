---
title: External Secrets
services: external-secrets
tags: secrets, vault, aws
---
# External Secrets

Syncs secrets from a provider (AWS Secrets Manager, Vault, GCP) into Kubernetes Secrets.
When it breaks, existing Secrets stay as they are, but rotations and new secrets stop flowing.

## ClusterSecretStore not Ready (k8s-health rule)

```bash
kubectl get clustersecretstores
kubectl describe clustersecretstore <name> | sed -n '/Status/,$p'
```

The status message says why: usually expired or revoked credentials, or a changed IAM role / IRSA trust policy.

## An ExternalSecret isn't syncing

```bash
kubectl -n <ns> get externalsecrets
kubectl -n <ns> describe externalsecret <name>
```

- `SecretSyncedError` with `not found`: the key or property name in the provider changed.
- Pods crash-looping on a missing key after a deploy often trace back here; see [CrashLoopBackOff](#/runbooks/crashloopbackoff).
