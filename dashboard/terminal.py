"""Shells in running pods (#68): open one with exec, stream its output, send keystrokes and resizes.

Off unless TERMINAL_ENABLED=true as well as ACTIONS_ENABLED (a shell can do far more than the other actions, and
needs pods/exec in RBAC). The same users may open one, production clusters need the pod's name typed, and opening
and closing are audited. Keystrokes are not: they can hold passwords and tokens."""
import base64
import json
import os
import secrets
import threading
import time

from dashboard import actions, auth, kube, store

ENABLED = os.environ.get("TERMINAL_ENABLED", "").lower() in ("1", "true", "yes")
MAX_SESSIONS = int(os.environ.get("TERMINAL_MAX_SESSIONS", "10"))  # each holds a server thread while it's open
PING_SECONDS = 15  # how soon a closed tab is noticed when the shell is quiet
# bash where there is one; TERM so clear, less and vi work (exec doesn't set it)
SHELL = ["/bin/sh", "-c", "TERM=xterm-256color; export TERM; command -v bash >/dev/null && exec bash || exec sh"]
NO_SHELL = (" The image may have no shell (distroless). Try an ephemeral debug container: "
            "kubectl debug -it {pod} -n {ns} --image=busybox --target={container}")

_sessions, _lock = {}, threading.Lock()
_listening = threading.Lock()


# With Redis (#118), keystrokes and resizes may reach any replica: they're published, and the replica holding the
# shell (the one streaming its output) applies them.
def _remote_input(channel, m):
    s = _sessions.get(channel.split(":", 1)[1])
    if s and s["ws"]:
        _apply(s, m.get("data"), m.get("cols"), m.get("rows"))


def _listen():
    if store.enabled() and _listening.acquire(blocking=False):
        store.subscribe("term:*", _remote_input)


def open_session(ident, b):
    """b: cluster, namespace, name (the pod), container, confirm, cols, rows -> (session, None) or (None, (error, status))."""
    cluster, namespace, pod = b.get("cluster"), b.get("namespace"), b.get("name")

    def refuse(result, status, message):
        auth.audit(ident, "exec", cluster, namespace, "Pod", pod, result=result, message=message, container=b.get("container"))
        return None, ({"ok": False, "message": message}, status)

    if not ENABLED:
        return refuse("denied", 403, "The terminal is turned off (TERMINAL_ENABLED).")
    if no := actions.check(ident, b, "terminal"):
        return refuse(*no)
    p = kube.get(cluster, f"/api/v1/namespaces/{namespace}/pods/{pod}")
    if not p:
        return refuse("refused", 404, f"Pod {namespace}/{pod} not found.")
    if p.get("status", {}).get("phase") != "Running":
        return refuse("refused", 409, f"Pod {pod} isn't running ({p.get('status', {}).get('phase')}).")
    names = [c["name"] for c in p["spec"]["containers"]]
    container = b.get("container") or p["metadata"].get("annotations", {}).get("kubectl.kubernetes.io/default-container") or names[0]
    if container not in names:
        return refuse("refused", 400, f"Pod {pod} has no container {container} (it has {', '.join(names)}).")
    with _lock:
        if len(_sessions) >= MAX_SESSIONS:
            return refuse("refused", 429, f"{MAX_SESSIONS} terminals are open already (TERMINAL_MAX_SESSIONS); close one.")
        sid = secrets.token_urlsafe(16)
        _sessions[sid] = s = {"id": sid, "ident": ident, "user": ident["user"], "cluster": cluster, "namespace": namespace, "pod": pod,
                              "container": container, "containers": names, "started": time.time(), "ws": None}
    try:
        s["ws"] = kube.exec_ws(cluster, namespace, pod, container, SHELL)
        resize(s, b.get("cols"), b.get("rows"))
    except Exception as e:  # RBAC 403 without pods/exec, unreachable
        with _lock:
            _sessions.pop(sid, None)
        return refuse("error", 502, f"Couldn't start a shell: {type(e).__name__}: {e}"[:400])
    if store.enabled():
        _listen()
        store.put(f"terminal:{sid}", {"user": s["user"]}, 86400)
    auth.audit(ident, "exec", cluster, namespace, "Pod", pod, container=container, message="opened a terminal")
    return s, None


def output(s):
    """Yield ("out", base64 bytes), ("ping", None) while the shell is quiet, then ("end", message). Closes the session
    when done, or when the caller stops (the tab went away)."""
    ws, out = s["ws"], b""
    try:
        while ws.is_open():
            ws.update(timeout=PING_SECONDS)
            data = ws.read_channel(1) + ws.read_channel(2)
            out = (out + data)[-200:]  # the tail, to explain a failed start
            yield ("out", base64.b64encode(data).decode()) if data else ("ping", None)
        yield "end", _ended(s, ws.read_channel(3), out)
    finally:
        close(s)


def _ended(s, status, tail):
    try:
        st = json.loads(status or b"{}")
    except ValueError:
        st = {}
    if not st or st.get("status") == "Success":
        return "The shell exited."
    code = next((c.get("message") for c in st.get("details", {}).get("causes", []) if c.get("reason") == "ExitCode"), None)
    if code in ("126", "127") and (b"no such file" in tail.lower() or b"not found" in tail.lower()):
        return f"The shell exited with code {code}." + NO_SHELL.format(pod=s["pod"], ns=s["namespace"], container=s["container"])
    return f"The shell exited with code {code}." if code else st.get("message", "The shell ended.")


def find(ident, sid):
    """The session, only for the user who opened it. With Redis, one open on another replica: {"id", "user", "remote"}."""
    s = _sessions.get(sid)
    if not s and store.enabled() and isinstance(sid, str) and len(sid) <= 64:
        meta = store.get(f"terminal:{sid}")
        s = meta and {"id": sid, "user": meta["user"], "remote": True}
    return s if s and ident and s["user"] == ident["user"] else None


def write(s, data):
    if s.get("remote"):
        store.publish(f"term:{s['id']}", {"data": data})
    else:
        _apply(s, data, None, None)


def resize(s, cols, rows):
    if s.get("remote"):
        store.publish(f"term:{s['id']}", {"cols": cols, "rows": rows})
    else:
        _apply(s, None, cols, rows)


def _apply(s, data, cols, rows):
    if isinstance(data, str):
        s["ws"].write_channel(0, data.encode())
    if all(isinstance(v, int) and 0 < v <= 1000 for v in (cols, rows)):
        s["ws"].write_channel(4, json.dumps({"Width": cols, "Height": rows}))


def close(s):
    with _lock:
        if _sessions.pop(s["id"], None) is None:
            return
    if store.enabled():
        try:
            store.drop(f"terminal:{s['id']}")
        except Exception:
            pass
    try:
        s["ws"].close()
    finally:
        auth.audit(s["ident"], "exec-end", s["cluster"], s["namespace"], "Pod", s["pod"], container=s["container"],
                   seconds=round(time.time() - s["started"]))
