import os

os.environ["SPLUNK_API_TOKEN"] = "abc123\n"  # as `echo token > file` writes it; status must strip it
os.environ.setdefault("DEMO", "1")  # every test runs against the seeded demo source unless it patches kube.get


import pytest


@pytest.fixture(autouse=True)
def _no_build_loop(monkeypatch):
    """Tests that turn on builds would start the reconcile thread against the real kubeconfig."""
    from dashboard import builds
    monkeypatch.setattr(builds, "start", lambda: None)
    from dashboard import auth
    monkeypatch.setattr(auth, "AUDIT_EVENTS", False)  # tests that record kube.write see only the change itself
