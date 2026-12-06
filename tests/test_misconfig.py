from dashboard import kube, misconfig
from dashboard.app import app


def labels(kind, name, ns="shop", container=None):
    d = {"trivy-operator.resource.kind": kind, "trivy-operator.resource.name": name, "trivy-operator.resource.namespace": ns}
    if container:
        d["trivy-operator.container.name"] = container
    return d


def test_parse_audit_keeps_failed_checks_worst_first():
    a = misconfig.parse_audit({"metadata": {}, "report": {"updateTimestamp": "t", "checks": [
        {"checkID": "KSV011", "severity": "LOW", "title": "CPU not limited", "success": False},
        {"checkID": "KSV020", "severity": "HIGH", "title": "passes", "success": True},
        {"checkID": "KSV017", "severity": "HIGH", "title": "Privileged", "success": False, "remediation": "Set privileged false",
         "messages": ["Container 'x' should..."]},
        {"checkID": "KSV999", "title": "no severity", "success": False}]}})
    assert [c["id"] for c in a["checks"]] == ["KSV017", "KSV011", "KSV999"]
    assert a["counts"]["HIGH"] == 1 and a["counts"]["LOW"] == 1 and a["counts"]["UNKNOWN"] == 1
    assert a["checks"][0]["remediation"] == "Set privileged false" and a["checks"][0]["messages"]


def test_audits_map_replicasets_to_deployments(monkeypatch):
    reports = [{"metadata": {"labels": labels("ReplicaSet", "web-7d4b9c")}, "report": {"checks": [{"checkID": "A", "severity": "LOW"}]}},
               {"metadata": {"labels": labels("CronJob", "export")}, "report": {"checks": []}}]
    monkeypatch.setattr(misconfig, "items", lambda c, path: reports if path.endswith("configauditreports") else [])
    monkeypatch.setattr(misconfig, "cached", lambda key, ttl, fn: fn())
    got = misconfig.audits("c")
    assert set(got) == {("shop", "Deployment", "web"), ("shop", "CronJob", "export")}
    assert misconfig.summary(got[("shop", "CronJob", "export")])["risk"] == 0
    assert misconfig.summary(None) == {"counts": {s: 0 for s in misconfig.SEVERITIES}, "risk": 0, "scanned": False}


def test_secrets_only_reports_with_findings(monkeypatch):
    reports = [{"metadata": {"labels": labels("ReplicaSet", "pay-5f6d7", container="pay")},
                "report": {"registry": {"server": "ghcr.io"}, "artifact": {"repository": "acme/pay", "tag": "1.2"},
                           "secrets": [{"target": "/app/.env", "ruleID": "aws-access-key-id", "title": "AWS Access Key ID",
                                        "severity": "CRITICAL", "match": "AWS_ACCESS_KEY_ID=****"}]}},
               {"metadata": {"labels": labels("ReplicaSet", "web-7d4b9c")}, "report": {"secrets": []}}]
    monkeypatch.setattr(misconfig, "items", lambda c, path: reports if path.endswith("exposedsecretreports") else [])
    monkeypatch.setattr(misconfig, "cached", lambda key, ttl, fn: fn())
    got = misconfig.secrets("c")
    assert list(got) == [("shop", "Deployment", "pay")]
    s = got[("shop", "Deployment", "pay")][0]
    assert (s["image"], s["container"], s["rule"], s["match"]) == ("ghcr.io/acme/pay:1.2", "pay", "aws-access-key-id", "AWS_ACCESS_KEY_ID=****")


def test_missing_crds_are_empty(monkeypatch):
    monkeypatch.setattr(misconfig, "items", lambda c, path: [])  # kube.get turns a 404 (CRD not installed) into {}
    monkeypatch.setattr(misconfig, "cached", lambda key, ttl, fn: fn())
    assert misconfig.audits("c") == {} and misconfig.secrets("c") == {}


def test_api_security_includes_misconfig_and_secrets():
    d = app.test_client().get("/api/vulns").json
    assert d["misconfig"] and d["misconfig"] == sorted(d["misconfig"], key=lambda r: -r["risk"])
    assert all(r["checks"] for r in d["misconfig"])
    leaks = {(s["cluster"], s["name"]) for s in d["exposed_secrets"]}
    assert ("prod-us-east-1", "payments") in leaks and all(n == "payments" for _, n in leaks)
    privileged = next(r for r in d["misconfig"] if r["name"] == "cilium")
    assert {"KSV017", "KSV023"} <= {c["id"] for c in privileged["checks"]} and privileged["linked"]


def test_api_workload_security_detail():
    w = app.test_client().get("/api/workloads/prod-us-east-1/shop/Deployment/payments").json
    assert w["misconfig"]["checks"] and all(c["remediation"] for c in w["misconfig"]["checks"])
    assert {s["rule"] for s in w["exposed_secrets"]} == {"aws-access-key-id", "aws-secret-access-key"}
    w = app.test_client().get("/api/workloads/prod-us-east-1/shop/Deployment/checkout").json
    assert w["exposed_secrets"] == []
