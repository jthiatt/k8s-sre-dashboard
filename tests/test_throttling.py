from dashboard import resources, throttling
from dashboard.app import app


def res(ns, pod, container, v):
    return {"metric": {"namespace": ns, "pod": pod, "container": container}, "value": [0, str(v)]}


WL = [{"namespace": "shop", "kind": "Deployment", "name": "api", "pods": [{"name": f"api-7d9f-{x}"} for x in "abc"]},
      {"namespace": "shop", "kind": "Deployment", "name": "api-admin", "pods": [{"name": "api-admin-5c-x"}]}]


def test_parse_takes_the_worst_pod_and_container_and_adds_up_time_lost():
    data = {"now": [res("shop", "api-7d9f-a", "app", 0.10), res("shop", "api-7d9f-b", "app", 0.30), res("shop", "api-7d9f-a", "proxy", 0.02),
                    res("shop", "api-admin-5c-x", "app", 0.5), res("shop", "gone-1", "app", 0.9), res("shop", "api-7d9f-c", "app", "NaN")],
            "peak": [res("shop", "api-7d9f-a", "app", 0.45), res("shop", "api-7d9f-a", "proxy", 0.08)],
            "secs": [res("shop", "api-7d9f-a", "app", 0.2), res("shop", "api-7d9f-b", "app", 0.3)]}
    got = throttling.parse(data, WL)
    api = got[("shop", "Deployment", "api")]
    assert api["now"] == 0.30 and api["peak"] == 0.45 and api["secs"] == 0.5  # worst pod; time lost summed over pods
    assert api["containers"]["proxy"] == {"now": 0.02, "peak": 0.08, "secs": 0.0}
    assert got[("shop", "Deployment", "api-admin")]["now"] == 0.5  # the longer name owns its pods, not "api"
    assert len(got) == 2  # pods of no known workload are ignored
    replaced = throttling.parse({"now": [res("shop", "api-6b1e-old", "app", 0.9)], "peak": [], "secs": []}, WL)
    assert replaced == {}  # a pod from before a rollout (still in the 5m/1h window) doesn't count


def test_levels():
    assert [throttling.level(x) for x in (None, 0.0, 0.05, 0.249, 0.25)] == [None, "ok", "warn", "warn", "serious"]


def test_without_prometheus_nothing_is_measured(monkeypatch):
    monkeypatch.setattr(throttling.kube, "DEMO", False)
    monkeypatch.delenv("PROMETHEUS_URL", raising=False)
    assert throttling.for_cluster("c", WL) == {"source": None, "workloads": {}, "error": None}


def test_prometheus_down_is_not_an_error_page(monkeypatch):
    monkeypatch.setattr(throttling.kube, "DEMO", False)
    monkeypatch.setenv("PROMETHEUS_URL", "http://prom")
    monkeypatch.setattr(throttling.kube, "_cache", {})

    def down(*a):
        raise ConnectionError("refused")
    monkeypatch.setattr(throttling, "raw", down)
    got = throttling.for_cluster("c", WL)
    assert got["source"] is None and "refused" in got["error"]


def test_workload_rows_carry_throttling():
    rows = {(w["cluster"], w["name"]): w for w in app.test_client().get("/api/workloads").json["workloads"]}
    gw = rows[("prod-us-east-1", "api-gateway")]
    assert gw["throttle"]["peak"] == 0.38 and gw["cpu_limit"] > 0
    assert rows[("prod-us-east-1", "checkout")]["throttle"] == {}  # measured, nothing throttled (and no CPU limit)


def container(name="app", cpu_limit=0.5):
    return {"name": name, "image": "a:1", "set": {"requests": {}, "limits": {}}, "cpu_request": 0.5, "cpu_limit": cpu_limit,
            "mem_request": None, "mem_limit": None, "cpu_used": 0.4, "mem_used": None}


def test_panel_shows_measured_throttling_per_container(monkeypatch):
    monkeypatch.setattr(resources, "vpa_for", lambda *a: None)
    monkeypatch.setattr(resources, "hpa_for", lambda *a: None)
    monkeypatch.setattr(resources, "vpa_supported", lambda c: False)
    w = {"namespace": "shop", "kind": "Deployment", "name": "api", "pods": [], "desired": 2,
         "containers": [container("app"), container("sidecar"), container("nolimit", cpu_limit=None)]}
    thr = {"source": "prometheus", "workloads": {("shop", "Deployment", "api"): {"containers": {"app": {"now": 0.1, "peak": 0.3, "secs": 0.2}}}}}
    p = resources.panel("c", w, thr=thr)
    by = {c["name"]: c["throttle"] for c in p["containers"]}
    assert by == {"app": {"now": 0.1, "peak": 0.3, "secs": 0.2}, "sidecar": {"now": 0.0, "peak": 0.0, "secs": 0.0}, "nolimit": None}
    assert p["throttle_measured"] and p["throttle_risk"] is False  # the estimate gives way to the measurement
    unmeasured = resources.panel("c", w, thr={"source": None, "workloads": {}})
    assert all(c["throttle"] is None for c in unmeasured["containers"]) and not unmeasured["throttle_measured"]


def test_pod_level_numbers_stand_in_when_containers_are_unlabelled():
    # cri-dockerd: only the pod cgroup has namespace/pod labels. containerd: both, and the pod row must not double count
    data = {"now": [res("shop", "api-7d9f-a", "", 0.6), res("shop", "api-admin-5c-x", "", 0.9), res("shop", "api-admin-5c-x", "app", 0.2)],
            "peak": [res("shop", "api-7d9f-a", "", 0.7)],
            "secs": [res("shop", "api-7d9f-a", "", 0.1), res("shop", "api-admin-5c-x", "", 5.0), res("shop", "api-admin-5c-x", "app", 0.3)]}
    got = throttling.parse(data, WL)
    assert got[("shop", "Deployment", "api")]["containers"] == {"": {"now": 0.6, "peak": 0.7, "secs": 0.1}}
    admin = got[("shop", "Deployment", "api-admin")]
    assert set(admin["containers"]) == {"app"} and admin["now"] == 0.2 and admin["secs"] == 0.3


def test_panel_applies_pod_level_numbers_to_limited_containers(monkeypatch):
    monkeypatch.setattr(resources, "vpa_for", lambda *a: None)
    monkeypatch.setattr(resources, "hpa_for", lambda *a: None)
    monkeypatch.setattr(resources, "vpa_supported", lambda c: False)
    w = {"namespace": "shop", "kind": "Deployment", "name": "api", "pods": [], "desired": 1, "containers": [container("app"), container("x", None)]}
    thr = {"source": "prometheus", "workloads": {("shop", "Deployment", "api"): {"containers": {"": {"now": 0.5, "peak": 0.6, "secs": 0.1}}}}}
    by = {c["name"]: c["throttle"] for c in resources.panel("c", w, thr=thr)["containers"]}
    assert by == {"app": {"now": 0.5, "peak": 0.6, "secs": 0.1, "pod": True}, "x": None}
