import json

from dashboard import logs


def test_sort_key_compares_trimmed_fractions():
    # RFC 3339 drops trailing zeros: "…:00Z" is earlier than "…:00.5Z" though it sorts after it as a string
    lines = ["2026-12-05T10:00:00.5Z b", "2026-12-05T10:00:00Z a", "2026-12-05T10:00:00.123456789Z a2"]
    assert [l.split()[1] for l in sorted(lines, key=logs.sort_key)] == ["a", "a2", "b"]
    assert logs.sort_key("no timestamp") is None


def fake_world(monkeypatch, pods, streams):
    """pods: {name: status}; streams: {pod: [lines]} for backlog, and a follow stream of `live` lines."""
    w = {"pods": [{"name": n, "status": s, "containers": ["app"]} for n, s in pods.items()]}
    monkeypatch.setattr(logs.workloads, "find", lambda c, ns, k, n: w if n == "api" else None)

    def log_lines(cluster, ns, pod, container=None, tail=500, follow=False, since_time=None, on_open=None):
        v = streams[pod]
        if isinstance(v, Exception):
            raise v
        yield from (v if not follow else [f"2026-12-05T10:00:09Z live from {pod}"])
    monkeypatch.setattr(logs.kube, "log_lines", log_lines)
    return w


def test_backlog_interleaves_pods_by_timestamp(monkeypatch):
    fake_world(monkeypatch, {"api-aaaaa": "Running", "api-bbbbb": "Running", "api-ccccc": "ContainerCreating"}, {
        "api-aaaaa": ["2026-12-05T10:00:01Z a1", "  continuation of a1", "2026-12-05T10:00:03Z a3"],
        "api-bbbbb": ["2026-12-05T10:00:02Z b2", "2026-12-05T10:00:04Z b4"],
        "api-ccccc": RuntimeError("400 container is waiting to start"),
    })
    out = list(logs.merged("c", "ns", "Deployment", "api", follow=False))
    assert out[0] == ("sys", "api-ccccc: 400 container is waiting to start")
    assert [e[3].split()[-1] for e in out[1:]] == ["a1", "a1", "b2", "a3", "b4"]
    assert out[2][1] == "api-aaaaa"  # the continuation line stays with its pod


def test_caps_streams_and_prefers_running_pods(monkeypatch):
    monkeypatch.setattr(logs, "MAX_STREAMS", 2)
    fake_world(monkeypatch, {"api-p1xxx": "Pending", "api-r1xxx": "Running", "api-r2xxx": "Running"},
               {p: [f"2026-12-05T10:00:00Z {p}"] for p in ("api-p1xxx", "api-r1xxx", "api-r2xxx")})
    out = list(logs.merged("c", "ns", "Deployment", "api", follow=False))
    assert out[0] == ("sys", "Showing 2 of 3 containers (LOG_MAX_STREAMS).")
    assert {e[1] for e in out[1:]} == {"api-r1xxx", "api-r2xxx"}


def test_unknown_workload(monkeypatch):
    fake_world(monkeypatch, {}, {})
    assert list(logs.merged("c", "ns", "Deployment", "nope")) == [("sys", "Deployment ns/nope not found")]


def test_follow_streams_new_pods_and_ends_old_ones(monkeypatch):
    monkeypatch.setattr(logs, "RESCAN_SECONDS", 0)
    monkeypatch.setattr(logs, "PING_SECONDS", 0)
    w = fake_world(monkeypatch, {"api-old11": "Running"}, {"api-old11": [], "api-new22": []})
    gen = logs.merged("c", "ns", "Deployment", "api")
    seen = []
    for ev in gen:
        seen.append(ev)
        if ev == ("sys", "api-old11 ended"):
            w["pods"] = [{"name": "api-new22", "status": "Running", "containers": ["app"]}]  # rollout replaced the pod
        if ev[0] == "line" and ev[1] == "api-new22":
            break
    gen.close()
    assert ("line", "api-old11", "app", "2026-12-05T10:00:09Z live from api-old11") in seen
    assert ("sys", "api-new22 joined") in seen and ("ping",) in seen


def test_merged_logs_endpoint():
    from dashboard.app import app
    client = app.test_client()
    body = client.get("/api/logs/prod-us-east-1/shop/Deployment/checkout?follow=0&tail=40").data.decode()
    data = [json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: {")]
    assert len({d["pod"] for d in data}) > 1 and all(d["container"] and d["line"] for d in data)
    assert body.rstrip().endswith('event: end\ndata: ""')


def test_pod_still_starting_is_retried_quietly(monkeypatch):
    monkeypatch.setattr(logs, "RESCAN_SECONDS", 0)
    w = {"pods": [{"name": "api-new22", "status": "ContainerCreating", "containers": ["app"]}]}
    monkeypatch.setattr(logs.workloads, "find", lambda *a: w)
    calls = []

    def log_lines(cluster, ns, pod, container=None, tail=500, follow=False, since_time=None, on_open=None):
        calls.append(follow)
        if len(calls) < 3:  # backlog and first follow: still creating
            raise RuntimeError('400 Bad Request: container "app" is waiting to start: ContainerCreating')
        yield "2026-12-05T10:00:09Z up"
    monkeypatch.setattr(logs.kube, "log_lines", log_lines)
    gen = logs.merged("c", "ns", "Deployment", "api")
    out = [next(gen) for _ in range(3)]
    gen.close()
    assert out[0][0] == "sys" and "waiting to start" in out[0][1]  # the backlog says why it's empty
    assert out[1:] == [("sys", "api-new22 joined"), ("line", "api-new22", "app", "2026-12-05T10:00:09Z up")]


def test_a_restarted_container_is_followed_again_without_repeats(monkeypatch):
    monkeypatch.setattr(logs, "RESCAN_SECONDS", 0)
    monkeypatch.setattr(logs, "PING_SECONDS", 3600)
    monkeypatch.setattr(logs.workloads, "find", lambda *a: {"pods": [{"name": "api-crash", "status": "Running", "containers": ["app"]}]})
    follows = []

    def log_lines(cluster, ns, pod, container=None, tail=500, follow=False, since_time=None, on_open=None):
        if not follow:  # backlog, then the follow overlaps it (sinceTime is whole seconds)
            yield from ["2026-12-05T10:00:01.2Z a", "2026-12-05T10:00:01.5Z b"]
            return
        follows.append(since_time)
        if len(follows) == 1:  # the first run of the container, until it crashes
            yield from ["2026-12-05T10:00:01.2Z a", "2026-12-05T10:00:01.5Z b", "2026-12-05T10:00:02Z c"]
        elif len(follows) == 2:  # after the restart
            yield from ["2026-12-05T10:00:02Z c", "2026-12-05T10:00:20Z restarted"]
    monkeypatch.setattr(logs.kube, "log_lines", log_lines)
    gen = logs.merged("c", "ns", "Deployment", "api")
    out = []
    for ev in gen:
        out.append(ev)
        if ev[0] == "line" and ev[3].endswith("restarted"):
            break
    gen.close()
    lines = [e[3].split()[-1] for e in out if e[0] == "line"]
    assert lines == ["a", "b", "c", "restarted"]  # nothing twice, and the second run shows up
    assert follows[1] == "2026-12-05T10:00:02Z" and ("sys", "api-crash joined") not in out
