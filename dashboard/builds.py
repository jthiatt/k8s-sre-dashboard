"""Build from Git: a repo with a Dockerfile (or Containerfile) and unit tests becomes a running workload.

A repo qualifies when its Dockerfile has a stage named `test` that runs the unit tests (`FROM base AS test` +
`RUN pytest`, `go test ./...`, `npm test`, ...) and it contains test files. Both are checked twice: up front from
GitHub (preflight), so you hear at once, and again in the build, so other Git hosts are held to the same rule.

The build is a Job in the workload's namespace, visible on the Workloads page with its logs:
  clone   git clone --depth 1 of the branch or tag
  build   Podman (rootless, as user 1000) builds the `test` stage (the tests run; a failure stops here), then the
          image, pushed to BUILD_REGISTRY/<namespace>/<name>:<build id>. The second build reuses the first's layers.
          vfs storage and chroot isolation: no /dev/fuse, no mounts, no privileged.
When the Job succeeds, the dashboard creates the Deployment or Job you asked for with that image (checked every 15s;
a build that finished more than 10 minutes ago is left alone, so deleting the workload sticks).

Rootless Podman needs seccomp and AppArmor Unconfined (it creates its own user namespace, through newuidmap), so
Pod Security `baseline` and `restricted` reject the build pod: run builds where `privileged` is allowed.

BUILD_REGISTRY           where builds push (`ghcr.io/acme/builds`, `registry.internal:5000`); unset: Git builds are off
BUILD_PULL_REGISTRY      where nodes pull the same images from, if that differs (minikube: localhost:5000)
BUILD_PUSH_SECRET        a kubernetes.io/dockerconfigjson Secret, in the namespace builds run in, for pushing
BUILD_NAMESPACE          run every build there instead of in the workload's namespace: the repo's code (its tests run
                         in the build) stays away from the team's Secrets, service accounts and network; the chart
                         puts a NetworkPolicy there that keeps builds off the cluster's own addresses
BUILD_RUNTIME_CLASS      a RuntimeClass (gVisor, Kata) for build pods, so unconfined builds run in a sandbox
BUILD_INSECURE_REGISTRY  true for a plain-HTTP registry
BUILD_IMAGE, BUILD_GIT_IMAGE  the Podman (runs as its `podman` user, 1000) and git images
BUILD_SIGNING_KEY        signs the workload a build Job carries (the chart generates one). Unset: a key per process, so
                         a build still running when the dashboard restarts isn't deployed

Only build Jobs this dashboard signed are deployed, and only workloads shaped like the ones New workload makes:
anyone who can create a Job could otherwise label one and have the dashboard create whatever it describes."""
import base64
import hashlib
import hmac
import secrets
import json
import os
import re
import threading
import time
from datetime import datetime, timezone

from dashboard import auth, kube, pipelines, store

REGISTRY = (os.environ.get("BUILD_REGISTRY") or "").rstrip("/")
PULL = (os.environ.get("BUILD_PULL_REGISTRY") or REGISTRY).rstrip("/")
PUSH_SECRET = os.environ.get("BUILD_PUSH_SECRET") or ""
INSECURE = os.environ.get("BUILD_INSECURE_REGISTRY", "").lower() in ("1", "true", "yes")
PODMAN = os.environ.get("BUILD_IMAGE") or "quay.io/podman/stable:v6.2.1"
GIT = os.environ.get("BUILD_GIT_IMAGE") or "alpine/git:v2.47.2"
TIMEOUT_MINUTES = int(os.environ.get("BUILD_TIMEOUT_MINUTES") or 60)
DEPLOY_WITHIN = 600  # seconds after a build finishes that its workload is still created
SIGNING_KEY = (os.environ.get("BUILD_SIGNING_KEY") or "").strip().encode() or secrets.token_bytes(32)
NAMESPACE = os.environ.get("BUILD_NAMESPACE") or ""
RUNTIME_CLASS = os.environ.get("BUILD_RUNTIME_CLASS") or ""
WORKLOAD, BY, SIGNATURE = "sre-dashboard/workload", "sre-dashboard/created-by", "sre-dashboard/signature"

REPO = re.compile(r"^https://[a-z0-9.-]+(:\d+)?(/[\w.-]+)+?(\.git)?/?$", re.I)
REF = re.compile(r"^[\w][\w./-]{0,199}$")
FILE = re.compile(r"^[\w][\w./-]{0,199}$")
# POSIX ERE, so the build's grep uses the very same rules
TEST_STAGE = r"^[[:space:]]*FROM[[:space:]].*[[:space:]][Aa][Ss][[:space:]]+[Tt][Ee][Ss][Tt][[:space:]]*$"
TEST_FILES = (r"(^|/)(test_[^/]*\.py|[^/]*_test\.(py|go)|[^/]*\.(test|spec)\.[cm]?[jt]sx?|[^/]*Tests?\.(java|kt|cs|swift)"
              r"|[^/]*_spec\.rb|[^/]*_test\.(rs|exs|cpp|cc|c))$")
STAGE_PY = re.compile(TEST_STAGE.replace("[[:space:]]", r"\s"), re.M)

SCRIPT = r'''set -eu
cd /workspace
F="$DOCKERFILE"
if [ -z "$F" ]; then for c in Dockerfile Containerfile; do if [ -f "$c" ]; then F="$c"; break; fi; done; fi
if [ -z "$F" ] || [ ! -f "$F" ]; then echo "REFUSED: no Dockerfile or Containerfile${DOCKERFILE:+ at $DOCKERFILE}."; exit 2; fi
if ! grep -qE "$TEST_STAGE" "$F"; then echo "REFUSED: $F has no stage named test. Add one that runs the unit tests: FROM base AS test, then RUN <your tests>."; exit 3; fi
if ! find . -path ./.git -prune -o -type f -print | grep -qE "$TEST_FILES"; then echo "REFUSED: no unit test files in the repo (test_*.py, *_test.go, *.test.ts, *Test.java, ...)."; exit 3; fi
P="podman --storage-driver vfs"
echo "== Unit tests: building stage test of $F =="
$P build --isolation chroot --target test -f "$F" .
echo "== Tests passed. Building and pushing $DEST =="
$P build --isolation chroot -t "$DEST" -f "$F" .
$P push --tls-verify="$TLS_VERIFY" "$DEST"
echo "== Pushed $DEST =="
'''


class Problem(Exception):
    pass


def enabled():
    return bool(REGISTRY) or kube.DEMO


def validate(repo, ref, dockerfile):
    if not isinstance(repo, str) or not REPO.match(repo) or ".." in repo:
        raise Problem("Give the repo as an https URL, like https://github.com/acme/app")
    if not isinstance(ref, str) or not REF.match(ref) or ".." in ref:
        raise Problem("Give a branch or tag name, like main")
    if dockerfile and (not isinstance(dockerfile, str) or not FILE.match(dockerfile) or ".." in dockerfile):
        raise Problem("The Dockerfile path is relative to the repo, like Dockerfile or docker/Containerfile")


def preflight(repo, ref, dockerfile=None):
    """-> {"checked": bool, "ok": bool, "checks": [{"name", "ok", "detail"}]}. GitHub repos only; others are checked
    in the build."""
    validate(repo, ref, dockerfile)
    gh = pipelines.github_repo(repo)
    if not gh:
        return {"checked": False, "ok": True, "checks": [], "note": "Not a GitHub repo: the build checks for the test stage and tests."}
    tree = pipelines.github(f"/repos/{gh}/git/trees/{ref}?recursive=1")
    if "tree" not in tree:
        raise Problem(f"Can't read {gh} at {ref}: {tree.get('error') or tree.get('message') or 'not found'}")
    paths = [t["path"] for t in tree["tree"] if t.get("type") == "blob"]
    f = dockerfile or next((c for c in ("Dockerfile", "Containerfile") if c in paths), None)
    checks = [{"name": "Dockerfile", "ok": bool(f and f in paths), "detail": f or "no Dockerfile or Containerfile at the root"}]
    stage = False
    if checks[0]["ok"]:
        got = pipelines.github(f"/repos/{gh}/contents/{f}?ref={ref}")
        stage = bool(STAGE_PY.search(base64.b64decode(got.get("content") or "").decode("utf-8", "replace")))
    checks.append({"name": "test stage", "ok": stage, "detail": "FROM … AS test" if stage else "add a stage named test that runs the unit tests"})
    tests = [p for p in paths if re.search(TEST_FILES, p)]
    checks.append({"name": "unit tests", "ok": bool(tests), "detail": f"{len(tests)} test file{'s' if len(tests) != 1 else ''}, e.g. {tests[0]}" if tests else "no test files found"})
    return {"checked": True, "ok": all(c["ok"] for c in checks), "checks": checks}


def stamp():
    return datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")


def image_for(namespace, name, build_id):
    return f"{PULL or 'registry.demo'}/{namespace}/{name}:{build_id}"


def sign(namespace, job_name, workload, user):
    """HMAC of what reconcile() acts on: the Job's namespace and name, the workload annotation as is, and who asked."""
    return hmac.new(SIGNING_KEY, json.dumps([namespace, job_name, workload, user]).encode(), hashlib.sha256).hexdigest()


SAFE_POD = {"containers", "automountServiceAccountToken", "tolerations", "nodeSelector", "restartPolicy"}
SAFE_CONTAINER = {"name", "image", "command", "resources", "securityContext"}
LOCKED = {"allowPrivilegeEscalation": False, "privileged": False}


def unsafe(w, namespace):
    """Why a build's workload isn't one New workload would make -> a reason, or None. Defence in depth behind the
    signature: no host access, no volumes, no ServiceAccount token, nothing privileged."""
    if not isinstance(w, dict) or w.get("kind") not in PATHS:
        return "not a Deployment or Job"
    md, spec = w.get("metadata") or {}, w.get("spec") or {}
    if md.get("namespace") != namespace or (md.get("labels") or {}).get("app.kubernetes.io/managed-by") != "sre-dashboard":
        return "namespace or labels differ from the build's"
    pod = (spec.get("template") or {}).get("spec") or {}
    if set(pod) - SAFE_POD or pod.get("automountServiceAccountToken") is not False or len(pod.get("containers") or []) != 1:
        return "pod spec has fields New workload never sets"
    c = pod["containers"][0]
    if set(c) - SAFE_CONTAINER or c.get("securityContext") != LOCKED:
        return "container has fields or a security context New workload never sets"
    return None


def job(namespace, name, build_id, repo, ref, dockerfile, workload, user):
    """The build Job, carrying the workload to create once it succeeds, signed."""
    dest = f"{REGISTRY or 'registry.demo'}/{namespace}/{name}:{build_id}"
    job_name, wl, by = f"build-{name[:40]}-{build_id}", json.dumps(workload, separators=(",", ":")), user or "unknown"
    labels = {"sre-dashboard/build": "true", "sre-dashboard/for": name, "app.kubernetes.io/managed-by": "sre-dashboard"}
    if NAMESPACE:  # builds for every namespace share one: keep job names apart
        job_name, labels = f"build-{namespace[:15]}-{name[:27]}-{build_id}", {**labels, "sre-dashboard/for-namespace": namespace}
        namespace = NAMESPACE
    env = {"REPO": repo, "REF": ref, "DOCKERFILE": dockerfile or "", "DEST": dest, "TEST_STAGE": TEST_STAGE, "TEST_FILES": TEST_FILES,
           "TLS_VERIFY": "false" if INSECURE else "true", **({"REGISTRY_AUTH_FILE": "/run/push/config.json"} if PUSH_SECRET else {})}
    env = [{"name": k, "value": v} for k, v in env.items()]
    secure = {"allowPrivilegeEscalation": False, "privileged": False}
    return {"apiVersion": "batch/v1", "kind": "Job",
            "metadata": {"name": job_name, "namespace": namespace, "labels": labels,
                         "annotations": {BY: by, "sre-dashboard/repo": f"{repo}@{ref}", WORKLOAD: wl,
                                         SIGNATURE: sign(namespace, job_name, wl, by)}},
            "spec": {"backoffLimit": 0, "activeDeadlineSeconds": TIMEOUT_MINUTES * 60, "ttlSecondsAfterFinished": 86400,
                     "template": {"metadata": {"labels": labels}, "spec": {
                         "restartPolicy": "Never", "automountServiceAccountToken": False, "enableServiceLinks": False,
                         **({"runtimeClassName": RUNTIME_CLASS} if RUNTIME_CLASS else {}),
                         "initContainers": [{"name": "clone", "image": GIT, "env": env, "securityContext": secure,
                                             "command": ["sh", "-c", 'git clone --depth 1 --branch "$REF" -- "$REPO" /workspace && git -C /workspace log -1 --format="cloned %H %s"'],
                                             "volumeMounts": [{"name": "workspace", "mountPath": "/workspace"}]}],
                         # rootless: user 1000, no privileged; newuidmap needs privilege escalation and Unconfined profiles
                         "containers": [{"name": "build", "image": PODMAN, "env": env, "command": ["sh", "-c", SCRIPT],
                                         "securityContext": {"runAsUser": 1000, "runAsGroup": 1000, "privileged": False,
                                                             "seccompProfile": {"type": "Unconfined"}, "appArmorProfile": {"type": "Unconfined"}},
                                         "resources": {"requests": {"cpu": "500m", "memory": "1Gi"}, "limits": {"memory": "4Gi"}},
                                         "volumeMounts": [{"name": "workspace", "mountPath": "/workspace", "readOnly": True},
                                                          {"name": "storage", "mountPath": "/home/podman/.local/share/containers"},
                                                          *([{"name": "push", "mountPath": "/run/push", "readOnly": True}] if PUSH_SECRET else [])]}],
                         "volumes": [{"name": "workspace", "emptyDir": {}}, {"name": "storage", "emptyDir": {}},
                                     *([{"name": "push", "secret": {"secretName": PUSH_SECRET, "items": [{"key": ".dockerconfigjson", "path": "config.json"}]}}] if PUSH_SECRET else [])]}}}}


PATHS = {"Deployment": "/apis/apps/v1/namespaces/{}/deployments", "Job": "/apis/batch/v1/namespaces/{}/jobs"}
_done = set()


def reconcile(cluster, now=None):
    """Create the workload of every build that succeeded in the last DEPLOY_WITHIN seconds. Idempotent: an existing
    workload (409) counts as done, so several dashboard processes can run this side by side."""
    from dashboard.workloads import job_state
    now = now or datetime.now(timezone.utc)
    for j in kube.items(cluster, "/apis/batch/v1/jobs", labelSelector="sre-dashboard/build=true"):
        md, st = j["metadata"], j.get("status") or {}
        key = (cluster, md["namespace"], md["name"])
        done_at = st.get("completionTime")
        if key in _done or job_state(j)[0] != "Complete" or not done_at:
            continue
        if (now - datetime.fromisoformat(done_at.replace("Z", "+00:00"))).total_seconds() > DEPLOY_WITHIN:
            continue
        ann = md.get("annotations") or {}
        raw, by = ann.get(WORKLOAD) or "", ann.get(BY) or ""
        _done.add(key)
        if store.enabled() and not store.claim(f"build:{store.digest(key)}", DEPLOY_WITHIN * 2):
            continue  # another replica has it
        if not hmac.compare_digest(ann.get(SIGNATURE) or "", sign(md["namespace"], md["name"], raw, by)):
            auth.audit({"user": None}, "create-workload", cluster, md["namespace"], "Job", md["name"], result="refused", via="build",
                       message="build Job not signed by this dashboard (made elsewhere, edited, or signed with another key): not deploying")
            continue
        try:
            w = json.loads(raw)
        except ValueError:
            w = None
        # a build in BUILD_NAMESPACE deploys to the namespace its signed workload names; any other only to its own
        target = ((w or {}).get("metadata") or {}).get("namespace") if NAMESPACE and md["namespace"] == NAMESPACE else md["namespace"]
        if why := unsafe(w, target):
            auth.audit({"user": by}, "create-workload", cluster, md["namespace"], "Job", md["name"], result="refused", via="build", message=why)
            continue
        who = {"user": by}
        try:
            kube.write(cluster, "POST", PATHS[w["kind"]].format(target), w)
            result = "ok"
        except kube.ApiError as e:
            result = "ok" if e.status == 409 else f"error: {e}"[:300]
        auth.audit(who, "create-workload", cluster, target, w["kind"], w["metadata"]["name"], result=result, build=f'{md["namespace"]}/{md["name"]}', via="build")


_started = threading.Lock()


def start():
    """Run reconcile every 15 seconds in the background, once per process."""
    if kube.DEMO or not REGISTRY or not _started.acquire(blocking=False):
        return

    def loop():
        while True:
            for c in kube.clusters():
                try:
                    reconcile(c)
                except Exception as e:  # one unreachable cluster mustn't stop the others
                    print(json.dumps({"builds": "reconcile failed", "cluster": c, "error": f"{type(e).__name__}: {e}"[:300]}), flush=True)
            time.sleep(15)
    threading.Thread(target=loop, daemon=True, name="builds").start()
