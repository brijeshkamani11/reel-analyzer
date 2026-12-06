"""User feedback, reviews and problem reports, stored on the server with a status workflow.

Every report keeps the user's own words next to Claude's cleaned-up version, plus automatic context
(version, OS, engine, recent errors) so it can be acted on later. Statuses change over time and each
change is kept in the report's history.
"""

from __future__ import annotations

import json
import platform
import re
import threading
import time
import urllib.parse
from pathlib import Path

from config import CFG, HOME

PATH = HOME / "feedback.json"
REPO = "https://github.com/brijeshkamani11/reel-analyzer"

KINDS = {
    "bug": "something broke or gave a wrong result",
    "feature": "a new ability the user wants",
    "improvement": "make something that works better (faster, clearer, easier)",
    "review": "an opinion or rating of the connector",
    "question": "something unclear in how it works",
}
STATUSES = {
    "pending": "received, not looked at yet",
    "in_review": "being looked at",
    "acknowledged": "confirmed as real/valid, not scheduled yet",
    "planned": "will be done",
    "done": "fixed or built",
    "not_possible": "can't be done (limits of a site, the law, or the hardware)",
    "ignored": "won't be acted on",
    "duplicate": "same as another report",
}
ALIASES = {"review": "in_review", "reviewing": "in_review", "ack": "acknowledged", "fixed": "done",
           "resolved": "done", "closed": "done", "wontfix": "ignored", "won't fix": "ignored",
           "impossible": "not_possible", "not possible": "not_possible", "in review": "in_review"}
OPEN = ("pending", "in_review", "acknowledged", "planned")
SEVERITIES = ("low", "normal", "high", "blocker")
_lock = threading.Lock()


def version() -> str:
    try:  # regex, not tomllib: Python 3.10 has no tomllib
        text = (Path(__file__).parent / "pyproject.toml").read_text(encoding="utf-8-sig")
        return re.search(r'(?m)^version\s*=\s*"([^"]+)"', text).group(1)
    except Exception:
        return "?"


def redact(text: str) -> str:
    """Remove secrets and personal paths before anything is stored or exported."""
    text = str(text or "")
    tok = str(CFG.get("token") or "")
    if len(tok) >= 8:
        text = text.replace(tok, "<token>")
    home = str(Path.home())
    text = re.sub(re.escape(home), "~", text, flags=re.I)
    text = re.sub(r"(/dl/)[A-Za-z0-9_-]{8,}", r"\1<link>", text)
    return re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._-]{8,}", r"\1<token>", text)


def normalize_status(s: str) -> str:
    s = (s or "").strip().lower().replace("-", "_")
    s = ALIASES.get(s, ALIASES.get(s.replace("_", " "), s))
    if s not in STATUSES:
        raise ValueError(f"status must be one of: {', '.join(STATUSES)}")
    return s


def _load() -> list[dict]:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save(items: list[dict]) -> None:
    PATH.write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")


def auto_context(url: str = "") -> dict:
    """What a maintainer needs to reproduce: version, platform, engine and the latest errors."""
    import health
    import media

    snap = health.snapshot()
    errs = [e for e in snap.get("events", []) if not e.get("ok")][-3:]
    return {
        "version": version(),
        "os": f"{platform.system()} {platform.release()} {platform.machine()}",
        "python": platform.python_version(),
        "engine": "gpu" if media.gpu_available() else "cpu",
        "recent_errors": [redact(f"{e['time']} {e['stage']}: {e['detail'][:200]}") for e in errs],
        "site": urllib.parse.urlparse(url).hostname or "" if url else "",
    }


def missing(kind: str, f: dict) -> list[str]:
    """Questions Claude should ask the user before submitting, so the report is actionable."""
    q = []
    if len((f.get("summary") or "").split()) < 6:
        q.append("a clear one- or two-sentence description in plain words")
    if kind == "bug":
        if not f.get("expected"):
            q.append("what the user expected to happen")
        if not f.get("actual"):
            q.append("what actually happened (the error or wrong result)")
        if not (f.get("steps") or f.get("url") or f.get("tool")):
            q.append("what they were doing: the link, the request, or the steps")
    if kind in ("feature", "improvement") and not f.get("expected"):
        q.append("what they want it to do / how it should work, and why it matters to them")
    if kind == "review" and not f.get("rating"):
        q.append("a rating from 1 to 5 (optional, but useful)")
    return q


def similar(title: str, summary: str) -> list[dict]:
    words = lambda s: {w for w in re.findall(r"[a-z0-9]{4,}", s.lower())}
    mine = words(title + " " + summary)
    out = []
    for it in _load():
        if it["status"] not in OPEN or not mine:
            continue
        theirs = words(it["title"] + " " + it["summary"])
        if theirs and len(mine & theirs) / len(mine | theirs) >= 0.35:
            out.append(it)
    return out


def add(kind: str, title: str, summary: str, user_words: str = "", expected: str = "", actual: str = "",
        steps: str = "", url: str = "", file_id: str = "", tool: str = "", severity: str = "normal",
        rating: int = 0) -> dict:
    now = time.time()
    item = {
        "kind": kind, "title": redact(title.strip())[:120], "summary": redact(summary.strip()),
        "user_words": redact(user_words.strip()), "expected": redact(expected.strip()),
        "actual": redact(actual.strip()), "steps": redact(steps.strip()), "url": url.strip(),
        "file_id": file_id.strip(), "tool": tool.strip(), "severity": severity,
        "rating": int(rating or 0), "status": "pending", "created": now, "updated": now,
        "history": [{"time": now, "status": "pending", "note": "submitted"}],
        "context": auto_context(url),
    }
    with _lock:
        items = _load()
        n = max([int(i["id"].split("-")[1]) for i in items] or [0]) + 1
        item["id"] = f"FB-{n:04d}"
        items.append(item)
        _save(items)
    return item


def get(fid: str) -> dict | None:
    fid = fid.strip().upper()
    if fid.isdigit():
        fid = f"FB-{int(fid):04d}"
    return next((i for i in _load() if i["id"] == fid), None)


def list_items(status: str = "", kind: str = "") -> list[dict]:
    items = _load()
    if status == "open":
        items = [i for i in items if i["status"] in OPEN]
    elif status:
        st = normalize_status(status)
        items = [i for i in items if i["status"] == st]
    if kind:
        items = [i for i in items if i["kind"] == kind]
    return sorted(items, key=lambda i: i["updated"], reverse=True)


def update(fid: str, status: str = "", note: str = "", duplicate_of: str = "") -> dict:
    st = normalize_status(status) if status else ""
    with _lock:
        items = _load()
        target = get(fid)
        if not target:
            raise KeyError(fid)
        for it in items:
            if it["id"] == target["id"]:
                now = time.time()
                if st:
                    it["status"] = st
                if duplicate_of:
                    it["duplicate_of"] = duplicate_of.upper()
                it["updated"] = now
                it["history"].append({"time": now, "status": it["status"], "note": redact(note)})
                target = it
        _save(items)
    return target


def counts() -> dict:
    out: dict[str, int] = {}
    for i in _load():
        out[i["status"]] = out.get(i["status"], 0) + 1
    return out


def when(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def render(it: dict, full: bool = False) -> str:
    head = (f"{it['id']} · {it['kind']} · {it['status']} ({STATUSES[it['status']]}) · {it['severity']} · "
            f"{it['title']}")
    if not full:
        return head + f" · updated {when(it['updated'])}"
    lines = [head, f"Summary: {it['summary']}"]
    for k, label in (("user_words", "User's own words"), ("expected", "Expected / wanted"),
                     ("actual", "What happened"), ("steps", "Steps / request"), ("url", "Link"),
                     ("file_id", "File"), ("tool", "Tool")):
        if it.get(k):
            lines.append(f"{label}: {it[k]}")
    if it.get("rating"):
        lines.append(f"Rating: {'★' * it['rating']}{'☆' * (5 - it['rating'])}")
    if it.get("duplicate_of"):
        lines.append(f"Duplicate of: {it['duplicate_of']}")
    c = it.get("context", {})
    lines.append(f"Context: v{c.get('version')} · {c.get('os')} · {c.get('engine')} engine"
                 + (f" · site {c['site']}" if c.get("site") else ""))
    for e in c.get("recent_errors", []):
        lines.append(f"  recent error: {e}")
    lines.append("History:")
    lines += [f"  {when(h['time'])} → {h['status']}" + (f": {h['note']}" if h.get("note") else "")
              for h in it["history"]]
    return "\n".join(lines)


def issue_link(it: dict) -> str:
    """Pre-filled GitHub issue for the project's maintainers. Opened by the user; nothing is sent automatically."""
    label = {"bug": "bug", "feature": "enhancement", "improvement": "enhancement"}.get(it["kind"], "")
    body = render(it, full=True).split("\nHistory:")[0]
    body = (body.replace(f"{it['id']} · ", "", 1)[:5000]
            + "\n\n_Reported through the connector's feedback tool._")
    q = {"title": f"[{it['kind']}] {it['title']}", "body": body}
    if label:
        q["labels"] = label
    return f"{REPO}/issues/new?" + urllib.parse.urlencode(q)
