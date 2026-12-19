"""Fix PRs in the GitOps repo: finding the image in plain, Kustomize and Helm layouts, a one-line edit, and the
GitHub calls (against an in-memory fake). Never a push to the target branch."""
import base64

import pytest

from dashboard import gitops

KUSTOMIZATION = """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ../../base   # shared
images:
  - name: ghcr.io/acme/sidecar
    newTag: "0.9.1"
  - name: ghcr.io/acme/checkout
    newTag: "5bc4667"   # pinned by CI
patches:
  - path: replicas.yaml
"""
BASE_DEPLOY = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: checkout
spec:
  template:
    spec:
      containers:
        - name: app
          image: ghcr.io/acme/checkout:latest
"""
VALUES = """# values for prod
replicaCount: 3
image:
  registry: docker.io
  repository: library/nginx
  tag: 1.16.0   # old
  pullPolicy: IfNotPresent
sidecar:
  image:
    repository: busybox
    tag: "1.36"
"""
PLAIN = """apiVersion: apps/v1
kind: Deployment
metadata: {name: legacy-web}
spec:
  template:
    spec:
      containers:
      - name: web
        image: 'nginx:1.16.0'
        ports: [{containerPort: 80}]
"""


class FakeGitHub:
    def __init__(self, files, default="main"):
        self.files = {"main": dict(files)}
        self.default, self.calls, self.prs = default, [], []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path.split("?")[0], body))
        repo_path = path.split("?")[0].split("/", 3)[3] if path.count("/") >= 3 else ""
        ref = path.split("ref=")[1] if "ref=" in path else None
        if method == "GET" and path == "/repos/acme/gitops":
            return {"default_branch": self.default}
        if method == "GET" and "/git/ref/heads/" in path:
            b = path.rsplit("/heads/", 1)[1]
            return {"object": {"sha": f"sha-{b}"}} if b in self.files else None
        if method == "GET" and "/contents/" in path:
            p = repo_path.split("contents/", 1)[1].strip("/")
            files = self.files[ref]
            if p in files:
                return {"path": p, "sha": f"blob-{p}", "content": base64.b64encode(files[p].encode()).decode()}
            kids = {f[len(p) + 1:].split("/")[0]: f for f in files if f.startswith(p + "/")}
            if not kids:
                return None
            return [{"name": n, "type": "file" if files.get(f"{p}/{n}") is not None else "dir"} for n in kids]
        if method == "POST" and path.endswith("/git/refs"):
            self.files[body["ref"].split("refs/heads/")[1]] = dict(self.files["main"])
            return {}
        if method == "PUT" and "/contents/" in path:
            assert body["branch"] != "main"
            self.files[body["branch"]][repo_path.split("contents/", 1)[1]] = base64.b64decode(body["content"]).decode()
            return {}
        if method == "POST" and path.endswith("/pulls"):
            self.prs.append(body)
            return {"html_url": "https://github.com/acme/gitops/pull/7", "number": 7}
        if method == "GET" and path.startswith("/repos/acme/gitops/pulls"):
            return [{"number": 7, "title": "x", "html_url": "u", "created_at": "t", "state": "closed", "merged_at": "m",
                     "merge_commit_sha": "c" * 40, "head": {"ref": "sre-dashboard/checkout/2.0-1"}},
                    {"number": 8, "title": "y", "html_url": "u", "created_at": "t", "state": "open", "merged_at": None,
                     "merge_commit_sha": None, "head": {"ref": "renovate/foo"}},
                    {"number": 9, "title": "z", "html_url": "u", "created_at": "t", "state": "open", "merged_at": None,
                     "merge_commit_sha": None, "head": {"ref": "sre-dashboard/checkout-api/1.0-1"}}]  # another app
        raise AssertionError((method, path))


def app(path, **kw):
    return {"name": "checkout", "repo": "https://github.com/acme/gitops.git", "path": path, "target_revision": "HEAD",
            "chart": None, "value_files": [], "history": [{"revision": "c" * 40}], "revision": "d" * 40, **kw}


WL = {"cluster": "prod", "namespace": "shop", "kind": "Deployment", "name": "checkout"}


@pytest.fixture
def github(monkeypatch):
    def make(files):
        g = FakeGitHub(files)
        monkeypatch.setattr(gitops, "gh", g)
        return g
    return make


def test_kustomize_overlay_images_entry(github):
    g = github({"apps/checkout/overlays/prod/kustomization.yaml": KUSTOMIZATION, "apps/checkout/base/deploy.yaml": BASE_DEPLOY,
                "apps/checkout/base/kustomization.yaml": "resources:\n  - deploy.yaml\n"})
    p = gitops.preview(app("apps/checkout/overlays/prod"), "ghcr.io/acme/checkout:5bc4667", "ghcr.io/acme/checkout:6.0.1")
    assert p["file"] == "apps/checkout/overlays/prod/kustomization.yaml" and p["kind"] == "kustomize" and p["base"] == "main"
    assert p["diff"] == [{"line": 9, "before": '    newTag: "5bc4667"   # pinned by CI', "after": '    newTag: "6.0.1"   # pinned by CI'}]
    assert not any(m != "GET" for m, _, _ in g.calls)  # a preview writes nothing


def test_kustomize_falls_through_to_the_base_manifest(github):
    github({"apps/web/kustomization.yaml": "resources:\n  - ../base\n", "apps/base/kustomization.yaml": "resources:\n- deploy.yaml\n",
            "apps/base/deploy.yaml": BASE_DEPLOY})
    p = gitops.preview(app("apps/web"), "ghcr.io/acme/checkout:latest", "ghcr.io/acme/checkout:2.0.0")
    assert p["file"] == "apps/base/deploy.yaml" and p["diff"][0]["after"] == "          image: ghcr.io/acme/checkout:2.0.0"


def test_helm_values_tag_beside_repository(github):
    github({"charts/web/Chart.yaml": "name: web\n", "charts/web/values.yaml": VALUES, "charts/web/values-prod.yaml": VALUES})
    p = gitops.preview(app("charts/web", value_files=["values-prod.yaml"]), "nginx:1.16.0", "nginx:1.27.3-alpine")
    assert p["file"] == "charts/web/values-prod.yaml" and p["kind"] == "helm"
    assert p["diff"] == [{"line": 6, "before": "  tag: 1.16.0   # old", "after": "  tag: 1.27.3-alpine   # old"}]


def test_helm_repository_change_edits_both(github):
    github({"c/Chart.yaml": "", "c/values.yaml": VALUES})
    p = gitops.preview(app("c"), "nginx:1.16.0", "nginxinc/nginx-unprivileged:1.27-alpine")
    assert [d["after"] for d in p["diff"]] == ["  tag: 1.27-alpine   # old", "  repository: nginxinc/nginx-unprivileged"]


def test_plain_manifest_keeps_quotes(github):
    github({"legacy/deploy.yaml": PLAIN, "legacy/svc.yaml": "kind: Service\n"})
    p = gitops.preview(app("legacy"), "nginx:1.16.0", "nginx:1.27-alpine")
    assert p["diff"][0]["after"] == "        image: 'nginx:1.27-alpine'"


def test_ambiguous_and_missing_are_refused_with_where_it_looked(github):
    github({"x/a.yaml": PLAIN, "x/b.yaml": PLAIN})
    with pytest.raises(gitops.Problem, match="set in 2 places"):
        gitops.preview(app("x"), "nginx:1.16.0", "nginx:1.27")
    github({"x/a.yaml": "kind: ConfigMap\n"})
    with pytest.raises(gitops.Problem, match="couldn't find nginx.*looked in x/a.yaml"):
        gitops.preview(app("x"), "nginx:1.16.0", "nginx:1.27")


@pytest.mark.parametrize("a,msg", [({"repo": "https://gitlab.com/acme/gitops"}, "not a GitHub repo"),
                                   ({"chart": "nginx", "repo": "https://github.com/acme/gitops.git"}, "Helm repository"),
                                   ({"target_revision": "v1.2.0"}, "isn't a branch")])
def test_sources_we_cant_change(github, a, msg):
    github({"x/a.yaml": PLAIN})
    with pytest.raises(gitops.Problem, match=msg):
        gitops.preview(app("x", **a), "nginx:1.16.0", "nginx:1.27")


def test_open_pr_branches_commits_and_leaves_main_alone(github):
    g = github({"apps/checkout/overlays/prod/kustomization.yaml": KUSTOMIZATION})
    pr = gitops.open_pr(app("apps/checkout/overlays/prod"), WL, "app", "ghcr.io/acme/checkout:5bc4667", "ghcr.io/acme/checkout:6.0.1",
                        "alice@acme.dev", cves={"CRITICAL": 2, "HIGH": 5, "ids": ["CVE-2024-1", "CVE-2024-2"]})
    assert pr["url"].endswith("/pull/7") and pr["branch"].startswith("sre-dashboard/checkout/6.0.1-") and pr["base"] == "main"
    assert g.files["main"]["apps/checkout/overlays/prod/kustomization.yaml"] == KUSTOMIZATION  # main untouched
    changed = g.files[pr["branch"]]["apps/checkout/overlays/prod/kustomization.yaml"]
    assert changed == KUSTOMIZATION.replace('newTag: "5bc4667"', 'newTag: "6.0.1"')  # byte for byte otherwise
    (body,) = g.prs
    assert body["head"] == pr["branch"] and body["base"] == "main" and body["title"] == "Update checkout 5bc4667 → 6.0.1 in checkout"
    assert "2 critical and 5 high" in body["body"] and "CVE-2024-1" in body["body"] and "alice@acme.dev" in body["body"]
    writes = [(m, p) for m, p, _ in g.calls if m != "GET"]
    assert [m for m, _ in writes] == ["POST", "PUT", "POST"] and not any("merge" in p for _, p in writes)


def test_prs_lists_the_dashboards_and_marks_deployed(github):
    github({})
    (p,) = gitops.prs(app("x"))
    assert p["number"] == 7 and p["state"] == "merged" and p["deployed"] is True


def test_no_token_is_a_clear_message(monkeypatch):
    monkeypatch.setattr(gitops, "DEMO", False)
    monkeypatch.setattr(gitops, "TOKEN", "")
    with pytest.raises(gitops.Problem, match="GITOPS_TOKEN"):
        gitops.gh("GET", "/repos/acme/gitops")


@pytest.mark.parametrize("line,new,want", [('  newTag: "1"  # c', "2", '  newTag: "2"  # c'), ("- image: a:1", "a:2", "- image: a:2"),
                                           ("tag: 1.0", "1.1", "tag: 1.1")])
def test_set_value(line, new, want):
    assert gitops.set_value(line, new) == want


# ---------- through the action, endpoint and chat (demo data and its in-memory acme/gitops) ----------

from dashboard import actions, auth, demo, kube  # noqa: E402
from dashboard.app import app as flask_app  # noqa: E402


@pytest.fixture
def demo_repo(monkeypatch):
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    demo.GITOPS.update(branches={}, prs=[])
    kube._cache.clear()
    return demo.GITOPS


def test_preview_endpoint(demo_repo):
    c = flask_app.test_client()
    q = "cluster=prod-us-east-1&namespace=shop&kind=Deployment&name=checkout"
    p = c.get(f"/api/gitops/preview?{q}&image=ghcr.io/acme/checkout:6.0.1").json
    assert p["file"] == "apps/checkout/overlays/prod-us-east-1/kustomization.yaml" and p["old_image"] == "ghcr.io/acme/checkout:5bc4667"
    assert p["diff"][0]["after"].strip() == 'newTag: "6.0.1"' and p["cves"]["HIGH"] >= 1 and demo_repo["prs"] == []
    assert "Give an image" in c.get(f"/api/gitops/preview?{q}&image=bad%20image").json["error"]
    assert c.get("/api/gitops/preview?cluster=prod-us-east-1&namespace=argocd&kind=Deployment&name=argocd-server&image=a:1").status_code == 404


def test_preview_needs_write_access(demo_repo, monkeypatch):
    monkeypatch.setattr(auth, "grants", lambda ident, policy=None: {"view": None})
    assert flask_app.test_client().get("/api/gitops/preview?cluster=prod-us-east-1&namespace=shop&kind=Deployment&name=checkout&image=a:1").status_code == 403


def test_action_opens_the_pr_and_lists_it(demo_repo, capsys):
    r = flask_app.test_client().post("/api/actions/gitops-pr", json={"cluster": "prod-us-east-1", "namespace": "shop", "kind": "Deployment",
                                                                     "name": "checkout", "image": "ghcr.io/acme/checkout:6.0.1", "confirm": "checkout"})
    assert r.status_code == 200 and "https://github.com/acme/gitops/pull/100" in r.json["message"]
    (pr,) = demo_repo["prs"]
    assert pr["base"]["ref"] == "main" and pr["head"]["ref"].startswith("sre-dashboard/checkout/6.0.1-")
    assert demo_repo["branches"]["main"]["apps/checkout/overlays/prod-us-east-1/kustomization.yaml"].count('"5bc4667"') == 1
    audit = [l for l in capsys.readouterr().out.splitlines() if '"gitops-pr"' in l][-1]
    assert '"result": "ok"' in audit and "pull/100" in audit and '"image": "ghcr.io/acme/checkout:6.0.1"' in audit
    d = flask_app.test_client().get("/api/workloads/prod-us-east-1/shop/Deployment/checkout").json
    assert d["pipeline"]["fix_prs"][0]["number"] == 100 and d["pipeline"]["fix_prs"][0]["state"] == "open"


def test_action_refused_without_an_argo_app(demo_repo):
    r = flask_app.test_client().post("/api/actions/gitops-pr", json={"cluster": "prod-us-east-1", "namespace": "argocd", "kind": "Deployment",
                                                                     "name": "argocd-server", "image": "a:1", "confirm": "argocd-server"})
    assert r.status_code == 409 and "Update image" in r.json["message"] and demo_repo["prs"] == []


def test_github_problems_are_refusals(demo_repo, monkeypatch):
    monkeypatch.setattr(gitops, "gh", lambda *a, **k: (_ for _ in ()).throw(gitops.Problem("GitHub 403: Resource not accessible")))
    r = flask_app.test_client().post("/api/actions/gitops-pr", json={"cluster": "staging", "namespace": "shop", "kind": "Deployment",
                                                                     "name": "checkout", "image": "ghcr.io/acme/checkout:6.0.1"})
    assert r.status_code == 409 and "403" in r.json["message"]
