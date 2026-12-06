"""Image vulnerabilities from Trivy Operator's VulnerabilityReports (aquasecurity.github.io/v1alpha1), one report
per workload container, plus remediation steps ranked by how many findings each one clears."""
import os
import re

from dashboard.kube import cached, items

CACHE_SECONDS = int(os.environ.get("VULN_CACHE_SECONDS", "120"))
SEVERITIES = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"]
WEIGHT = {"CRITICAL": 100, "HIGH": 10, "MEDIUM": 1, "LOW": 0.1, "UNKNOWN": 0}
UPGRADE_CMD = {"alpine": "apk upgrade --no-cache", "debian": "apt-get update && apt-get upgrade -y",
               "ubuntu": "apt-get update && apt-get upgrade -y", "redhat": "dnf upgrade -y", "amazon": "dnf upgrade -y",
               "centos": "yum update -y", "rocky": "dnf upgrade -y", "wolfi": "apk upgrade --no-cache"}


def workload_of(labels):
    """Trivy labels -> (namespace, kind, name). Reports on a ReplicaSet belong to its Deployment."""
    kind, name = labels.get("trivy-operator.resource.kind"), labels.get("trivy-operator.resource.name", "")
    if kind == "ReplicaSet":
        kind, name = "Deployment", name.rsplit("-", 1)[0]
    return labels.get("trivy-operator.resource.namespace"), kind, name


OS_PURLS = ("pkg:deb/", "pkg:apk/", "pkg:rpm/", "pkg:alpm/")
PURL_KIND = {"golang": "Go modules", "pypi": "Python packages", "npm": "npm packages", "maven": "Java packages",
             "gem": "Ruby gems", "cargo": "Rust crates", "nuget": ".NET packages", "composer": "PHP packages"}


def is_os_pkg(v):
    """Older Trivy Operator reports set `class`; newer ones only carry the package URL."""
    if v.get("class"):
        return v["class"] == "os-pkgs"
    return (v.get("packagePURL") or "").startswith(OS_PURLS)


def pkg_where(v):
    if v.get("target") or v.get("pkgPath"):
        return v.get("target") or v.get("pkgPath")
    purl = v.get("packagePURL") or ""
    return PURL_KIND.get(purl[4:].split("/", 1)[0], "") if purl.startswith("pkg:") else ""


def fix_for(installed, fixed):
    """Trivy lists one fix per release branch ("2.2.10, 2.3.7, 2.4.2"): take the smallest one above what's installed."""
    cands = sorted({f.strip() for f in fixed.split(",") if f.strip()}, key=_version_key)
    return next((c for c in cands if _version_key(c) > _version_key(installed)), cands[-1])


def counts(vs):
    c = {s: 0 for s in SEVERITIES}
    for v in vs:
        c[v.get("severity", "UNKNOWN")] = c.get(v.get("severity", "UNKNOWN"), 0) + 1
    return c


def remediation(report, vs):
    """-> ordered steps [{title, detail, fixes: {severity: n}, command?}], biggest impact first."""
    steps = []
    os_info = report.get("os") or {}
    family = (os_info.get("family") or "").lower()
    image = image_ref(report)
    if os_info.get("eosl"):
        steps.append({"title": f"Move off {family} {os_info.get('name', '')}: it's end of life",
                      "detail": "No more security fixes will ship for this base. Pick a supported release, or a "
                                "minimal base (distroless, Chainguard/Wolfi) to shrink the attack surface.",
                      "fixes": counts(vs), "priority": 0})
    os_fixable = [v for v in vs if is_os_pkg(v) and v.get("fixedVersion")]
    if os_fixable:
        steps.append({"title": f"Rebuild {image} on a patched {family or 'base'} image",
                      "detail": f"{len(os_fixable)} findings in OS packages already have fixes. Bump the base image tag, "
                                "or upgrade packages in the Dockerfile, then let CI rebuild and Argo roll it out.",
                      "command": UPGRADE_CMD.get(family), "fixes": counts(os_fixable), "priority": 1})
    by_pkg = {}
    for v in vs:
        if not is_os_pkg(v) and v.get("fixedVersion"):
            by_pkg.setdefault((v.get("resource"), pkg_where(v)), []).append(v)
    for (pkg, target), pvs in by_pkg.items():
        fixed = max((fix_for(v.get("installedVersion", ""), v["fixedVersion"]) for v in pvs), key=_version_key)
        where = f" in {target}" if target else ""
        steps.append({"title": f"Upgrade {pkg} {pvs[0].get('installedVersion', '')} to {fixed}{where}",
                      "detail": "Fixes " + ", ".join(sorted({v['vulnerabilityID'] for v in pvs})[:4])
                                + (" and more" if len(pvs) > 4 else "") + ".",
                      "fixes": counts(pvs), "priority": 2})
    unfixed = [v for v in vs if not v.get("fixedVersion") and v.get("severity") in ("CRITICAL", "HIGH")]
    if unfixed:
        steps.append({"title": f"{len(unfixed)} critical/high findings have no fix yet",
                      "detail": "Check whether the vulnerable code is reachable. If not, record a VEX statement so "
                                "Trivy stops flagging it; if it is, mitigate (network policy, drop capabilities, "
                                "read-only root FS) or switch to a base without the package. Re-check when upstream ships a fix.",
                      "fixes": {s: 0 for s in SEVERITIES}, "priority": 3})
    score = lambda s: -sum(WEIGHT[k] * n for k, n in s["fixes"].items())
    return sorted(steps, key=lambda s: (s["priority"] if s["priority"] in (0, 3) else 1, score(s)))


def _version_key(v):
    return [int(p) if p.isdigit() else -1 for p in re.split(r"[.\-+~:]", v.lstrip("v"))]


def image_ref(report):
    a = report.get("artifact") or {}
    server = (report.get("registry") or {}).get("server", "")
    return "/".join(p for p in (server if server not in ("index.docker.io", "docker.io") else "", a.get("repository")) if p) \
        + (f":{a['tag']}" if a.get("tag") else "")


def parse(report_obj):
    labels = report_obj["metadata"].get("labels") or {}
    report = report_obj.get("report") or {}
    vs = report.get("vulnerabilities") or []
    ns, kind, name = workload_of(labels)
    return {
        "namespace": ns, "kind": kind, "name": name,
        "container": labels.get("trivy-operator.container.name"),
        "image": image_ref(report),
        "os": " ".join(p for p in ((report.get("os") or {}).get("family"), (report.get("os") or {}).get("name")) if p),
        "scanned": (report.get("updateTimestamp") or report_obj["metadata"].get("creationTimestamp")),
        "counts": counts(vs),
        "fixable": sum(bool(v.get("fixedVersion")) for v in vs),
        "vulnerabilities": sorted(
            [{k: v.get(k) for k in ("vulnerabilityID", "severity", "resource", "installedVersion", "fixedVersion",
                                    "title", "primaryLink", "score")} | {"class": "os-pkgs" if is_os_pkg(v) else "lang-pkgs", "target": pkg_where(v)}
             for v in vs],
            key=lambda v: (SEVERITIES.index(v["severity"] or "UNKNOWN"), -(v["score"] or 0))),
        "remediation": remediation(report, vs),
    }


def reports(cluster):
    """-> {(namespace, kind, name): [container report]}"""
    def fetch():
        out = {}
        for r in items(cluster, "/apis/aquasecurity.github.io/v1alpha1/vulnerabilityreports"):
            p = parse(r)
            out.setdefault((p["namespace"], p["kind"], p["name"]), []).append(p)
        return out
    return cached(("vulns", cluster), CACHE_SECONDS, fetch)


def risk(cs):
    return sum(WEIGHT[k] * n for k, n in cs.items())


def summary(container_reports):
    total = {s: sum(r["counts"][s] for r in container_reports) for s in SEVERITIES}
    return {"counts": total, "risk": risk(total), "fixable": sum(r["fixable"] for r in container_reports),
            "scanned": bool(container_reports)}
