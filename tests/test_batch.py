from datetime import datetime, timedelta, timezone

import pytest

from dashboard import workloads

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


def ts(hours_ago):
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def job(name, hours_ago, cond=None, owner=None, active=0, reason=None):
    md = {"name": name, "namespace": "ns", "creationTimestamp": ts(hours_ago)}
    if owner:
        md["ownerReferences"] = [{"kind": "CronJob", "name": owner}]
    st = {"startTime": ts(hours_ago), "active": active}
    if cond:
        st["conditions"] = [{"type": cond, "status": "True", "reason": reason}]
        st["completionTime"] = ts(hours_ago - 0.1) if cond == "Complete" else None
    return {"metadata": md, "spec": {"template": {"spec": {"containers": [{"name": "m", "image": "i",
                                                                           "resources": {"requests": {"cpu": "1"}}}]}}},
            "status": st}


def cron(last_success_hours=None, suspend=False):
    st = {"lastScheduleTime": ts(0.5)}
    if last_success_hours is not None:
        st["lastSuccessfulTime"] = ts(last_success_hours)
    return {"metadata": {"name": "report", "namespace": "ns"}, "status": st,
            "spec": {"schedule": "0 * * * *", "suspend": suspend, "jobTemplate": {"spec": {"template": {"spec": {"containers": [
                {"name": "m", "image": "img:1", "resources": {"requests": {"cpu": "500m"}}}]}}}}}}


@pytest.mark.parametrize("cond,health,reason", [("Complete", "healthy", "complete"), ("Failed", "down", "failed: BackoffLimitExceeded"),
                                                 (None, "healthy", "running")])
def test_job_health(cond, health, reason):
    h, why, info = workloads.batch_info("Job", job("j", 1, cond, reason="BackoffLimitExceeded" if cond == "Failed" else None), [], NOW)
    assert (h, why) == (health, reason)


def test_cronjob_last_run_failed():
    jobs = [job("report-3", 1, "Failed", reason="BackoffLimitExceeded"), job("report-2", 2, "Complete"), job("report-1", 3, "Complete")]
    h, why, info = workloads.batch_info("CronJob", cron(2), jobs, NOW)
    assert (h, why) == ("degraded", "last run failed (BackoffLimitExceeded)")
    assert [r["state"] for r in info["runs"]] == ["Failed", "Complete", "Complete"] and info["schedule"] == "0 * * * *"


def test_cronjob_overdue_from_estimated_period():
    jobs = [job("report-2", 10, "Complete"), job("report-1", 11, "Complete")]  # runs hourly, last success 10h ago
    assert workloads.batch_info("CronJob", cron(10), jobs, NOW)[:2] == ("degraded", "no successful run in 10h")
    recent = [job("report-2", 1, "Complete"), job("report-1", 2, "Complete")]
    assert workloads.batch_info("CronJob", cron(1), recent, NOW)[:2] == ("healthy", "last run complete")


def test_cronjob_suspended_and_never_run():
    assert workloads.batch_info("CronJob", cron(suspend=True), [], NOW)[:2] == ("suspended", "suspended")
    assert workloads.batch_info("CronJob", cron(), [], NOW)[:2] == ("healthy", "not run yet")


def pod(name, job_name, phase, state):
    return {"metadata": {"name": name, "namespace": "ns", "ownerReferences": [{"kind": "Job", "name": job_name}]},
            "spec": {"containers": [{"name": "m"}]}, "status": {"phase": phase, "containerStatuses": [{"ready": phase == "Running", "state": state}]}}


def test_build_folds_jobs_into_their_cronjob_and_costs_only_running_pods():
    objs = [("CronJob", cron(1)), ("Job", job("report-2", 0.1, owner="report", active=1)),
            ("Job", job("report-1", 1, "Complete", owner="report")), ("Job", job("migrate", 5, "Complete"))]
    pods = [pod("report-2-abcde", "report-2", "Running", {"running": {}}),
            pod("report-1-fghij", "report-1", "Succeeded", {"terminated": {"reason": "Completed"}}),
            pod("migrate-klmno", "migrate", "Succeeded", {"terminated": {"reason": "Completed"}})]
    ws = {w["name"]: w for w in workloads.build("c", objs, pods, [])}
    assert set(ws) == {"report", "migrate"}  # the CronJob's Jobs aren't separate rows
    report = ws["report"]
    assert report["kind"] == "CronJob" and len(report["pods"]) == 2 and report["images"] == ["img:1"]
    assert report["cpu_request"] == pytest.approx(0.5)  # one running pod x 500m; the finished one costs nothing
    assert ws["migrate"]["cpu_request"] == 0 and ws["migrate"]["health"] == "healthy"


def test_demo_failing_cronjob_detail():
    from dashboard.app import app
    d = app.test_client().get("/api/workloads/prod-us-east-1/shop/CronJob/nightly-report").json
    assert d["health"] == "degraded" and d["batch"]["runs"][0]["state"] == "Failed"
    assert any(e["reason"] == "BackoffLimitExceeded" for e in d["events"])
    assert d["runbooks"][0]["slug"] == "failed-jobs" or "failed-jobs" in [r["slug"] for r in d["runbooks"]]
    failed = next(p for p in d["pods"] if p["status"] == "Error")
    body = app.test_client().get(f"/api/logs/prod-us-east-1/shop/{failed['name']}").data.decode()
    assert "statement timeout" in body
