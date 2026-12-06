"""Fix a vulnerable image where Argo CD gets it from: a one-line change in the GitOps repo, as a pull request.

Finds the image in the Application's source path through the GitHub API:
  Kustomize: an `images:` entry (newTag / newName / digest), in the app's path or the bases it pulls in
  Helm:      `repository:` + `tag:` (or `image: repo:tag`) in the app's value files, else values.yaml
  plain:     a container's `image:`
It only proceeds when there's exactly one place to change, edits that line's value as text (formatting and comments
stay), commits to a new branch and opens a pull request. It never pushes to the target branch and never merges.
Needs GITOPS_TOKEN (or GITHUB_TOKEN) with contents and pull-request write access to the repo.
"""
import base64
import json
import os
import posixpath
import re
import time
import urllib.error
import urllib.request

from dashboard import demo, pipelines
from dashboard.kube import DEMO, _cache, cached

TOKEN = (os.environ.get("GITOPS_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "").rstrip("/")
BRANCH_PREFIX = "sre-dashboard/"
YAML = (".yaml", ".yml")
MAX_FILES = 60  # files read per lookup


class Problem(Exception):
    pass


def gh(method, path, body=None):
    if DEMO:
        return demo.gitops(method, path, body)
    if not TOKEN:
        raise Problem("Opening pull requests needs GITOPS_TOKEN (or GITHUB_TOKEN) with contents and pull-request write access.")
    req = urllib.request.Request(pipelines.GITHUB_API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                                          "Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404 and method == "GET":
            return None
        detail = (json.loads(e.read() or b"{}").get("message") or e.reason) if e.code != 404 else "not found, or the token can't see it"
        raise Problem(f"GitHub {e.code} on {method} {path.split('?')[0]}: {detail}")


def split_image(ref):
    """'ghcr.io/a/b:1.2@sha256:..' -> ('ghcr.io/a/b', '1.2', 'sha256:..')"""
    ref, _, digest = ref.partition("@")
    name, tag = (ref.rsplit(":", 1) if ":" in ref.rsplit("/", 1)[-1] else (ref, None))
    return name, tag, digest or None


def same_repo(a, b):
    """docker.io/library/nginx == nginx; compare without the default registry and library/."""
    norm = lambda n: re.sub(r"^(docker\.io/|index\.docker\.io/)?(library/)?", "", n.lower())
    return norm(a) == norm(b)


VALUE = re.compile(r"""^(?P<head>\s*(?:-\s+)?[\w.-]+:\s*)(?P<q>["']?)(?P<val>[^"'#\s]*)(?P=q)(?P<tail>\s*(?:#.*)?)$""")


def set_value(line, new):
    """'  newTag: "1.0"  # pinned' -> '  newTag: "2.0"  # pinned'"""
    m = VALUE.match(line)
    if not m:
        raise Problem(f"can't edit this line safely: {line.strip()}")
    return f"{m['head']}{m['q']}{new}{m['q']}{m['tail']}"


def key_of(line):
    m = re.match(r"^\s*(?:-\s+)?([\w.-]+):", line)
    return m.group(1) if m else None


def col(line):
    """Column where the line's key starts ("  - name: x" -> 4); None for blank and comment lines."""
    m = re.match(r"^(\s*(?:-\s+)?)[\w.-]+:", line)
    return len(m.group(1)) if m else None


def item_start(line):
    return line.lstrip().startswith("- ")


def siblings(lines, i):
    """Keys of the YAML mapping line i belongs to -> {key: line_no}, plus the parent's key under "_parent"."""
    c, out = col(lines[i]), {}
    j = i
    while not item_start(lines[j]) and j > 0:  # up to the start of this mapping
        k = j - 1
        if col(lines[k]) is None or col(lines[k]) > c:
            j = k
            continue
        if col(lines[k]) < c:
            break
        j = k
    parent = next((key_of(lines[k]) for k in range(j - 1, -1, -1) if col(lines[k]) is not None and col(lines[k]) < c), None)
    for k in range(j, len(lines)):
        ck = col(lines[k])
        if ck is None or ck > c:
            continue
        if ck < c or (k > j and item_start(lines[k])):
            break
        out[key_of(lines[k])] = k
    return {**out, "_parent": parent}


# ---------- finding the image ----------

def _read(repo, ref, path):
    """A file -> {"path", "sha", "text"}; a directory -> its listing; missing -> None."""
    f = gh("GET", f"/repos/{repo}/contents/{path}?ref={ref}")
    if f is None or isinstance(f, list):
        return f
    return {"path": f["path"], "sha": f["sha"], "text": base64.b64decode(f["content"]).decode()}


def kustomize_edits(text, old, new):
    """Edits to the `images:` entry naming the old image's repo -> [(line_no, new_line)], or [] when none matches."""
    lines = text.split("\n")
    old_name = split_image(old)[0]
    new_name, new_tag, new_digest = split_image(new)
    found = []
    for i, l in enumerate(lines):
        if key_of(l) != "name" or not (m := VALUE.match(l)) or not same_repo(m["val"], old_name):
            continue
        entry = siblings(lines, i)
        if entry["_parent"] != "images":
            continue
        edits = []
        if new_digest:
            if "digest" not in entry:
                raise Problem("the kustomization pins a tag; switching it to a digest is a judgment call, do it by hand")
            edits.append((entry["digest"], set_value(lines[entry["digest"]], new_digest)))
        elif new_tag:
            if "newTag" not in entry:
                raise Problem(f"the images entry for {old_name} has no newTag to change")
            edits.append((entry["newTag"], set_value(lines[entry["newTag"]], new_tag)))
        if not same_repo(new_name, old_name):
            if "newName" not in entry:
                raise Problem(f"moving to {new_name} needs a newName line in the images entry; add it by hand")
            edits.append((entry["newName"], set_value(lines[entry["newName"]], new_name)))
        found.append(edits)
    if len(found) > 1:
        raise Problem(f"{old_name} appears in {len(found)} images entries")
    return found[0] if found else []


def image_line_edits(text, old, new):
    """`image: repo:tag` lines for the old image's repo -> [(line_no, new_line)]."""
    old_name = split_image(old)[0]
    out = []
    for i, l in enumerate(text.split("\n")):
        if key_of(l) == "image" and (m := VALUE.match(l)) and m["val"] and same_repo(split_image(m["val"])[0], old_name):
            out.append((i, set_value(l, new)))
    return out


def helm_edits(text, old, new):
    """`repository: <old repo>` with a sibling `tag:` (or `image: repo:tag`) in values -> edits."""
    lines = text.split("\n")
    old_name = split_image(old)[0]
    new_name, new_tag, new_digest = split_image(new)
    found = []
    for i, l in enumerate(lines):
        if key_of(l) != "repository" or not (m := VALUE.match(l)):
            continue
        # values often leave the registry to a separate `registry:` key: compare without it too
        if not (same_repo(m["val"], old_name) or same_repo(m["val"], old_name.split("/", 1)[-1])):
            continue
        sib = siblings(lines, i)
        if new_digest and "digest" in sib:
            edits = [(sib["digest"], set_value(lines[sib["digest"]], new_digest))]
        elif new_tag and "tag" in sib:
            edits = [(sib["tag"], set_value(lines[sib["tag"]], new_tag))]
        else:
            raise Problem(f"{old_name} has a repository but no {'digest' if new_digest else 'tag'} beside it in values; set it by hand")
        if not same_repo(new_name, old_name):
            edits.append((i, set_value(l, new_name)))
        found.append(edits)
    if len(found) > 1:
        raise Problem(f"{old_name} appears {len(found)} times in the values")
    return found[0] if found else image_line_edits(text, old, new)


def locate(app, old, new):
    """-> {"file", "sha", "text", "edits", "kind", "looked"}; raises Problem unless exactly one place to change."""
    repo = pipelines.github_repo(app["repo"])
    ref = app["_base"]
    root = (app["path"] or ".").strip("/") or "."
    looked, hits, budget = [], [], [MAX_FILES]

    def read(path):
        if budget[0] <= 0:
            raise Problem(f"stopped after reading {MAX_FILES} files; looked in {', '.join(looked)}")
        budget[0] -= 1
        return _read(repo, ref, path)

    def scan_dir(d, depth=0, seen=None):
        seen = seen if seen is not None else set()
        if d in seen or depth > 3:
            return
        seen.add(d)
        listing = read(d)
        if not isinstance(listing, list):
            return
        names = {e["name"]: e for e in listing}
        kfile = next((n for n in ("kustomization.yaml", "kustomization.yml", "Kustomization") if n in names), None)
        if kfile:
            f = read(posixpath.join(d, kfile))
            looked.append(f["path"])
            if edits := kustomize_edits(f["text"], old, new):
                hits.append({**f, "edits": edits, "kind": "kustomize"})
                return
            for res in re.findall(r"^\s*-\s+([^\s#]+)", f["text"].split("resources:", 1)[1] if "resources:" in f["text"] else "", re.M):
                if "://" in res:
                    continue
                target = posixpath.normpath(posixpath.join(d, res))
                if target.endswith(YAML):
                    rf = read(target)
                    if rf and not isinstance(rf, list):
                        looked.append(rf["path"])
                        if e := image_line_edits(rf["text"], old, new):
                            hits.append({**rf, "edits": e, "kind": "manifest"})
                else:
                    scan_dir(target, depth + 1, seen)
            return
        if "Chart.yaml" in names:
            files = [posixpath.normpath(posixpath.join(d, v)) for v in app.get("value_files") or []] or [posixpath.join(d, "values.yaml")]
            for path in files:
                f = read(path)
                if f and not isinstance(f, list):
                    looked.append(f["path"])
                    if e := helm_edits(f["text"], old, new):
                        hits.append({**f, "edits": e, "kind": "helm"})
            return
        for n, e in sorted(names.items()):
            p = posixpath.join(d, n)
            if e["type"] == "file" and n.endswith(YAML):
                f = read(p)
                looked.append(f["path"])
                if ed := image_line_edits(f["text"], old, new):
                    hits.append({**f, "edits": ed, "kind": "manifest"})
            elif e["type"] == "dir" and depth < 2:
                scan_dir(p, depth + 1, seen)

    scan_dir(root)
    places = sum(len(h["edits"]) if h["kind"] == "manifest" else 1 for h in hits)
    if not hits:
        raise Problem(f"couldn't find {split_image(old)[0]} in {repo} at {ref}; looked in {', '.join(looked) or root}")
    if places > 1:
        raise Problem(f"{split_image(old)[0]} is set in {places} places ({', '.join(h['path'] for h in hits)}); change it by hand")
    return {**hits[0], "repo": repo, "base": ref, "looked": looked}


# ---------- the pull request ----------

def base_branch(app):
    repo = pipelines.github_repo(app["repo"])
    if not repo:
        raise Problem(f"{app['name']} deploys from {app['repo'] or 'a Helm repository'}, not a GitHub repo: change it there")
    if app.get("chart"):
        raise Problem(f"{app['name']} installs chart {app['chart']} from a Helm repository; its image is set in the Application's helm values")
    rev = app["target_revision"]
    if rev in ("", "HEAD"):
        rev = (gh("GET", f"/repos/{repo}") or {}).get("default_branch") or "main"
    head = gh("GET", f"/repos/{repo}/git/ref/heads/{rev}")
    if not head:
        raise Problem(f"{app['name']} tracks {rev}, which isn't a branch in {repo}: open the pull request by hand")
    return rev, head["object"]["sha"]


def preview(app, old, new):
    app = {**app, "_base": base_branch(app)[0]}
    hit = locate(app, old, new)
    lines = hit["text"].split("\n")
    return {"repo": hit["repo"], "base": hit["base"], "file": hit["path"], "kind": hit["kind"],
            "diff": [{"line": i + 1, "before": lines[i], "after": after} for i, after in hit["edits"]]}


def open_pr(app, workload, container, old, new, user, cves=None):
    base, base_sha = base_branch(app)
    hit = locate({**app, "_base": base}, old, new)
    lines = hit["text"].split("\n")
    for i, after in hit["edits"]:
        lines[i] = after
    text = "\n".join(lines)
    repo, name = hit["repo"], workload["name"]
    branch = f"{BRANCH_PREFIX}{app['name']}-{re.sub(r'[^A-Za-z0-9._-]+', '-', split_image(new)[1] or 'digest')[:40]}-{int(time.time())}"
    gh("POST", f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": base_sha})
    title = f"Update {split_image(old)[0].rsplit('/', 1)[-1]} {split_image(old)[1] or ''} → {split_image(new)[1] or split_image(new)[2] or new} in {name}".replace("  ", " ")
    gh("PUT", f"/repos/{repo}/contents/{hit['path']}", {"message": title, "branch": branch, "sha": hit["sha"],
                                                         "content": base64.b64encode(text.encode()).decode()})
    c = cves or {}
    body = "\n".join([
        f"Updates the `{container}` container of {workload['kind']} `{workload['namespace']}/{name}` (Argo CD app `{app['name']}`, cluster `{workload['cluster']}`).",
        "", f"- From: `{old}`", f"- To: `{new}`", f"- File: `{hit['path']}` ({hit['kind']})", "",
        (f"**Fixes:** {c.get('CRITICAL', 0)} critical and {c.get('HIGH', 0)} high vulnerabilities reported by Trivy in the current image"
         + (f": {', '.join(c['ids'][:20])}" + (" and more" if len(c['ids']) > 20 else "") if c.get("ids") else "") + "." if c else ""),
        "", f"Requested by {user} from the SRE dashboard" + (f": {DASHBOARD_URL}/#/w/{workload['cluster']}/{workload['namespace']}/{workload['kind']}/{name}" if DASHBOARD_URL else "."),
        "Once merged, Argo CD deploys it on its next sync.",
    ])
    pr = gh("POST", f"/repos/{repo}/pulls", {"title": title, "head": branch, "base": base, "body": body})
    _cache.pop(("fix-prs", repo), None)
    return {"url": pr["html_url"], "number": pr["number"], "repo": repo, "file": hit["path"], "branch": branch, "base": base}


def prs(app):
    """The dashboard's fix pull requests for an app, newest first, each marked deployed once Argo CD synced its merge."""
    repo = pipelines.github_repo(app["repo"])
    if not repo:
        return []
    def fetch():
        try:
            return gh("GET", f"/repos/{repo}/pulls?state=all&per_page=50&sort=created&direction=desc") or []
        except Problem:
            return []
    listing = fetch() if DEMO else cached(("fix-prs", repo), 60, fetch)  # one call per repo, however many apps
    deployed = {h["revision"] for h in app["history"]} | {app["revision"]}
    return [{"number": p["number"], "title": p["title"], "url": p["html_url"], "created": p["created_at"],
             "state": "merged" if p.get("merged_at") else p["state"], "merged": p.get("merged_at"),
             "deployed": bool(p.get("merge_commit_sha")) and p.get("merged_at") is not None and p["merge_commit_sha"] in deployed}
            for p in listing if p["head"]["ref"].startswith(f"{BRANCH_PREFIX}{app['name']}-")][:10]
