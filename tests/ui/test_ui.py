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
