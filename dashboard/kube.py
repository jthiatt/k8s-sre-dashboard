"""Raw Kubernetes API access across clusters. Every view is built from `get(cluster, path)`, which returns the
API's JSON as plain dicts, so the demo source only has to fake this one function (and `log_lines`).

Clusters are kubeconfig contexts (all of them, or KUBE_CONTEXTS=a,b), or `in-cluster` when running in a pod."""
import json
import os
import re
import threading
import time

from dashboard import demo

DEMO = os.environ.get("DEMO", "").lower() in ("1", "true", "yes")
TIMEOUT = int(os.environ.get("KUBE_TIMEOUT_SECONDS", "10"))
CONNECT_TIMEOUT = int(os.environ.get("KUBE_CONNECT_TIMEOUT_SECONDS", "3"))
NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")  # a DNS-1123 object or namespace name
DOWN_SECONDS = 30  # after a failed connect, fail fast for this long instead of making every call wait again

_clients, _down = {}, {}


class NotFound(Exception):
    pass


def clusters():
    if DEMO:
        return demo.CLUSTERS
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        return [os.environ.get("CLUSTER_NAME", "in-cluster")]
    from kubernetes import config
    wanted = [c for c in os.environ.get("KUBE_CONTEXTS", "").split(",") if c]
    contexts, _ = config.list_kube_config_contexts()
    return wanted or [c["name"] for c in contexts]


def _client(cluster):
    if cluster not in _clients:
        from kubernetes import config
        from kubernetes.client import ApiClient, Configuration
        cfg = Configuration()
        if os.environ.get("KUBERNETES_SERVICE_HOST"):
            config.load_incluster_config(client_configuration=cfg)
        else:
            config.load_kube_config(context=cluster, client_configuration=cfg)
        cfg.retries = False  # urllib3 retries a dead endpoint 3 times by default: 4x the timeout per call
        _clients[cluster] = ApiClient(cfg)
    return _clients[cluster]


class ApiError(Exception):
    def __init__(self, status, reason, body=b""):
        self.status = status
        super().__init__(f"{status} {reason}: {body[:300].decode('utf-8', 'replace')}".strip())


def _call(cluster, path, query, stream=False, method="GET", body=None, content_type=None):
    """Request path -> the raw urllib3 response (body not read yet). Raises ApiError on a non-2xx status."""
    if cluster not in clusters():
        raise NotFound(f"unknown cluster {cluster}")
    if cluster in _down and time.time() - _down[cluster][0] < DOWN_SECONDS:
        raise ConnectionError(f"unreachable (retrying in {DOWN_SECONDS - int(time.time() - _down[cluster][0])}s): {_down[cluster][1]}")
    api = _client(cluster)
    # kubernetes client 37+ (new OpenAPI generator): build the request, then send it; call_api no longer raises on errors
    method, url, headers, body, post = api.param_serialize(
        method, path, query_params=[(k, v) for k, v in query.items() if v not in (None, "")],
        header_params={"Accept": "application/json", **({"Content-Type": content_type} if content_type else {})},
        body=body, auth_settings=["BearerToken"])
    from urllib3.exceptions import HTTPError, ReadTimeoutError
    try:
        resp = api.call_api(method, url, header_params=headers, body=body, post_params=post,
                            _request_timeout=(CONNECT_TIMEOUT, None if stream else TIMEOUT)).response
    except HTTPError as e:  # connect/read timeout, refused, DNS, TLS
        msg = f"{type(e).__name__}: {e}"[:200]
        if not isinstance(getattr(e, "reason", None) or e, ReadTimeoutError):  # one slow call isn't a dead cluster
            _down[cluster] = (time.time(), msg)
        raise ConnectionError(msg) from e
    _down.pop(cluster, None)
    if not 200 <= resp.status < 300:
        raise ApiError(resp.status, resp.reason, resp.data)
    return resp


def get(cluster, path, **query):
    """GET an API path -> dict. A missing API group (CRD not installed, no metrics-server) -> {}."""
    if DEMO:
        return demo.get(cluster, path, **query)
    try:
        return json.loads(_call(cluster, path, query).data)
    except ApiError as e:
        if e.status in (404, 503):  # 503: an aggregated API (metrics.k8s.io) that's registered but down
            return {}
        raise


PATCH_TYPES = {"merge": "application/merge-patch+json", "strategic": "application/strategic-merge-patch+json"}


def write(cluster, method, path, body=None, patch="merge"):
    """POST/PATCH/DELETE -> the API's JSON. Clears the read cache so the next page load shows the change."""
    if DEMO:
        return demo.write(cluster, method, path, body)
    resp = _call(cluster, path, {}, method=method, body=body, content_type=(PATCH_TYPES[patch] if method == "PATCH" else "application/json") if body is not None else None)
    _cache.clear()
    return json.loads(resp.data or b"{}")


def items(cluster, path, **query):
    return get(cluster, path, **query).get("items", [])


def log_lines(cluster, namespace, pod, container=None, tail=500, follow=False, previous=False, since_time=None,
              on_open=None):
    """Yield a pod's log lines (str). With follow, keeps yielding until the client goes away.
    since_time (RFC 3339) replaces tail. on_open(resp) gets the HTTP response, so another thread can close it."""
    if DEMO:
        yield from demo.log_lines(cluster, namespace, pod, container, tail, follow, since_time)
        return
    resp = _call(cluster, f"/api/v1/namespaces/{namespace}/pods/{pod}/log",
                 {"container": container, "tailLines": None if since_time else tail, "sinceTime": since_time,
                  "follow": str(follow).lower(), "previous": str(previous).lower(), "timestamps": "true"}, stream=follow)
    if on_open:
        on_open(resp)
    buf = b""
    for chunk in resp.stream(4096):
        buf += chunk
        *lines, buf = buf.split(b"\n")
        for line in lines:
            yield line.decode("utf-8", "replace")
    if buf:
        yield buf.decode("utf-8", "replace")


def exec_ws(cluster, namespace, pod, container, command):
    """An interactive exec (stdin, tty) -> a kubernetes WSClient: update(), read_channel(), write_channel(), close().
    Built here rather than with kubernetes.stream.stream, which swaps call_api on the shared ApiClient while it
    connects (other threads' requests would go out as websockets) and keeps all output in memory."""
    if DEMO:
        return demo.exec_ws(cluster, namespace, pod, container, command)
    if cluster not in clusters():
        raise NotFound(f"unknown cluster {cluster}")
    from kubernetes.stream.ws_client import WSClient, get_websocket_url
    api = _client(cluster)
    query = [*([("container", container)] if container else []), *(("command", c) for c in command),
             ("stdin", "true"), ("stdout", "true"), ("stderr", "true"), ("tty", "true")]
    _, url, headers, _, _ = api.param_serialize("GET", f"/api/v1/namespaces/{namespace}/pods/{pod}/exec",
                                                query_params=query, auth_settings=["BearerToken"])
    return WSClient(api.configuration, get_websocket_url(url), headers, False, binary=True)


_cache = {}
_fetching, _fetching_lock = {}, threading.Lock()
FAIL_SECONDS = 5  # how long a failed fetch's error is handed out before trying again


def cached(key, ttl, fn):
    """fn()'s result, kept ttl seconds. One fetch per key at a time: other requests wait for it and share its result
    or its error (#140). Without this, while the API server hung, every request piled up on its own fetch, and when it
    answered they all parsed the whole cluster at once: one copy per request, enough to OOM-kill the dashboard.
    A failure is kept FAIL_SECONDS, so an outage answers at once instead of every request waiting out a timeout."""
    # ponytail: per-process cache; run one gunicorn worker (threads are fine) so clusters are polled once per ttl.
    def fresh(hit):
        return hit and time.time() < hit[0]
    hit = _cache.get(key)
    if not fresh(hit):
        with _fetching_lock:
            lock = _fetching.setdefault(key, threading.Lock())
        with lock:
            hit = _cache.get(key)
            if not fresh(hit):  # nobody fetched it while we waited
                try:
                    hit = _cache[key] = (time.time() + ttl, fn(), None)
                except Exception as e:
                    hit = _cache[key] = (time.time() + FAIL_SECONDS, None, e)
    if hit[2] is not None:
        raise hit[2]
    return hit[1]
