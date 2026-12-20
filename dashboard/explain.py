"""Explain a failing workload with Claude: a bounded snapshot of what an SRE would look at, sent once, answer streamed.

On when ANTHROPIC_API_KEY is set. The snapshot holds the workload's status, resources, events, the failing pod's
recent logs (current and previous container), its last Argo CD sync and CI run, and the runbooks that might apply.
It never includes Secrets or environment variables (the dashboard doesn't read either), and secret-looking values
in log lines are masked. Answers are kept per pod and restart count, so clicking again doesn't bill again.
"""
import json
import os
import re
import threading

from markdown_it import MarkdownIt

from dashboard import kube, pipelines, runbooks, store, workloads

ENABLED = bool(os.environ.get("ANTHROPIC_API_KEY"))
MODEL = os.environ.get("EXPLAIN_MODEL", "claude-opus-5-5")
LOG_LINES = int(os.environ.get("EXPLAIN_LOG_LINES", "120"))
MAX_LINE = 400  # characters kept per log line: stack traces stay readable, a minified blob doesn't eat the budget
# model output: no raw HTML, and no images: logs and events the model reads can carry instructions, and an image is
# fetched without a click, with whatever was put in its URL (#106). An image comes out as a plain link.
render_md = MarkdownIt("commonmark", {"html": False}).disable("image").render

SYSTEM = """You are an experienced Kubernetes site reliability engineer helping an on-call engineer who is looking \
at a failing workload in an SRE dashboard. You get a JSON snapshot: the workload and its status, its pods' container \
states, recent events, recent logs of the failing pod (current and, when it restarted, the previous container), the \
last Argo CD sync and CI run, and runbooks that may apply.

Work only from the snapshot. If it doesn't show the cause, say what's missing and how to get it; don't guess. Prefer \
the simplest explanation the evidence supports, and say how sure you are when it matters.

Answer in Markdown with exactly these sections:

## Likely cause
One or two sentences.

## Evidence
Bullets, each quoting the exact log line, event or status field it rests on, in backticks.

## Next steps
A short numbered list, most useful first: the command to run or the change to make. Use kubectl with the cluster \
context, namespace and names from the snapshot. Mention a rollback or restart only if the evidence points there.

## Runbooks
Link the snapshot's runbooks that apply, as [title](#/runbooks/slug). Leave the section out if none apply.

Keep it under 300 words. No preamble."""

SECRETISH = re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization|bearer|access[_-]?key)(\W{1,3})((?:bearer|basic)\s+)?(\S+)")


def mask(line):
    """Hide values that look like credentials: `password=hunter2` -> `password=****`, `Authorization: Bearer x` -> `Authorization: ****`."""
    return SECRETISH.sub(lambda m: f"{m.group(1)}{m.group(2)}****", line)[:MAX_LINE]


def _logs(cluster, namespace, pod, container, previous):
    try:
        return [mask(l) for l in kube.log_lines(cluster, namespace, pod, container=container, tail=LOG_LINES, previous=previous)]
    except Exception as e:  # e.g. no previous container, or still creating
        return [f"(logs unavailable: {str(e)[:200]})"]


def target_pod(w, pod_name=None):
    pods = w["pods"]
    if pod_name:
        return next((p for p in pods if p["name"] == pod_name), None)
    return next((p for p in pods if p["status"] not in ("Running", "Completed") or p["restarts"]), pods[0] if pods else None)


def snapshot(cluster, namespace, kind, name, pod_name=None, logs=True):
    """The bounded context sent to Claude, or None when there's no such workload."""
    w = workloads.find(cluster, namespace, kind, name)
    if not w:
        return None
    pod = target_pod(w, pod_name)
    argo = next((a for a in pipelines.apps(cluster) if a["name"] == w["argo_app"]), None) if w["argo_app"] else None
    pipe = pipelines.pipeline(argo) if argo else None
    states = {p["status"] for p in w["pods"]} | {p["last_termination"] for p in w["pods"] if p["last_termination"]}
    snap = {
        "cluster": cluster, "namespace": namespace, "kind": kind, "name": name,
        "health": w["health"], "health_reason": w.get("health_reason"),
        "replicas": {"desired": w["desired"], "ready": w["ready"]}, "images": w["images"],
        "resources_total": {k: w[k] for k in ("cpu_request", "mem_request", "cpu", "memory") if k in w},
        "conditions": w.get("conditions"), "batch": w.get("batch"),
        "pods": [{k: p.get(k) for k in ("name", "status", "ready", "restarts", "last_termination", "node", "age")} for p in w["pods"][:20]],
        "events": workloads.events(cluster, namespace, name)[:25],
        "runbooks": runbooks.related([name], states),
    }
    if pod and logs:
        container = (pod.get("containers") or [None])[0]
        snap["failing_pod"] = {"name": pod["name"], "container": container,
                               "logs": _logs(cluster, namespace, pod["name"], container, False)}
        if pod.get("restarts"):
            snap["failing_pod"]["previous_container_logs"] = _logs(cluster, namespace, pod["name"], container, True)
    if pipe:
        snap["argo"] = {k: pipe.get(k) for k in ("sync", "health", "revision", "target_revision", "auto_sync", "operation")}
        run = next((r for r in pipe["runs"] if r.get("deployed")), pipe["runs"][0] if pipe["runs"] else None)
        if run:
            snap["ci_run"] = {k: run.get(k) for k in ("workflow", "conclusion", "branch", "sha", "title", "started", "deployed", "url")}
    return snap


def cache_key(snap):
    """Same pod, same restart count -> same answer. A new restart or a different pod asks again."""
    pod = (snap.get("failing_pod") or {}).get("name")
    restarts = next((p["restarts"] for p in snap["pods"] if p["name"] == pod), 0) if pod else sum(p["restarts"] or 0 for p in snap["pods"])
    return (snap["cluster"], snap["namespace"], snap["kind"], snap["name"], pod, restarts, snap["health_reason"])


_answers, _lock = {}, threading.Lock()


def client():
    import anthropic
    return anthropic.Anthropic()


def stream(snap):
    """Yield ("text", delta) as the answer arrives, then ("done", {"html", "cached", "model"})."""
    key = cache_key(snap)
    with _lock:
        hit = _answers.get(key)
    if not hit and store.enabled():  # another replica may have asked already
        hit = store.get(f"answer:{store.digest(key)}")
    if hit:
        yield ("text", hit["text"])
        yield ("done", {"html": render_md(hit["text"]), "cached": True, "model": hit["model"]})
        return
    parts = []
    with client().beta.messages.stream(
        model=MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",  # a safety decline is retried on Anthropic's recommended model instead of failing
        output_config={"effort": "medium"},
        system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],  # fixed: cacheable
        messages=[{"role": "user", "content": "Snapshot:\n```json\n" + json.dumps(snap, indent=1, default=str) + "\n```"}],
    ) as s:
        for text in s.text_stream:
            parts.append(text)
            yield ("text", text)
        final = s.get_final_message()
    if final.stop_reason == "refusal":
        raise RuntimeError("Claude declined to answer this one.")
    text = "".join(parts)
    with _lock:
        _answers[key] = {"text": text, "model": final.model}
    if store.enabled():
        store.put(f"answer:{store.digest(key)}", _answers[key], 86400)
    yield ("done", {"html": render_md(text), "cached": False, "model": final.model,
                    "truncated": final.stop_reason == "max_tokens"})
