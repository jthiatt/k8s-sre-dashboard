"""The live Kubernetes and GitHub clients, with their transports faked."""
import io
import json
import urllib.error

import pytest

from dashboard import kube, pipelines


class Resp:
    def __init__(self, status, data=b"", chunks=()):
        self.status, self.reason, self.data, self._chunks = status, "Reason", data, chunks

    def stream(self, n):
        yield from self._chunks


class FakeClient:
    def __init__(self, resp):
        self.resp, self.seen = resp, []

    def param_serialize(self, method, path, query_params=None, **kw):
        self.seen.append((path, dict(query_params or [])))
        return method, "https://x" + path, {}, None, []

    def call_api(self, *a, **kw):
        return type("R", (), {"response": self.resp})()


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["c1"])
    monkeypatch.setattr(kube, "_down", {})

    def use(resp):
        client = FakeClient(resp)
        monkeypatch.setattr(kube, "_client", lambda c: client)
        return client
    return use


def test_get_parses_json_and_drops_empty_params(live):
    client = live(Resp(200, b'{"items": [{"a": 1}]}'))
    assert kube.items("c1", "/api/v1/pods", labelSelector="", limit=5) == [{"a": 1}]
    assert client.seen == [("/api/v1/pods", {"limit": 5})]


@pytest.mark.parametrize("status", [404, 503])
def test_missing_api_group_is_empty(live, status):
    live(Resp(status, b"not found"))
    assert kube.get("c1", "/apis/metrics.k8s.io/v1beta1/pods") == {}


def test_other_errors_raise_with_body(live):
    live(Resp(403, b'pods is forbidden: User "x" cannot list'))
    with pytest.raises(kube.ApiError, match="403 Reason: pods is forbidden"):
        kube.get("c1", "/api/v1/pods")


def test_unknown_cluster(live):
    with pytest.raises(kube.NotFound):
        kube.get("nope", "/api/v1/pods")


def test_log_lines_split_across_chunks(live):
    client = live(Resp(200, chunks=[b"2026-01-01T00:00:00Z one\n2026-01-01T00:00:01Z t", b"wo\npartial"]))
    assert list(kube.log_lines("c1", "ns", "pod", container="app", tail=10, follow=True)) == \
        ["2026-01-01T00:00:00Z one", "2026-01-01T00:00:01Z two", "partial"]
    path, query = client.seen[0]
    assert path == "/api/v1/namespaces/ns/pods/pod/log" and query == {"container": "app", "tailLines": 10, "follow": "true",
                                                                       "previous": "false", "timestamps": "true"}


def test_clusters_from_kubeconfig_and_in_cluster(monkeypatch):
    monkeypatch.setattr(kube, "DEMO", False)
    from kubernetes import config
    monkeypatch.setattr(config, "list_kube_config_contexts", lambda: ([{"name": "a"}, {"name": "b"}], None))
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.delenv("KUBE_CONTEXTS", raising=False)
    assert kube.clusters() == ["a", "b"]
    monkeypatch.setenv("KUBE_CONTEXTS", "b")
    assert kube.clusters() == ["b"]
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("CLUSTER_NAME", "prod")
    assert kube.clusters() == ["prod"]


def test_client_disables_retries(monkeypatch):
    from kubernetes import config
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setattr(config, "load_kube_config", lambda context, client_configuration: setattr(client_configuration, "host", "https://k"))
    monkeypatch.setattr(kube, "_clients", {})
    api = kube._client("ctx")
    assert api.configuration.retries is False and api.configuration.host == "https://k"


class FakeHTTP(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_github_client(monkeypatch):
    seen = {}

    def ok(req, timeout):
        seen.update(url=req.full_url, auth=req.get_header("Authorization"))
        return FakeHTTP(json.dumps({"workflow_runs": []}).encode())

    monkeypatch.setattr(pipelines, "DEMO", False)
    monkeypatch.setattr(pipelines, "GITHUB_TOKEN", "t0k")
    monkeypatch.setattr(pipelines.urllib.request, "urlopen", ok)
    assert pipelines.github("/repos/a/b/actions/runs") == {"workflow_runs": []}
    assert seen == {"url": "https://api.github.com/repos/a/b/actions/runs", "auth": "Bearer t0k"}

    def denied(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 403, "rate limit exceeded", {}, None)

    monkeypatch.setattr(pipelines.urllib.request, "urlopen", denied)
    assert pipelines.github("/repos/a/b/actions/runs") == {"error": "GitHub 403: rate limit exceeded"}
    kube._cache.pop(("runs", "a/private"), None)
    assert pipelines.runs("a/private") == {"error": "GitHub 403: rate limit exceeded", "runs": []}


def test_app_without_github_repo_explains_annotation():
    app = {"cluster": "c", "name": "x", "revision": "abc", "images": [], "history": [], "ci_repo": None}
    p = pipelines.pipeline(app)
    assert "sre-dashboard/ci-repo" in p["ci_error"] and p["runs"] == []


def test_write_sends_patch_type_and_clears_cache(live, monkeypatch):
    client = live(Resp(200, b'{"kind": "Scale"}'))
    sent = {}
    client.param_serialize = lambda method, path, query_params=None, header_params=None, body=None, **kw: (
        sent.update(method=method, path=path, headers=header_params, body=body) or (method, "https://x" + path, {}, None, []))
    kube._cache["k"] = (0, 1)
    assert kube.write("c1", "PATCH", "/apis/apps/v1/namespaces/a/deployments/b/scale", {"spec": {"replicas": 2}}) == {"kind": "Scale"}
    assert sent["headers"]["Content-Type"] == "application/merge-patch+json" and sent["body"] == {"spec": {"replicas": 2}}
    assert kube._cache == {}
    live(Resp(200, b""))
    assert kube.write("c1", "DELETE", "/api/v1/namespaces/a/pods/p") == {}


def test_exec_ws_builds_the_websocket_url(monkeypatch):
    from kubernetes.client import ApiClient, Configuration
    from kubernetes.stream import ws_client
    cfg = Configuration(host="https://k8s.example:6443", api_key={"authorization": "t0k"}, api_key_prefix={"authorization": "Bearer"})
    monkeypatch.setattr(kube, "DEMO", False)
    monkeypatch.setattr(kube, "clusters", lambda: ["c1"])
    monkeypatch.setattr(kube, "_client", lambda c: ApiClient(cfg))
    monkeypatch.setattr(ws_client, "WSClient", lambda conf, url, headers, capture_all, binary: (url, headers, capture_all, binary))
    url, headers, capture_all, binary = kube.exec_ws("c1", "shop", "web-1", None, ["/bin/sh", "-c", "exec sh"])
    assert url == ("wss://k8s.example:6443/api/v1/namespaces/shop/pods/web-1/exec?command=/bin/sh&command=-c&command=exec%20sh"
                   "&stdin=true&stdout=true&stderr=true&tty=true")
    assert headers["authorization"] == "Bearer t0k" and capture_all is False and binary is True
    assert "container=web" in kube.exec_ws("c1", "shop", "web-1", "web", ["sh"])[0]
    with pytest.raises(kube.NotFound):
        kube.exec_ws("other", "shop", "web-1", None, ["sh"])
