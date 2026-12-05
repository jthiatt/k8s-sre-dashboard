---
title: Prometheus and Alertmanager
services: prometheus
tags: monitoring, alerting
---
# Prometheus and Alertmanager

## Config reload failed (k8s-health rule)

Prometheus or Alertmanager is still running the **old** config; the new one was rejected.

```bash
kubectl -n monitoring logs sts/prometheus-<release>-prometheus -c prometheus --tail=100 | grep -i reload
```

The error names the bad rule or scrape config. Usually a PrometheusRule with an invalid expression; find recently
changed PrometheusRules and fix or revert in Git.

## Rule evaluation failures

`prometheus_rule_evaluation_failures_total` rising means some alerts aren't being evaluated: you may be missing alerts.
The Prometheus UI's **Rules** page shows the error per rule. Common: a query returning duplicate series after a label change.

## Notification failures

`alertmanager_notifications_failed_total` rising means alerts fire but don't reach anyone. Check the receiver's
credentials (Slack webhook, PagerDuty key) and Alertmanager's logs.
