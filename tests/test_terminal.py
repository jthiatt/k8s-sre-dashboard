"""Terminals (#68) against a fake pod API and the demo's fake shell, through the HTTP endpoints."""
import base64
import json

import pytest

from dashboard import actions, auth, demo, kube, terminal
from dashboard.app import app

POD = {"metadata": {"name": "web-1", "namespace": "shop", "annotations": {}},
       "spec": {"containers": [{"name": "web"}, {"name": "sidecar"}]}, "status": {"phase": "Running"}}


@pytest.fixture
def env(monkeypatch, capsys):
    """(client, shells opened, audit lines so far)."""
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(terminal, "ENABLED", True)
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["staging", "prod-us"])
    pods = {"web-1": POD, "done-1": {**POD, "status": {"phase": "Succeeded"}}}
    monkeypatch.setattr(kube, "get", lambda c, path, **q: pods.get(path.rsplit("/", 1)[1], {}))
    shells = []

    def exec_ws(cluster, namespace, pod, container, command):
        assert command == terminal.SHELL
        shells.append(s := demo.FakeShell(pod, container))
        s.resizes = []
        orig = s.write_channel
        s.write_channel = lambda ch, data: s.resizes.append(json.loads(data)) if ch == 4 else orig(ch, data)
        return s
    monkeypatch.setattr(kube, "exec_ws", exec_ws)
    terminal._sessions.clear()

    def audits():
        return [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"audit": true' in line]
    return app.test_client(), shells, audits


def events(resp):
    """Parse the SSE body as it streams: yields (event, data)."""
    for chunk in resp.response:
        for block in chunk.decode().split("\n\n"):
            if block.startswith("event: "):
                ev, data = block.split("\n", 1)
                yield ev[7:], json.loads(data[6:])


def opened(client, **body):
    r = client.post("/api/terminal", json={"cluster": "staging", "namespace": "shop", "name": "web-1", "cols": 120, "rows": 40, **body})
    assert r.status_code == 200, r.json
    ev = events(r)
    kind, info = next(ev)
    assert kind == "open"
    return info, ev


def test_open_type_resize_and_exit(env):
    client, shells, audits = env
    info, ev = opened(client)
    assert info["container"] == "web" and info["containers"] == ["web", "sidecar"]
    assert shells[0].resizes == [{"Width": 120, "Height": 40}]
    kind, out = next(ev)
    assert kind == "out" and b"pretend shell" in base64.b64decode(out)
    assert client.post(f"/api/terminal/{info['id']}", json={"cols": 80, "rows": 24}).status_code == 204
    assert shells[0].resizes[-1] == {"Width": 80, "Height": 24}
    assert client.post(f"/api/terminal/{info['id']}", json={"data": "ls\r"}).status_code == 204
    assert b"ls: not run" in base64.b64decode(next(ev)[1])
    client.post(f"/api/terminal/{info['id']}", json={"data": "exit\r"})
    assert list(ev)[-1] == ("end", "The shell exited.")
    assert info["id"] not in terminal._sessions
    a = audits()
    assert [(x["action"], x["result"], x["container"]) for x in a] == [("exec", "ok", "web"), ("exec-end", "ok", "web")]
    assert "seconds" in a[1] and "ls" not in json.dumps(a)  # keystrokes aren't audited


def test_container_choice_and_default_annotation(env, monkeypatch):
    client, shells, _ = env
    assert opened(client, container="sidecar")[0]["container"] == "sidecar"
    POD["metadata"]["annotations"]["kubectl.kubernetes.io/default-container"] = "sidecar"
    try:
        assert opened(client)[0]["container"] == "sidecar"
    finally:
        POD["metadata"]["annotations"].clear()


@pytest.mark.parametrize("setup, body, status, message", [
    (lambda m: m.setattr(terminal, "ENABLED", False), {}, 403, "TERMINAL_ENABLED"),
    (lambda m: m.setattr(actions, "ENABLED", False), {}, 403, "ACTIONS_ENABLED"),
    (lambda m: m.setattr(auth, "IN_CLUSTER", True), {}, 403, "permission"),
    (None, {"cluster": "prod-us"}, 400, "type the name"),
    (None, {"name": "../etc"}, 400, "Kubernetes names"),
    (None, {"name": "gone-1"}, 404, "not found"),
    (None, {"name": "done-1"}, 409, "isn't running (Succeeded)"),
    (None, {"container": "nope"}, 400, "has no container nope (it has web, sidecar)"),
])
def test_refused(env, monkeypatch, setup, body, status, message):
    client, shells, audits = env
    if setup:
        setup(monkeypatch)
    r = client.post("/api/terminal", json={"cluster": "staging", "namespace": "shop", "name": "web-1", **body})
    assert r.status_code == status and message in r.json["message"]
    a = audits()[-1]
    assert not shells and a["action"] == "exec" and a["result"] in ("denied", "refused")


def test_prod_needs_the_typed_name(env):
    client, _, _ = env
    r = client.post("/api/terminal", json={"cluster": "prod-us", "namespace": "shop", "name": "web-1", "confirm": "web-1"})
    assert r.status_code == 200


def test_limit_and_exec_failure(env, monkeypatch):
    client, _, audits = env
    monkeypatch.setattr(terminal, "MAX_SESSIONS", 1)
    opened(client)
    r = client.post("/api/terminal", json={"cluster": "staging", "namespace": "shop", "name": "web-1"})
    assert r.status_code == 429 and "TERMINAL_MAX_SESSIONS" in r.json["message"]
    terminal._sessions.clear()

    def boom(*a):
        raise kube.ApiError(403, "Forbidden", b"pods/exec is forbidden")
    monkeypatch.setattr(kube, "exec_ws", boom)
    r = client.post("/api/terminal", json={"cluster": "staging", "namespace": "shop", "name": "web-1"})
    assert r.status_code == 502 and "pods/exec is forbidden" in r.json["message"] and not terminal._sessions
    assert audits()[-1]["result"] == "error"


def test_input_only_for_the_user_who_opened_it(env):
    client, _, _ = env
    info, _ = opened(client)
    assert client.post("/api/terminal/nope", json={"data": "x"}).status_code == 404
    assert client.post(f"/api/terminal/{info['id']}", data="x").status_code == 415
    terminal._sessions[info["id"]]["user"] = "someone-else"
    assert client.post(f"/api/terminal/{info['id']}", json={"data": "x"}).status_code == 404


def test_cross_site_and_bad_body(env):
    client, _, _ = env
    assert client.post("/api/terminal", json={}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/terminal", data="x").status_code == 415


def test_a_shell_that_went_away_mid_keystroke(env):
    client, shells, _ = env
    info, _ = opened(client)

    def gone(ch, data):
        raise BrokenPipeError("socket closed")
    shells[0].write_channel = gone
    r = client.post(f"/api/terminal/{info['id']}", json={"data": "x"})
    assert r.status_code == 410 and "BrokenPipeError" in r.json["error"]


@pytest.mark.parametrize("status, tail, expect", [
    (b"", b"", "The shell exited."),
    (b'{"status":"Success"}', b"", "The shell exited."),
    (b"not json", b"", "The shell exited."),
    (b'{"status":"Failure","details":{"causes":[{"reason":"ExitCode","message":"3"}]}}', b"", "The shell exited with code 3."),
    (b'{"status":"Failure","details":{"causes":[{"reason":"ExitCode","message":"127"}]}}',
     b'exec: "/bin/sh": stat /bin/sh: no such file or directory', "kubectl debug -it web-1 -n shop --image=busybox --target=web"),
    (b'{"status":"Failure","message":"error dialing backend"}', b"", "error dialing backend"),
])
def test_why_it_ended(status, tail, expect):
    assert expect in terminal._ended({"pod": "web-1", "namespace": "shop", "container": "web"}, status, tail)


def test_quiet_shell_pings_and_close_is_once(env, monkeypatch):
    client, shells, audits = env
    monkeypatch.setattr(terminal, "PING_SECONDS", 0.01)
    info, ev = opened(client)
    next(ev)  # the banner
    s = terminal._sessions[info["id"]]
    out = terminal.output(s)
    assert next(out) == ("ping", None)
    out.close()  # the tab went away
    terminal.close(s)
    assert [a["action"] for a in audits()].count("exec-end") == 1


def test_me_says_whether_the_terminal_is_on(env, monkeypatch):
    client, _, _ = env
    assert client.get("/api/me").json["terminal"] is True
    monkeypatch.setattr(actions, "ENABLED", False)
    assert client.get("/api/me").json["terminal"] is False


def test_demo_pod_lookup_and_shell():
    w = demo._world("staging")
    p = w["pods"][0]["metadata"]
    assert demo.get("staging", f"/api/v1/namespaces/{p['namespace']}/pods/{p['name']}")["metadata"]["name"] == p["name"]
    assert demo.get("staging", f"/api/v1/namespaces/{p['namespace']}/pods/nope") == {}
    s = demo.exec_ws("staging", "shop", "web-1", "web", terminal.SHELL)
    s.read_channel(1)
    s.write_channel(4, "{}")
    s.write_channel(0, b"ab\x7f\x03\r")
    out = s.read_channel(1)
    assert out.startswith(b"ab\b \b^C") and s.read_channel(2) == b""
    s.close()
    assert not s.is_open()
