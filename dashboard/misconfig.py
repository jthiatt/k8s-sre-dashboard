"""Kubernetes misconfigurations (ConfigAuditReports) and secrets baked into images (ExposedSecretReports), both
from Trivy Operator and keyed by workload like the vulnerability reports. A missing CRD just means no findings."""
import os

from dashboard.kube import cached, items
from dashboard.vulns import SEVERITIES, counts, risk, workload_of

CACHE_SECONDS = int(os.environ.get("VULN_CACHE_SECONDS", "120"))
API = "/apis/aquasecurity.github.io/v1alpha1"


def parse_audit(obj):
    report = obj.get("report") or {}
    failed = [{"id": c.get("checkID"), "title": c.get("title"), "severity": c.get("severity", "UNKNOWN"),
               "description": c.get("description", ""), "remediation": c.get("remediation", ""),
               "messages": c.get("messages") or []}
              for c in report.get("checks") or [] if not c.get("success")]  # reports may include passed checks
    failed.sort(key=lambda c: (SEVERITIES.index(c["severity"]) if c["severity"] in SEVERITIES else 9, c["id"] or ""))
    return {"checks": failed, "counts": counts(failed), "scanned": report.get("updateTimestamp")}


def parse_secrets(obj):
    report = obj.get("report") or {}
    a = report.get("artifact") or {}
    image = "/".join(p for p in ((report.get("registry") or {}).get("server"), a.get("repository")) if p) + (f":{a['tag']}" if a.get("tag") else "")
    container = (obj["metadata"].get("labels") or {}).get("trivy-operator.container.name")
    return [{"image": image, "container": container, "target": s.get("target"), "rule": s.get("ruleID"), "title": s.get("title"),
             "severity": s.get("severity", "UNKNOWN"), "match": s.get("match", "")}  # Trivy already masks the value
            for s in report.get("secrets") or []]


def audits(cluster):
    """-> {(namespace, kind, name): {checks, counts, scanned}}"""
    def fetch():
        out = {}
        for r in items(cluster, f"{API}/configauditreports"):
            key = workload_of(r["metadata"].get("labels") or {})
            if key[1] in ("ReplicaSet", None):
                continue
            out[key] = parse_audit(r)
        return out
    return cached(("audits", cluster), CACHE_SECONDS, fetch)


def secrets(cluster):
    """-> {(namespace, kind, name): [exposed secret]}"""
    def fetch():
        out = {}
        for r in items(cluster, f"{API}/exposedsecretreports"):
            found = parse_secrets(r)
            if found:
                out.setdefault(workload_of(r["metadata"].get("labels") or {}), []).extend(found)
        return out
    return cached(("secrets", cluster), CACHE_SECONDS, fetch)


def summary(audit):
    return {"counts": (audit or {}).get("counts") or counts([]), "risk": risk((audit or {}).get("counts") or counts([])),
            "scanned": audit is not None}
