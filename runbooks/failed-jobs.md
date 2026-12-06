---
title: Job or CronJob failed
triggers: backofflimitexceeded, deadlineexceeded, failed
tags: batch, jobs, cronjobs
---
# Job or CronJob failed

A Job gives up after `backoffLimit` failed pods (`BackoffLimitExceeded`) or when it runs past
`activeDeadlineSeconds` (`DeadlineExceeded`). For a CronJob, the next scheduled run starts fresh, so the question
is whether you can wait for it or need to rerun now.

## Triage

1. **Read the failed pod's logs.** On the CronJob's **Runs** tab, open **Logs** for the failed run. Job pods are
   kept until the Job is deleted (`failedJobsHistoryLimit`, default 1), so the logs are usually still there.
    ```bash
    kubectl -n <ns> logs job/<job-name>
    ```
2. **Check why the Job stopped.**
    ```bash
    kubectl -n <ns> describe job <job-name> | sed -n '/Conditions/,$p'
    ```
    | Reason | Meaning |
    |---|---|
    | `BackoffLimitExceeded` | Every retry failed. The cause is in the logs (exit code, error message). |
    | `DeadlineExceeded` | It ran too long. Slower dependency, more data than usual, or a hang. |
    | Pod `OOMKilled` | See [OOMKilled](#/runbooks/oomkilled). |
    | Pods `Pending` | See [Pods stuck Pending](#/runbooks/pending-pods). |

## Rerun it

Once the cause is fixed, run the CronJob now instead of waiting for its schedule:

```bash
kubectl -n <ns> create job --from=cronjob/<cronjob> <cronjob>-manual-$(date +%s)
```

## A CronJob that stopped running at all

- **Suspended**: `spec.suspend: true`. Someone paused it; check Git for why before resuming.
- **Missed too many schedules**: if the controller misses more than 100 schedules (for example after the CronJob
  was suspended for a long time), it stops scheduling. Set `startingDeadlineSeconds`, or recreate it.
- **`concurrencyPolicy: Forbid`** with a run that never finishes blocks every later run. Find and fix the stuck Job.
