"""SLOs for workloads instrumented with Splunk Observability APM (#143): availability, latency and success rate, each
over the last hour and rolling 7 and 28 days, with the error budget left in each window.

Which workloads: those with an APM service name (service()). Targets: annotations on the workload, so the team that
owns it sets them in its own manifests (targets()); missing ones use the cluster defaults (SLO_* below).

SLIs, from APM's service.request histogram (one per service, split by sf_error):
  success rate   requests without an error / all requests
  availability   minutes up / minutes with traffic; a minute is down when >= SLO_DOWN_ERROR_RATE of its requests failed
  latency        minutes whose pXX stayed at or under the threshold / minutes with traffic
Minutes without traffic don't count either way. Error budgets: for success rate, (1 - target) of the requests; for
availability and latency, (1 - target) of the whole window (99.9% of 28 days: 40 minutes), so a new or quiet service
isn't breached by its first bad minute. Per-minute data from one SignalFlow job per service, folded into
hourly totals here: 7 and 28 days roll by the hour.
"""
import json
import os
import re
import threading
import time
import urllib.request

from dashboard import demo, status
from dashboard.kube import DEMO, cached

PREFIX = "slo.sre-dashboard/"
WINDOWS = {"1h": 3600, "7d": 7 * 86400, "28d": 28 * 86400}  # 1h is "now"; 7d and 28d are the budget windows
KINDS = ("availability", "success-rate", "latency")
DEFAULTS = {"availability": os.environ.get("SLO_AVAILABILITY", "99.9"),
            "success-rate": os.environ.get("SLO_SUCCESS_RATE", "99.5"),
            "latency": os.environ.get("SLO_LATENCY", "99"),
            "latency-threshold": os.environ.get("SLO_LATENCY_THRESHOLD", "p99 500ms")}
DOWN_ERROR_RATE = float(os.environ.get("SLO_DOWN_ERROR_RATE", "0.05"))
CACHE_SECONDS = 120  # after the first 28-day read, a refresh reads only the last hour or two
STREAM = f"https://stream.{status.REALM}.signalfx.com/v2/signalflow/execute"
SERVICE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")  # what goes into the SignalFlow program, quoted
PERCENTILES = ("p50", "p90", "p99")


def configured():
    return DEMO or bool(status.TOKEN)


def _resource_attrs(value):
    return dict(kv.split("=", 1) for kv in (value or "").split(",") if "=" in kv)


def service(metadata, template):
    """The workload's APM service: {"service", "environment", "source"}, or None if it isn't instrumented. First match:
    the slo.sre-dashboard/service annotation, OTEL_SERVICE_NAME or service.name in OTEL_RESOURCE_ATTRIBUTES on a
    container, an OpenTelemetry operator inject-* annotation (the service is then named after the workload)."""
    ann = {**((template.get("metadata") or {}).get("annotations") or {}), **(metadata.get("annotations") or {})}
    name = env = src = None
    for c in (template.get("spec") or {}).get("containers", []):
        e = {v["name"]: v.get("value") for v in c.get("env") or [] if "value" in v}
        attrs = _resource_attrs(e.get("OTEL_RESOURCE_ATTRIBUTES"))
        name = name or e.get("OTEL_SERVICE_NAME") or attrs.get("service.name")
        env = env or attrs.get("deployment.environment.name") or attrs.get("deployment.environment")
    if name:
        src = "OTEL_SERVICE_NAME"
    if ann.get(PREFIX + "service"):
        name, src = ann[PREFIX + "service"], "annotation"
    if not name and any(k.startswith("instrumentation.opentelemetry.io/inject-") and v not in ("false", "")
                        for k, v in ann.items()):
        name, src = metadata.get("name"), "OpenTelemetry operator"
    if not name:
        return None
    return {"service": name, "environment": ann.get(PREFIX + "environment") or env, "source": src}


def _percent(v):
    try:
        t = float(str(v).strip().rstrip("%"))
    except ValueError:
        raise ValueError("a target is a percentage, like 99.9") from None
    if not 50 <= t < 100:
        raise ValueError("a target is a percentage from 50 to under 100 (100% leaves no error budget)")
    return t


def threshold(v):
    """'p99 300ms', '300ms', '0.3s', 'p90 1s' -> ("p99", 300.0)"""
    m = re.fullmatch(r"\s*(?:(p50|p90|p99)\s+)?(\d+(?:\.\d+)?)\s*(ms|s)\s*", str(v))
    if not m:
        raise ValueError("a latency threshold looks like 'p99 300ms' (p50, p90 or p99; ms or s)")
    ms = float(m[2]) * (1000 if m[3] == "s" else 1)
    if ms <= 0:
        raise ValueError("a latency threshold is above 0")
    return m[1] or "p99", ms


def targets(annotations):
    """The workload's targets, from its annotations, else the defaults. A bad annotation falls back to the default
    and says why (errors), so a typo shows up on the page instead of silently changing the SLO."""
    ann, out, errors = annotations or {}, {}, []
    for key in (*KINDS, "latency-threshold"):
        own = ann.get(PREFIX + key)
        parse = threshold if key == "latency-threshold" else _percent
        try:
            value, default = (parse(own), False) if own is not None else (parse(DEFAULTS[key]), True)
        except ValueError as e:
            errors.append(f"{PREFIX}{key}: {own!r}: {e}")
            value, default = parse(DEFAULTS[key]), True
        out[key] = {"value": value, "default": default}
    out["errors"] = errors
    return out


def _budget(good, total, target, unit, minutes_per_point=1.0, window_minutes=None):
    """One SLI over one window: the SLI, and the error budget: the bad events the target allows, how many happened,
    and the share of the budget left (below 0 when it's overspent). Requests: the target's share of the requests.
    Minutes: the target's share of the whole window, not just the minutes with traffic."""
    if not total:
        return {"sli": None, "total": 0, "unit": unit}
    scale = minutes_per_point if unit == "minutes" else 1.0
    bad = (total - good) * scale
    allowed = (1 - target / 100) * (window_minutes if unit == "minutes" else total)
    return {"sli": good / total, "total": total * scale, "bad": bad, "allowed": allowed,
            "left": allowed - bad, "budget_left": 1 - bad / allowed, "unit": unit}


def evaluate(counts, tg):
    """counts: {window: {"requests", "errors", "minutes", "down", "slow", "resolution_ms"}} -> per SLO and window."""
    out = {}
    for w, c in counts.items():
        mpp, wm = (c.get("resolution_ms") or 60000) / 60000, WINDOWS[w] / 60
        out.setdefault("success-rate", {})[w] = _budget(c["requests"] - c["errors"], c["requests"], tg["success-rate"]["value"], "requests")
        out.setdefault("availability", {})[w] = _budget(c["minutes"] - c["down"], c["minutes"], tg["availability"]["value"], "minutes", mpp, wm)
        out.setdefault("latency", {})[w] = _budget(c["minutes"] - c["slow"], c["minutes"], tg["latency"]["value"], "minutes", mpp, wm)
    return out


def state(slos):
    """The worst of the 7d and 28d budgets: breached (spent), at risk (under a quarter left), ok, or no data."""
    lefts = [s[w]["budget_left"] for s in slos.values() for w in ("7d", "28d") if s.get(w, {}).get("sli") is not None]
    if not lefts:
        return "no-data"
    worst = min(lefts)
    return "breached" if worst < 0 else "at-risk" if worst < 0.25 else "ok"


def program(svc, env, pct):
    """The SignalFlow program: per minute, requests, failed requests, and the latency percentile (ns) of the rest."""
    q = json.dumps  # a JSON string is a valid SignalFlow string literal; names are also checked against SERVICE
    f = f"filter('sf_service', {q(svc)})" + (f" and filter('sf_environment', {q(env)})" if env else "")
    # ponytail: APM's histogram MetricSets (service.request), Splunk's default now; orgs still on the older
    # service.request.count / duration.ns.pXX metrics find nothing. Add those if one turns up.
    return "\n".join([f"f = {f}",
                      "histogram('service.request', filter=f).count().publish('req')",
                      "histogram('service.request', filter=f and filter('sf_error', 'true')).count().publish('err')",
                      f"histogram('service.request', filter=f and filter('sf_error', 'false')).percentile({pct[1:]}).publish('lat')"])


def _events(resp):
    """Server-sent events -> (event, data dict)."""
    ev, data = None, []
    for raw in resp:
        line = raw.decode("utf-8").rstrip("\n").rstrip("\r")
        if not line:
            if data:
                yield ev, json.loads("\n".join(data))
            ev, data = None, []
        elif line.startswith("event:"):
            ev = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
    if data:
        yield ev, json.loads("\n".join(data))


def signalflow(svc, env, pct, start_ms, stop_ms):
    """Per-minute series from start to stop, yielded as they stream in: (minute_ms, {"req", "err", "lat"}), so a
    28-day read never holds its 40,000 minutes at once. A plain range keeps 1-minute resolution even over 28 days;
    rolling windows in SignalFlow (over='28d') would make Splunk coarsen the job."""
    qs = f"?start={start_ms}&stop={stop_ms}&resolution=60000&immediate=true"
    req = urllib.request.Request(STREAM + qs, data=program(svc, env, pct).encode(), method="POST",
                                 headers={"X-SF-Token": status.TOKEN, "Content-Type": "text/plain"})
    labels, t, point = {}, None, {}
    with urllib.request.urlopen(req, timeout=120) as r:
        for ev, d in _events(r):
            if ev == "metadata":
                labels[d["tsId"]] = d.get("properties", {}).get("sf_streamLabel")
            elif ev == "data":
                if d["logicalTimestampMs"] != t:  # timestamps arrive in order; the last one is complete
                    if point:
                        yield t, point
                    t, point = d["logicalTimestampMs"], {}
                for p in d.get("data", []):
                    if p.get("value") is not None and labels.get(p["tsId"]):
                        point[labels[p["tsId"]]] = p["value"]
            elif ev == "message" and d.get("message", {}).get("messageCode") == "JOB_RUNNING_RESOLUTION":
                if d["message"].get("contents", {}).get("resolutionMs", 60000) != 60000:
                    raise RuntimeError("Splunk didn't give 1-minute data")
            elif ev == "error":
                raise RuntimeError(f"SignalFlow: {json.dumps(d)[:300]}")
    if point:
        yield t, point


MINUTE, HOUR = 60_000, 3_600_000
LAG = 2 * MINUTE  # APM metrics land a minute or two late: the newest minutes would be incomplete
_reads = threading.BoundedSemaphore(4)  # Splunk jobs at once: a cold start reads 28 days per service
_series = {}  # (svc, env, pct, ms) -> {"hours": {hour_ms: [req, err, minutes, down, slow]}, "minutes": {...}, "upto": ms}


def _minute(p, ms):
    """One minute's point -> [requests, errors, had traffic, down, slow]."""
    req, err, lat = p.get("req") or 0, p.get("err") or 0, p.get("lat")
    if req <= 0:
        return [0, 0, 0, 0, 0]
    return [req, err, 1, int(err / req >= DOWN_ERROR_RATE), int(lat is not None and lat > ms * 1e6)]


def refresh(svc, env, pct, ms, now_ms=None):
    """Fetch what's new and fold it into hourly totals; keep per-minute detail for the last two hours (the 1h window).
    The first call reads 28 days; later ones re-read from the start of the previous hour, so late data counts."""
    key = (svc, env, pct, ms)
    now = (now_ms or int(time.time() * 1000)) // MINUTE * MINUTE - LAG
    st = _series.get(key) or {"hours": {}, "minutes": {}, "upto": None}
    start = now - WINDOWS["28d"] * 1000 if st["upto"] is None else st["upto"] // HOUR * HOUR - HOUR
    hours = {}  # the hours from start on, rebuilt from the points read; st changes only once the read succeeds
    minutes = {t: m for t, m in st["minutes"].items() if t < start}
    with _reads:
        for t, p in signalflow(svc, env, pct, start, now):
            if t >= now:  # Splunk includes a point at stop; the range is [start, stop)
                continue
            m = _minute(p, ms)
            if t >= now - 2 * HOUR:
                minutes[t] = m
            hour = hours.setdefault(t // HOUR * HOUR, [0, 0, 0, 0, 0])
            for i, v in enumerate(m):
                hour[i] += v
    keep = now - WINDOWS["28d"] * 1000 - HOUR
    st["hours"] = {h: v for h, v in st["hours"].items() if keep <= h < start // HOUR * HOUR} | hours
    st["minutes"] = {t: m for t, m in minutes.items() if t >= now - 2 * HOUR}
    st["upto"] = now
    _series[key] = st
    return windows(st, now)


def windows(st, now):
    """Hourly and recent per-minute totals -> per window: requests, errors, minutes with traffic, down, slow."""
    def total(rows):
        t = [sum(col) for col in zip(*rows)] or [0, 0, 0, 0, 0]
        return dict(zip(("requests", "errors", "minutes", "down", "slow"), t)) | {"resolution_ms": MINUTE}
    out = {"1h": total([m for t, m in st["minutes"].items() if t >= now - HOUR])}
    for w in ("7d", "28d"):  # rolling by the hour
        out[w] = total([v for h, v in st["hours"].items() if h > now - WINDOWS[w] * 1000 - HOUR])
    return out


def counts(svc, env, pct, ms):
    if DEMO:
        return demo.apm(svc, env, pct, ms)
    return cached(("slo", svc, env, pct, ms), CACHE_SECONDS, lambda: refresh(svc, env, pct, ms))


def for_workload(w):
    """The workload's SLOs: its service, targets, and per SLO and window the SLI and budget. None if not instrumented."""
    apm = w.get("apm")
    if not apm:
        return None
    tg = targets(w.get("annotations"))
    out = {"service": apm, "targets": {k: v for k, v in tg.items() if k != "errors"}, "errors": tg["errors"],
           "windows": list(WINDOWS), "down_error_rate": DOWN_ERROR_RATE}
    if not configured():
        return {**out, "state": "no-data", "error": "Set SPLUNK_REALM and SPLUNK_API_TOKEN to read APM."}
    if not SERVICE.fullmatch(apm["service"]) or (apm["environment"] and not SERVICE.fullmatch(apm["environment"])):
        return {**out, "state": "no-data", "error": "The APM service or environment name has characters SLOs don't support."}
    pct, ms = tg["latency-threshold"]["value"]
    try:
        c = counts(apm["service"], apm["environment"], pct, ms)
    except Exception as e:  # one service's failure shouldn't hide the rest
        return {**out, "state": "no-data", "error": f"Splunk: {type(e).__name__}: {e}"[:300]}
    slos = evaluate(c, tg)
    if not c["28d"]["requests"]:
        return {**out, "slos": slos, "state": "no-data", "error": f"No APM data for {apm['service']} in the last 28 days."}
    return {**out, "slos": slos, "state": state(slos)}
