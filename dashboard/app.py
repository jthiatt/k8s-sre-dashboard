"""SRE dashboard: one JSON API over every cluster, plus a single-page UI. Run with DEMO=1 to try it without a cluster."""
import json
import os
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, Response, abort, g, jsonify, render_template, request

from dashboard import actions, auth, explain, history, logs, misconfig, cost, kube, pipelines, runbooks, status, vulns, workloads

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
    hist = cost_history(cluster, ws)
    rows = []
    for w in ws:
        h = hist["workloads"].get((w["namespace"], w["kind"], w["name"]))
        rows.append({**{k: v for k, v in w.items() if k != "pods"}, "pod_count": len(w["pods"]),
                     "pods_brief": [{k: p[k] for k in ("name", "status", "containers")} for p in w["pods"]],
                     "cost": cost.workload_cost(w, h, hist["window"]),
                     "vulns": vulns.summary(reports.get((w["namespace"], w["kind"], w["name"]), []))})
    return rows


@app.before_request
def who():
    g.identity = auth.identity(request.headers)
    if g.identity is None and request.path.startswith("/api/"):
        return jsonify({"error": "not signed in", "sign_in": auth.SIGN_IN_URL}), 401


@app.get("/api/me")
def api_me():
    return jsonify({**g.identity, "auth_proxy": auth.AUTH_PROXY, "can_write": auth.can_write(g.identity),
                    "actions": actions.ENABLED, "prod_pattern": actions.PROD.pattern, "explain": explain.ENABLED})


@app.post("/api/explain")
def api_explain():
    """Claude's read on a failing workload, streamed as server-sent events: data {"text"} deltas, then `event: done`
    with the rendered HTML. POST only, so a link or prefetch can't spend tokens."""
    if not explain.ENABLED:
        return jsonify({"error": "Set ANTHROPIC_API_KEY to turn on explanations."}), 404
    if request.headers.get("Origin") not in (None, request.host_url.rstrip("/")):
        abort(403)
    b = request.get_json(silent=True)
    if not isinstance(b, dict) or not all(isinstance(b.get(k), str) and b[k] for k in ("cluster", "namespace", "kind", "name")):
        return jsonify({"error": "send JSON with cluster, namespace, kind and name"}), 400
    snap = explain.snapshot(b["cluster"], b["namespace"], b["kind"], b["name"], b.get("pod") or None)
    if snap is None:
        abort(404)

    def sse():
        try:
            for kind, data in explain.stream(snap):
                yield (f"data: {json.dumps({'text': data})}\n\n" if kind == "text"
                       else f"event: done\ndata: {json.dumps(data)}\n\n")
        except Exception as e:  # rate limit, auth, refusal: show it in the panel
            yield f"event: error\ndata: {json.dumps(f'{type(e).__name__}: {e}'[:400])}\n\n"

    return Response(sse(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/actions/<action>")
def api_action(action):
    """JSON body: cluster, namespace, kind, name, plus replicas / history_id, and confirm (the name) on prod clusters.
    Every attempt is audited, including refused and denied ones."""
    if action not in actions.ACTIONS:
        abort(404)
    if request.headers.get("Origin") not in (None, request.host_url.rstrip("/")):
        abort(403)  # cross-site request (JSON-only already forces a CORS preflight we never answer)
    b = request.get_json(force=False, silent=True)
    if not isinstance(b, dict):
        return jsonify({"error": "send a JSON object with Content-Type: application/json"}), 415
    kind = actions.ACTIONS[action][0] or b.get("kind")
    cluster, namespace, name = b.get("cluster"), b.get("namespace"), b.get("name")
    extra = {k: b[k] for k in ("replicas", "history_id") if k in b}

    def done(result, status, message):
        auth.audit(g.identity, action, cluster, namespace, kind, name, result=result, message=message, **extra)
        return jsonify({"ok": result == "ok", "message": message}), status

    if not actions.ENABLED:
        return done("denied", 403, "Actions are turned off (ACTIONS_ENABLED).")
    if not auth.can_write(g.identity):
        return done("denied", 403, "You don't have permission to make changes.")
    if not all(isinstance(v, str) and v for v in (cluster, namespace, name)) or cluster not in kube.clusters():
        return done("refused", 400, "cluster, namespace and name are required")
    if actions.needs_typed_name(cluster) and b.get("confirm") != name:
        return done("refused", 400, f"{cluster} looks like production: type the name ({name}) to confirm.")
    try:
        message = actions.ACTIONS[action][1](cluster, namespace, name, g.identity["user"], kind=kind, **extra)
    except actions.Refused as e:
        return done("refused", 409, str(e))
    except kube.ApiError as e:  # e.g. 403 from RBAC without deploy/rbac-actions.yaml
        return done("error", e.status if 400 <= e.status < 500 else 502, str(e))
    return done("ok", 200, message + (" (demo data: nothing was changed)" if kube.DEMO else ""))


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/")
def index():
    return render_template("index.html", demo=kube.DEMO)


@app.get("/api/clusters")
def api_clusters():
    rows, errors = per_cluster(enriched)
    out = []
    for c in kube.clusters():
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
                    "high": sum(w["vulns"]["counts"]["HIGH"] for w in ws)})
    return jsonify(out)


@app.get("/api/workloads")
def api_workloads():
    rows, errors = per_cluster(enriched, request.args.get("cluster"))
    return jsonify({"workloads": rows, "errors": errors})


@app.get("/api/workloads/<cluster>/<namespace>/<kind>/<name>")
def api_workload(cluster, namespace, kind, name):
    w = workloads.find(cluster, namespace, kind, name)
    if not w:
        abort(404)
    reports = vulns.reports(cluster).get((namespace, kind, name), [])
    audit = misconfig.audits(cluster).get((namespace, kind, name))
    app_name = w["argo_app"]
    argo = next((a for a in pipelines.apps(cluster) if a["name"] == app_name), None) if app_name else None
    hist = cost_history(cluster, workloads.workloads(cluster))
    h = hist["workloads"].get((namespace, kind, name))
    c = cost.workload_cost(w, h, hist["window"])
    states = {p["status"] for p in w["pods"]} | {p["last_termination"] for p in w["pods"] if p["last_termination"]}
    if w["batch"]:  # a finished pod's Error isn't a crash loop; the Job's reason (BackoffLimitExceeded) picks the runbook
        runs = w["batch"].get("runs") or [w["batch"]]
        states = (states - {"Error", "Completed"}) | {r.get("reason") or r.get("state") for r in runs[:1]}
    return jsonify({**w, "cost": c, "recommendation": cost.recommendation(w, c, h, hist["window"]),
                    "vuln_summary": vulns.summary(reports), "vuln_reports": reports,
                    "misconfig": audit, "exposed_secrets": misconfig.secrets(cluster).get((namespace, kind, name), []),
                    "events": workloads.events(cluster, namespace, name),
                    "pipeline": pipelines.pipeline(argo) if argo else None,
                    "runbooks": runbooks.related([name], states)})


@app.get("/api/cost")
def api_cost():
    window = history.window_or_default(request.args.get("window"))
    rows, errors = per_cluster(workloads.workloads, request.args.get("cluster"))
    hist = {c: cost_history(c, [w for w in rows if w["cluster"] == c], window) for c in {w["cluster"] for w in rows}}
    return jsonify({**cost.summarize(rows, hist), "window": window, "windows": list(history.WINDOWS), "errors": errors})


@app.get("/api/vulns")
def api_vulns():
    def rows(cluster):
        return [{"cluster": cluster, "namespace": ns, "kind": kind, "name": name, **vulns.summary(rs),
                 "linked": kind in workloads.KINDS,  # Jobs, static Pods etc. have no workload page (yet)
                 "images": [r["image"] for r in rs], "top_fix": next((r["remediation"][0] for r in rs if r["remediation"]), None)}
                for (ns, kind, name), rs in vulns.reports(cluster).items()]
    out, errors = per_cluster(rows, request.args.get("cluster"))
    cves = {}
    for cluster in ([request.args["cluster"]] if request.args.get("cluster") else kube.clusters()):
        if cluster in errors:
            continue
        for (ns, kind, name), rs in vulns.reports(cluster).items():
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
    return jsonify({"workloads": sorted(out, key=lambda w: -w["risk"]), "totals": totals, "errors": errors,
                    "cves": [{**v, "workloads": sorted(v["workloads"])} for v in top[:100]],
                    "misconfig": sorted(configs, key=lambda w: -w["risk"]), "exposed_secrets": secrets})


@app.get("/api/pipelines")
def api_pipelines():
    out, errors = per_cluster(lambda c: [pipelines.pipeline(a) for a in pipelines.apps(c)], request.args.get("cluster"))
    return jsonify({"apps": out, "errors": errors, "github_token": bool(pipelines.GITHUB_TOKEN) or kube.DEMO})


@app.get("/api/status")
def api_status():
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
    return jsonify(runbooks.search(request.args.get("q", "")))


@app.get("/api/runbooks/<slug>")
def api_runbook(slug):
    return jsonify(runbooks.get(slug) or abort(404))


@app.get("/api/logs/<cluster>/<namespace>/<pod>")
def api_logs(cluster, namespace, pod):
    """Server-sent events, one log line per `data:` message. follow=1 keeps the stream open."""
    args = request.args
    lines = kube.log_lines(cluster, namespace, pod, container=args.get("container") or None,
                           tail=int(args.get("tail", 500)), follow=args.get("follow") == "1",
                           previous=args.get("previous") == "1")

    def stream():
        try:
            for line in lines:
                yield f"data: {json.dumps(line)}\n\n"
        except Exception as e:
            yield f"event: error\ndata: {json.dumps(str(e)[:500])}\n\n"
        yield "event: end\ndata: \"\"\n\n"

    return Response(stream(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/logs/<cluster>/<namespace>/<kind>/<name>")
def api_workload_logs(cluster, namespace, kind, name):
    """Every pod of a workload in one SSE stream: data is {"pod", "container", "line"}; `event: sys` for joins/ends."""
    events = logs.merged(cluster, namespace, kind, name, tail=int(request.args.get("tail", 500)),
                         follow=request.args.get("follow") != "0")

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

    return Response(stream(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":  # pragma: no cover  (local dev; the container runs gunicorn)
    # localhost by default: there's no login, and this can read every pod's logs
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8080")), threaded=True)
