"""Instagram posts: single photos and carousels (photos + videos mixed).

yt-dlp only understands Instagram *videos*; on a photo post or a photo carousel it fails with "No video
formats found". This module reads the post the way Instagram's own web app does (the media info API, with
the user's Instagram sign-in), then saves every slide in original quality. Video slides are transcribed and
sampled into frames with the same engine as videos.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from pathlib import Path

import health
from config import CACHE_DIR, CFG, FFMPEG, log

APP_ID = "936619743392459"  # Instagram's public web-app id (sent by instagram.com itself)
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
POST_RE = re.compile(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?p/([A-Za-z0-9_-]{5,})", re.I)
TYPES = {1: "photo", 2: "video", 8: "carousel"}
_kinds: dict[str, int] = {}  # shortcode -> media_type, so repeat calls don't ask Instagram again
_recent: dict[str, tuple[float, dict]] = {}  # shortcode -> (time, post) just read; file URLs stay valid for hours
_lock = threading.Lock()


class PostError(Exception):
    def __init__(self, failure: health.Failure):
        super().__init__(failure.message)
        self.failure = failure


def shortcode(url: str) -> str | None:
    """Shortcode of an Instagram /p/ post link (reels and /tv/ are always videos: yt-dlp handles them)."""
    m = POST_RE.search(url or "")
    return m.group(1) if m else None


def media_id(sc: str) -> int:
    n = 0
    for ch in sc[:11]:
        n = n * 64 + ALPHABET.index(ch)
    return n


def _cookies() -> dict:
    """The user's Instagram sign-in, from cookies_file or the browser (same source as video downloads)."""
    import media

    return media.site_cookies("instagram.com")


def _get(url: str, headers: dict | None = None, cookies: dict | None = None, timeout: int = 30):
    from curl_cffi import requests as cr  # browser impersonation: plain clients get blocked

    return cr.get(url, headers=headers or {}, cookies=cookies or {}, impersonate="chrome", timeout=timeout)


def _fail(status: int, text: str, signed_in: bool) -> health.Failure:
    low = text.lower()
    if status in (401, 403) or "login_required" in low or "checkpoint" in low:
        if not signed_in:
            return health.Failure("auth", "Instagram needs a signed-in account to show this post's photos.",
                                  "Set up Instagram sign-in (cookies_file in config.json; see README → Instagram "
                                  "sign-in).", False, "Instagram hides post data from visitors who aren't signed in.")
        return health.Failure("auth", "Instagram refused the saved sign-in for this post.",
                              "Export fresh Instagram cookies (README → Instagram sign-in), then try again.", False,
                              "The cookies expired, Instagram logged the session out, or it wants a security check.")
    if status == 404 or "media not found" in low or "not available" in low:
        return health.Failure("unavailable", "This Instagram post doesn't exist anymore or isn't visible to the "
                              "signed-in account.", "Check the link opens in the Instagram app. Private "
                              "accounts' posts need the server's account to follow them.", False,
                              "Deleted, archived, or from a private account.")
    if status == 429 or "please wait" in low:
        return health.Failure("rate_limited", "Instagram asked to slow down.", "Wait 10-15 minutes and try again.",
                              True, "Too many requests from this connection in a short time.")
    return health.Failure("unknown", f"Instagram answered HTTP {status} for this post.",
                          "Try again in a minute; if it repeats, run diagnose.", True, text[:160])


def _best(cands: list[dict]) -> dict:
    return max(cands or [{}], key=lambda c: (c.get("width") or 0) * (c.get("height") or 0))


def _slide(m: dict, n: int, total: int) -> dict:
    img = _best((m.get("image_versions2") or {}).get("candidates") or [])
    vids = m.get("video_versions") or []
    is_video = bool(vids) or m.get("media_type") == 2
    v = _best(vids) if vids else {}
    return {"n": n, "total": total, "kind": "video" if is_video else "photo",
            "url": v.get("url") if is_video else img.get("url"), "image_url": img.get("url"),
            "width": v.get("width") or img.get("width"), "height": v.get("height") or img.get("height"),
            "duration": float(m.get("video_duration") or 0), "alt": (m.get("accessibility_caption") or "").strip(),
            "tagged": [t["user"]["username"] for t in ((m.get("usertags") or {}).get("in") or []) if t.get("user")]}


def fetch(url: str) -> dict:
    """Read a post: owner, caption, counts and every slide with its original-quality URL."""
    sc = shortcode(url)
    if not sc:
        raise ValueError("not an Instagram /p/ post link")
    ck = _cookies()
    headers = {"X-IG-App-ID": APP_ID, "X-CSRFToken": ck.get("csrftoken", ""), "X-Requested-With": "XMLHttpRequest",
               "Referer": f"https://www.instagram.com/p/{sc}/"}
    try:
        r = _get(f"https://www.instagram.com/api/v1/media/{media_id(sc)}/info/", headers, ck)
    except Exception as e:
        raise PostError(health.classify(e))
    if r.status_code != 200 or not r.text.lstrip().startswith("{"):
        f = _fail(r.status_code, r.text[:400], bool(ck.get("sessionid")))
        health.record("instagram_post", False, f.message, f.fix)
        raise PostError(f)
    try:
        it = r.json()["items"][0]
    except Exception:
        raise PostError(_fail(404, "media not found", bool(ck.get("sessionid"))))
    health.record("instagram_post", True)
    items = it.get("carousel_media") or [it]
    user = it.get("user") or {}
    post = {
        "shortcode": sc, "url": f"https://www.instagram.com/p/{sc}/", "media_type": it.get("media_type"),
        "type": TYPES.get(it.get("media_type"), "post"), "user": user.get("username") or "",
        "full_name": user.get("full_name") or "", "caption": ((it.get("caption") or {}).get("text") or "").strip(),
        "taken_at": it.get("taken_at") or 0, "likes": it.get("like_count"), "comments": it.get("comment_count"),
        "location": (it.get("location") or {}).get("name") or "",
        "slides": [_slide(m, i, len(items)) for i, m in enumerate(items, 1)],
    }
    with _lock:
        _kinds[sc] = post["media_type"]
    return post


def needs_post_reader(url: str) -> bool:
    """True for photo posts and carousels. A single-video /p/ post goes through the normal video path.
    If Instagram can't be asked (no sign-in, error), returns False so the video path gives its own answer."""
    sc = shortcode(url)
    if not sc:
        return False
    if sc in _kinds:
        return _kinds[sc] != 2
    if (CACHE_DIR / f"ig_{sc}" / "post.json").exists():
        return True
    try:
        post = fetch(url)
        with _lock:
            _kinds[sc] = post["media_type"]
            _recent[sc] = (time.time(), post)  # analyze() reuses it: one Instagram request, not two
        return post["media_type"] != 2
    except Exception as e:
        log.info("post reader check failed for %s: %s", sc, e)
        return False


def summary(post: dict) -> str:
    kinds = [s["kind"] for s in post["slides"]]
    if len(kinds) == 1:
        return f"single {kinds[0]}"
    parts = [f"{kinds.count(k)} {k}{'s' if kinds.count(k) > 1 else ''}" for k in ("photo", "video") if k in kinds]
    return f"carousel of {len(kinds)} slides ({', '.join(parts)})"


def parse_slides(spec: str, total: int) -> list[int]:
    """'' / 'all' → every slide; '2' → [2]; '1,3' or '2-4' → those slides."""
    spec = (spec or "").strip().lower()
    if spec in ("", "all", "0"):
        return list(range(1, total + 1))
    out: list[int] = []
    for part in spec.replace(" ", "").split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            out += list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    bad = [n for n in out if not 1 <= n <= total]
    if bad or not out:
        raise ValueError(f"slides must be between 1 and {total} (e.g. '2', '1,3' or '2-4')")
    return sorted(set(out))


def _download(url: str, dest: Path) -> Path:
    import urllib.parse

    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not (host.endswith(".cdninstagram.com") or host.endswith(".fbcdn.net")):
        raise PostError(health.Failure("blocked", f"Unexpected file host {host} in the post data.",
                                       "Report it with feedback(kind='bug').", False))
    r = _get(url, {"Referer": "https://www.instagram.com/"}, timeout=120)
    if r.status_code != 200 or not r.content:
        raise PostError(_fail(r.status_code, r.text[:200] if r.status_code != 200 else "empty file", True))
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(r.content)
    tmp.replace(dest)
    return dest


def _ext(slide: dict) -> str:
    if slide["kind"] == "video":
        return ".mp4"
    path = (slide["url"] or "").split("?")[0].lower()
    return ".webp" if path.endswith(".webp") else ".png" if path.endswith(".png") else ".jpg"


def save_slides(post: dict, outdir: Path, which: list[int], name: str) -> list[Path]:
    """Download the chosen slides in original quality: '<name> [slide 2 of 5].jpg'."""
    outdir.mkdir(parents=True, exist_ok=True)
    out = []
    for s in post["slides"]:
        if s["n"] not in which or not s["url"]:
            continue
        tag = f" [slide {s['n']} of {s['total']}]" if s["total"] > 1 else f" [{post['shortcode']}]"
        dest = outdir / f"{name}{tag}{_ext(s)}"
        out.append(dest if dest.exists() and dest.stat().st_size else _download(s["url"], dest))
    return out


def for_claude(src: Path, dest: Path, side: int = 1280) -> Path:
    """A JPEG small enough to send to Claude (Instagram originals are up to 2048 px, often webp/heic)."""
    if dest.exists():
        return dest
    subprocess.run([FFMPEG, "-nostdin", "-y", "-loglevel", "error", "-i", str(src), "-frames:v", "1",
                    "-vf", f"scale='min({side},iw)':-2", "-q:v", "3", str(dest)],
                   capture_output=True, stdin=subprocess.DEVNULL, timeout=60, check=True)
    return dest


FILLER = {"thank you", "thanks", "thank you very much", "thanks for watching", "thank you for watching", "you",
          "bye", "music", "applause", "subscribe", "please subscribe", ""}


def is_filler(text: str) -> bool:
    """Phrases speech models produce on music or silence ('Thank you.', '[Music]', '♪')."""
    return re.sub(r"[^a-z ]", "", text.lower().replace("♪", "")).strip() in FILLER


def analyze(url: str, progress=lambda s: None) -> dict:
    """Fetch the post, save every slide to the cache, transcribe video slides and pick frames from them.
    Result is cached in CACHE_DIR/ig_<code>/post.json and reused by follow-ups."""
    import media

    sc = shortcode(url)
    d = CACHE_DIR / f"ig_{sc}"
    cached = d / "post.json"
    if cached.exists():
        (d / ".last_used").touch()
        return json.loads(cached.read_text(encoding="utf-8"))
    progress("reading the post")
    t, post = _recent.pop(sc, (0.0, None))
    if not post or time.time() - t > 600:
        post = fetch(url)
    d.mkdir(parents=True, exist_ok=True)
    progress(f"saving {len(post['slides'])} slide(s)")
    files = save_slides(post, d, [s["n"] for s in post["slides"]], "slide")
    by_n = {s["n"]: f for s, f in zip([s for s in post["slides"] if s["url"]], files)}
    notes: list[str] = []
    for s in post["slides"]:
        f = by_n.get(s["n"])
        if not f:
            s["error"] = "Instagram gave no file for this slide"
            continue
        s["file"] = f.name
        if s["kind"] == "photo":
            s["view"] = [for_claude(f, d / f"view_{s['n']}.jpg").name]
            continue
        progress(f"slide {s['n']}: transcribing the video")
        dur = media.probe_duration(f) or s["duration"] or 1.0
        s["duration"] = dur
        n = 3 if dur <= 15 else 5 if dur <= 45 else 6
        pts = [{"start": dur * i / n, "t": dur * (i + 0.5) / n, "kind": "fill"} for i in range(n)]
        sub = d / f"v{s['n']}"
        sub.mkdir(exist_ok=True)
        shots = media.stills(f, pts, sub, 1024)
        s["frames"] = [{"t": x["t"], "jpg": str(Path(x["jpg"]).relative_to(d))} for x in shots]
        try:
            segs, lang, engine = media.transcribe(f, dur, notes)
            if segs and all(is_filler(x[2]) for x in segs):
                segs = []  # music/ambience: whisper invents "Thank you." on clips without speech
            s["speech"], s["lang"] = [list(x) for x in segs], lang
            s["engine"] = engine
        except Exception as e:  # visuals still useful without speech
            s["speech"], s["speech_error"] = [], str(getattr(e, "failure", e))[:200]
    post["notes"] = notes
    post["created"] = time.time()
    cached.write_text(json.dumps(post, ensure_ascii=False, indent=1), encoding="utf-8")
    (d / ".last_used").touch()
    return post


def cached(url: str) -> dict | None:
    sc = shortcode(url)
    p = CACHE_DIR / f"ig_{sc}" / "post.json" if sc else None
    if p and p.exists():
        (p.parent / ".last_used").touch()
        return json.loads(p.read_text(encoding="utf-8"))
    return None


def transcript_text(post: dict) -> str:
    from config import fmt_ts

    lines = [f"Caption by @{post['user']}:", post["caption"] or "(no caption)"]
    for s in post["slides"]:
        if s["kind"] == "video":
            said = s.get("speech") or []
            lines += ["", f"Slide {s['n']} (video, {fmt_ts(s.get('duration') or 0)}):"]
            lines += [f"[{fmt_ts(a)}] {t}" for a, b, t in said] or ["(no speech)"]
    return "\n".join(lines)
