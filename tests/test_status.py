"""Status logic ported from k8s-health's status page; these tests came with it."""
import os

from dashboard import status as status_page  # noqa: E402
from dashboard.status import DAY, STALE_AFTER, history, summarize  # noqa: E402

NOW = 10**12
TODAY = NOW // DAY * DAY


def dims(svc, chk, cluster="c1"):
    return {"cluster": cluster, "service": svc, "check": chk}


MTS = [{"id": "a", "dimensions": dims("coredns", "dns")},
       {"id": "b", "dimensions": dims("coredns", "deploy")},
       {"id": "c", "dimensions": dims("cilium", "ds")},
       {"id": "d", "dimensions": dims("argocd", "sts")},
       {"id": "e", "dimensions": dims("fluxcd", "deploy")},
       # same check from two nodes (agent pod rescheduled; collector adds host dims)
       {"id": "f", "dimensions": {**dims("traefik", "deploy"), "host.name": "node-1"}},
       {"id": "g", "dimensions": {**dims("traefik", "deploy"), "host.name": "node-2"}},
       # a whole cluster whose agent has gone silent
       {"id": "z", "dimensions": dims("coredns", "dns", "c2")}]
DATA = {"a": [[NOW - 5000, 1]], "b": [[NOW - 70000, 1], [NOW - 5000, 0]],
        "c": [[NOW - STALE_AFTER * 1000 - 1, 1]], "e": [[NOW - 5000, 1], [NOW - 1000, None]],
        "f": [[NOW - STALE_AFTER * 5000, 0]], "g": [[NOW - 5000, 1]]}


def test_token_whitespace_is_stripped():
    assert status_page.TOKEN == "abc123"


def test_summarize_states():
    summary = summarize(MTS, DATA, NOW)
    s = summary["c1"]
    assert s["coredns"]["state"] == "down"
    assert s["cilium"]["state"] == "stale"
    assert "argocd" not in s  # no data in the window while c1 reports: removed from checks.json, dropped
    assert summary["c2"]["coredns"]["state"] == "stale"  # whole cluster silent: kept, shown as stale
    assert s["fluxcd"]["state"] == "up"
    assert s["traefik"]["state"] == "up" and len(s["traefik"]["checks"]) == 1  # old node's MTS merged away


def test_history_worst_series_per_day():
    hourly = {"a": [[TODAY - DAY, 1], [TODAY - DAY + 3_600_000, 0.5], [TODAY, 1]],  # yesterday mean .75
              "b": [[TODAY - DAY, 1], [TODAY, 0], [TODAY + 1, None]]}               # today mean 0
    assert history(MTS, hourly, NOW, days=3)[("c1", "coredns")] == [None, 0.75, 0.0]


def incident(name, label, active, events, **kw):
    return {"detectorName": name, "detectLabel": label, "severity": "Critical", "active": active,
            "detectorId": "D1", "events": events, **kw}


def test_incidents_times_filter_and_links(monkeypatch):
    monkeypatch.setattr(status_page, "DETECTOR_MATCH", "k8s-health")
    monkeypatch.setattr(status_page, "api", lambda path, **_: [
        incident("k8s-health core services", "Service down", False,
                 [{"anomalyState": "OK", "timestamp": NOW - 60_000}, {"anomalyState": "ANOMALOUS", "timestamp": NOW - 180_000}],
                 anomalyStateUpdateTimestamp=NOW - 180_000),  # lags: must not be used as the resolve time
        incident("k8s-health core services", "old", False, [{"timestamp": NOW - 30 * DAY}]),  # resolved too long ago
        incident("k8s-health agent deadman", "Agent not reporting", True, [], anomalyStateUpdateTimestamp=NOW - 5000),
        incident("book-tracker SLO", "x", True, [{"timestamp": NOW}])])  # another detector: filtered out
    active, resolved = status_page.incidents(NOW)
    assert active["active"] and active["started_ms"] == NOW - 5000  # no events: falls back to the state timestamp
    assert resolved["started_ms"] == NOW - 180_000 and resolved["updated_ms"] == NOW - 60_000 and not resolved["active"]
    assert resolved["url"] == "https://app.us1.observability.splunkcloud.com/#/detector/v2/D1/edit?detectorSignalFlowEditor=1"
