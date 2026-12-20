import re

import pytest
from playwright.sync_api import expect

ROUTES = ["/", "/workloads", "/workloads?problems=1", "/cost", "/security", "/pipelines", "/status", "/runbooks",
          "/runbooks/coredns", "/w/prod-us-east-1/shop/Deployment/checkout", "/w/prod-us-east-1/shop/CronJob/nightly-report",
          "/pipelines/prod-eu-west-1/notifications"]
TABS = ["pods", "events", "cost", "security", "pipeline", "runbooks", "spec"]


def go(page, base_url, route):
    page.goto(f"{base_url}/#{route}")
    expect(page.locator("#view .loading")).to_have_count(0)
    # unreachable cluster / failed API call; other red banners (a deploy from a failed CI run) are content
    expect(page.locator("#view .banner.err", has_text=re.compile("unreachable|Couldn't load"))).to_have_count(0)


@pytest.mark.parametrize("route", ROUTES)
def test_route_renders_without_errors(page, base_url, errors, route):
    go(page, base_url, route)
    expect(page.locator("#view h1").first).to_be_visible()
    assert errors == []


@pytest.mark.parametrize("tab", TABS)
def test_workload_tabs(page, base_url, errors, tab):
    go(page, base_url, f"/w/prod-eu-west-1/shop/Deployment/notifications?tab={tab}")
    expect(page.locator(f'[data-tab="{tab}"]')).to_have_attribute("aria-selected", "true")
    expect(page.locator("#tab")).not_to_be_empty()
    assert "undefined" not in page.locator("#tab").inner_text()
    assert errors == []


def command(page, text):
    page.keyboard.press(":")
    expect(page.locator("#cmd-input")).to_be_focused()
    page.locator("#cmd-input").fill(text)
    page.keyboard.press("Enter")


def test_command_workloads_filter(page, base_url):
    go(page, base_url, "/")
    command(page, "wl checkout")
    expect(page).to_have_url(re.compile(r"#/workloads\?filter=checkout$"))
    expect(page.locator("#wl tbody tr").first).to_be_visible()
    rows = page.locator("#wl tbody tr").all_inner_texts()
    assert any("checkout" in r.split("\n")[0] for r in rows)
    # the filter also matches other columns (migrate-orders-v42 runs the checkout image), so check the count dropped
    assert len(rows) < 20


def test_command_logs(page, base_url):
    go(page, base_url, "/")
    command(page, "logs checkout")  # a workload name: every pod
    expect(page).to_have_url(re.compile(r"#/logs/[^/]+/shop/Deployment/checkout$"))
    expect(page.locator("#logs div").first).to_be_visible()
    page.get_by_role("link", name="One pod").click()
    expect(page).to_have_url(re.compile(r"#/logs/[^/]+/shop/checkout-[^/]+$"))
    expect(page.locator("#logs div").first).to_be_visible()
    expect(page.locator("#logs .pt")).to_have_count(0)


def test_merged_logs(page, base_url, errors):
    go(page, base_url, "/logs/prod-us-east-1/shop/Deployment/catalog?tail=100")
    tags = page.locator("#logs .pt")
    expect(tags.nth(30)).to_be_attached()
    names = {t.get_attribute("title") for t in tags.all()[:200]}
    assert len(names) > 1  # several pods in one stream
    one = tags.first.inner_text()
    page.locator("#lg-f").fill(one)  # the filter matches the pod name too
    expect(page.locator("#logstat")).to_contain_text("shown")
    assert {t.inner_text() for t in tags.all()} == {one}
    page.locator("#lg-f").fill("")
    page.locator("#lg-err").check()
    expect(page.locator("#logstat")).to_contain_text("shown")
    with page.expect_download() as dl:
        page.locator("#lg-dl").click()
    text = open(dl.value.path()).read()
    assert dl.value.suggested_filename == "catalog-all-pods.log" and re.search(r"^\[\w+\] \d{4}-", text, re.M)
    assert errors == []


def test_command_ctx_and_runbook(page, base_url):
    go(page, base_url, "/workloads")
    command(page, "ctx staging")
    expect(page.locator("#ctx-cluster")).to_have_text("staging")
    expect(page.locator("#wl-sub")).to_contain_text("in staging")
    command(page, "rb dns")
    expect(page).to_have_url(re.compile(r"#/runbooks\?q=dns$"))
    expect(page.locator(".rb-list li").first).to_contain_text("CoreDNS")


def test_keyboard_navigation(page, base_url):
    go(page, base_url, "/workloads")
    rows = page.locator("#wl tr[data-href]")
    expect(rows.first).to_be_visible()
    page.locator("body").click(position={"x": 5, "y": 300})  # focus the page, not an input
    page.keyboard.press("j")
    page.keyboard.press("j")
    page.keyboard.press("k")
    expect(rows.nth(0)).to_have_class(re.compile(r"\bsel\b"))
    href = rows.nth(0).get_attribute("data-href")
    page.keyboard.press("Enter")
    expect(page).to_have_url(re.compile(re.escape(href) + "$"))
    page.keyboard.press("Escape")
    expect(page).to_have_url(re.compile(r"#/workloads$"))
    expect(rows.first).to_be_visible()
    page.keyboard.press("j")
    page.keyboard.press("l")
    expect(page).to_have_url(re.compile(r"#/logs/"))
    page.go_back()
    expect(rows.first).to_be_visible()  # the view re-renders after going back
    page.keyboard.press("/")
    expect(page.locator('[data-filter="wl"]')).to_be_focused()


def test_logs_stream_and_filter(page, base_url, errors):
    go(page, base_url, "/")
    command(page, "logs checkout")
    lines = page.locator("#logs > div:not(.sys)")
    expect(lines.nth(100)).to_be_attached()
    page.locator("#lg-f").fill("OutOfMemoryError|ERROR")
    expect(page.locator("#logstat")).to_contain_text("shown")  # the filter is debounced
    shown = lines.all_inner_texts()
    assert shown and all(re.search("OutOfMemoryError|ERROR", t, re.I) for t in shown)
    expect(page.locator("#logs mark").first).to_be_visible()
    assert errors == []


@pytest.mark.parametrize("route", ["/", "/workloads", "/w/prod-us-east-1/shop/Deployment/checkout", "/cost", "/security",
                                   "/pipelines", "/status", "/runbooks/crashloopbackoff"])
def test_phone_width_has_no_horizontal_scroll(page, base_url, route):
    page.set_viewport_size({"width": 390, "height": 844})
    go(page, base_url, route)
    expect(page.locator("#view h1").first).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


def test_security_flags_leaked_secrets_and_misconfigs(page, base_url, errors):
    go(page, base_url, "/security")
    expect(page.locator(".banner.secrets")).to_contain_text("secrets baked into images")
    expect(page.locator("#sec-m tbody tr").first).to_be_visible()
    go(page, base_url, "/w/prod-us-east-1/shop/Deployment/payments?tab=security")
    expect(page.locator(".banner.secrets")).to_contain_text("AWS Secret Access Key")
    expect(page.locator("#tab")).to_contain_text("Configuration")
    assert errors == []


def test_signed_in_user_shown(page, base_url):
    go(page, base_url, "/")
    expect(page.locator("#user")).to_be_visible()
    expect(page.locator("#user")).not_to_have_text(re.compile("local:"))


def test_expired_session_shows_sign_in(page, base_url):
    page.route("**/api/clusters", lambda r: r.fulfill(status=401, content_type="application/json",
                                                     body='{"error": "not signed in", "sign_in": "/oauth2/start"}'))
    page.goto(f"{base_url}/#/")
    link = page.get_by_role("link", name="Sign in")
    expect(link).to_have_attribute("href", re.compile(r"^/oauth2/start\?rd=%2F%23%2F"))


@pytest.fixture
def actions_on(monkeypatch):
    from dashboard import actions, auth, demo
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(auth, "IN_CLUSTER", False)
    demo.WRITES.clear()
    return demo.WRITES


def test_no_actions_unless_enabled(page, base_url):
    go(page, base_url, "/w/staging/shop/Deployment/checkout")
    expect(page.locator("[data-act]")).to_have_count(0)
    page.locator("body").click(position={"x": 5, "y": 300})
    page.keyboard.press("r")
    expect(page.locator("dialog.confirm")).to_have_count(0)


def test_restart_on_prod_needs_the_name_typed(page, base_url, errors, actions_on):
    go(page, base_url, "/w/prod-us-east-1/shop/Deployment/checkout")
    page.get_by_role("button", name="Restart").click()
    dialog = page.locator("dialog.confirm")
    expect(dialog).to_contain_text("prod-us-east-1")
    expect(dialog).to_contain_text("shop")
    ok = dialog.get_by_role("button", name="Restart")
    expect(ok).to_be_disabled()
    dialog.locator("#cf-name").fill("checkou")
    expect(ok).to_be_disabled()
    dialog.locator("#cf-name").fill("checkout")
    ok.click()
    expect(page.locator("#toast")).to_contain_text("Restarting Deployment shop/checkout (demo data: nothing was changed)")
    assert actions_on[-1][:3] == ("prod-us-east-1", "PATCH", "/apis/apps/v1/namespaces/shop/deployments/checkout")
    assert errors == []


def test_scale_from_the_keyboard(page, base_url, actions_on):
    go(page, base_url, "/workloads?ctx=staging")
    page.locator("#wl").get_by_text("catalog", exact=True).first.wait_for()
    page.locator('[data-filter="wl"]').fill("catalog")
    page.locator("body").click(position={"x": 5, "y": 300})
    page.keyboard.press("j")
    page.keyboard.press("s")
    dialog = page.locator("dialog.confirm")
    expect(dialog.locator("#cf-name")).to_have_count(0)  # staging: a click is enough
    dialog.locator("#cf-replicas").fill("5")
    dialog.get_by_role("button", name="Scale").click()
    expect(page.locator("#toast")).to_contain_text("to 5")
    assert actions_on[-1][2].endswith("/deployments/catalog/scale") and actions_on[-1][3] == {"spec": {"replicas": 5}}


def test_cancel_changes_nothing(page, base_url, actions_on):
    go(page, base_url, "/w/staging/shop/Deployment/catalog?tab=pods")
    page.locator("#tab").get_by_role("button", name="Delete").first.click()
    page.locator("dialog.confirm").get_by_role("button", name="Cancel").click()
    expect(page.locator("dialog.confirm")).to_have_count(0)
    assert actions_on == []


def test_delete_pod_from_the_keyboard(page, base_url, actions_on):
    go(page, base_url, "/w/staging/shop/Deployment/catalog?tab=pods")
    page.locator("#tab tr[data-href]").first.wait_for()
    page.locator("body").click(position={"x": 5, "y": 300})
    page.keyboard.press("j")
    page.keyboard.press("d")
    page.locator("dialog.confirm").get_by_role("button", name="Delete").click()
    expect(page.locator("#toast")).to_contain_text("Deleted pod shop/catalog-")
    assert actions_on[-1][1] == "DELETE"


def test_argo_sync_and_rollback_rules(page, base_url, actions_on):
    go(page, base_url, "/pipelines")
    page.locator("#pipe tbody tr").first.wait_for()
    import json, urllib.request
    apps = json.load(urllib.request.urlopen(f"{base_url}/api/pipelines"))["apps"]
    auto = next(a for a in apps if a["auto_sync"] and len(a["history"]) > 1)
    go(page, base_url, f"/pipelines/{auto['cluster']}/{auto['name']}")
    expect(page.get_by_text("Rollback is off while auto-sync is on")).to_be_visible()
    expect(page.get_by_role("button", name="Roll back")).to_have_count(0)
    page.get_by_role("button", name=re.compile("^Sync to")).click()
    dialog = page.locator("dialog.confirm")
    if dialog.locator("#cf-name").count():
        dialog.locator("#cf-name").fill(auto["name"])
    dialog.get_by_role("button", name="Sync").click()
    expect(page.locator("#toast")).to_contain_text(f"Syncing {auto['name']}")
    assert actions_on[-1][3]["operation"]["sync"]["revision"] == auto["target_revision"]


def test_argo_rollback_on_a_manual_app(page, base_url, actions_on):
    import json, urllib.request
    apps = json.load(urllib.request.urlopen(f"{base_url}/api/pipelines"))["apps"]
    app_ = next(a for a in apps if not a["auto_sync"] and any(h["revision"] != a["revision"] for h in a["history"]))
    old = next(h for h in app_["history"] if h["revision"] != app_["revision"])
    go(page, base_url, f"/pipelines/{app_['cluster']}/{app_['name']}")
    page.get_by_role("button", name="Roll back").first.click()
    dialog = page.locator("dialog.confirm")
    expect(dialog).to_contain_text(old["revision"][:7])
    if dialog.locator("#cf-name").count():
        dialog.locator("#cf-name").fill(app_["name"])
    dialog.get_by_role("button", name="Roll back").click()
    expect(page.locator("#toast")).to_contain_text(f"Rolling {app_['name']} back to {old['revision'][:7]}")
    assert actions_on[-1][3]["operation"]["sync"]["revision"] == old["revision"]


def test_argo_app_page_replaces_argo_cds_ui(page, base_url, actions_on):
    """Resources, the diff, the failed sync, events; refresh and a sync with prune."""
    go(page, base_url, "/pipelines/prod-us-east-1/postgres")
    expect(page.locator(".banner.err").first).to_contain_text("SyncError")
    expect(page.get_by_role("heading", name=re.compile("^Resources"))).to_contain_text("2 OutOfSync")
    expect(page.get_by_text("not in Git: deleted by a sync with prune").first).to_be_visible()
    expect(page.locator("pre.diff .add").first).to_contain_text("value: 1GB")
    expect(page.get_by_text("5 objects, 1 failed")).to_be_visible()
    expect(page.get_by_text("OperationCompleted")).to_be_visible()
    page.get_by_role("link", name="postgres", exact=True).first.wait_for()
    page.get_by_role("button", name="Hard refresh").click()
    page.locator("dialog.confirm").get_by_role("button", name="Hard refresh").click()
    expect(page.locator("#toast")).to_contain_text("Hard refreshing postgres")
    assert actions_on[-1][3] == {"metadata": {"annotations": {"argocd.argoproj.io/refresh": "hard"}}}
    page.get_by_role("button", name="Sync…").click()
    dialog = page.locator("dialog.confirm")
    expect(dialog).to_contain_text("(1 object)")
    dialog.locator("#cf-prune").check()
    dialog.locator("#cf-name").fill("postgres")
    dialog.get_by_role("button", name="Sync").click()
    expect(page.locator("#toast")).to_contain_text("deleting what's no longer in Git")
    assert actions_on[-1][3]["operation"]["sync"]["prune"] is True


def test_gpu_page_shows_cost_utilization_and_waste(page, base_url, errors):
    """Idle and underused GPU workloads, unallocated GPU nodes, and the verdict on the workload's page."""
    go(page, base_url, "/gpu")
    expect(page.locator(".banner.err")).to_contain_text("aren't allocated to any pod")
    expect(page.locator("#gpu-t tbody tr").first).to_contain_text("research-notebook")
    expect(page.locator("#gpu-t .badge.CRITICAL").first).to_have_text("Idle")
    expect(page.locator("#gpu-t .badge.HIGH").first).to_have_text("Underused")
    expect(page.locator("#gpu-n")).to_contain_text("gpu-a100-1.ec2.internal")
    page.locator("#gpu-t tbody tr").first.click()
    expect(page.locator(".banner.err")).to_contain_text("busy over 24 hours")
    expect(page.locator("#tab")).to_contain_text("NVIDIA-A100-SXM4-80GB at $2.93/hour")
    page.keyboard.press("8")
    expect(page).to_have_url(re.compile("#/gpu$"))


def test_overview_lists_idle_gpus_and_empty_gpu_nodes(page, base_url, errors):
    go(page, base_url, "/")
    panel = page.locator("#idle-gpus")
    expect(panel.locator("li").first).to_contain_text("research-notebook")
    expect(panel).to_contain_text("embeddings")
    expect(panel).not_to_contain_text("llm-inference")
    expect(panel).to_contain_text("gpu-a100-1.ec2.internal")
    panel.get_by_role("link", name="All GPUs").click()
    expect(page).to_have_url(re.compile("#/gpu$"))


@pytest.fixture
def create_on(actions_on, monkeypatch):
    from dashboard import actions
    monkeypatch.setattr(actions, "CREATE", True)
    return actions_on


def test_new_workload_from_a_git_repo_needs_unit_tests(page, base_url, create_on):
    """The repo is checked as you type; one without tests can't be submitted; one with them starts a build."""
    go(page, base_url, "/gpu")
    page.get_by_role("button", name="New workload…").click()
    d = page.locator("dialog.confirm")
    d.locator("#nw-cluster").select_option("staging")
    d.locator("#nw-ns").fill("ml")
    d.locator("#nw-name").fill("hello")
    d.locator("#nw-repo").fill("https://github.com/acme/legacy-api")
    expect(d.locator("#nw-pre")).to_contain_text("no test files found")
    expect(d.get_by_role("button", name="Build and create")).to_be_disabled()
    d.locator("#nw-repo").fill("https://github.com/acme/hello-api")
    expect(d.locator("#nw-pre")).to_contain_text("1 test file, e.g. test_app.py")
    expect(d.locator("#nw-summary")).to_contain_text("in GPUs")
    expect(d.locator("#nw-image")).to_be_hidden()
    expect(d.locator("#nw-rep")).to_be_hidden()
    d.get_by_role("button", name="Build and create").click()
    expect(page.locator("#toast")).to_contain_text("unit tests first, then the image")
    _, method, path, body = create_on[-1]
    assert (method, path) == ("POST", "/apis/batch/v1/namespaces/ml/jobs") and body["metadata"]["labels"]["sre-dashboard/build"] == "true"
    expect(page).to_have_url(re.compile(r"#/w/staging/ml/Job/build-hello-\d+$"))


def test_new_workload_from_an_image_on_the_workloads_page(page, base_url, create_on):
    go(page, base_url, "/workloads")
    page.get_by_role("button", name="New workload…").click()
    d = page.locator("dialog.confirm")
    d.get_by_role("button", name="Image").click()
    d.locator("#nw-cluster").select_option("staging")
    d.locator("#nw-ns").fill("shop")
    d.locator("#nw-kind").select_option("Deployment")
    d.locator("#nw-name").fill("echo")
    d.locator("#nw-image").fill("ghcr.io/acme/echo:1.0.0")
    expect(d.locator("#nw-summary")).to_contain_text("No GPUs")
    d.get_by_role("button", name="Create", exact=True).click()
    expect(page.locator("#toast")).to_contain_text("Created Deployment shop/echo (no GPUs)")
    _, method, path, body = create_on[-1]
    assert (method, path) == ("POST", "/apis/apps/v1/namespaces/shop/deployments") and body["spec"]["template"]["spec"]["containers"][0]["image"] == "ghcr.io/acme/echo:1.0.0"


def test_cost_window_and_trends(page, base_url, errors):
    go(page, base_url, "/cost")
    expect(page.locator("#view .head p")).to_contain_text("OpenCost over the last 7d")
    expect(page.locator(".seg a.on")).to_have_text("7d")
    expect(page.locator("svg.spark").first).to_be_visible()
    page.locator(".seg a", has_text="30d").click()
    expect(page.locator(".seg a.on")).to_have_text("30d")
    expect(page.locator("#view .head p")).to_contain_text("last 30d")
    assert page.locator("svg.spark").first.locator("circle").count() == 30
    expect(page.locator("#cost-t")).to_contain_text("30d average (OpenCost)")
    go(page, base_url, "/cost")  # the window sticks
    expect(page.locator(".seg a.on")).to_have_text("30d")
    assert errors == []


@pytest.fixture
def fake_claude(monkeypatch):
    from types import SimpleNamespace
    from dashboard import explain
    calls = []

    class Stream:
        text_stream = iter(["## Likely cause\nThe JVM runs out of heap warming the price cache.\n\n",
                            "## Evidence\n- `java.lang.OutOfMemoryError: Java heap space`\n\n## Next steps\n1. Raise the memory limit.\n"])
        __enter__ = lambda self: self
        __exit__ = lambda self, *a: False
        get_final_message = lambda self: SimpleNamespace(stop_reason="end_turn", model="claude-opus-5-5")

    def stream(**kw):
        calls.append(kw)
        s = Stream()
        s.text_stream = iter(list(Stream.text_stream)) if not calls[1:] else iter([])
        return s
    monkeypatch.setattr(explain, "ENABLED", True)
    monkeypatch.setattr(explain, "client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream))))
    explain._answers.clear()
    return calls


def test_no_explain_button_without_a_key(page, base_url):
    go(page, base_url, "/w/prod-us-east-1/shop/Deployment/checkout")
    expect(page.locator("[data-explain]")).to_have_count(0)


def test_explain_streams_into_the_page_and_reuses_the_answer(page, base_url, errors, fake_claude):
    go(page, base_url, "/w/prod-us-east-1/shop/Deployment/checkout")
    page.get_by_role("button", name="Explain this").click()
    panel = page.locator("#explain")
    expect(panel.locator("h2", has_text="Likely cause")).to_be_visible()
    expect(panel.locator("code")).to_contain_text("OutOfMemoryError")
    expect(panel.locator("#explain-meta")).to_contain_text("claude-opus-5-5")
    page.get_by_role("button", name="Explain this").click()
    expect(panel.locator("#explain-meta")).to_contain_text("Saved answer, no new request")
    assert len(fake_claude) == 1
    assert errors == []


def test_explain_a_single_crashing_pod(page, base_url, fake_claude):
    go(page, base_url, "/w/prod-us-east-1/shop/Deployment/checkout?tab=pods")
    page.locator("#tab").get_by_role("button", name="Explain").first.click()
    expect(page.locator("#explain h2").first).to_contain_text("checkout-")
    expect(page.locator("#explain .explain-body h2", has_text="Likely cause")).to_be_visible()


@pytest.fixture
def fake_chat(monkeypatch):
    import re
    from types import SimpleNamespace
    from dashboard import actions, chat, demo, explain
    from tests.test_chat import FakeStream, text, use
    W = {"cluster": "prod-us-east-1", "namespace": "shop", "kind": "Deployment", "name": "checkout"}
    script = [
        ([use("describe_workload", W, 1), use("search_runbooks", {"query": "OOMKilled"}, 2)], "tool_use"),
        ([text("**Heap exhaustion**: `java.lang.OutOfMemoryError: Java heap space`. See [Container OOMKilled](#/runbooks/oomkilled)."),
          use("propose_action", {"action": "restart", **W, "root_cause": "The JVM runs out of heap", "evidence": "OutOfMemoryError in the previous container",
                                 "runbook": "oomkilled, step 2", "expected_effect": "Pods restart cleanly", "risk": "Brief capacity drop"}, 3)], "tool_use"),
        ([use("describe_workload", W, 4)], "tool_use"),
        ([text("Restarted. New pods are starting.")], "end_turn"),
    ]
    requests = []
    monkeypatch.setattr(explain, "ENABLED", True)
    monkeypatch.setattr(actions, "ENABLED", True)
    monkeypatch.setattr(actions, "PROD", re.compile("^$"))
    monkeypatch.setattr(chat, "client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(
        stream=lambda **kw: requests.append(kw) or FakeStream(*script.pop(0))))))
    chat._convs.clear()
    demo.WRITES.clear()
    return SimpleNamespace(requests=requests, writes=demo.WRITES)


def test_no_chat_without_a_key(page, base_url):
    go(page, base_url, "/")
    page.keyboard.press("c")
    expect(page.locator("#chat")).to_be_hidden()


def test_chat_investigates_proposes_and_runs_only_after_approval(page, base_url, errors, fake_chat):
    go(page, base_url, "/w/prod-us-east-1/shop/Deployment/checkout")
    page.keyboard.press("c")
    chat = page.locator("#chat")
    expect(chat).to_be_visible()
    expect(page.locator("#chat-ctx")).to_have_text("prod-us-east-1 / shop / checkout")
    page.locator("#chat-text").fill("why is checkout restarting?")
    page.keyboard.press("Enter")
    expect(chat.locator(".msg.tool")).to_have_count(2)
    expect(chat.locator(".msg.bot strong")).to_have_text("Heap exhaustion")
    card = chat.locator(".msg.proposal")
    expect(card).to_contain_text("Proposed: Restart checkout")
    expect(card).to_contain_text("The JVM runs out of heap")
    assert fake_chat.writes == []
    card.get_by_role("button", name="Approve…").click()
    page.locator("dialog.confirm #cf-ok").click()
    expect(card.locator(".actions")).to_contain_text("Done:")
    expect(chat.locator(".msg.bot").last).to_contain_text("Restarted")
    assert len(fake_chat.writes) == 1
    assert errors == []


def test_chat_command_with_a_question(page, base_url, fake_chat):
    go(page, base_url, "/")
    page.locator("#cmd-input").fill("chat anything degraded?")
    page.keyboard.press("Enter")
    expect(page.locator("#chat .msg.me")).to_have_text("anything degraded?")
    expect(page.locator("#chat .msg.proposal")).to_be_visible()


def test_update_image_shows_old_and_new_and_rolls_out(page, base_url, errors, actions_on):
    go(page, base_url, "/w/staging/argocd/Deployment/argocd-server")
    page.get_by_role("button", name="Update image…").click()
    dialog = page.locator("dialog.confirm")
    expect(dialog.locator("#cf-old")).to_have_text("quay.io/argoproj/argocd:v2.10.4")
    dialog.locator("#cf-image").fill("quay.io/argoproj/argocd:latest")
    expect(dialog.locator("#cf-tagwarn")).to_be_visible()
    dialog.locator("#cf-image").fill("quay.io/argoproj/argocd:v2.13.3")
    expect(dialog.locator("#cf-tagwarn")).to_be_hidden()
    assert actions_on == []  # nothing until confirmed
    dialog.get_by_role("button", name="Update image", exact=True).click()
    expect(page.locator("#toast")).to_contain_text("from quay.io/argoproj/argocd:v2.10.4 to quay.io/argoproj/argocd:v2.13.3")
    banner = page.locator(".banner.rollout")
    expect(banner).to_contain_text("ready")
    expect(banner.get_by_role("button", name="Roll back to quay.io/argoproj/argocd:v2.10.4")).to_be_visible()
    assert actions_on[-1][3]["spec"]["template"]["spec"]["containers"] == [{"name": "argocd-server", "image": "quay.io/argoproj/argocd:v2.13.3"}]
    banner.get_by_role("button", name="Roll back to quay.io/argoproj/argocd:v2.10.4").click()
    expect(page.locator("dialog.confirm #cf-image")).to_have_value("quay.io/argoproj/argocd:v2.10.4")
    expect(page.locator("dialog.confirm #cf-old")).to_have_text("quay.io/argoproj/argocd:v2.13.3")
    assert errors == []


def test_fix_pr_from_security_for_an_auto_synced_app(page, base_url, errors, actions_on):
    from dashboard import demo
    demo.GITOPS.update(branches={}, prs=[])
    go(page, base_url, "/security")
    row = page.locator("#sec-w tr", has_text="notifications").filter(has_text="prod-eu-west-1")
    expect(row.get_by_role("button", name="Update image…")).to_have_count(0)  # auto-sync would revert it
    row.get_by_role("button", name="Open fix PR…").click()
    dialog = page.locator("dialog.confirm")
    ok = dialog.get_by_role("button", name="Open pull request")
    dialog.locator("#cf-name").fill("notifications")
    expect(ok).to_be_disabled()  # no preview yet
    dialog.locator("#cf-image").fill("ghcr.io/acme/notifications:1.0.0")
    expect(dialog.locator("#cf-preview")).to_contain_text("apps/notifications/overlays/prod-eu-west-1/kustomization.yaml")
    expect(dialog.locator(".diff .del")).to_contain_text('newTag: "63a9961"')
    expect(dialog.locator(".diff .add")).to_contain_text('newTag: "1.0.0"')
    expect(ok).to_be_enabled()
    dialog.locator("#cf-image").fill("not an image!")
    expect(dialog.locator("#cf-preview .banner.err")).to_be_visible()
    expect(ok).to_be_disabled()
    dialog.locator("#cf-image").fill("ghcr.io/acme/notifications:1.0.0")
    expect(ok).to_be_enabled()
    ok.click()
    expect(page.locator("#toast")).to_contain_text("https://github.com/acme/gitops/pull/100")
    assert len(demo.GITOPS["prs"]) == 1 and actions_on == []  # a pull request, not a cluster change
    go(page, base_url, "/w/prod-eu-west-1/shop/Deployment/notifications?tab=pipeline")
    expect(page.locator("#tab")).to_contain_text("Fix pull requests")
    expect(page.locator("#tab")).to_contain_text("#100")
    assert errors == []


def test_resources_tab_resize_with_warnings_and_rollback(page, base_url, errors, actions_on):
    go(page, base_url, "/w/prod-us-east-1/argocd/Deployment/argocd-server?tab=resources")
    tab = page.locator("#tab")
    expect(tab).to_contain_text("Vertical Pod Autoscaler")
    tab.get_by_role("button", name="Apply…").first.click()
    dialog = page.locator("dialog.confirm")
    expect(dialog.locator("#cf-mem_limit")).not_to_have_value("")  # pre-filled from the recommendation
    expect(dialog.locator("#cf-res-summary")).to_contain_text("Monthly cost")
    dialog.locator("#cf-mem_limit").fill("1Mi")
    expect(dialog.locator("#cf-res-summary")).to_contain_text("below peak use")
    dialog.locator("#cf-mem_limit").fill("1Gi")
    dialog.locator("#cf-mem_request").fill("512Mi")
    dialog.locator("#cf-cpu_limit").fill("10m")
    expect(dialog.locator("#cf-res-summary")).to_contain_text("throttled")
    dialog.locator("#cf-cpu_limit").fill("")
    assert actions_on == []
    dialog.locator("#cf-name").fill("argocd-server")
    dialog.get_by_role("button", name="Resize").click()
    expect(page.locator("#toast")).to_contain_text("Resizing argocd-server")
    body = actions_on[-1][3]["spec"]["template"]["spec"]["containers"][0]
    assert body["resources"]["limits"]["memory"] == "1Gi" and body["resources"]["requests"]["memory"] == "512Mi"
    expect(page.locator(".banner.rollout").get_by_role("button", name="Roll back the sizes")).to_be_visible()
    assert errors == []


def test_cpu_throttling_in_overview_list_and_resources(page, base_url, errors, actions_on):
    go(page, base_url, "/")
    panel = page.locator("section.panel", has_text="CPU throttling")
    expect(panel.locator("li").first).to_contain_text("api-gateway")
    expect(panel.locator("li").first.locator(".badge.CRITICAL")).to_have_text("38%")
    page.goto(f"{base_url}/#/workloads?throttled=1")
    rows = page.locator("#wl tbody tr")
    expect(rows.first).to_contain_text("api-gateway")
    expect(rows).to_have_count(9)  # api-gateway, notifications, k8s-health-agent in 3 clusters; auth (1%) is under 5%
    page.goto(f"{base_url}/#/w/prod-us-east-1/shop/Deployment/api-gateway?tab=resources")  # Argo auto-sync: no resize here
    expect(page.locator(".banner", has_text="CPU throttled")).to_contain_text("paused in 38% of CPU periods")
    page.goto(f"{base_url}/#/w/prod-us-east-1/observability/Deployment/k8s-health-agent?tab=resources")
    banner = page.locator(".banner", has_text="CPU throttled")
    expect(banner).to_contain_text("paused in 27% of CPU periods")
    expect(page.locator("#tab tbody tr").first).to_contain_text("27%")
    banner.get_by_role("button", name="Remove CPU limit…").click()
    dialog = page.locator("dialog.confirm")
    expect(dialog.locator("#cf-cpu_limit")).to_have_value("")
    expect(dialog.locator("#cf-cpu_request")).to_have_value("50m")  # the request stays when the limit goes
    dialog.locator("#cf-name").fill("k8s-health-agent")
    dialog.get_by_role("button", name="Resize").click()
    expect(page.locator("#toast")).to_contain_text("Resizing k8s-health-agent")
    res = actions_on[-1][3]["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert res == {"limits": {"cpu": None}}  # only the CPU limit goes (null removes it); the request is untouched
    assert errors == []


def test_resources_tab_under_auto_sync_offers_the_vpa_not_a_resize(page, base_url, actions_on):
    go(page, base_url, "/w/prod-us-east-1/shop/Deployment/checkout?tab=resources")
    tab = page.locator("#tab")
    expect(tab).to_contain_text("OOMKilled recently")
    expect(tab).to_contain_text("auto-sync on")
    expect(tab.get_by_role("button", name="Apply…")).to_have_count(0)
    expect(tab).to_contain_text("in Off mode")
    tab.get_by_role("button", name="Change mode…").click()
    dialog = page.locator("dialog.confirm")
    dialog.locator("#cf-mode").select_option("Initial")
    dialog.locator("#cf-name").fill("checkout")
    dialog.get_by_role("button", name="Set VPA for").click()
    expect(page.locator("#toast")).to_contain_text("now in Initial mode")
    assert actions_on[-1][1:3] == ("PATCH", "/apis/autoscaling.k8s.io/v1/namespaces/shop/verticalpodautoscalers/checkout")


def test_hpa_at_max_shown_in_list_and_raised_from_resources_tab(page, base_url, errors, actions_on):
    go(page, base_url, "/workloads?filter=api-gateway")
    expect(page.locator("#wl tbody tr").first).to_contain_text("at max")
    go(page, base_url, "/w/prod-us-east-1/shop/Deployment/api-gateway?tab=resources")
    tab = page.locator("#tab")
    expect(tab).to_contain_text("At its maximum of 3 replicas")
    expect(tab).to_contain_text("cpu: 96% of requests, target 70%")
    tab.get_by_role("button", name="Change…").click()
    dialog = page.locator("dialog.confirm")
    expect(dialog.locator("#cf-max")).to_have_value("3")
    dialog.locator("#cf-max").fill("6")
    dialog.locator("#cf-name").fill("api-gateway")
    dialog.get_by_role("button", name="Change autoscaler of").click()
    expect(page.locator("#toast")).to_contain_text("now scales api-gateway between 1 and 6")
    assert actions_on[-1][3]["spec"]["maxReplicas"] == 6
    page.get_by_role("button", name="Scale").first.click()
    expect(page.locator("dialog.confirm")).to_contain_text("An HPA manages replicas (1–3)")
    assert errors == []


def test_autoscale_a_workload_without_an_hpa(page, base_url, actions_on):
    go(page, base_url, "/w/staging/shop/Deployment/auth?tab=resources")
    page.locator("#tab").get_by_role("button", name="Autoscale…").click()
    dialog = page.locator("dialog.confirm")
    expect(dialog.locator("#cf-cpu")).to_have_value("70")
    dialog.get_by_role("button", name="Autoscale").click()
    expect(page.locator("#toast")).to_contain_text("Created HPA auth: 2–4 replicas on cpu 70%")
    assert actions_on[-1][1] == "POST"


def test_traffic_view_live_map_flows_and_connections(page, base_url, errors):
    go(page, base_url, "/traffic?cluster=prod-us-east-1&ns=shop")
    expect(page.locator("#t-live")).to_contain_text("Live · demo flows · shop")
    expect(page.locator(".t-node[data-node='api-gateway']")).to_be_visible()
    expect(page.locator(".t-node[data-node='kube-system/coredns']")).to_contain_text("kube-system")
    expect(page.locator(".t-node[data-node='api.stripe.com']")).to_contain_text("outside the cluster")
    expect(page.locator("#t-figs")).to_contain_text("Dropped/s")
    drop = page.locator("[data-edge='search→payments'] .t-line")
    expect(drop).to_have_class("t-line t-drop")
    page.locator("[data-edge='search→payments'] .t-hit").focus()  # keyboard gets the same details as hover
    expect(page.locator(".t-tip")).to_contain_text("dropped: POLICY_DENIED")
    page.locator("#t-verdict").select_option("dropped")
    expect(page.locator(".t-flows tbody tr").first).to_contain_text("POLICY_DENIED")
    page.get_by_role("tab", name="Connections").click()
    expect(page.locator("#t-list")).to_contain_text("api-gateway")
    expect(page.locator("#t-list tr", has_text="search").filter(has_text="POLICY_DENIED")).to_have_count(1)
    page.get_by_role("button", name="Pause").click()
    expect(page.locator("#t-pause")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#t-pause")).to_contain_text("buffered", timeout=5000)
    page.locator(".t-node[data-node='checkout']").click()  # opens that workload's Traffic tab
    expect(page).to_have_url(re.compile(r"#/w/prod-us-east-1/shop/Deployment/checkout\?tab=traffic$"))
    expect(page.locator("#t-live")).to_contain_text("shop / checkout")
    expect(page.locator(".t-node.focus[data-node='checkout']")).to_be_visible()
    assert errors == []


def test_traffic_from_the_rail_and_command(page, base_url):
    go(page, base_url, "/")
    page.keyboard.press("7")
    expect(page).to_have_url(re.compile(r"#/traffic$"))
    expect(page.locator("#tv-ns")).to_have_value("shop")
    expect(page.locator(".t-svg")).to_be_visible()


def test_terminal_from_a_pod_type_and_exit(page, base_url, errors, actions_on, monkeypatch):
    from dashboard import terminal
    go(page, base_url, "/w/staging/shop/Deployment/web-frontend")
    expect(page.locator("a.btn", has_text="Terminal")).to_have_count(0)  # actions on, terminal off
    monkeypatch.setattr(terminal, "ENABLED", True)
    page.reload()  # same hash: goto wouldn't reload /api/me
    page.locator("a.btn", has_text="Terminal").first.click()
    expect(page.locator("#tm-stat")).to_have_text("Connected · web-frontend")
    rows = page.locator(".xterm-rows")
    expect(rows).to_contain_text("pretend shell")
    page.keyboard.type("ls -la")
    page.keyboard.press("Escape")  # stays in the terminal (vi needs it) instead of blurring
    page.keyboard.press("Enter")
    expect(rows).to_contain_text("ls: not run (demo)")
    page.keyboard.type("exit")
    page.keyboard.press("Enter")
    expect(page.locator("#tm-stat")).to_have_text("The shell exited.")
    assert errors == []


def test_terminal_on_prod_asks_for_the_pod_name(page, base_url, actions_on, monkeypatch):
    from dashboard import kube, terminal
    monkeypatch.setattr(terminal, "ENABLED", True)
    pod = next(p["metadata"] for p in kube.get("prod-us-east-1", "/api/v1/pods")["items"] if p["status"]["phase"] == "Running")
    go(page, base_url, f"/term/prod-us-east-1/{pod['namespace']}/{pod['name']}")
    expect(page.locator("#tm-stat")).to_contain_text("looks like production")
    page.locator("#tm-confirm").fill("wrong")
    page.get_by_role("button", name="Connect").click()
    expect(page.locator("#tm-stat")).to_contain_text("type the name")
    page.locator("#tm-confirm").fill(pod["name"])
    page.locator("#tm-confirm").press("Enter")
    expect(page.locator("#tm-stat")).to_contain_text("Connected")


def test_signed_in_without_a_role_sees_no_access_and_can_sign_out(page, base_url, monkeypatch):
    from dashboard import auth
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "POLICY", {"roles": {"admin": {"*"}}, "bindings": [
        {"role": "admin", "users": {"ana@acme.io"}, "groups": set(), "scope": None}]})
    page.set_extra_http_headers({"X-Forwarded-Email": "eve@acme.io"})
    page.goto(base_url + "/#/workloads")
    expect(page.get_by_role("heading", name="No access")).to_be_visible()
    expect(page.locator("#view")).to_contain_text("signed in as eve@acme.io")
    expect(page.locator("#sign-out")).to_have_attribute("href", "/oauth2/sign_out")
    page.set_extra_http_headers({"X-Forwarded-Email": "ana@acme.io"})
    page.reload()
    expect(page.get_by_role("heading", name="No access")).to_have_count(0)
    expect(page.locator("#user")).to_have_text("ana@acme.io")


def test_a_developer_sees_only_their_namespace_and_cluster_pages(page, base_url, monkeypatch):
    from dashboard import auth
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "POLICY", {"roles": {**auth.BUILTIN_ROLES, "lite": {"status", "runbooks"}}, "bindings": [
        {"role": "developer", "users": {"dee@acme.io"}, "groups": set(), "scope": frozenset({("*", "shop")})},
        {"role": "lite", "users": {"lu@acme.io"}, "groups": set(), "scope": None}]})
    page.set_extra_http_headers({"X-Forwarded-Email": "dee@acme.io"})
    page.goto(base_url + "/#/workloads")
    expect(page.locator("tbody tr").first).to_be_visible()
    names = page.locator("tbody tr td:nth-child(2)").all_inner_texts()  # "name\nnamespace · cluster"
    assert names and {n.split("\n")[1].split(" · ")[0] for n in names} == {"shop"}, names
    expect(page.locator(".rail a[data-nav=status]")).to_be_visible()
    expect(page.locator(".rail a[data-nav=runbooks]")).to_be_visible()
    expect(page.locator("#user")).to_have_attribute("title", re.compile(r"In: shop"))
    page.set_extra_http_headers({"X-Forwarded-Email": "lu@acme.io"})
    page.reload()  # same hash: goto wouldn't reload /api/me
    expect(page).to_have_url(re.compile(r"#/status$"))
    expect(page.locator(".rail a[data-nav=workloads]")).to_be_hidden()
    expect(page.locator(".rail a[data-nav=runbooks]")).to_be_visible()


def test_admins_edit_access_and_check_a_user(page, base_url, monkeypatch, tmp_path):
    import json as _json
    from dashboard import access, auth
    f = tmp_path / "access.json"
    f.write_text(_json.dumps({"teams": {"shop": ["shop"]}, "bindings": [{"role": "admin", "groups": ["sre-admins"]}]}))
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(access, "FILE", str(f))
    monkeypatch.setattr(access, "_state", {"version": None, "checked": 0.0, "error": None})
    access.refresh(force=True)
    page.set_extra_http_headers({"X-Forwarded-Email": "ana@acme.io", "X-Forwarded-Groups": "sre-admins"})
    page.goto(base_url + "/#/access")
    expect(page.locator(".rail a[data-nav=access]")).to_be_visible()
    expect(page.locator("#ac-save")).to_be_disabled()
    page.get_by_role("button", name="Add binding").click()
    page.locator("[data-path='bindings.1.role']").select_option("developer")
    page.fill("[data-path='bindings.1.groups']", "team-shop")
    page.fill("[data-path='bindings.1.teams']", "shop")
    page.fill("#ac-check input[name=user]", "dee@acme.io")
    page.fill("#ac-check input[name=groups]", "team-shop")
    page.locator("#ac-check button").click()
    expect(page.locator("#ac-result")).to_contain_text("developer")  # the unsaved draft
    page.locator("#ac-save").click()
    expect(page.locator("#toast")).to_contain_text("Access saved")
    assert _json.loads(f.read_text())["bindings"][1] == {"role": "developer", "groups": ["team-shop"], "teams": ["shop"]}
    page.reload()  # the save is audited, and shows under Recent changes (#117)
    recent = page.locator("section.panel", has_text="Recent changes")
    expect(recent.locator("tbody tr").first).to_contain_text("access-update")
    expect(recent.locator("tbody tr").first).to_contain_text("ana@acme.io")
    page.get_by_role("button", name="Add binding").click()
    page.fill("[data-path='bindings.2.groups']", "x")
    page.fill("[data-path='bindings.2.orgs']", "nope")
    page.locator("#ac-save").click()
    expect(page.locator("#ac-err")).to_contain_text("unknown teams or orgs")
    page.set_extra_http_headers({"X-Forwarded-Email": "dee@acme.io", "X-Forwarded-Groups": "team-shop"})
    page.goto(base_url + "/#/workloads")
    page.reload()
    expect(page.locator(".rail a[data-nav=access]")).to_be_hidden()


def test_slo_page_shows_budgets_worst_first_and_the_workload_tab(page, base_url, errors):
    """SLOs for APM-instrumented workloads (#143): the spent budget first, then the workload's own SLO tab."""
    go(page, base_url, "/slos")
    first = page.locator("#slo-t tbody tr").first
    expect(first).to_contain_text("checkout")
    expect(first).to_contain_text("Budget spent")
    expect(first.locator(".budget.spent").first).to_contain_text("over budget")
    expect(page.locator("#slo-t")).to_contain_text("1 bad annotation")
    expect(page.locator("#slo-t")).not_to_contain_text("search")  # not instrumented
    first.click()
    expect(page.locator("#tab .slo-card")).to_have_count(3)
    expect(page.locator("#tab")).to_contain_text("Target 99% of minutes with p99 ≤ 800ms")
    expect(page.locator("#tab")).to_contain_text("from OTEL_SERVICE_NAME")
    page.keyboard.press("o")
    expect(page).to_have_url(re.compile("#/slos$"))
