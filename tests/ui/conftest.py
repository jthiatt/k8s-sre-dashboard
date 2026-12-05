"""Browser tests against the demo data. Run: uv run pytest -m ui (add --browser-channel chrome to use your Chrome)."""
import threading

import pytest
from werkzeug.serving import make_server

from dashboard.app import app


@pytest.fixture(scope="session")
def base_url():
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def page(page, base_url):
    """Hermetic: answer every request that isn't to the app (Google Fonts) with an empty 204."""
    page.route(lambda url: not url.startswith(base_url), lambda route: route.fulfill(status=204, body=""))
    return page


@pytest.fixture
def errors(page):
    """Console errors and uncaught exceptions seen by the page; a test asserts it ends empty."""
    seen = []
    page.on("console", lambda m: m.type == "error" and seen.append(m.text))
    page.on("pageerror", lambda e: seen.append(str(e)))
    return seen


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/ui/" in str(item.fspath):
            item.add_marker(pytest.mark.ui)
