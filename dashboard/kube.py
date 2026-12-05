"""Raw Kubernetes API access across clusters. Every view is built from `get(cluster, path)`, which returns the
API's JSON as plain dicts, so the demo source only has to fake this one function (and `log_lines`).

Clusters are kubeconfig contexts (all of them, or KUBE_CONTEXTS=a,b), or `in-cluster` when running in a pod."""
import json
import os
import time

from dashboard import demo

DEMO = os.environ.get("DEMO", "").lower() in ("1", "true", "yes")
TIMEOUT = int(os.environ.get("KUBE_TIMEOUT_SECONDS", "10"))

_clients = {}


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
        if os.environ.get("KUBERNETES_SERVICE_HOST"):
            config.load_incluster_config()
            from kubernetes.client import ApiClient
            _clients[cluster] = ApiClient()
        else:
            _clients[cluster] = config.new_client_from_config(context=cluster)
    return _clients[cluster]


def _call(cluster, path, query, stream=False):
    if cluster not in clusters():
        raise NotFound(f"unknown cluster {cluster}")
    resp, status, _ = _client(cluster).call_api(
        path, "GET", query_params=[(k, v) for k, v in query.items() if v not in (None, "")],
        header_params={"Accept": "application/json"}, auth_settings=["BearerToken"],
        _preload_content=False, _request_timeout=None if stream else TIMEOUT)
    return resp


def get(cluster, path, **query):
    """GET an API path -> dict. A missing API group (CRD not installed, no metrics-server) -> {}."""
    if DEMO:
        return demo.get(cluster, path, **query)
    from kubernetes.client.exceptions import ApiException
    try:
        return json.loads(_call(cluster, path, query).data)
    except ApiException as e:
        if e.status in (404, 503):  # 503: an aggregated API (metrics.k8s.io) that's registered but down
            return {}
        raise


def items(cluster, path, **query):
    return get(cluster, path, **query).get("items", [])


def log_lines(cluster, namespace, pod, container=None, tail=500, follow=False, previous=False):
    """Yield a pod's log lines (str). With follow, keeps yielding until the client goes away."""
    if DEMO:
        yield from demo.log_lines(cluster, namespace, pod, container, tail, follow)
        return
    resp = _call(cluster, f"/api/v1/namespaces/{namespace}/pods/{pod}/log",
                 {"container": container, "tailLines": tail, "follow": str(follow).lower(),
                  "previous": str(previous).lower(), "timestamps": "true"}, stream=follow)
    buf = b""
    for chunk in resp.stream(4096):
        buf += chunk
        *lines, buf = buf.split(b"\n")
        for line in lines:
            yield line.decode("utf-8", "replace")
    if buf:
        yield buf.decode("utf-8", "replace")


_cache = {}


def cached(key, ttl, fn):
    # ponytail: per-process cache; run one gunicorn worker (threads are fine) so clusters are polled once per ttl.
    hit = _cache.get(key)
    if not hit or time.time() - hit[0] > ttl:
        hit = _cache[key] = (time.time(), fn())
    return hit[1]
