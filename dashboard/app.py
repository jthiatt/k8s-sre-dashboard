"""SRE dashboard: one JSON API over every cluster, plus a single-page UI. Run with DEMO=1 to try it without a cluster."""
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from flask import stream_with_context, Flask, Response, abort, g, jsonify, render_template, request

from dashboard import access, actions, argocd, auth, builds, chat, cost, explain, gitops, gpu, history, hubble, kube, ldap, logs, misconfig, pipelines, resources, runbooks, slo, status, terminal, throttling, vulns, workloads

app = Flask(__name__)
pool = ThreadPoolExecutor(max_workers=16)


def per_cluster(fn, cluster=None):
    """Run fn(cluster) for one or every cluster in parallel -> (merged list, {cluster: error})."""
    names = [cluster] if cluster else kube.clusters()
    out, errors = [], {}
    for name, fut in [(n, pool.submit(fn, n)) for n in names]:
        try:
            out.extend(fut.result())
        except Exception as e:  # one unreachable cluster mustn't blank the whole page
            errors[name] = f"{type(e).__name__}: {e}"[:300]
    return out, errors


def cost_history(cluster, ws, window=None):
    """OpenCost/Prometheus history for a cluster (cached), or an empty one when neither is configured."""
    return history.for_cluster(cluster, window, ws, (cost.CPU_HOURLY, cost.MEM_HOURLY))


def enriched(cluster):
    """Workloads with their cost and vulnerability summary attached."""
    reports = vulns.reports(cluster)
    ws = workloads.workloads(cluster)
    hpas = resources.hpas(cluster)
    hist = cost_history(cluster, ws)
    thr = throttling.for_cluster(cluster, ws)
    gpus = gpu.for_cluster(cluster, ws)["workloads"]
    rows = []
    for w in ws:
        h = hist["workloads"].get((w["namespace"], w["kind"], w["name"]))
        gp = gpus.get((w["namespace"], w["kind"], w["name"]))
        rows.append({**{k: v for k, v in w.items() if k != "pods"}, "pod_count": len(w["pods"]),
                     "pods_brief": [{k: p[k] for k in ("name", "status", "containers")} for p in w["pods"]],
                     "cost": cost.workload_cost(w, h, hist["window"], gp), "gpu_usage": gp,
                     "vulns": vulns.summary(reports.get((w["namespace"], w["kind"], w["name"]), [])),
                     "hpa": {k: h[k] for k in ("min", "max", "current", "at_max")} if (h := hpas.get((w["namespace"], w["kind"], w["name"]))) else None,
                     # None: no Prometheus (unknown); {} with a source: not throttled, or no CPU limit (cpu_limit tells which)
                     "throttle": throttling.brief(thr["workloads"].get((w["namespace"], w["kind"], w["name"]))) or ({} if thr["source"] else None)})
    return rows


# Script only from this app (no inline script: an injected <script> or onerror can't run), no framing (a page
# elsewhere can't trick a click on Restart), images only from here (a model answer can't send data out in an image
# URL). Inline style attributes stay: the UI and xterm set them. Fonts: Google Fonts, as index.html loads them.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; object-src 'none'; "
       "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
SECURITY_HEADERS = {"Content-Security-Policy": CSP, "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "same-origin"}


@app.after_request
def security_headers(resp):
    for k, v in SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    return resp


@app.before_request
def who():
    access.refresh()
    if actions.ENABLED and actions.CREATE:
        builds.start()
    g.identity = auth.identity(request.headers)
    if g.identity is None and request.path.startswith("/api/"):
        return jsonify({"error": "not signed in", "sign_in": auth.SIGN_IN_URL}), 401
    if request.path.startswith("/api/") and request.path != "/api/me" and not auth.permissions(g.identity):
        return jsonify({"error": "no access: you have no role here"}), 403


def need(permission, cluster=None, namespace=None):
    """403 unless the user has the permission (in that cluster and namespace, if given)."""
    if not auth.can(g.identity, permission, cluster, namespace):
        where = f" in {cluster}/{namespace}" if namespace else ""
        abort(Response(json.dumps({"error": f"You don't have the {permission} permission{where}."}), 403, mimetype="application/json"))


# Long-lived streams (log follows, traffic, terminals, chat, Explain) each hold one of gunicorn's 64 threads while open.
# Cap them, in all and per user, so a few busy tabs or a script can't take every thread and stop the dashboard (#113).
MAX_STREAMS = int(os.environ.get("MAX_STREAMS", "40"))
MAX_STREAMS_PER_USER = int(os.environ.get("MAX_STREAMS_PER_USER", "8"))
_streams, _streams_lock = {}, threading.Lock()


def stream_slot():
    """Take a stream slot for this user -> release() (safe to call more than once), or abort with 429."""
    who = (g.identity or {}).get("user") or request.remote_addr or "?"
    with _streams_lock:
        if sum(_streams.values()) >= MAX_STREAMS or _streams.get(who, 0) >= MAX_STREAMS_PER_USER:
            mine = _streams.get(who, 0) >= MAX_STREAMS_PER_USER
            abort(Response(json.dumps({"error": f"You have {MAX_STREAMS_PER_USER} live views open (logs, terminals, traffic, chat): close one."
                                       if mine else "The dashboard is serving as many live views as it can: try again shortly."}),
                           429, mimetype="application/json"))
        _streams[who] = _streams.get(who, 0) + 1
    held = [True]

    def release():
        with _streams_lock:
            if held[0]:
                held[0] = False
                if _streams.get(who, 0) > 1:
                    _streams[who] -= 1
                else:
                    _streams.pop(who, None)
    return release


def sse(gen, release, context=False):
    """A text/event-stream response that gives its stream slot back when the stream ends or the client goes away."""
    def run():
        try:
            yield from gen
        finally:
            release()
    resp = Response(stream_with_context(run()) if context else run(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    resp.call_on_close(release)
    return resp


def visible(rows, key=lambda r: (r["cluster"], r["namespace"])):
    """The rows in namespaces this user may view (all of them for most people)."""
    need("view")
    sc = auth.scope(g.identity)
    return rows if sc is None else [r for r in rows if auth.allows(sc, *key(r))]


@app.get("/api/me")
def api_me():
    perms = auth.permissions(g.identity)
    sc = auth.scope(g.identity)
    access.seen(g.identity)
    if not perms:  # once per page load: the UI shows "no access" and calls nothing else
        auth.audit(g.identity, "sign-in", None, None, None, None, result="denied", message="no role")
    return jsonify({**g.identity, "auth_proxy": auth.AUTH_PROXY, "sign_out": auth.SIGN_OUT_URL if auth.AUTH_PROXY else None,
                    "permissions": sorted(perms), "roles": auth.roles(g.identity), "can_write": "actions" in perms,
                    # where view is limited to, as "cluster/namespace" ("*" for any); None: everywhere
                    "scope": None if sc is None else sorted(f"{c}/{n}" for c, n in sc),
                    **dict(zip(("teams", "orgs"), auth.teams_and_orgs(g.identity))),
                    "actions": actions.ENABLED, "terminal": actions.ENABLED and terminal.ENABLED and "terminal" in perms,
                    "create_workloads": actions.ENABLED and actions.CREATE and "actions" in perms,
                    "build_from_git": actions.ENABLED and actions.CREATE and builds.enabled() and "actions" in perms, "prod_pattern": actions.PROD.pattern, "explain": explain.ENABLED, "chat": explain.ENABLED and g.identity.get("user") is not None and "view" in perms,
                    "traffic": [c for c in kube.clusters() if hubble.enabled(c)]})


@app.post("/api/explain")
def api_explain():
    """Claude's read on a failing workload, streamed as server-sent events: data {"text"} deltas, then `event: done`
    with the rendered HTML. POST only, so a link or prefetch can't spend tokens."""
    if not explain.ENABLED:
        return jsonify({"error": "Set ANTHROPIC_API_KEY to turn on explanations."}), 404
    if cross_site():
        abort(403)
    b = request.get_json(silent=True)
    if not isinstance(b, dict) or not all(isinstance(b.get(k), str) and b[k] for k in ("cluster", "namespace", "kind", "name")):
        return jsonify({"error": "send JSON with cluster, namespace, kind and name"}), 400
    need("view", b["cluster"], b["namespace"])
    snap = explain.snapshot(b["cluster"], b["namespace"], b["kind"], b["name"], b.get("pod") or None)
    if snap is None:
        abort(404)
    release = stream_slot()

    def events():
        try:
            for kind, data in explain.stream(snap):
                yield (f"data: {json.dumps({'text': data})}\n\n" if kind == "text"
                       else f"event: done\ndata: {json.dumps(data)}\n\n")
        except Exception as e:  # rate limit, auth, refusal: show it in the panel
            yield f"event: error\ndata: {json.dumps(f'{type(e).__name__}: {e}'[:400])}\n\n"

    return sse(events(), release)


def cross_site():
    """A browser POST from another site (CSRF). Compares hosts only: behind a TLS ingress the app sees http://."""
    origin = request.headers.get("Origin")
    return origin is not None and urlparse(origin).netloc != request.host


def _chat_sse(conv, can_act):
    """The caller holds conv["busy"]; it's released once, when the stream ends or the response closes (also when the
    tab went away before the stream started)."""
    held = [True]
    try:
        slot = stream_slot()
    except BaseException:
        conv["busy"].release()
        raise

    def release():
        slot()
        if held[0]:
            held[0] = False
            try:
                chat.save(conv)
            finally:
                conv["busy"].release()

    def gen():
        try:
            for kind, data in chat.turn(conv, g.identity, can_act):
                yield f"event: {kind}\ndata: {json.dumps(data, default=str)}\n\n"
            yield f"event: end\ndata: {json.dumps({'id': conv['id'], 'tool_calls': conv['tool_calls'], 'tokens': conv['tokens']})}\n\n"
        except Exception as e:  # limit, rate limit, auth, refusal: show it in the chat
            yield f"event: error\ndata: {json.dumps(f'{type(e).__name__}: {e}'[:400] if not isinstance(e, chat.Limit) else str(e))}\n\n"
        finally:
            release()
    resp = Response(stream_with_context(gen()), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    resp.call_on_close(release)
    return resp


def _hold(conv):
    """Take the conversation before changing it: a second tab or a double-click gets 409 instead of a corrupt history."""
    if not conv["busy"].acquire(blocking=False):
        abort(Response(json.dumps({"error": "Still answering the last message."}), 409, mimetype="application/json"))


def _chat_guard():
    if not explain.ENABLED:
        abort(404)
    if cross_site():
        abort(403)
    if g.identity.get("user") is None:
        abort(401)
    need("view")  # the tools only answer about the namespaces this user may view (chat.run_tool)
    b = request.get_json(silent=True)
    if not isinstance(b, dict):
        abort(400)
    return b


@app.post("/api/chat")
def api_chat():
    """JSON {conversation?, message, context?} -> SSE: thinking, text, tool, proposal, answer, end | error."""
    b = _chat_guard()
    if not isinstance(b.get("message"), str) or not b["message"].strip():
        return jsonify({"error": "message is required"}), 400
    conv = chat.conversation(b.get("conversation"), g.identity["user"], create=True)
    _hold(conv)
    conv["messages"].append({"role": "user", "content": chat.context_note(b.get("context")) + b["message"][:8000]})
    return _chat_sse(conv, actions.ENABLED and auth.can_write(g.identity))


@app.post("/api/chat/<cid>/proposals/<pid>")
def api_chat_decide(cid, pid):
    """JSON {decision: approve|reject, confirm?} -> runs or rejects the proposal, then Claude follows up (SSE)."""
    b = _chat_guard()
    conv = chat.conversation(cid, g.identity["user"])
    if not conv or b.get("decision") not in ("approve", "reject"):
        abort(404 if not conv else 400)
    _hold(conv)
    try:
        p, note = chat.decide(conv, g.identity, pid, b["decision"], b.get("confirm"), b.get("replicas"), b)
    except BaseException as e:
        conv["busy"].release()
        if isinstance(e, chat.Limit):
            return jsonify({"error": str(e)}), 409
        raise
    conv["messages"].append({"role": "user", "content": note})
    resp = _chat_sse(conv, actions.ENABLED and auth.can_write(g.identity))
    resp.headers["X-Proposal"] = json.dumps({"status": p["status"], "result": p.get("result")})
    return resp


@app.delete("/api/chat/<cid>")
def api_chat_clear(cid):
    if cross_site():
        abort(403)
    chat.clear(cid, g.identity.get("user"))
    return "", 204


@app.post("/api/actions/<action>")
def api_action(action):
    """JSON body: cluster, namespace, kind, name, plus replicas / history_id, and confirm (the name) on prod clusters.
    Every attempt is audited, including refused and denied ones."""
    if action not in actions.ACTIONS:
        abort(404)
    if cross_site():
        abort(403)  # cross-site request (JSON-only already forces a CORS preflight we never answer)
    b = request.get_json(force=False, silent=True)
    if not isinstance(b, dict):
        return jsonify({"error": "send a JSON object with Content-Type: application/json"}), 415
    payload, status_code = actions.perform(g.identity, action, b)
    return jsonify(payload), status_code


@app.get("/api/builds/preflight")
def api_build_preflight():
    """Whether a Git repo can be built and deployed: a Dockerfile with a test stage, and unit tests."""
    a = request.args
    if not (actions.ENABLED and actions.CREATE and builds.enabled() and auth.can(g.identity, "actions")):
        abort(403)
    try:
        return jsonify(builds.preflight(a.get("repo", ""), a.get("ref") or "main", a.get("dockerfile") or None))
    except builds.Problem as e:
        return jsonify({"error": str(e)}), 400


@app.get("/api/gitops/preview")
def api_gitops_preview():
    """What a fix pull request would change: repo, file, the line before and after, and the CVEs it addresses."""
    a = request.args
    if not actions.ENABLED or not auth.can(g.identity, "actions", a.get("cluster", ""), a.get("namespace", "")):
        abort(403)
    w = workloads.find(a.get("cluster", ""), a.get("namespace", ""), a.get("kind", ""), a.get("name", ""))
    app_ = next((x for x in pipelines.apps(a["cluster"]) if x["name"] == w["argo_app"]), None) if w and w["argo_app"] else None
    if not app_:
        return jsonify({"error": "No Argo CD app manages this workload, so there's no Git repo to change."}), 404
    try:
        actions._image(a.get("image"))
        c = actions._container(w, a.get("container"))
        out = gitops.preview(app_, c["image"], a["image"])
    except (actions.Refused, gitops.Problem) as e:  # 200: an answer to "what would change?", asked as the user types
        return jsonify({"error": str(e)})
    return jsonify({**out, "old_image": c["image"], "container": c["name"], "cves": actions.cve_summary(a["cluster"], w["namespace"], w["kind"], w["name"])})


def effective(ident, policy=None):
    """What a user gets: roles, teams, orgs, permissions, and where (None: everywhere)."""
    teams, orgs = auth.teams_and_orgs(ident, policy)
    gr = auth.grants(ident, policy)
    return {"roles": auth.roles(ident, policy), "teams": teams, "orgs": orgs, "permissions": sorted(gr),
            "where": {p: None if s is None else sorted(f"{c}/{n}" for c, n in s) for p, s in sorted(gr.items())}}


def _access_page():
    need("access")
    access.refresh(force=True)
    try:
        policy = access.read()[0]
    except Exception as e:
        policy = {}
        access._state["error"] = access._state["error"] or f"{type(e).__name__}: {e}"[:400]
    namespaces = sorted({w["namespace"] for c in kube.clusters() for w in _safe(workloads.workloads, c)})
    users = [{**u, "last": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(u["last"])),
              **effective({"user": u["user"], "groups": u["groups"], "local": False})} for u in access.seen_users()]
    return {**access.status(), "ldap": ldap.status(), "policy": policy, "builtin_roles": {k: sorted(v) for k, v in auth.BUILTIN_ROLES.items()},
            "permissions": list(auth.PERMISSIONS), "cluster_wide": sorted(auth.CLUSTER_WIDE),
            "clusters": kube.clusters(), "namespaces": namespaces, "users": users, "changes": auth.recent()}


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:  # an unreachable cluster just gives no namespace hints
        return []


@app.get("/api/access")
def api_access():
    """The access policy as JSON plus what the admin panel needs: where it's stored, whether it can be saved, the
    built-in roles, known clusters and namespaces, and the users seen since the app started with what they get."""
    return jsonify(_access_page())


@app.put("/api/access")
def api_access_save():
    """JSON {policy, version}: validate, refuse an edit that would lock the editor out, save if nobody saved since
    `version` (else 409), audit."""
    need("access")
    if cross_site():
        abort(403)
    b = request.get_json(silent=True)
    if not isinstance(b, dict) or "policy" not in b:
        return jsonify({"error": "send JSON with policy and version"}), 400
    if not access.editable():
        return jsonify({"error": f"The policy ({access.describe() or 'none'}) is read-only here: set access.editable in the Helm chart."}), 409
    try:
        draft = auth.parse(b["policy"])
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not g.identity["local"] and "access" not in auth.permissions(g.identity, draft):
        return jsonify({"error": "This would take away your own access to this page. Keep an admin binding for you or one of your groups."}), 400
    before = auth.POLICY
    try:
        access.save(b["policy"], b.get("version"))
    except access.Conflict as e:
        return jsonify({"error": f"{e} Reload to see the latest, then make your change again."}), 409
    old = {(x["role"], tuple(sorted(x["users"])), tuple(sorted(x["groups"]))) for x in (before or {}).get("bindings", [])}
    new = {(x["role"], tuple(sorted(x["users"])), tuple(sorted(x["groups"]))) for x in draft["bindings"]}
    auth.audit(g.identity, "access-update", None, None, None, access.describe(), result="ok",
               bindings=len(draft["bindings"]), added=[f"{r}: {', '.join([*u, *g_])}" for r, u, g_ in sorted(new - old)],
               removed=[f"{r}: {', '.join([*u, *g_])}" for r, u, g_ in sorted(old - new)],
               roles=sorted(set(b["policy"].get("roles") or {})), teams=sorted(set(b["policy"].get("teams") or {})),
               orgs=sorted(set(b["policy"].get("orgs") or {})))
    return jsonify(_access_page())


@app.post("/api/access/check")
def api_access_check():
    """JSON {user, groups, policy?} -> what that user would get, under the draft policy if given (else the live one)."""
    need("access")
    b = request.get_json(silent=True)
    if not isinstance(b, dict) or not isinstance(b.get("user"), str) or not b["user"].strip():
        return jsonify({"error": "send JSON with user (and groups)"}), 400
    groups = b.get("groups") or []
    if isinstance(groups, str):
        groups = [x.strip() for x in groups.split(",") if x.strip()]
    from_ldap = ldap.groups(b["user"].strip())  # as at sign-in
    groups = [*groups, *(x for x in from_ldap if x not in groups)]
    try:
        policy = auth.parse(b["policy"]) if b.get("policy") is not None else auth.POLICY
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({**effective({"user": b["user"].strip(), "groups": groups, "local": False}, policy), "ldap_groups": from_ldap})


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/")
def index():
    return render_template("index.html", demo=kube.DEMO)


@app.get("/api/clusters")
def api_clusters():
    rows, errors = per_cluster(enriched)
    rows, sc = visible(rows), auth.scope(g.identity)
    out = []
    for c in kube.clusters():
        if not auth.in_cluster(sc, c):
            continue
        ws = [w for w in rows if w["cluster"] == c]
        out.append({"name": c, "error": errors.get(c), "workloads": len(ws),
                    "healthy": sum(w["health"] == "healthy" for w in ws),
                    "degraded": sum(w["health"] == "degraded" for w in ws),
                    "down": sum(w["health"] == "down" for w in ws),
                    "pods": sum(w["pod_count"] for w in ws), "restarts": sum(w["restarts"] for w in ws),
                    "cpu": sum(w["cpu"] for w in ws), "cpu_request": sum(w["cpu_request"] for w in ws),
                    "memory": sum(w["memory"] for w in ws), "mem_request": sum(w["mem_request"] for w in ws),
                    "monthly": sum(w["cost"]["monthly"] for w in ws),
                    "critical": sum(w["vulns"]["counts"]["CRITICAL"] for w in ws),
                    "high": sum(w["vulns"]["counts"]["HIGH"] for w in ws),
                    # GPUs on nodes that no pod holds: whole-cluster information, so only for whole-cluster viewers
                    "gpu_nodes": None if sc is not None or errors.get(c) else
                    [{k: n[k] for k in ("name", "model", "gpus", "allocated", "free_monthly")} for n in gpu.for_cluster(c, workloads.workloads(c))["nodes"]]})
    return jsonify(out)


@app.get("/api/workloads")
def api_workloads():
    rows, errors = per_cluster(enriched, request.args.get("cluster"))
    return jsonify({"workloads": visible(rows), "errors": errors})


def _slo_row(w):
    return {**{k: w[k] for k in ("cluster", "namespace", "kind", "name", "health")}, "slo": slo.for_workload(w)}


@app.get("/api/slos")
def api_slos():
    """Every APM-instrumented workload this user may view, with its SLOs (#143). Splunk is asked once per service
    per CACHE_SECONDS, in parallel."""
    rows, errors = per_cluster(lambda c: [w for w in workloads.workloads(c) if w.get("apm")], request.args.get("cluster"))
    rows = list(pool.map(_slo_row, visible(rows)))
    return jsonify({"workloads": rows, "errors": errors, "configured": slo.configured(), "windows": list(slo.WINDOWS),
                    "defaults": slo.DEFAULTS, "down_error_rate": slo.DOWN_ERROR_RATE})


@app.get("/api/slos/<cluster>/<namespace>/<kind>/<name>")
def api_workload_slo(cluster, namespace, kind, name):
    need("view", cluster, namespace)
    w = workloads.find(cluster, namespace, kind, name)
    if not w or not w.get("apm"):
        abort(404)
    return jsonify(_slo_row(w))


@app.get("/api/workloads/<cluster>/<namespace>/<kind>/<name>")
def api_workload(cluster, namespace, kind, name):
    need("view", cluster, namespace)
    w = workloads.find(cluster, namespace, kind, name)
    if not w:
        abort(404)
    reports = vulns.reports(cluster).get((namespace, kind, name), [])
    audit = misconfig.audits(cluster).get((namespace, kind, name))
    app_name = w["argo_app"]
    argo = next((a for a in pipelines.apps(cluster) if a["name"] == app_name), None) if app_name else None
    hist = cost_history(cluster, workloads.workloads(cluster))
    h = hist["workloads"].get((namespace, kind, name))
    gp = gpu.for_cluster(cluster, workloads.workloads(cluster))["workloads"].get((namespace, kind, name))
    c = cost.workload_cost(w, h, hist["window"], gp)
    states = {p["status"] for p in w["pods"]} | {p["last_termination"] for p in w["pods"] if p["last_termination"]}
    if w["batch"]:  # a finished pod's Error isn't a crash loop; the Job's reason (BackoffLimitExceeded) picks the runbook
        runs = w["batch"].get("runs") or [w["batch"]]
        states = (states - {"Error", "Completed"}) | {r.get("reason") or r.get("state") for r in runs[:1]}
    return jsonify({**w, "cost": c, "recommendation": cost.recommendation(w, c, h, hist["window"], gp), "gpu_usage": gp,
                    "vuln_summary": vulns.summary(reports), "vuln_reports": reports,
                    "misconfig": audit, "exposed_secrets": misconfig.secrets(cluster).get((namespace, kind, name), []),
                    "events": workloads.events(cluster, namespace, name),
                    "pipeline": {**pipelines.pipeline(argo), "fix_prs": gitops.prs(argo)} if argo else None,
                    "runbooks": runbooks.related([name], states) if auth.can(g.identity, "runbooks") else [],
                    "resources": resources.panel(cluster, w, h, throttling.for_cluster(cluster, workloads.workloads(cluster))) if kind in actions.PLURAL else None})


@app.get("/api/cost")
def api_cost():
    window = history.window_or_default(request.args.get("window"))
    rows, errors = per_cluster(workloads.workloads, request.args.get("cluster"))
    hist = {c: cost_history(c, [w for w in rows if w["cluster"] == c], window) for c in {w["cluster"] for w in rows}}
    gpus = {c: gpu.for_cluster(c, [w for w in rows if w["cluster"] == c]) for c in hist}
    out = cost.summarize(visible(rows), hist, gpus)
    if auth.scope(g.identity) is not None:  # a cluster's trend is all of it: sum just the namespaces shown instead
        for b in out["by_cluster"]:
            trends = [n["trend"] for n in out["by_namespace"] if n["cluster"] == b["cluster"]]
            b["trend"] = [sum(t) for t in zip(*trends)] if trends else []
    return jsonify({**out, "window": window, "windows": list(history.WINDOWS), "errors": errors})


@app.get("/api/gpu")
def api_gpu():
    """GPU workloads with utilization and cost; GPU nodes and their unallocated GPUs for whoever sees whole clusters."""
    rows, errors = per_cluster(workloads.workloads, request.args.get("cluster"))
    gpus = {c: gpu.for_cluster(c, [w for w in rows if w["cluster"] == c]) for c in {w["cluster"] for w in rows}}
    out = []
    for w in visible([w for w in rows if w["gpu"]]):
        gp = gpus[w["cluster"]]["workloads"][(w["namespace"], w["kind"], w["name"])]
        out.append({**{k: w[k] for k in ("cluster", "namespace", "kind", "name", "health", "health_reason", "desired", "ready", "gpu")}, **gp,
                    "pods": [{k: p[k] for k in ("name", "node", "gpu", "status")} for p in w["pods"] if p["gpu"]]})
    sc = auth.scope(g.identity)
    nodes = None if sc is not None else [{"cluster": c, **n} for c, v in sorted(gpus.items()) for n in v["nodes"]]
    models = {}  # what a new GPU workload can ask for: models and free GPUs, without the node names
    for c, v in gpus.items():
        for n in v["nodes"]:
            m = models.setdefault(c, {}).setdefault(n["model"] or "", {"model": n["model"], "hourly": gpu.price(n["model"]), "free": 0, "max_per_node": 0})
            m["free"] += n["gpus"] - n["allocated"]
            m["max_per_node"] = max(m["max_per_node"], n["gpus"])
    return jsonify({"workloads": out, "nodes": nodes, "errors": errors, "thresholds": {"idle": gpu.IDLE, "low": gpu.LOW},
                    "models": {c: list(m.values()) for c, m in models.items()}, "limits": {"max_gpus": actions.MAX_GPUS, "max_job_hours": actions.MAX_JOB_HOURS},
                    "sources": {c: {"source": v["source"], "error": v["error"]} for c, v in gpus.items()},
                    "prices": {"default": gpu.HOURLY, "by_model": dict(gpu.BY_MODEL)}})


@app.get("/api/vulns")
def api_vulns():
    sc = auth.scope(g.identity)

    def rows(cluster):
        ws = {(w["namespace"], w["kind"], w["name"]): w for w in workloads.workloads(cluster)}
        auto = {a["name"] for a in pipelines.apps(cluster) if a["auto_sync"]}
        return [{"cluster": cluster, "namespace": ns, "kind": kind, "name": name, **vulns.summary(rs),
                 "argo_app": (ws.get((ns, kind, name)) or {}).get("argo_app"),
                 "auto_sync": (ws.get((ns, kind, name)) or {}).get("argo_app") in auto,
                 "linked": kind in workloads.KINDS,  # Jobs, static Pods etc. have no workload page (yet)
                 "images": [r["image"] for r in rs], "top_fix": next((r["remediation"][0] for r in rs if r["remediation"]), None)}
                for (ns, kind, name), rs in vulns.reports(cluster).items()]
    out, errors = per_cluster(rows, request.args.get("cluster"))
    out = visible(out)
    cves = {}
    for cluster in ([request.args["cluster"]] if request.args.get("cluster") else kube.clusters()):
        if cluster in errors:
            continue
        for (ns, kind, name), rs in vulns.reports(cluster).items():
            if not auth.allows(sc, cluster, ns):
                continue
            for r in rs:
                for v in r["vulnerabilities"]:
                    e = cves.setdefault(v["vulnerabilityID"], {**v, "workloads": set()})
                    e["workloads"].add(f"{cluster}/{ns}/{name}")
    top = sorted(cves.values(), key=lambda v: (vulns.SEVERITIES.index(v["severity"] or "UNKNOWN"), -len(v["workloads"])))
    totals = {s: sum(w["counts"][s] for w in out) for s in vulns.SEVERITIES}

    def config_rows(cluster):
        return [{"cluster": cluster, "namespace": ns, "kind": kind, "name": name, "linked": kind in workloads.KINDS,
                 **misconfig.summary(a), "checks": [{k: c[k] for k in ("id", "title", "severity")} for c in a["checks"]]}
                for (ns, kind, name), a in misconfig.audits(cluster).items() if a["checks"]]

    def secret_rows(cluster):
        return [{"cluster": cluster, "namespace": ns, "kind": kind, "name": name, "linked": kind in workloads.KINDS, **s}
                for (ns, kind, name), found in misconfig.secrets(cluster).items() for s in found]
    configs, _ = per_cluster(config_rows, request.args.get("cluster"))
    secrets, _ = per_cluster(secret_rows, request.args.get("cluster"))
    configs, secrets = visible(configs), visible(secrets)
    return jsonify({"workloads": sorted(out, key=lambda w: -w["risk"]), "totals": totals, "errors": errors,
                    "cves": [{**v, "workloads": sorted(v["workloads"])} for v in top[:100]],
                    "misconfig": sorted(configs, key=lambda w: -w["risk"]), "exposed_secrets": secrets})


@app.get("/api/pipelines")
def api_pipelines():
    need("view")
    sc = auth.scope(g.identity)  # an Argo CD app is in the namespace it deploys to
    out, errors = per_cluster(lambda c: [{**pipelines.pipeline(a), "fix_prs": gitops.prs(a)} for a in pipelines.apps(c)
                                         if sc is None or a["destination"] and auth.allows(sc, c, a["destination"])],
                              request.args.get("cluster"))
    return jsonify({"apps": out, "errors": errors, "github_token": bool(pipelines.GITHUB_TOKEN) or kube.DEMO})


@app.get("/api/pipelines/<cluster>/<name>/live")
def api_pipeline_live(cluster, name):
    """For one app's page, on demand: its events and (with ARGOCD_URL) what differs from Git."""
    need("view")
    if cluster not in kube.clusters():
        abort(404)
    sc = auth.scope(g.identity)
    app_ = next((a for a in pipelines.apps(cluster) if a["name"] == name), None)
    if not app_ or not (sc is None or app_["destination"] and auth.allows(sc, cluster, app_["destination"])):
        abort(Response(json.dumps({"error": f"No Argo CD application {name} in {cluster} that you can see."}), 404, mimetype="application/json"))
    evs = [{"type": e.get("type"), "reason": e.get("reason"), "message": e.get("message"), "count": e.get("count") or 1,
            "last": e.get("lastTimestamp") or e.get("eventTime") or e["metadata"].get("creationTimestamp")}
           for e in kube.items(cluster, f"/api/v1/namespaces/{app_['namespace']}/events")
           if (e.get("involvedObject") or {}).get("kind") == "Application" and e["involvedObject"].get("name") == name]
    out = {"events": sorted(evs, key=lambda e: e["last"] or "", reverse=True)[:30], "diffs": None, "diff_error": None,
           "diff_configured": argocd.configured(cluster)}
    if out["diff_configured"]:
        try:  # cluster-scoped objects (""): only for people who see everything
            out["diffs"] = argocd.diffs(cluster, app_, lambda ns: sc is None or bool(ns) and auth.allows(sc, cluster, ns))
        except Exception as e:
            out["diff_error"] = f"Argo CD API: {type(e).__name__}: {e}"[:300]
    return jsonify(out)


@app.get("/api/status")
def api_status():
    need("status")
    try:
        s = status.status()
    except Exception as e:
        return jsonify({"configured": True, "error": f"Splunk API error: {e}"}), 502
    if s.get("configured"):
        for cluster, services in s["clusters"].items():
            for name, svc in services.items():
                svc["runbooks"] = [rb["slug"] for rb in runbooks.related([name])]
    return jsonify(s)


@app.get("/api/runbooks")
def api_runbooks():
    need("runbooks")
    return jsonify(runbooks.search(request.args.get("q", "")))


@app.get("/api/runbooks/<slug>")
def api_runbook(slug):
    need("runbooks")
    return jsonify(runbooks.get(slug) or abort(404))


NAME = kube.NAME
METRICS_EVERY = 15


@app.get("/api/traffic/<cluster>/<namespace>")
def api_traffic(cluster, namespace):
    """Live Hubble flows as SSE: `hello`, then `flows` (a list) about every second, `metrics` every 15s, `error`."""
    workload = request.args.get("workload") or None
    if cluster not in kube.clusters() or not NAME.match(namespace) or (workload and not NAME.match(workload)):
        abort(404)
    need("view", cluster, namespace)
    if not hubble.enabled(cluster):
        return jsonify({"error": f"No Hubble Relay configured for {cluster} (HUBBLE_RELAY_URL)"}), 404
    ev = lambda kind, data: f"event: {kind}\ndata: {json.dumps(data)}\n\n"
    release = stream_slot()

    def gen():
        yield ev("hello", {"cluster": cluster, "namespace": namespace, "workload": workload, "demo": kube.DEMO})
        box, last = {}, 0.0

        def fetch():
            box["m"] = hubble.metrics(cluster, namespace)
        try:
            for batch in hubble.stream(cluster, namespace, workload):
                yield ev("flows", batch)
                if "m" in box:
                    yield ev("metrics", box.pop("m"))
                if time.time() - last > METRICS_EVERY:  # off-thread, so a slow Prometheus never stalls the flows
                    last = time.time()
                    threading.Thread(target=fetch, daemon=True).start()
        except hubble.Busy as e:
            yield ev("error", str(e))
        except Exception as e:
            yield ev("error", f"{type(e).__name__}: {e}"[:400])

    return sse(gen(), release)


@app.post("/api/terminal")
def api_terminal():
    """Open a shell in a pod. JSON body: cluster, namespace, name (the pod), container, confirm, cols, rows.
    Server-sent events: `open` ({id, container, containers}), `out` (base64 bytes), `end` (why it ended)."""
    if cross_site():
        abort(403)
    b = request.get_json(force=False, silent=True)
    if not isinstance(b, dict):
        return jsonify({"error": "send a JSON object with Content-Type: application/json"}), 415
    release = stream_slot()
    s, err = terminal.open_session(g.identity, b)
    if err:
        release()
        return jsonify(err[0]), err[1]
    out = terminal.output(s)

    def gen():
        try:
            yield f"event: open\ndata: {json.dumps({k: s[k] for k in ('id', 'container', 'containers')})}\n\n"
            for kind, data in out:
                yield ": ping\n\n" if kind == "ping" else f"event: {kind}\ndata: {json.dumps(data)}\n\n"
        finally:
            out.close()
    resp = sse(gen(), release)
    resp.call_on_close(lambda: terminal.close(s))  # the tab went away before the stream started
    return resp


@app.post("/api/terminal/<sid>")
def api_terminal_input(sid):
    """Keystrokes ({"data": "..."}) or a resize ({"cols", "rows"}) for a terminal this user opened."""
    if cross_site():
        abort(403)
    s, b = terminal.find(g.identity, sid), request.get_json(force=False, silent=True)
    if not s:
        return jsonify({"error": "no such terminal (it ended?)"}), 404
    if not isinstance(b, dict):
        return jsonify({"error": "send a JSON object with Content-Type: application/json"}), 415
    try:
        if isinstance(b.get("data"), str):
            terminal.write(s, b["data"][:65536])
        terminal.resize(s, b.get("cols"), b.get("rows"))
    except Exception as e:  # the shell went away mid-keystroke
        return jsonify({"error": f"{type(e).__name__}: {e}"[:300]}), 410
    return "", 204


MAX_TAIL = 5000


def _log_target(cluster, *names, container=None):
    """404 unless these are a known cluster and Kubernetes names (they go into API paths); -> tail, clamped (#114)."""
    if cluster not in kube.clusters() or not all(kube.NAME.match(n) for n in names) or (container and not kube.NAME.match(container)):
        abort(404)
    try:
        return max(1, min(int(request.args.get("tail", 500)), MAX_TAIL))
    except ValueError:
        abort(Response(json.dumps({"error": "tail is a number of lines"}), 400, mimetype="application/json"))


@app.get("/api/logs/<cluster>/<namespace>/<pod>")
def api_logs(cluster, namespace, pod):
    """Server-sent events, one log line per `data:` message. follow=1 keeps the stream open."""
    args = request.args
    tail = _log_target(cluster, namespace, pod, container=args.get("container"))
    need("view", cluster, namespace)
    lines = kube.log_lines(cluster, namespace, pod, container=args.get("container") or None,
                           tail=tail, follow=args.get("follow") == "1",
                           previous=args.get("previous") == "1")
    release = stream_slot()

    def stream():
        try:
            for line in lines:
                yield f"data: {json.dumps(line)}\n\n"
        except Exception as e:
            yield f"event: error\ndata: {json.dumps(str(e)[:500])}\n\n"
        yield "event: end\ndata: \"\"\n\n"

    return sse(stream(), release)


@app.get("/api/logs/<cluster>/<namespace>/<kind>/<name>")
def api_workload_logs(cluster, namespace, kind, name):
    """Every pod of a workload in one SSE stream: data is {"pod", "container", "line"}; `event: sys` for joins/ends."""
    if kind not in workloads.KINDS:
        abort(404)
    tail = _log_target(cluster, namespace, name)
    need("view", cluster, namespace)
    events = logs.merged(cluster, namespace, kind, name, tail=tail,
                         follow=request.args.get("follow") != "0")
    release = stream_slot()

    def stream():
        try:
            for ev in events:
                if ev[0] == "line":
                    yield f"data: {json.dumps({'pod': ev[1], 'container': ev[2], 'line': ev[3]})}\n\n"
                elif ev[0] == "sys":
                    yield f"event: sys\ndata: {json.dumps(ev[1])}\n\n"
                else:
                    yield ": ping\n\n"
        except Exception as e:
            yield f"event: error\ndata: {json.dumps(str(e)[:500])}\n\n"
        finally:
            events.close()
        yield "event: end\ndata: \"\"\n\n"

    return sse(stream(), release)


if __name__ == "__main__":  # pragma: no cover  (local dev; the container runs gunicorn)
    # localhost by default: there's no login, and this can read every pod's logs
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8080")), threaded=True)
