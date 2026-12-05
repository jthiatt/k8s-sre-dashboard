---
title: ImagePullBackOff / ErrImagePull
triggers: imagepullbackoff, errimagepull, invalidimagename
tags: pods, images, registry, ci
---
# ImagePullBackOff / ErrImagePull

The kubelet can't pull the container image, so the pod never starts.

## Find the reason

The pull error is in the pod's events (the workload's **Events** panel):

```bash
kubectl -n <ns> describe pod <pod> | sed -n '/Events/,$p'
```

| Error says | Cause | Fix |
|---|---|---|
| `not found` / `manifest unknown` | The tag doesn't exist. Often the CI run that should have pushed it failed, but the manifest bump was merged anyway. | Check the **Pipelines** view: is the run for this SHA green? Fix CI, or roll back to the previous tag. |
| `unauthorized` / `denied` | Missing or expired pull credentials. | Check `imagePullSecrets` on the pod or its ServiceAccount, and the node role's registry access (ECR). |
| `toomanyrequests` | Docker Hub rate limit. | Use a pull-through cache or mirror. |
| `i/o timeout` / `no such host` | Node can't reach the registry. | Check egress, NAT, DNS, and VPC endpoints. |

## Prevent it

Make the GitOps manifest bump depend on the image push succeeding (the same workflow job, `needs:` the push),
so a tag can't be deployed before it exists.
