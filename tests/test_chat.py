"""Troubleshooting chat: read-only tools on the demo data, and a scripted conversation against a fake model."""
import json
from types import SimpleNamespace

import pytest

from dashboard import actions, auth, chat, demo, explain
from dashboard.app import app

C, NS = "prod-us-east-1", "shop"
POD = None  # filled from demo data


def crashing_pod():
    w = chat.describe_workload(C, NS, "Deployment", "checkout")
    return next(p["name"] for p in w["pods"] if p["status"] == "CrashLoopBackOff")


# ---------- tools ----------

def test_tools_on_demo_data():
    assert {c["cluster"] for c in chat.cluster_overview()["clusters"]} >= {C}
    bad = chat.list_workloads(problems_only=True)["workloads"]
    assert any(w["name"] == "checkout" for w in bad) and all(w["health"] not in ("healthy",) for w in bad if "health" in w)
    d = chat.describe_workload(C, NS, "Deployment", "checkout")
    assert d["health"] == "degraded" and "failing_pod" not in d and d["events"] and "monthly" in d["cost"]
    logs = chat.pod_logs(C, NS, crashing_pod(), previous=True, contains="OutOfMemory")
    assert logs["lines"] and all("OutOfMemory" in l for l in logs["lines"])
    assert chat.search_runbooks("OOMKilled")["runbooks"][0]["slug"] == "oomkilled"
    rb = chat.read_runbook("oomkilled")
    assert rb["markdown"].startswith("#") or "OOM" in rb["markdown"]
    assert "error" in chat.read_runbook("../etc/passwd") and "error" in chat.describe_workload(C, NS, "Deployment", "nope")
    assert "syncs" in chat.recent_changes(hours=24 * 365)
    assert "vulnerabilities" in chat.security_findings("prod-eu-west-1", NS, "Deployment", "notifications")


def test_tool_results_are_bounded_and_inputs_checked():
    assert len(chat.list_workloads()["workloads"]) <= 61
    assert len(chat.pod_logs(C, NS, crashing_pod(), tail=10_000)["lines"]) <= 300
    assert "invalid arguments" in chat.run_tool("describe_workload", {"cluster": C})["error"]
    assert "invalid arguments" in chat.run_tool("pod_logs", {"cluster": C, "namespace": NS, "pod": "x", "rm": "-rf"})["error"]
    assert "unknown tool" in chat.run_tool("kubectl_exec", {})["error"]
    assert chat.run_tool("pod_logs", {"cluster": "nope", "namespace": NS, "pod": "x"}).get("error")


def test_no_tool_reads_secrets_or_env():
    names = set(chat.TOOLS)
    assert not any(w in n for n in names for w in ("secret", "env", "exec", "configmap"))
    text = json.dumps(chat.describe_workload(C, NS, "Deployment", "checkout"), default=str).lower()
    assert '"env"' not in text and "secretkeyref" not in text


def test_propose_tool_offered_only_to_people_who_can_act():
    assert "propose_action" not in {t["name"] for t in chat.tool_defs(False)}
    defs = chat.tool_defs(True)
    assert defs[-1]["name"] == "propose_action" and defs[-1]["cache_control"] == {"type": "ephemeral"}
    assert all(t["eager_input_streaming"] for t in defs)


# ---------- a scripted conversation ----------

def block(kind, **kw):
    b = SimpleNamespace(type=kind, **kw)
    b.to_dict = lambda: {"type": kind, **kw}
    return b


def use(name, args, i):
    return block("tool_use", id=f"tu{i}", name=name, input=args)


def text(t):
    return block("text", text=t)


class FakeStream:
    def __init__(self, content, stop):
        self.content, self.stop = content, stop

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for b in self.content:
            if b.type == "text":
                yield SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text=b.text))

    def get_final_message(self):
        return SimpleNamespace(content=self.content, stop_reason=self.stop, model="claude-opus-5-5",
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0))


@pytest.fixture
def model(monkeypatch):
    """Plays back scripted turns; records every request."""
    script, requests = [], []

    def stream(**kw):
        requests.append({**kw, "messages": json.loads(json.dumps(kw["messages"], default=str))})
        content, stop = script.pop(0)
        return FakeStream(content, stop)
    monkeypatch.setattr(explain, "ENABLED", True)
    monkeypatch.setattr(chat, "client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream))))
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(actions, "PROD", __import__("re").compile("^$"))  # no typed name in this test
    chat._convs.clear()
    demo.WRITES.clear()
    return SimpleNamespace(script=script, requests=requests)


def investigate(model):
    pod = crashing_pod()
    model.script += [
        ([use("describe_workload", {"cluster": C, "namespace": NS, "kind": "Deployment", "name": "checkout"}, 1),
          use("search_runbooks", {"query": "OOMKilled"}, 2)], "tool_use"),
        ([use("pod_logs", {"cluster": C, "namespace": NS, "pod": pod, "previous": True}, 3), use("read_runbook", {"slug": "oomkilled"}, 4)], "tool_use"),
        ([text("The JVM runs out of heap: `java.lang.OutOfMemoryError: Java heap space`. Following [Container OOMKilled](#/runbooks/oomkilled)."),
          use("propose_action", {"action": "restart", "cluster": C, "namespace": NS, "kind": "Deployment", "name": "checkout",
                                 "root_cause": "heap exhaustion", "evidence": "`OutOfMemoryError`", "runbook": "oomkilled step 2",
                                 "expected_effect": "pods come back", "risk": "brief capacity drop"}, 5)], "tool_use"),
    ]


def events(resp):
    out = []
    for chunk in resp.data.decode().split("\n\n"):
        if chunk.startswith("event: "):
            ev, data = chunk.split("\n", 1)
            out.append((ev[7:], json.loads(data[6:])))
    return out


def ask(msg, conversation=None, **kw):
    return app.test_client().post("/api/chat", json={"message": msg, "conversation": conversation,
                                                     "context": {"cluster": C, "namespace": NS, "kind": "Deployment", "name": "checkout"}}, **kw)


def test_investigate_runbook_propose_approve_verify(model, capsys):
    investigate(model)
    ev = events(ask("why is checkout restarting?"))
    kinds = [k for k, _ in ev]
    assert [d["name"] for k, d in ev if k == "tool"] == ["describe_workload", "search_runbooks", "pod_logs", "read_runbook"]
    (prop,) = [d for k, d in ev if k == "proposal"]
    assert prop["action"] == "restart" and prop["status"] == "pending" and kinds[-1] == "end"
    cid = ev[-1][1]["id"]
    # context reached the model; tool results went back; cached instructions; latest model with fallbacks
    first = model.requests[0]
    assert "[Engineer is viewing: cluster=prod-us-east-1" in first["messages"][0]["content"]
    assert first["model"] == "claude-opus-5-5" and first["fallbacks"] == "default" and first["cache_control"] == {"type": "ephemeral"}
    results = model.requests[2]["messages"][-1]["content"]
    assert any("OutOfMemoryError" in r["content"] for r in results)
    # nothing ran: the proposal waits
    assert demo.WRITES == [] and len(model.requests) == 3
    audit = [json.loads(l) for l in capsys.readouterr().out.splitlines() if l.startswith("{")]
    assert any(a["action"] == "chat-propose" and a["conversation"] == cid for a in audit)

    # approve: runs through actions.perform, then Claude verifies
    model.script += [([use("describe_workload", {"cluster": C, "namespace": NS, "kind": "Deployment", "name": "checkout"}, 6)], "tool_use"),
                     ([text("Restarted; new pods are starting. Watch for a new OOM in the next few minutes.")], "end_turn")]
    r = app.test_client().post(f"/api/chat/{cid}/proposals/{prop['id']}", json={"decision": "approve"})
    assert json.loads(r.headers["X-Proposal"])["status"] == "done"
    ev = events(r)
    assert [d["name"] for k, d in ev if k == "tool"] == ["describe_workload"] and "Restarted" in [d for k, d in ev if k == "answer"][-1]
    assert len(demo.WRITES) == 1 and "checkout" in demo.WRITES[0][2]
    note = model.requests[3]["messages"][-1]["content"]
    assert "approved proposal p1" in note and "Check whether it worked" in note
    audit = [json.loads(l) for l in capsys.readouterr().out.splitlines() if l.startswith("{")]
    assert any(a["action"] == "restart" and a["result"] == "ok" and a["proposal"] == "p1" and a["conversation"] == cid for a in audit)
    # a decided proposal can't be approved again
    assert app.test_client().post(f"/api/chat/{cid}/proposals/p1", json={"decision": "approve"}).status_code == 409


def test_closing_the_tab_mid_tool_use_leaves_a_valid_history(model):
    investigate(model)
    conv = chat.conversation(None, "me", create=True)
    conv["messages"].append({"role": "user", "content": "why?"})
    t = chat.turn(conv, {"user": "me", "groups": [], "local": False}, True)
    for kind, _ in t:
        if kind == "tool":
            break
    t.close()  # the browser went away while the first tool ran
    assert [m["role"] for m in conv["messages"]] == ["user"]  # no tool_use without its tool_result


def test_reject_is_audited_and_runs_nothing(model, capsys):
    investigate(model)
    cid = events(ask("why?"))[-1][1]["id"]
    model.script.append(([text("Understood, leaving it.")], "end_turn"))
    r = app.test_client().post(f"/api/chat/{cid}/proposals/p1", json={"decision": "reject"})
    events(r)
    assert json.loads(r.headers["X-Proposal"])["status"] == "rejected" and demo.WRITES == []
    assert "rejected proposal p1" in model.requests[-1]["messages"][-1]["content"]
    assert any('"result": "rejected"' in l for l in capsys.readouterr().out.splitlines())


def test_users_who_cant_write_get_no_proposals_and_cant_approve(model, monkeypatch):
    investigate(model)
    cid = events(ask("why?"))[-1][1]["id"]
    assert "propose_action" in {t["name"] for t in model.requests[0]["tools"]}
    monkeypatch.setattr(auth, "grants", lambda ident, policy=None: {"view": None})
    model.script.append(([text("ok")], "end_turn"))
    r = app.test_client().post(f"/api/chat/{cid}/proposals/p1", json={"decision": "approve"})
    events(r)
    assert json.loads(r.headers["X-Proposal"])["status"] == "failed" and demo.WRITES == []
    assert "propose_action" not in {t["name"] for t in model.requests[-1]["tools"]}


def test_prod_needs_the_typed_name(model, monkeypatch):
    monkeypatch.setattr(actions, "PROD", __import__("re").compile("prod"))
    investigate(model)
    cid = events(ask("why?"))[-1][1]["id"]
    model.script.append(([text("It didn't run.")], "end_turn"))
    r = app.test_client().post(f"/api/chat/{cid}/proposals/p1", json={"decision": "approve", "confirm": "wrong"})
    assert json.loads(r.headers["X-Proposal"])["status"] == "failed" and demo.WRITES == []


def test_limits(model, monkeypatch):
    monkeypatch.setattr(chat, "MAX_TOOL_CALLS", 1)
    model.script += [([use("cluster_overview", {}, 1), use("status_page", {}, 2)], "tool_use"), ([text("Here's what I have.")], "end_turn")]
    ev = events(ask("anything wrong?"))
    assert [d["name"] for k, d in ev if k == "tool"] == ["cluster_overview"]
    capped = model.requests[1]["messages"][-1]["content"][1]
    assert capped["is_error"] and "limit" in capped["content"]
    monkeypatch.setattr(chat, "MAX_TOKENS", 1)
    ev = events(ask("more?", conversation=ev[-1][1]["id"]))
    assert ev[-1][0] == "error" and "token limit" in ev[-1][1]


def test_conversations_belong_to_their_user_and_can_be_cleared(model):
    model.script.append(([text("hi")], "end_turn"))
    cid = events(ask("hello"))[-1][1]["id"]
    assert chat.conversation(cid, "someone-else") is None
    assert app.test_client().delete(f"/api/chat/{cid}").status_code == 204 and cid not in chat._convs


def test_endpoint_guards(model, monkeypatch):
    assert ask("x", headers={"Origin": "https://evil.example"}).status_code == 403
    assert app.test_client().post("/api/chat", json={"message": " "}).status_code == 400
    assert app.test_client().post("/api/chat/nope/proposals/p1", json={"decision": "approve"}).status_code == 404
    assert app.test_client().get("/api/me").json["chat"] is True
    monkeypatch.setattr(explain, "ENABLED", False)
    assert ask("x").status_code == 404 and app.test_client().get("/api/me").json["chat"] is False


def test_refusal_and_api_errors_show_in_the_stream(model):
    model.script.append(([], "refusal"))
    assert events(ask("x"))[-1] == ("error", "Claude declined to continue this conversation.")


# ---------- set-image proposals (#27) ----------

def propose_image(model, ns, name, image, cluster=C):
    model.script += [
        ([use("security_findings", {"cluster": cluster, "namespace": ns, "kind": "Deployment", "name": name}, 1)], "tool_use"),
        ([text("Old image with known CVEs."), use("propose_action", {"action": "set-image", "cluster": cluster, "namespace": ns, "kind": "Deployment",
                                                                      "name": name, "image": image, "root_cause": "outdated image", "evidence": "Trivy",
                                                                      "expected_effect": "CVEs fixed", "risk": "behaviour changes"}, 2)], "tool_use")]


def test_chat_proposes_an_image_upgrade_and_applies_it_after_approval(model):
    propose_image(model, "argocd", "argocd-server", "quay.io/argoproj/argocd:v2.13.3")
    ev = events(ask("fix the vulnerabilities in argocd-server"))
    (p,) = [d for k, d in ev if k == "proposal"]
    assert p["old_image"] == "quay.io/argoproj/argocd:v2.10.4" and p["cves"]["CRITICAL"] >= 1 and demo.WRITES == []
    assert "set-image" in model.requests[0]["tools"][-1]["input_schema"]["properties"]["action"]["enum"]
    model.script.append(([text("Rolled out; Trivy will re-scan.")], "end_turn"))
    r = app.test_client().post(f"/api/chat/{ev[-1][1]['id']}/proposals/p1", json={"decision": "approve", "confirm": "argocd-server"})
    events(r)
    assert json.loads(r.headers["X-Proposal"])["status"] == "done"
    (_, method, path, body), = demo.WRITES
    assert path.endswith("/deployments/argocd-server") and body["spec"]["template"]["spec"]["containers"][0]["image"].endswith("v2.13.3")


def test_chat_image_change_refused_under_argo_auto_sync(model):
    propose_image(model, NS, "notifications", "ghcr.io/acme/notifications:1.0.0", cluster="prod-eu-west-1")
    ev = events(ask("fix notifications"))
    model.script.append(([text("That belongs in Git.")], "end_turn"))
    r = app.test_client().post(f"/api/chat/{ev[-1][1]['id']}/proposals/p1", json={"decision": "approve", "confirm": "notifications"})
    events(r)
    res = json.loads(r.headers["X-Proposal"])
    assert res["status"] == "failed" and "auto-sync" in res["result"] and demo.WRITES == []
    assert "auto-sync" in model.requests[-1]["messages"][-1]["content"]


def test_chat_proposes_a_fix_pr_for_argo_managed_workloads(model):
    demo.GITOPS.update(branches={}, prs=[])
    model.script += [([text("Argo CD manages notifications, so the fix belongs in Git."),
                       use("propose_action", {"action": "gitops-pr", "cluster": "prod-eu-west-1", "namespace": NS, "kind": "Deployment",
                                              "name": "notifications", "image": "ghcr.io/acme/notifications:1.0.0", "root_cause": "old base image",
                                              "evidence": "Trivy", "expected_effect": "CVEs fixed after merge + sync", "risk": "app changes"}, 1)], "tool_use")]
    ev = events(ask("fix notifications in prod-eu"))
    (p,) = [d for k, d in ev if k == "proposal"]
    assert p["action"] == "gitops-pr" and p["old_image"] == "ghcr.io/acme/notifications:63a9961" and p["cves"]
    assert "gitops-pr" in model.requests[0]["tools"][-1]["input_schema"]["properties"]["action"]["enum"] and demo.GITOPS["prs"] == []
    model.script.append(([text("Opened the PR.")], "end_turn"))
    r = app.test_client().post(f"/api/chat/{ev[-1][1]['id']}/proposals/p1", json={"decision": "approve", "confirm": "notifications"})
    events(r)
    assert json.loads(r.headers["X-Proposal"])["status"] == "done" and len(demo.GITOPS["prs"]) == 1 and demo.WRITES == []
    assert "github.com/acme/gitops/pull/" in model.requests[-1]["messages"][-1]["content"]


def resize_proposal(name, ns):
    return [([text("Memory is at its limit."), use("propose_action", {"action": "set-resources", "cluster": C, "namespace": ns, "kind": "Deployment",
                                                                        "name": name, "mem_request": "1.2Gi", "mem_limit": "1.2Gi",
                                                                        "root_cause": "memory limit too low", "evidence": "lastState OOMKilled",
                                                                        "runbook": "oomkilled", "expected_effect": "no more OOMKills", "risk": "more memory"}, 2)], "tool_use")]


def test_chat_proposes_more_memory_and_the_engineer_can_adjust_it(model):
    model.script += resize_proposal("argocd-server", "argocd")
    ev = events(ask("argocd-server keeps dying"))
    (p,) = [d for k, d in ev if k == "proposal"]
    assert p["container"] == "argocd-server" and "mem_limit" in p["current"] and demo.WRITES == []
    model.script.append(([text("Resized.")], "end_turn"))
    r = app.test_client().post(f"/api/chat/{ev[-1][1]['id']}/proposals/p1",
                               json={"decision": "approve", "confirm": "argocd-server", "mem_limit": "1.5Gi", "cpu_request": None})
    events(r)
    assert json.loads(r.headers["X-Proposal"])["status"] == "done"
    (_, _, path, body), = demo.WRITES
    assert body["spec"]["template"]["spec"]["containers"][0]["resources"] == {"requests": {"memory": "1.2Gi"}, "limits": {"memory": "1.5Gi"}}


def test_chat_resize_refused_under_auto_sync(model):
    model.script += resize_proposal("checkout", NS)
    ev = events(ask("why does checkout keep dying?"))
    model.script.append(([text("That belongs in Git.")], "end_turn"))
    r = app.test_client().post(f"/api/chat/{ev[-1][1]['id']}/proposals/p1", json={"decision": "approve", "confirm": "checkout"})
    events(r)
    res = json.loads(r.headers["X-Proposal"])
    assert res["status"] == "failed" and "auto-sync" in res["result"] and demo.WRITES == []


def test_chat_proposes_a_higher_max_for_an_hpa_at_its_limit(model):
    model.script += [([text("Pinned at 3."), use("propose_action", {"action": "autoscale", "cluster": C, "namespace": NS, "kind": "Deployment", "name": "api-gateway",
                                                                    "min_replicas": 1, "max_replicas": 6, "cpu_percent": 70, "root_cause": "HPA at max",
                                                                    "evidence": "ScalingLimited TooManyReplicas", "runbook": "", "expected_effect": "room to scale",
                                                                    "risk": "more pods"}, 2)], "tool_use")]
    ev = events(ask("api-gateway is slow"))
    model.script.append(([text("Done.")], "end_turn"))
    r = app.test_client().post(f"/api/chat/{ev[-1][1]['id']}/proposals/p1", json={"decision": "approve", "confirm": "api-gateway", "max_replicas": 8})
    events(r)
    assert json.loads(r.headers["X-Proposal"])["status"] == "done"
    (_, method, path, body), = demo.WRITES
    assert method == "PATCH" and path.endswith("/horizontalpodautoscalers/api-gateway") and body["spec"]["maxReplicas"] == 8


def test_a_busy_conversation_refuses_messages_and_decisions(model):
    investigate(model)
    cid = events(ask("why?"))[-1][1]["id"]
    conv = chat._convs[cid]
    before = len(conv["messages"])
    conv["busy"].acquire()  # another tab is mid-answer
    try:
        assert ask("and now?", conversation=cid).status_code == 409
        assert app.test_client().post(f"/api/chat/{cid}/proposals/p1", json={"decision": "approve"}).status_code == 409
    finally:
        conv["busy"].release()
    assert len(conv["messages"]) == before and demo.WRITES == [] and conv["proposals"]["p1"]["status"] == "pending"
    # free again once the other answer finishes
    model.script.append(([text("Leaving it.")], "end_turn"))
    assert app.test_client().post(f"/api/chat/{cid}/proposals/p1", json={"decision": "reject"}).status_code == 200
    assert not conv["busy"].locked()


def test_describe_workload_includes_cpu_throttling():
    r = chat.describe_workload("prod-us-east-1", "shop", "Deployment", "api-gateway")["resources"]
    assert r["containers"][0]["throttle"]["peak"] == 0.38 and r["cpu_throttling"].startswith("measured")
    assert "CPU throttling" in chat.SYSTEM


# ---------- an engineer limited to some namespaces ----------

DEV = {"X-Forwarded-Email": "dee@acme.io", "X-Forwarded-Groups": "team-shop"}


@pytest.fixture
def developer(monkeypatch, tmp_path):
    """dee: developer in shop on staging, viewer in shop on prod-*."""
    f = tmp_path / "access.json"
    f.write_text(json.dumps({"bindings": [
        {"role": "developer", "groups": ["team-shop"], "namespaces": ["shop"], "clusters": ["staging"]},
        {"role": "viewer", "groups": ["team-shop"], "namespaces": ["shop"], "clusters": ["prod-*"]}]}))
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "POLICY", auth.load_policy(str(f)))
    return auth.identity(DEV)


def test_a_developers_tools_see_only_their_namespaces(developer):
    run = lambda tool, **a: chat.run_tool(tool, a, developer)
    ws = run("list_workloads")["workloads"]
    assert ws and {w["namespace"] for w in ws} == {"shop"}
    assert run("list_workloads", namespace="data")["workloads"] == []
    assert {c["cluster"] for c in run("cluster_overview")["clusters"]} == {"staging", "prod-us-east-1", "prod-eu-west-1"}
    assert sum(c["workloads"] for c in run("cluster_overview")["clusters"]) == len(ws)
    assert {s.get("destination") for s in run("recent_changes", hours=24 * 365)["syncs"]} - {None} == {"shop"}
    for name, args in (("describe_workload", {"cluster": "staging", "namespace": "data", "kind": "StatefulSet", "name": "postgres"}),
                       ("pod_logs", {"cluster": "staging", "namespace": "data", "pod": "postgres-0"}),
                       ("traffic", {"cluster": "staging", "namespace": "kube-system"}),
                       ("security_findings", {"cluster": C, "namespace": "argocd", "kind": "Deployment", "name": "argocd-server"})):
        assert "outside the namespaces" in chat.run_tool(name, args, developer)["error"], name
    assert run("describe_workload", cluster=C, namespace=NS, kind="Deployment", name="checkout")["health"] == "degraded"
    assert "runbooks" in run("search_runbooks", query="OOMKilled") and "error" not in run("status_page")


def test_a_developer_chats_within_their_namespaces(developer, model):
    model.script += [([use("pod_logs", {"cluster": "staging", "namespace": "data", "pod": "postgres-0"}, 1)], "tool_use"),
                     ([text("That's outside what you can see.")], "end_turn")]
    evs = events(app.test_client().post("/api/chat", json={"message": "is postgres ok?"}, headers=DEV))
    assert evs[-1][0] == "end"
    result = model.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] and "outside the namespaces" in result["content"]
    note = model.requests[0]["system"][-1]["text"]
    assert "namespace shop in cluster staging" in note and "namespace shop in cluster prod-*" in note
    assert "propose_action" in {t["name"] for t in model.requests[0]["tools"]}  # may act (in staging)


def test_a_developers_approval_outside_their_namespace_is_denied(developer, model):
    model.script += [([use("propose_action", {"action": "restart", "cluster": C, "namespace": NS, "kind": "Deployment", "name": "checkout",
                                              "root_cause": "x", "evidence": "y", "expected_effect": "z", "risk": "r"}, 1)], "tool_use"),
                     ([text("ok")], "end_turn")]
    c = app.test_client()
    cid = events(c.post("/api/chat", json={"message": "fix checkout in prod"}, headers=DEV))[-1][1]["id"]
    r = c.post(f"/api/chat/{cid}/proposals/p1", json={"decision": "approve"}, headers=DEV)
    events(r)
    assert json.loads(r.headers["X-Proposal"])["status"] == "failed" and demo.WRITES == []  # prod is read-only for dee


def test_everyone_unscoped_gets_no_scope_note():
    assert chat.scope_note(None) == [] and chat.scope_note({"user": "local:me", "groups": [], "local": True}) == []


def test_tools_need_the_page_permission_too(developer, tmp_path, monkeypatch):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"roles": {"look": ["view"]}, "bindings": [{"role": "look", "groups": ["team-shop"]}]}))
    monkeypatch.setattr(auth, "POLICY", auth.load_policy(str(f)))
    assert "status permission" in chat.run_tool("status_page", {}, developer)["error"]
    assert "runbooks permission" in chat.run_tool("read_runbook", {"slug": "oomkilled"}, developer)["error"]
    assert "workloads" in chat.run_tool("list_workloads", {}, developer)
