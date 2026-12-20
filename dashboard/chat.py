"""Troubleshooting chat: Claude investigates with the dashboard's own read-only tools, follows runbooks, and, with a
definite root cause, proposes one of the existing actions. Nothing changes until the user approves the proposal in
the UI; approval goes through actions.perform (the same checks, confirmation and audit as the buttons).

Conversations live in memory (one gunicorn worker), belong to the user who started them, and have limits on tool
calls and tokens. Tool results are bounded and never include Secrets or environment variables.
"""
import json
import os
import threading
import time
import uuid

from dashboard import actions, auth, explain, hubble, kube, resources, misconfig, pipelines, runbooks, status, store, vulns, workloads

MODEL = os.environ.get("CHAT_MODEL", explain.MODEL)
MAX_TOOL_CALLS = int(os.environ.get("CHAT_MAX_TOOL_CALLS", "40"))  # per conversation
MAX_TOKENS = int(os.environ.get("CHAT_MAX_TOKENS", "600000"))  # input + output, per conversation
MAX_STEPS = 12  # model calls per user message
IDLE_SECONDS = 4 * 3600

SYSTEM = """You are the troubleshooting assistant in an SRE dashboard for Kubernetes, working with an on-call \
engineer. You investigate with read-only tools over the dashboard's clusters, then explain what's wrong.

How to work:
- Start from the engineer's context (the cluster, namespace and workload they're viewing) when they give one.
- Use tools to look before answering; don't guess. Keep investigating until you can name a cause or have run out of \
useful checks. Prefer a few well-chosen calls over many.
- Before proposing any fix, search the runbooks and read the one that matches. Follow its steps and say which step \
you're on. If no runbook matches, say so, and offer to draft one from what you found (Markdown with front matter: \
title, services, triggers, tags).
- Cite evidence: quote the exact log lines, events or fields you relied on, in backticks.
- Write kubectl commands with the cluster as --context, and the real namespace and names.

Mitigation:
- Only call propose_action when you have a definite root cause that the evidence shows, and the action addresses it \
(a runbook step, ideally). If you aren't sure, say what would confirm it instead.
- Vulnerable images: use security_findings, then pick a specific, current, supported tag (never latest), preferably \
the same image family; mention a minimal base (alpine, distroless, Chainguard).
  - Workload managed by an Argo CD app (describe_workload shows argo): propose gitops-pr, a pull request in the app's \
Git repo. Say why: a direct change would be reverted by auto-sync, or drift from Git otherwise. After approval, give \
the PR link and say the fix lands once it's merged and Argo CD syncs.
  - Not managed by Argo CD: propose set-image. Set run_as_non_root only when the new image supports it (e.g. nginx \
needs nginxinc/nginx-unprivileged). After approval, check the rollout finished and the pods are Ready.
  - Either way, Trivy re-scans on its own schedule.
- Network symptoms (timeouts, connection refused, 5xx between services, DNS errors): use traffic. DROPPED with \
POLICY_DENIED means a network policy blocks the path: say which policy direction is missing; never propose deleting a \
policy. Rising 5xx or p95 on one edge points at the destination: describe it next.
- Sizing (describe_workload has per-container requests, limits, peak usage and recommendations): propose \
set-resources from observed usage plus headroom; never below peak usage. For an OOMKilled container, raise the memory \
limit above the limit it died at (usage stops there, so the real peak is higher) and set the memory request to match. \
Prefer no CPU limit (it throttles). With little usage data and VPA installed, propose a vpa in Off mode to gather \
recommendations first. Never a VPA in Auto/Recreate mode alongside an HPA on CPU or memory.
- CPU throttling (resources.containers[].throttle, share of CFS periods throttled): latency, timeouts or slow health \
checks with throttle peak ≥ 5% (serious at 25%) mean the CPU limit is the bottleneck even when average CPU looks low. \
Propose set-resources that removes the CPU limit (cpu_limit "") or raises it above peak usage, keeping the request.
- Autoscaling (describe_workload resources.hpa): an HPA pinned at its maximum (at_max, ScalingLimited) under load \
means it needs a higher max_replicas, or the pods are undersized: propose autoscale with a higher max, not scale (the \
HPA would undo a manual scale). For a workload with steady load swings and no HPA, propose autoscale (min ≥ 2 for \
availability, CPU ~70%). It needs requests on every container; autoscale-off removes it.
- propose_action doesn't run anything: the engineer approves or rejects it. After calling it, stop and wait.
- When told a proposal was approved and ran, check whether it worked (health, pods, events) and report back. If it \
was rejected, don't propose it again unless asked.

Style: short and direct. Markdown. Lead with the answer, then evidence, then next steps. Link runbooks as \
[title](#/runbooks/slug) and workloads as [name](#/w/cluster/namespace/Kind/name)."""


# ---------- tools (read-only) ----------

def _cap(items, n):
    return items[:n] + ([{"truncated": f"{len(items) - n} more not shown"}] if len(items) > n else [])


def _clusters(cluster):
    return [cluster] if cluster else kube.clusters()


def list_workloads(cluster=None, namespace=None, problems_only=False, name_contains=None, scope=None):
    out, errors = [], {}
    for c in _clusters(cluster):
        try:
            for w in workloads.workloads(c):
                if (namespace and w["namespace"] != namespace) or (name_contains and name_contains.lower() not in w["name"].lower()):
                    continue
                if not auth.allows(scope, c, w["namespace"]):
                    continue
                if problems_only and w["health"] in ("healthy", "scaled-down", "suspended"):
                    continue
                out.append({"cluster": c, "namespace": w["namespace"], "kind": w["kind"], "name": w["name"],
                            "health": w["health"], "reason": w.get("health_reason"), "ready": f'{w["ready"]}/{w["desired"]}',
                            "restarts": w["restarts"]})
        except Exception as e:
            errors[c] = str(e)[:200]
    out.sort(key=lambda r: (r["health"] == "healthy", -r["restarts"]))
    return {"workloads": _cap(out, 60), "unreachable": errors}


def cluster_overview(scope=None):
    rows = []
    for c in kube.clusters():
        if not auth.in_cluster(scope, c):
            continue
        try:
            ws = [w for w in workloads.workloads(c) if auth.allows(scope, c, w["namespace"])]
            rows.append({"cluster": c, "workloads": len(ws), **{h: sum(w["health"] == h for w in ws) for h in ("healthy", "degraded", "down")},
                         "restarts": sum(w["restarts"] for w in ws)})
        except Exception as e:
            rows.append({"cluster": c, "error": str(e)[:200]})
    return {"clusters": rows}


def describe_workload(cluster, namespace, kind, name):
    """Status, pods, events, resources, last Argo CD sync and CI run, matching runbooks: everything but logs."""
    snap = explain.snapshot(cluster, namespace, kind, name, logs=False)
    if snap is None:
        return {"error": f"no {kind} {namespace}/{name} in {cluster}"}
    w = workloads.find(cluster, namespace, kind, name)
    from dashboard import cost
    snap["cost"] = {k: v for k, v in cost.workload_cost(w).items() if k in ("monthly", "cpu_efficiency", "mem_efficiency", "idle_monthly")}
    if kind in actions.PLURAL:  # per container: set (raw), effective numbers, peak usage, both recommendations
        from dashboard import throttling
        r = resources.panel(cluster, w, thr=throttling.for_cluster(cluster, workloads.workloads(cluster)))
        snap["resources"] = {"containers": [{k: c[k] for k in ("name", "set", "cpu_used", "mem_used", "recommendation", "vpa", "throttle")} for c in r["containers"]],
                             "cpu_throttling": "measured: share of CFS periods throttled (now = last 5 min, peak = p95 over 1 h)" if r["throttle_measured"]
                             else "not measured (no Prometheus)",
                             "oom_killed_recently": r["oom"], "vpa_installed": r["vpa_supported"],
                             "vpa": {k: r["vpa"][k] for k in ("name", "mode")} if r["vpa"] else None,
                             "hpa": {k: r["hpa"][k] for k in ("name", "min", "max", "current", "metrics", "at_max", "conditions")} if r["hpa"] else None}
    return snap


def pod_logs(cluster, namespace, pod, previous=False, tail=150, contains=None):
    if cluster not in kube.clusters() or not (kube.NAME.match(namespace) and kube.NAME.match(pod)):
        return {"error": f"no pod {namespace}/{pod} in {cluster}"}
    tail = max(1, min(int(tail or 150), 300))
    try:
        lines = [explain.mask(l) for l in kube.log_lines(cluster, namespace, pod, tail=tail if not contains else 2000, previous=bool(previous))]
    except Exception as e:
        return {"error": str(e)[:300]}
    if contains:
        lines = [l for l in lines if contains.lower() in l.lower()][-tail:]
    return {"pod": pod, "previous": bool(previous), "lines": lines[-tail:]}


def traffic(cluster, namespace, workload=None):
    """Recent Hubble flows to and from a namespace or workload, as edges: who talks to whom, drops, HTTP and DNS errors."""
    if not hubble.enabled(cluster):
        return {"error": f"Hubble isn't configured for {cluster} (HUBBLE_RELAY_URL)"}
    flows = hubble.recent(cluster, namespace, workload)
    span = round(flows[-1]["t"] - flows[0]["t"], 1) if len(flows) > 1 else 0
    return {"flows": len(flows), "seconds": span, "edges": _cap(hubble.summarize(flows, workload), 25),
            "metrics_5m": [m for m in (hubble.metrics(cluster, namespace) or []) if not workload or workload in (m["from"].split("/")[-1], m["to"].split("/")[-1])]}


def recent_changes(cluster=None, hours=24, scope=None):
    """Argo CD syncs in the last `hours`, newest first."""
    cutoff = time.time() - float(hours or 24) * 3600
    out = []
    for c in _clusters(cluster):
        try:
            for a in pipelines.apps(c):
                if scope is not None and not (a["destination"] and auth.allows(scope, c, a["destination"])):
                    continue
                for h in a["history"]:
                    ts = pipelines._ts(h["deployed"])
                    if ts and ts.timestamp() >= cutoff:
                        out.append({"cluster": c, "app": a["name"], "destination": a["destination"], "revision": (h["revision"] or "")[:12],
                                    "deployed": h["deployed"], "sync": a["sync"], "health": a["health"]})
        except Exception as e:
            out.append({"cluster": c, "error": str(e)[:200]})
    return {"syncs": _cap(sorted(out, key=lambda r: r.get("deployed") or "", reverse=True), 40)}


def security_findings(cluster, namespace, kind, name):
    reports = vulns.reports(cluster).get((namespace, kind, name), [])
    audit = misconfig.audits(cluster).get((namespace, kind, name))
    return {"vulnerabilities": vulns.summary(reports),
            "top_fixes": _cap([f for r in reports for f in r.get("remediation", [])], 5),
            "misconfigurations": _cap((audit or {}).get("checks", []), 10),
            "exposed_secrets": len(misconfig.secrets(cluster).get((namespace, kind, name), []))}


def status_page():
    s = status.status()
    if not s.get("configured"):
        return {"configured": False}
    down = [{"cluster": c, "service": n, "state": v["state"]} for c, svcs in s["clusters"].items() for n, v in svcs.items() if v["state"] != "up"]
    return {"headline": s["headline"], "not_up": _cap(down, 30), "active_incidents": [i for i in s["incidents"] if i.get("active")][:10]}


def search_runbooks(query):
    return {"runbooks": [{k: r[k] for k in ("slug", "title", "services", "triggers", "snippet")} for r in runbooks.search(query)[:5]]}


def read_runbook(slug):
    rb = runbooks.get(slug)
    if not rb:
        return {"error": f"no runbook {slug}"}
    raw = next((r for r in runbooks.load() if r["slug"] == slug), {})
    return {"slug": slug, "title": rb["title"], "markdown": raw.get("body", "")[:8000]}


S = lambda **props: {"type": "object", "properties": props, "required": [k for k, v in props.items() if not v.pop("optional", False)],
                     "additionalProperties": False}
STR, OPT = (lambda d: {"type": "string", "description": d}), (lambda t, d: {"type": t, "description": d, "optional": True})
WL = {"cluster": STR("kubeconfig context"), "namespace": STR("namespace"), "kind": {"type": "string", "enum": list(workloads.KINDS)},
      "name": STR("workload name")}

TOOLS = {
    "cluster_overview": (cluster_overview, "Health counts per cluster: workloads, degraded, down, restarts.", S()),
    "list_workloads": (list_workloads, "Find workloads, worst first. Filter by cluster, namespace, name, or problems only.",
                       S(cluster=OPT("string", "kubeconfig context; omit for all"), namespace=OPT("string", "namespace"),
                         problems_only=OPT("boolean", "only degraded/down"), name_contains=OPT("string", "substring of the name"))),
    "describe_workload": (describe_workload, "One workload: status, pods and their container states, events, resources, "
                          "cost, last Argo CD sync and CI run, matching runbooks. No logs.", S(**WL)),
    "pod_logs": (pod_logs, "A pod's recent log lines (credentials masked). previous=true for the container before the last restart. "
                 "contains filters lines.", S(cluster=STR("context"), namespace=STR("namespace"), pod=STR("pod name"),
                                              previous=OPT("boolean", "previous container"), tail=OPT("integer", "lines, max 300"),
                                              contains=OPT("string", "only lines containing this"))),
    "recent_changes": (recent_changes, "Argo CD syncs in the last N hours: what changed and when.",
                       S(cluster=OPT("string", "context; omit for all"), hours=OPT("number", "look-back, default 24"))),
    "traffic": (traffic, "Live network traffic from Hubble (Cilium) for a namespace or one workload: peers with flow counts, "
                "dropped flows with reasons (e.g. POLICY_DENIED = a NetworkPolicy blocks it), HTTP status classes, DNS failures, "
                "and 5-minute HTTP rate, error rate and p95 latency per edge when Prometheus has Hubble metrics.",
                S(cluster=STR("context"), namespace=STR("namespace"), workload=OPT("string", "workload name; omit for the namespace"))),
    "security_findings": (security_findings, "Trivy findings for one workload: CVEs, top fixes, misconfigurations, exposed secrets count.", S(**WL)),
    "status_page": (status_page, "The k8s-health status page: headline, services not up, active incidents.", S()),
    "search_runbooks": (search_runbooks, "Search runbooks by symptom, service or error.", S(query=STR("words to search"))),
    "read_runbook": (read_runbook, "Read one runbook's full Markdown.", S(slug=STR("runbook slug"))),
}

PROPOSE = {
    "name": "propose_action",
    "description": "Propose one change for the engineer to approve. Runs nothing. Only with a definite root cause.",
    "input_schema": S(action={"type": "string", "enum": list(actions.ACTIONS)}, cluster=STR("context"), namespace=STR("namespace"),
                      kind=OPT("string", "Deployment, StatefulSet, DaemonSet (restart/scale)"), name=STR("workload, pod or Argo CD app name"),
                      replicas=OPT("integer", "for scale"), history_id=OPT("integer", "for argo-rollback"),
                      image=OPT("string", "for set-image / gitops-pr: the new image, with a specific tag"),
                      container=OPT("string", "for set-image / gitops-pr: container name, when there are several"),
                      run_as_non_root=OPT("boolean", "for set-image: also require non-root"),
                      cpu_request=OPT("string", "for set-resources: e.g. 250m; empty string removes; omit to leave"),
                      cpu_limit=OPT("string", "for set-resources"), mem_request=OPT("string", "for set-resources: e.g. 512Mi"),
                      mem_limit=OPT("string", "for set-resources"),
                      mode=OPT("string", "for vpa: Off (recommend only), Initial, Recreate, Auto, or remove"),
                      min_replicas=OPT("integer", "for autoscale"), max_replicas=OPT("integer", "for autoscale"),
                      cpu_percent=OPT("integer", "for autoscale: target CPU utilization, % of the request (e.g. 70)"),
                      memory_percent=OPT("integer", "for autoscale: optional memory target %"),
                      root_cause=STR("the cause, in one sentence"), evidence=STR("the quoted lines/fields that show it"),
                      runbook=OPT("string", "runbook slug and step this follows"), expected_effect=STR("what should happen"),
                      risk=STR("what could go wrong")),
}


def tool_defs(can_act):
    defs = [{"name": n, "description": d, "input_schema": schema, "eager_input_streaming": True} for n, (_, d, schema) in TOOLS.items()]
    if can_act:
        defs.append({**PROPOSE, "eager_input_streaming": True})
    defs[-1] = {**defs[-1], "cache_control": {"type": "ephemeral"}}  # tools + system are fixed: cache them
    return defs


ONE_NAMESPACE = {"describe_workload", "pod_logs", "traffic", "security_findings"}  # tools about one namespace
LISTS = {"list_workloads", "cluster_overview", "recent_changes"}  # tools that filter to the user's namespaces
NEEDS = {"status_page": "status", "search_runbooks": "runbooks", "read_runbook": "runbooks"}


def run_tool(name, args, ident=None):
    """-> JSON-able result. Inputs are checked against the schema (eager streaming means the API didn't), and against
    what ident may see: the model only ever gets answers about the namespaces the engineer could open themselves."""
    if name not in TOOLS:
        return {"error": f"unknown tool {name}"}
    fn, _, schema = TOOLS[name]
    if not isinstance(args, dict) or set(args) - set(schema["properties"]) or set(schema["required"]) - set(args):
        return {"error": f"invalid arguments; expected {sorted(schema['properties'])}, required {schema['required']}"}
    sc = None
    if ident is not None:
        if not auth.can(ident, NEEDS.get(name, "view")):
            return {"error": f"This engineer doesn't have the {NEEDS.get(name, 'view')} permission."}
        sc = auth.scope(ident)
        if name in ONE_NAMESPACE and not auth.allows(sc, args["cluster"], args["namespace"]):
            return {"error": f"{args['cluster']}/{args['namespace']} is outside the namespaces this engineer may see."}
    try:
        return fn(**args, **({"scope": sc} if name in LISTS else {}))
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:300]}"}


# ---------- conversations ----------

class Limit(Exception):
    pass


_convs, _lock = {}, threading.Lock()


def conversation(cid, user, create=False):
    """This user's conversation cid (or a new one with create) -> dict, with "busy" to hold while changing it."""
    if store.enabled():  # any replica may get the next message: keep it in Redis, saved when each answer ends
        c = store.get(f"conv:{cid}") if isinstance(cid, str) and 0 < len(cid) <= 64 else None
        if not (c and c["user"] == user):
            if not create:
                return None
            c = {"id": uuid.uuid4().hex[:12], "user": user, "messages": [], "proposals": {}, "tool_calls": 0, "tokens": 0}
            save(c)
        c["busy"] = store.Lock(f"conv:{c['id']}:busy", 900)
        return c
    with _lock:
        for k in [k for k, c in _convs.items() if time.time() - c["touched"] > IDLE_SECONDS]:
            del _convs[k]
        c = _convs.get(cid)
        if c and c["user"] == user:
            c["touched"] = time.time()
            return c
        if create:
            c = {"id": uuid.uuid4().hex[:12], "user": user, "messages": [], "proposals": {}, "tool_calls": 0, "tokens": 0,
                 "touched": time.time(), "busy": threading.Lock()}
            _convs[c["id"]] = c
            return c
    return None


def save(conv):
    """After a turn (the caller holds conv["busy"]): with Redis, write it back for the next request, wherever it lands."""
    if store.enabled():
        store.put(f"conv:{conv['id']}", {k: v for k, v in conv.items() if k != "busy"}, IDLE_SECONDS)


def clear(cid, user):
    if store.enabled():
        c = store.get(f"conv:{cid}") if isinstance(cid, str) and 0 < len(cid) <= 64 else None
        if c and c["user"] == user:
            store.drop(f"conv:{cid}")
        return
    with _lock:
        c = _convs.get(cid)
        if c and c["user"] == user:
            del _convs[cid]


def context_note(ctx):
    if not isinstance(ctx, dict) or not ctx.get("cluster"):
        return ""
    parts = [f"{k}={ctx[k]}" for k in ("cluster", "namespace", "kind", "name", "pod") if isinstance(ctx.get(k), str) and ctx[k]]
    return f"[Engineer is viewing: {', '.join(parts)}]\n" if parts else ""


def client():
    return explain.client()


def scope_note(ident):
    """For an engineer limited to some namespaces: say so, so Claude doesn't go looking elsewhere."""
    sc = auth.scope(ident) if ident else None
    if sc is None:
        return []
    where = ", ".join(sorted(f"namespace {n} in {'every cluster' if c == '*' else 'cluster ' + c}" for c, n in sc))
    return [{"type": "text", "text": f"This engineer may only see and change: {where} (shell-style patterns). The tools "
             "refuse anything else and list only those namespaces. If the cause looks like it's outside them (a shared "
             "database, the cluster's DNS, a node), say so and suggest who to ask, instead of investigating there."}]


def turn(conv, ident, can_act):
    """Run the model until it answers (or proposes and waits). Yields (event, data) for the UI."""
    for _ in range(MAX_STEPS):
        if conv["tokens"] >= MAX_TOKENS:
            raise Limit(f"This conversation hit its token limit ({MAX_TOKENS:,}). Clear it to start a new one.")
        yield ("thinking", None)
        parts = []
        with client().beta.messages.stream(
            model=MODEL, max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "medium"},
            cache_control={"type": "ephemeral"},  # the growing conversation prefix
            system=[{"type": "text", "text": SYSTEM}, *scope_note(ident)],
            tools=tool_defs(can_act),
            messages=conv["messages"],
        ) as s:
            for ev in s:
                if ev.type == "content_block_delta" and getattr(ev.delta, "type", "") == "text_delta":
                    parts.append(ev.delta.text)
                    yield ("text", ev.delta.text)
            final = s.get_final_message()
        u = final.usage
        conv["tokens"] += (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0) + (u.output_tokens or 0)
        assistant = {"role": "assistant", "content": [b.to_dict() for b in final.content]}  # unchanged, thinking included
        uses = [b for b in final.content if b.type == "tool_use"]
        if final.stop_reason != "tool_use" or not uses:
            conv["messages"].append(assistant)
            if parts:
                yield ("answer", explain.render_md("".join(parts)))
            if final.stop_reason == "refusal":
                raise Limit("Claude declined to continue this conversation.")
            return
        # tool_use and its tool_results go into the history together: if the tab closes at one of the yields below,
        # the conversation loses this step instead of keeping a tool_use without a result (every later call: 400)
        if parts:
            yield ("answer", explain.render_md("".join(parts)))
        results, waiting = [], False
        for b in uses:
            if b.name == "propose_action" and can_act:
                p = propose(conv, ident, b.input)
                yield ("proposal", p)
                results.append({"type": "tool_result", "tool_use_id": b.id,
                                "content": f"Proposal {p['id']} is shown to the engineer. Stop here and wait for their decision."})
                waiting = True
                continue
            conv["tool_calls"] += 1
            if conv["tool_calls"] > MAX_TOOL_CALLS:
                results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                                "content": "Tool call limit reached for this conversation. Answer with what you have."})
                continue
            yield ("tool", {"name": b.name, "args": b.input})
            out = run_tool(b.name, b.input, ident)
            results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": "error" in out if isinstance(out, dict) else False,
                            "content": json.dumps(out, default=str)[:30000]})
        conv["messages"] += [assistant, {"role": "user", "content": results}]
        if waiting:
            return
    yield ("answer", explain.render_md("_Stopped after many steps; ask me to continue if you want me to keep going._"))


def propose(conv, ident, args):
    pid = f"p{len(conv['proposals']) + 1}"
    keys = ("action", "cluster", "namespace", "kind", "name", *actions.PARAMS, "root_cause", "evidence", "runbook", "expected_effect", "risk")
    p = {"id": pid, "status": "pending", **{k: args.get(k) for k in keys}}
    if p["action"] == "set-resources":  # the card shows before -> after
        try:
            w = workloads.find(p["cluster"], p["namespace"], p["kind"], p["name"]) or {}
            c = next((c for c in w.get("containers", []) if c["name"] == p.get("container")), None) or (w.get("containers") or [{}])[0]
            st = c.get("set") or {"requests": {}, "limits": {}}
            p["container"] = p.get("container") or c.get("name")
            p["current"] = {"cpu_request": st["requests"].get("cpu"), "cpu_limit": st["limits"].get("cpu"),
                            "mem_request": st["requests"].get("memory"), "mem_limit": st["limits"].get("memory")}
        except Exception:
            pass
    if p["action"] in ("set-image", "gitops-pr"):  # what the card shows: old -> new, and what Trivy says the old image carries
        try:
            w = workloads.find(p["cluster"], p["namespace"], p["kind"], p["name"]) or {}
            c = next((c for c in w.get("containers", []) if c["name"] == p.get("container")), None) or (w.get("containers") or [{}])[0]
            p["old_image"] = c.get("image")
            p["cves"] = vulns.summary(vulns.reports(p["cluster"]).get((p["namespace"], p["kind"], p["name"]), []))["counts"]
        except Exception:
            pass
    if p["action"] not in actions.ACTIONS:
        p["status"] = "invalid"
    conv["proposals"][pid] = p
    auth.audit(ident, "chat-propose", p["cluster"], p["namespace"], p["kind"], p["name"], result="proposed",
               conversation=conv["id"], proposal=pid, proposed_action=p["action"], root_cause=p["root_cause"])
    return p


def decide(conv, ident, pid, decision, confirm=None, replicas=None, edits=None):
    """Approve (run it through actions.perform) or reject a proposal; returns the note handed back to Claude."""
    p = conv["proposals"].get(pid)
    if not p or p["status"] != "pending":
        raise Limit("That proposal isn't waiting for a decision.")
    if decision == "reject":
        p["status"] = "rejected"
        auth.audit(ident, p["action"], p["cluster"], p["namespace"], p["kind"], p["name"], result="rejected",
                   conversation=conv["id"], proposal=pid)
        return p, f"[The engineer rejected proposal {pid} ({p['action']} {p['name']}).]"
    if p["action"] == "scale" and isinstance(replicas, int):
        p["replicas"] = replicas  # the engineer can change the count in the confirmation
    if p["action"] in ("set-resources", "vpa", "autoscale"):  # ...and the sizes, mode or bounds
        p.update({k: v for k, v in (edits or {}).items() if k in (*actions.FIELDS, "mode", "min_replicas", "max_replicas", "cpu_percent", "memory_percent")})
    body = {k: p[k] for k in ("cluster", "namespace", "kind", "name", *actions.PARAMS) if p.get(k) is not None}
    payload, code = actions.perform(ident, p["action"], {**body, "confirm": confirm}, conversation=conv["id"], proposal=pid)
    p["status"], p["result"] = ("done" if payload["ok"] else "failed"), payload["message"]
    note = (f"[The engineer approved proposal {pid}. It ran: {payload['message']}. Check whether it worked and report back.]"
            if payload["ok"] else f"[The engineer approved proposal {pid}, but it didn't run: {payload['message']}]")
    return p, note
