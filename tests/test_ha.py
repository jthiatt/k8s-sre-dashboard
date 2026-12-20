"""More than one replica (#118): with REDIS_URL, state any request may need is in Redis, so the next request can land
on any replica. Here a FakeRedis stands in; nothing kept in one process's memory is used."""
import json
import time
from types import SimpleNamespace

import fakeredis
import pytest

from dashboard import access, builds, chat, demo, kube, store, terminal
from dashboard.app import app
from test_chat import C, ask, events, investigate, model, test_investigate_runbook_propose_approve_verify, \
    test_reject_is_audited_and_runs_nothing  # noqa: F401 (model is a fixture)


@pytest.fixture
def shared(monkeypatch):
    r = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(store, "URL", "redis://test")
    monkeypatch.setattr(store, "_r", r)
    return r


@pytest.mark.parametrize("flow", [test_investigate_runbook_propose_approve_verify, test_reject_is_audited_and_runs_nothing])
def test_chat_flows_keep_working_over_redis(shared, model, capsys, flow):
    flow(model, capsys)
    assert chat._convs == {} and shared.keys("sre:conv:*")  # nothing kept in this process


def test_a_conversation_continues_on_another_replica(shared, model):
    investigate(model)
    cid = events(ask("why?"))[-1][1]["id"]
    saved = json.loads(shared.get(f"sre:conv:{cid}"))
    me = saved["user"]  # the local user: no sign-in in tests
    assert saved["proposals"]["p1"]["status"] == "pending" and "busy" not in saved
    assert 0 < shared.ttl(f"sre:conv:{cid}") <= chat.IDLE_SECONDS
    other = chat.conversation(cid, me)  # what another replica loads
    assert other["messages"] == saved["messages"] and chat.conversation(cid, "someone-else") is None
    # one replica mid-answer: the other refuses, then takes it once it's free
    assert other["busy"].acquire()
    assert ask("and now?", conversation=cid).status_code == 409
    assert app.test_client().post(f"/api/chat/{cid}/proposals/p1", json={"decision": "approve"}).status_code == 409
    other["busy"].release()
    model.script.append(([{"type": "text", "text": "Leaving it."}], "end_turn"))
    assert app.test_client().post(f"/api/chat/{cid}/proposals/p1", json={"decision": "reject"}).status_code == 200
    assert chat.conversation(cid, me)["proposals"]["p1"]["status"] == "rejected"
    assert not shared.exists(f"sre:conv:{cid}:busy")
    assert app.test_client().delete(f"/api/chat/{cid}").status_code == 204 and not shared.exists(f"sre:conv:{cid}")


def test_a_terminal_takes_keystrokes_through_any_replica(shared, monkeypatch):
    got = []
    ws = SimpleNamespace(write_channel=lambda ch, data: got.append((ch, data)))
    s = {"id": "abc", "user": "ana@acme.io", "ws": ws}
    monkeypatch.setattr(terminal, "_sessions", {"abc": s})  # held by this replica, which listens
    shared.set("sre:terminal:abc", json.dumps({"user": "ana@acme.io"}))
    terminal._listen()
    time.sleep(0.2)
    # another replica has no session in memory: it finds the shared one and publishes
    monkeypatch.setattr(terminal, "_sessions", {})
    remote = terminal.find({"user": "ana@acme.io"}, "abc")
    assert remote == {"id": "abc", "user": "ana@acme.io", "remote": True} and terminal.find({"user": "eve"}, "abc") is None
    terminal._sessions["abc"] = s  # (same process stands in for both: the listener dispatches to the holder)
    terminal.write(remote, "ls\n")
    terminal.resize(remote, 120, 40)
    for _ in range(50):
        if len(got) == 2:
            break
        time.sleep(0.05)
    assert got == [(0, b"ls\n"), (4, json.dumps({"Width": 120, "Height": 40}))]
    assert terminal.find({"user": "ana@acme.io"}, "nope") is None


def test_sign_ins_are_shared_and_capped(shared, monkeypatch):
    monkeypatch.setattr(access, "SEEN_MAX", 2)
    for u in ("a@x.io", "b@x.io", "a@x.io", "c@x.io"):
        access.seen({"user": u, "groups": ["g"]})
    assert [u["user"] for u in access.seen_users()] == ["c@x.io", "a@x.io"] and "c@x.io" not in access._seen
    assert shared.hlen("sre:seen:who") == 2


def test_only_one_replica_deploys_a_build(shared, monkeypatch):
    from test_create_workload import _job_for, _reconcile_one, built_workload
    first, _ = _reconcile_one(monkeypatch, _job_for(built_workload()))
    second, _ = _reconcile_one(monkeypatch, _job_for(built_workload()))  # another replica: its own empty _done
    assert len(first) == 1 and second == []


def test_recent_changes_are_shared_and_capped(shared, monkeypatch):
    from dashboard import auth
    monkeypatch.setattr(auth, "RECENT_MAX", 2)
    for name in ("a", "b", "c"):
        auth.audit({"user": "ana"}, "restart", "prod", "shop", "Deployment", name)
    assert [c["name"] for c in auth.recent()] == ["c", "b"] and shared.llen("sre:audit") == 2
    assert all(e["name"] not in ("a", "b", "c") for e in auth._recent)  # kept in Redis, not here
