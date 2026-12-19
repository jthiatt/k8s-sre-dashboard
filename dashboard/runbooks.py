"""Runbooks: Markdown files in RUNBOOKS_DIR, one or more directories separated by `:` (the built-in runbooks,
a ConfigMap, a git-sync checkout). A file in a later directory replaces one with the same name in an earlier one.

Optional front matter between `---` lines:
    title: CoreDNS
    services: coredns, kube-dns          # status-page services and workload names this runbook covers
    triggers: CrashLoopBackOff           # pod states that should suggest it
    tags: dns, networking
"""
import os
import re
from pathlib import Path

from markdown_it import MarkdownIt

# no raw HTML: runbooks come from repos and ConfigMaps, and their HTML would run as whoever reads them (#103)
md = MarkdownIt("commonmark", {"html": False}).enable("table")
RUNBOOKS_DIRS = [Path(d) for d in os.environ.get("RUNBOOKS_DIR", str(Path(__file__).resolve().parent.parent / "runbooks")).split(os.pathsep) if d]


def parse(slug, text):
    meta, body = {}, text
    if text.startswith("---\n"):
        head, _, body = text[4:].partition("\n---\n")
        for line in head.splitlines():
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
    lst = lambda k: [x.strip().lower() for x in meta.get(k, "").split(",") if x.strip()]
    title = meta.get("title") or next((l[2:] for l in body.splitlines() if l.startswith("# ")), slug)
    return {"slug": slug, "title": title, "services": lst("services"), "triggers": lst("triggers"),
            "tags": lst("tags"), "body": body}


def load():
    # ponytail: re-read on every call; a few hundred small files is cheap and edits show up without a restart.
    files = {p.stem: p for d in RUNBOOKS_DIRS for p in sorted(d.glob("*.md"))}  # later dirs win
    return [parse(slug, files[slug].read_text()) for slug in sorted(files)]


def search(q=""):
    terms = [t for t in re.split(r"\W+", q.lower()) if t]
    out = []
    for rb in load():
        hay = {"title": rb["title"].lower(), "meta": " ".join(rb["services"] + rb["triggers"] + rb["tags"]),
               "body": rb["body"].lower()}
        score = sum(5 * (t in hay["title"]) + 3 * (t in hay["meta"]) + min(hay["body"].count(t), 5) for t in terms)
        if score or not terms:
            out.append({**summary(rb), "score": score, "snippet": snippet(rb["body"], terms)})
    return sorted(out, key=lambda r: (-r["score"], r["title"].lower()))


def summary(rb):
    return {k: rb[k] for k in ("slug", "title", "services", "triggers", "tags")}


def snippet(body, terms, width=160):
    text = re.sub(r"[#*`>|-]+", " ", body)
    text = re.sub(r"\s+", " ", text).strip()
    i = min((text.lower().find(t) for t in terms if t in text.lower()), default=0)
    start = max(i - width // 3, 0)
    return ("…" if start else "") + text[start:start + width] + ("…" if start + width < len(text) else "")


def get(slug):
    if not re.fullmatch(r"[\w.-]+", slug):
        return None
    path = next((d / f"{slug}.md" for d in reversed(RUNBOOKS_DIRS) if (d / f"{slug}.md").is_file()), None)
    if not path:
        return None
    rb = parse(slug, path.read_text())
    return {**summary(rb), "html": md.render(rb["body"])}


def related(names=(), states=()):
    """Runbooks for these service/workload names or pod states."""
    names = {n.lower() for n in names if n}
    states = {s.lower() for s in states if s}
    return [summary(rb) for rb in load()
            if any(s in n for s in rb["services"] for n in names) or states & set(rb["triggers"])]
