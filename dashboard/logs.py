"""Merged logs: every pod (and container) of a workload in one stream.

The backlog is fetched per pod without follow and merge-sorted by timestamp, so history interleaves exactly. Then each
pod is followed from the moment the backlog was taken (sinceTime), and live lines interleave by arrival. Pods that
appear later (a rollout, a reschedule) join; streams end when their pod goes away."""
import os
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from dashboard import kube, workloads

MAX_STREAMS = int(os.environ.get("LOG_MAX_STREAMS", "20"))  # per request: a 200-pod DaemonSet mustn't eat every thread
RESCAN_SECONDS = 10
PING_SECONDS = 15
TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z?\s")


def sort_key(line):
    """RFC 3339 timestamps trim trailing zeros, so compare (seconds, fraction) instead of the raw string."""
    m = TS.match(line)
    return (m.group(1), float(m.group(2) or 0)) if m else None


def targets(cluster, namespace, kind, name):
    """[(pod, container)], running pods first so they win when there are more than MAX_STREAMS. None: no workload."""
    w = workloads.find(cluster, namespace, kind, name)
    if w is None:
        return None
    pods = sorted(w["pods"], key=lambda p: p["status"] != "Running")
    return [(p["name"], c) for p in pods for c in p["containers"]]


def backlog(cluster, namespace, streams, tail, last=None):
    """Each stream's last lines, merged by timestamp. A line without one keeps its place after the line before it.
    last: filled with each stream's newest timestamp key, so following can skip what the backlog already showed."""
    per = max(tail // max(len(streams), 1), 20)

    def fetch(t):
        try:
            return list(kube.log_lines(cluster, namespace, t[0], container=t[1], tail=per))
        except Exception as e:  # e.g. 400: container still waiting to start
            return e

    rows, notes = [], []
    with ThreadPoolExecutor(max(len(streams), 1)) as ex:
        for t, lines in zip(streams, ex.map(fetch, streams)):
            if isinstance(lines, Exception):
                notes.append(("sys", f"{t[0]}: {str(lines)[:300]}"))
                continue
            key = ("", 0.0)
            for i, line in enumerate(lines):
                key = sort_key(line) or key
                rows.append((key, i, t, line))
            if last is not None:
                last[t] = key
    rows.sort(key=lambda r: (r[0], r[2], r[1]))
    return notes + [("line", t[0], t[1], line) for _, _, t, line in rows]


def merged(cluster, namespace, kind, name, tail=500, follow=True):
    """Yield ("line", pod, container, text), ("sys", text) and ("ping",) events until the client goes away."""
    found = targets(cluster, namespace, kind, name)
    if found is None:
        yield ("sys", f"{kind} {namespace}/{name} not found")
        return
    if not found:
        yield ("sys", "No pods yet.")
    if len(found) > MAX_STREAMS:
        yield ("sys", f"Showing {MAX_STREAMS} of {len(found)} containers (LOG_MAX_STREAMS).")
    streams = found[:MAX_STREAMS]
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    last = {}  # (pod, container) -> newest timestamp key shown; sinceTime is whole seconds, so it overlaps
    yield from backlog(cluster, namespace, streams, tail, last)
    if not follow:
        return

    q, stop, live, seen, joined, resps = queue.Queue(), threading.Event(), set(), set(streams), set(), []
    resume = {}  # a stream that ended while its pod lives on (a crash-looping container): sinceTime to re-attach from

    def run(t, since_time, tail, quiet=False):
        shown = False
        try:
            for line in kube.log_lines(cluster, namespace, t[0], container=t[1], tail=tail, follow=True,
                                       since_time=since_time, on_open=resps.append):
                if stop.is_set():
                    return
                key = sort_key(line)
                if key and t in last and key <= last[t]:  # ponytail: drops a same-instant line too; nanosecond stamps make that rare
                    continue
                if key:
                    last[t] = key
                shown = True
                q.put(("line", t[0], t[1], line))
            if shown or not quiet:
                q.put(("sys", f"{t[0]} ended"))
        except Exception as e:
            if "waiting to start" in str(e):  # ContainerCreating, ImagePullBackOff: try again on the next scan
                q.put(("retry", t))
            elif not stop.is_set():
                q.put(("sys", f"{t[0]}: {str(e)[:300]}"))
        finally:
            q.put(("done", t))

    def start(t, since_time=None, tail=None, quiet=False):
        live.add(t)
        threading.Thread(target=run, args=(t, since_time, tail, quiet), daemon=True).start()

    for t in streams:
        start(t, since)
    next_scan, next_ping = time.time() + RESCAN_SECONDS, time.time() + PING_SECONDS
    try:
        while True:
            try:
                ev = q.get(timeout=1)
            except queue.Empty:
                ev = None
            if ev and ev[0] == "done":
                live.discard(ev[1])
                if ev[1] in seen:  # let the rescan re-attach if the pod is still there (the container restarted)
                    seen.discard(ev[1])
                    resume[ev[1]] = (last[ev[1]][0] + "Z") if last.get(ev[1], ("",))[0] else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            elif ev and ev[0] == "retry":
                seen.discard(ev[1])
            elif ev:
                if ev[0] == "line" and (ev[1], ev[2]) in joined:
                    joined.discard((ev[1], ev[2]))
                    yield ("sys", f"{ev[1]} joined")
                yield ev
            now = time.time()
            if now >= next_scan:
                next_scan = now + RESCAN_SECONDS
                for t in targets(cluster, namespace, kind, name) or []:
                    if t not in seen and t not in live and len(live) < MAX_STREAMS:
                        seen.add(t)
                        if t in resume:
                            start(t, since_time=resume.pop(t), quiet=True)
                        else:
                            start(t, tail=100)
                            joined.add(t)
            if now >= next_ping:  # an SSE comment, so a closed browser tab is noticed even when no pod is logging
                next_ping = now + PING_SECONDS
                yield ("ping",)
    finally:
        stop.set()
        for r in resps:  # unblock threads waiting on a quiet pod
            try:
                r.close()
            except Exception:
                pass
