"""Creating a (GPU) Deployment or Job from the GPUs page: opt-in, guarded, scoped, and what it creates."""
import pytest

from dashboard import actions, auth, gpu, kube
from dashboard.app import app

NODES = [{"name": "g1", "model": "NVIDIA-A100", "gpus": 4, "allocated": 1, "free_monthly": 0}]
JOB = {"cluster": "staging", "namespace": "ml", "kind": "Job", "name": "train", "image": "nvcr.io/nvidia/pytorch:24.05-py3",
       "cpu": "4", "memory": "16Gi", "gpus": 2, "gpu_model": "NVIDIA-A100", "command": ["python", "train.py"], "max_hours": 6}


@pytest.fixture
def post(monkeypatch):
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(actions, "CREATE", True)
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["staging", "prod-us"])
    monkeypatch.setattr(actions.workloads, "workloads", lambda c: [])
    monkeypatch.setattr(gpu, "for_cluster", lambda c, ws: {"nodes": NODES, "workloads": {}, "source": None, "error": None})
    monkeypatch.setattr(gpu, "BY_MODEL", [("a100", 3.0)])
    writes = []
    monkeypatch.setattr(kube, "write", lambda c, method, path, body=None, patch="merge": writes.append((c, method, path, body)) or {})
    client = app.test_client()

    def go(headers=None, **body):
        r = client.post("/api/actions/create-workload", json=body, headers=headers or {})
        return r.status_code, r.json["message"], writes
    return go


def test_a_gpu_job_is_limited_in_time_and_cleaned_up(post):
    status, msg, writes = post(**JOB)
    assert status == 200 and "2 GPUs, about $4,380 a month" in msg and "stops after 6h" in msg
    (c, method, path, body), = writes
    assert (c, method, path) == ("staging", "POST", "/apis/batch/v1/namespaces/ml/jobs")
    spec, pod = body["spec"], body["spec"]["template"]["spec"]
    assert spec["activeDeadlineSeconds"] == 6 * 3600 and spec["ttlSecondsAfterFinished"] == 3600 and pod["restartPolicy"] == "Never"
    ctr = pod["containers"][0]
    assert ctr["resources"] == {"requests": {"cpu": "4", "memory": "16Gi"}, "limits": {"cpu": "4", "memory": "16Gi", "nvidia.com/gpu": "2"}}
    assert ctr["command"] == ["python", "train.py"] and ctr["securityContext"]["allowPrivilegeEscalation"] is False
    assert pod["nodeSelector"] == {"nvidia.com/gpu.product": "NVIDIA-A100"} and pod["tolerations"][0]["key"] == "nvidia.com/gpu"
    assert pod["automountServiceAccountToken"] is False
    assert body["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "sre-dashboard" and "sre-dashboard/created-by" in body["metadata"]["annotations"]


def test_a_deployment_without_gpus(post):
    status, msg, writes = post(**{**JOB, "kind": "Deployment", "gpus": 0, "gpu_model": None, "command": None, "replicas": 2})
    assert status == 200 and "no GPUs" in msg and "Git repo to keep it" in msg
    (_, _, path, body), = writes
    assert path == "/apis/apps/v1/namespaces/ml/deployments" and body["spec"]["replicas"] == 2
    assert body["spec"]["selector"]["matchLabels"].items() <= body["spec"]["template"]["metadata"]["labels"].items()
    pod = body["spec"]["template"]["spec"]
    assert "tolerations" not in pod and "nodeSelector" not in pod and "nvidia.com/gpu" not in pod["containers"][0]["resources"]["limits"]


@pytest.mark.parametrize("change, why", [
    ({"kind": "StatefulSet"}, "Deployment"), ({"image": "bad image; rm"}, "image like"), ({"gpus": 9}, "MAX_GPUS"),
    ({"kind": "Deployment", "replicas": 5}, "more than MAX_GPUS"), ({"cpu": "lots"}, "CPU must be"), ({"memory": "999Ti"}, "Memory must be"),
    ({"gpu_model": "H100"}, "No node in staging has H100"), ({"gpus": 0}, "without GPUs"), ({"max_hours": 500}, "MAX_JOB_HOURS"),
    ({"command": "rm -rf /"}, "list of up to 50"),
])
def test_guardrails(post, change, why):
    status, msg, writes = post(**{**JOB, **change})
    assert status == 409 and why in msg and writes == []


def test_off_unless_enabled_and_prod_needs_the_name(post, monkeypatch):
    assert post(**{**JOB, "cluster": "prod-us"})[:2] == (400, "prod-us looks like production: type the name (train) to confirm.")
    assert post(**{**JOB, "cluster": "prod-us", "confirm": "train"})[0] == 200
    monkeypatch.setattr(actions, "CREATE", False)
    status, msg, _ = post(**JOB)
    assert status == 409 and "CREATE_WORKLOADS_ENABLED" in msg
    assert app.test_client().get("/api/me").json["create_workloads"] is False


def test_developers_create_only_in_their_namespaces(post, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "POLICY", auth.parse({"bindings": [{"role": "developer", "groups": ["ml"], "namespaces": ["ml"]}]}))
    who = {"X-Forwarded-Email": "dee@acme.io", "X-Forwarded-Groups": "ml"}
    assert post(who, **JOB)[0] == 200
    status, msg, writes = post(who, **{**JOB, "namespace": "shop"})
    assert status == 403 and len(writes) == 1


# ---------- from a Git repo ----------
import json  # noqa: E402

from dashboard import builds  # noqa: E402

REPO = {"repo": "https://github.com/acme/hello-api", "ref": "main", "image": None}
TREE = {"acme/hello-api": ["Dockerfile", "app.py", "tests/test_app.py"], "acme/legacy": ["Dockerfile", "app.py"]}
FILES = {"Dockerfile": "FROM python:3.13-slim AS base\nCOPY . /app\n\nFROM --platform=linux/amd64 base   as Test\nRUN python -m unittest\n\nFROM base\n"}


@pytest.fixture
def gh(monkeypatch):
    def github(path):
        repo = "/".join(path.split("/")[2:4])
        if "/git/trees/" in path:
            return {"tree": [{"path": p, "type": "blob"} for p in TREE[repo]]} if repo in TREE else {"error": "GitHub 404: Not Found"}
        return {"content": __import__("base64").b64encode(FILES["Dockerfile"].encode()).decode()}
    monkeypatch.setattr(builds.pipelines, "github", github)
    monkeypatch.setattr(builds, "REGISTRY", "registry.internal:5000")
    monkeypatch.setattr(builds, "PULL", "localhost:5000")


def test_a_repo_with_tests_is_built_then_deployed(post, gh):
    status, msg, writes = post(**{**JOB, **REPO, "kind": "Deployment", "replicas": 1})
    assert status == 200 and "unit tests first" in msg and "created when it succeeds" in msg
    (_, _, path, build), = writes
    assert path == "/apis/batch/v1/namespaces/ml/jobs" and build["metadata"]["name"].startswith("build-train-")
    env = {e["name"]: e["value"] for e in build["spec"]["template"]["spec"]["containers"][0]["env"]}
    bid = build["metadata"]["name"].rsplit("-", 1)[1]
    assert env["REPO"] == REPO["repo"] and env["REF"] == "main" and env["DEST"] == f"registry.internal:5000/ml/train:{bid}"
    script = build["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert script == builds.SCRIPT and REPO["repo"] not in script  # user input only ever in env, never in the script
    assert script.index("--target test") < script.index("push --tls-verify")
    ctr = build["spec"]["template"]["spec"]["containers"][0]
    assert ctr["image"].startswith("quay.io/podman/") and ctr["securityContext"]["runAsUser"] == 1000 and not ctr["securityContext"]["privileged"]
    w = json.loads(build["metadata"]["annotations"]["sre-dashboard/workload"])
    assert w["kind"] == "Deployment" and w["spec"]["template"]["spec"]["containers"][0]["image"] == f"localhost:5000/ml/train:{bid}"
    assert w["metadata"]["annotations"]["sre-dashboard/built-from"] == "https://github.com/acme/hello-api@main"


def test_a_repo_without_unit_tests_is_refused_before_anything_runs(post, gh):
    status, msg, writes = post(**{**JOB, **REPO, "repo": "https://github.com/acme/legacy"})
    assert status == 409 and "unit tests: no test files found" in msg and writes == []
    status, msg, _ = post(**{**JOB, **REPO, "repo": "https://github.com/acme/nope"})
    assert status == 409 and "Can't read acme/nope" in msg


@pytest.mark.parametrize("repo, ref, why", [("http://github.com/a/b", "main", "https URL"), ("https://x/a/../b", "main", "https URL"),
                                            ("https://github.com/a/b", "-c x", "branch or tag"), ("https://github.com/a/b", "a/../../b", "branch or tag")])
def test_repo_and_ref_are_validated(post, gh, repo, ref, why):
    status, msg, writes = post(**{**JOB, "repo": repo, "ref": ref})
    assert status == 409 and why in msg and writes == []


def test_off_without_a_registry(post, monkeypatch):
    monkeypatch.setattr(builds, "REGISTRY", "")
    status, msg, _ = post(**{**JOB, **REPO})
    assert status == 409 and "BUILD_REGISTRY" in msg


def test_other_git_hosts_are_checked_in_the_build(gh):
    assert builds.preflight("https://gitlab.com/acme/app.git", "v1.2")["checked"] is False
    assert builds.preflight("https://github.com/acme/hello-api", "main")["ok"] is True  # "as Test", --platform: still the test stage


def test_reconcile_creates_the_workload_once_after_a_fresh_successful_build(monkeypatch):
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    ts = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
    w = lambda ns="ml": built_workload(ns)

    def job(name, done, ns="ml", ok=True, wl=None):
        raw = json.dumps(wl or w(ns))
        return {"metadata": {"name": name, "namespace": "ml", "annotations": {
                    "sre-dashboard/workload": raw, "sre-dashboard/created-by": "dee", "sre-dashboard/signature": builds.sign("ml", name, raw, "dee")}},
                "status": {"completionTime": done, "conditions": [{"type": "Complete" if ok else "Failed", "status": "True"}]}}
    jobs = [job("fresh", ts(1)), job("old", ts(30)), job("failed", ts(1), ok=False), job("elsewhere", ts(1), ns="kube-system"), job("running", None)]
    monkeypatch.setattr(kube, "items", lambda c, path, **q: jobs if q.get("labelSelector") == "sre-dashboard/build=true" else [])
    writes = []

    def write(c, method, path, body=None, patch="merge"):
        writes.append(path)
        if len(writes) > 1:
            raise kube.ApiError(409, "AlreadyExists")
    monkeypatch.setattr(kube, "write", write)
    builds._done.clear()
    builds.reconcile("staging", now)
    builds.reconcile("staging", now)
    assert writes == ["/apis/apps/v1/namespaces/ml/deployments"]
    builds._done.clear()
    builds.reconcile("staging", now)  # another process: AlreadyExists counts as done
    assert len(writes) == 2


def built_workload(ns="ml"):
    """The workload New workload puts on a build Job."""
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": "web", "namespace": ns, "labels": {"app.kubernetes.io/name": "web", "app.kubernetes.io/managed-by": "sre-dashboard"}},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app.kubernetes.io/name": "web"}}, "template": {
                "metadata": {"labels": {"app.kubernetes.io/name": "web"}},
                "spec": {"automountServiceAccountToken": False, "containers": [{
                    "name": "web", "image": "registry.internal:5000/ml/web:1", "resources": {"requests": {"cpu": "1", "memory": "1Gi"}},
                    "securityContext": {"allowPrivilegeEscalation": False, "privileged": False}}]}}}}


def _reconcile_one(monkeypatch, j):
    """Run reconcile on one fresh Complete build Job -> (paths written, audit lines)."""
    from datetime import datetime, timezone
    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    j = {**j, "status": {"completionTime": "2026-12-19T11:59:00Z", "conditions": [{"type": "Complete", "status": "True"}]}}
    monkeypatch.setattr(kube, "items", lambda c, path, **q: [j])
    writes, audits = [], []
    monkeypatch.setattr(kube, "write", lambda c, m, path, body=None, patch="merge": writes.append(path))
    monkeypatch.setattr(auth, "audit", lambda ident, *a, **kw: audits.append({"user": ident.get("user"), **kw}))
    builds._done.clear()
    builds.reconcile("staging", now)
    return writes, audits


def _job_for(wl, by="dee", name="build-web-1", sign_as=None):
    raw = json.dumps(wl)
    ann = {"sre-dashboard/workload": raw, "sre-dashboard/created-by": by}
    if sign_as is not False:
        ann["sre-dashboard/signature"] = builds.sign("ml", name, *(sign_as or (raw, by)))
    return {"metadata": {"name": name, "namespace": "ml", "annotations": ann}}


def test_a_build_job_made_elsewhere_is_not_deployed(monkeypatch):
    """Anyone who can create a Job could otherwise label one and have the dashboard create any workload (#102)."""
    privileged = built_workload()
    privileged["spec"]["template"]["spec"]["containers"][0]["securityContext"] = {"privileged": True}
    writes, audits = _reconcile_one(monkeypatch, _job_for(privileged, by="admin@acme.io", sign_as=False))
    assert writes == []
    assert audits[0]["result"] == "refused" and audits[0]["user"] is None and "not signed" in audits[0]["message"]


def test_an_edited_build_job_is_not_deployed(monkeypatch):
    wl = built_workload()
    forged = json.loads(json.dumps(wl))
    forged["spec"]["template"]["spec"]["hostNetwork"] = True
    for j in (_job_for(forged, sign_as=(json.dumps(wl), "dee")),          # workload changed after signing
              _job_for(wl, by="admin@acme.io", sign_as=(json.dumps(wl), "dee")),  # creator changed: the audit would lie
              {"metadata": {**_job_for(wl)["metadata"], "name": "copied"}}):  # a signed Job's annotations copied to another Job
        writes, audits = _reconcile_one(monkeypatch, j)
        assert writes == [] and audits[0]["result"] == "refused"


def test_a_signed_build_still_must_look_like_new_workload_made_it(monkeypatch):
    for change in (lambda p: p.update(hostPID=True), lambda p: p.update(volumes=[{"name": "h", "hostPath": {"path": "/"}}]),
                   lambda p: p.update(serviceAccountName="admin"), lambda p: p.update(automountServiceAccountToken=True),
                   lambda p: p["containers"][0].update(securityContext={"privileged": True}),
                   lambda p: p["containers"][0].update(volumeMounts=[{"name": "h", "mountPath": "/h"}])):
        wl = built_workload()
        change(wl["spec"]["template"]["spec"])
        writes, audits = _reconcile_one(monkeypatch, _job_for(wl))
        assert writes == [] and audits[0]["result"] == "refused", wl


def test_the_build_job_new_workload_makes_is_deployed(monkeypatch):
    monkeypatch.setattr(builds, "REGISTRY", "registry.internal:5000")
    j = builds.job("ml", "web", "1", "https://github.com/acme/web", "main", None, built_workload(), "dee")
    writes, audits = _reconcile_one(monkeypatch, j)
    assert writes == ["/apis/apps/v1/namespaces/ml/deployments"] and audits[0]["result"] == "ok" and audits[0]["user"] == "dee"


@pytest.mark.parametrize("kind", ["Deployment", "Job"])
def test_what_new_workload_builds_passes_the_check(monkeypatch, kind):
    """The shape check mustn't refuse a real New workload build: GPUs, a model, a command, a Job's fields."""
    monkeypatch.setattr(actions, "CREATE", True)
    monkeypatch.setattr(builds, "REGISTRY", "registry.internal:5000")
    monkeypatch.setattr(builds, "preflight", lambda *a: {"checked": True, "ok": True, "checks": []})
    monkeypatch.setattr(gpu, "for_cluster", lambda c, ws: {"nodes": [{"model": "A100", "gpus": 8, "allocated": 0}], "workloads": {}})
    posted = []
    monkeypatch.setattr(kube, "write", lambda c, m, path, body=None, patch="merge": posted.append(body))
    actions.create_workload("staging", "ml", "train", "dee", kind=kind, cpu="4", memory="16Gi", gpus=2, gpu_model="A100",
                            command=["python", "train.py"], max_hours=4, repo="https://github.com/acme/train")
    writes, audits = _reconcile_one(monkeypatch, posted[0])
    assert writes == [builds.PATHS[kind].format("ml")] and audits[0]["result"] == "ok", audits


def test_builds_can_run_in_their_own_namespace(monkeypatch):
    """BUILD_NAMESPACE: the repo's code runs away from the team's namespace; the workload still lands there (#109)."""
    monkeypatch.setattr(builds, "NAMESPACE", "builds")
    monkeypatch.setattr(builds, "RUNTIME_CLASS", "gvisor")
    wl = built_workload("ml")
    j = builds.job("ml", "web", "261219120000", "https://github.com/acme/web", "main", None, wl, "dee")
    md, pod = j["metadata"], j["spec"]["template"]["spec"]
    assert md["namespace"] == "builds" and md["labels"]["sre-dashboard/for-namespace"] == "ml" and len(md["name"]) <= 63
    assert pod["runtimeClassName"] == "gvisor" and pod["enableServiceLinks"] is False
    assert "/ml/web:" in next(e["value"] for e in pod["containers"][0]["env"] if e["name"] == "DEST")
    writes, audits = _reconcile_one(monkeypatch, j)
    assert writes == ["/apis/apps/v1/namespaces/ml/deployments"] and audits[0]["result"] == "ok"
    # a build Job in a team's namespace still deploys only there, whatever its workload says
    other = _job_for(built_workload("payments"))
    writes, audits = _reconcile_one(monkeypatch, other)
    assert writes == [] and audits[0]["result"] == "refused"
