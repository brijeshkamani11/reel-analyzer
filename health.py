"""Failure awareness: classify errors, remember what broke, and say how to fix it."""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from config import CFG, CONFIG_PATH, STATE_PATH, log


@dataclass
class Failure:
    kind: str  # auth | rate_limited | bot_check | unavailable | extractor_broken | network | too_long | bad_url | unknown
    message: str  # what happened, in plain words
    fix: str  # what the user (or Claude via a tool) can do about it
    retryable: bool  # worth retrying automatically / later
    why: str = ""  # the likely cause, in plain words


WHY = {
    "bad_url": "Only web links (http/https) can be opened.",
    "too_long": "Very long videos take too long to process within a chat, so there is a length limit.",
    "bot_check": "YouTube sometimes suspects automated downloads from a home connection and asks for "
                 "a human check, usually after many requests in a short time.",
    "rate_limited": "Too many requests were made in a short time, so the site is temporarily refusing more.",
    "auth": "Instagram only serves reels to signed-in sessions. The saved session was rejected: it has "
            "expired, you logged out in the browser, or Instagram asked that account to re-verify.",
    "unavailable": "The post is private, deleted, age/region-restricted, or the link is incomplete.",
    "extractor_broken": "Instagram/YouTube changed their website, and the downloader (yt-dlp) doesn't "
                        "understand the new version yet. This happens every few weeks; updates fix it.",
    "network": "The PC couldn't reach the site: its internet dropped, Wi-Fi is weak, or the site was slow.",
    "unknown": "Something unexpected went wrong that isn't one of the known problems.",
    "blocked": "For safety the server only opens links on the public internet, so a shared link can't "
               "reach devices on your home or cloud network.",
    "no_video_found": "The page didn't contain a video that can be fetched without logging in: it may be "
                      "loaded by a player that needs sign-in, or the page has no video.",
    "drm": "The publisher encrypts the video (DRM), as streaming services do; decrypting it is not supported.",
    "live": "A stream that is still live has no end, so it can't be downloaded as a complete file yet.",
    "too_big": "The file is bigger than the configured download limit (download_max_gb).",
    "forbidden": "The website answered '403 Forbidden': it blocks this kind of request (bot protection, "
                 "login or region restriction).",
}


_RULES: list[tuple[str, str, str, bool]] = [
    # (regex on the error text, kind, fix, retryable)
    (r"not a web link", "bad_url",
     "Share a normal web link starting with http:// or https://.", False),
    (r"private/local address|too many redirects", "blocked",
     "Use a public web link (not a local/private network address).", False),
    (r"\bdrm\b|skd://|unable to open key file|widevine|playready", "drm",
     "It can't be downloaded with this tool; use the publisher's own app or offline feature.", False),
    (r"is live|live event|premieres in|this live", "live",
     "Wait until the stream ends, then use the replay link.", True),
    (r"larger than max-filesize|max_filesize|file is larger", "too_big",
     "Pick a lower quality, or raise download_max_gb in config.json.", False),
    (r"video is .* long; the limit", "too_long",
     "Use a shorter video, or raise max_duration_seconds in config.json.", False),
    (r"sign in to confirm you.?re not a bot|confirm you are not a robot", "bot_check",
     "YouTube is asking for a bot check from this connection. Wait 10-30 minutes and try again; "
     "if it keeps happening, export YouTube cookies the same way as the Instagram ones.", True),
    (r"\b429\b|too many requests|rate.?limit|please wait a few minutes", "rate_limited",
     "The site is rate-limiting this account/connection. Wait 10-15 minutes, then try again.", True),
    (r"login required|empty media response|cookies|not logged in|\b401\b|checkpoint_required"
     r"|use --cookies|requested content is not available.*log", "auth",
     "Instagram wants a valid signed-in session. Re-export instagram_cookies.txt from your browser "
     "(Get cookies.txt LOCALLY extension on instagram.com) into %USERPROFILE%\\.reel-analyzer\\ "
     "and call maintenance(action='restart_server').", False),
    (r"private|has been removed|no longer available|video unavailable|this video is unavailable"
     r"|\b404\b|does not exist|deleted", "unavailable",
     "The video is private, deleted or region-blocked; it can't be downloaded.", False),
    (r"http error 400|bad request", "unavailable",
     "The link looks wrong or the post was deleted. Copy it again (Share → Copy link) and retry; "
     "if every Instagram link gives this, call status() — cookies or yt-dlp may need attention.", False),
    (r"http error 403|\b403\b.*forbidden|forbidden", "forbidden",
     "The site refused the download. Open the link in a browser: if it needs a login, region or age "
     "check it can't be fetched; otherwise try again later (some sites block bursts of requests).", True),
    (r"unsupported url|unable to extract|nsig|signature solving|no video formats|"
     r"unable to download (?:json|webpage)|extractorerror|requested format is not available", "extractor_broken",
     "The site probably changed and yt-dlp needs an update: call maintenance(action='update_ytdlp').", True),
    (r"timed? ?out|connection (?:reset|aborted|refused)|temporary failure|getaddrinfo|"
     r"network is unreachable|remote end closed|ssl", "network",
     "Network problem between the PC and the site. Check the PC's internet and try again.", True),
]


def classify(exc: BaseException | str) -> Failure:
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "").strip()
    low = text.lower()
    for pattern, kind, fix, retry in _RULES:
        if re.search(pattern, low):
            return Failure(kind, text[:600], fix, retry, WHY.get(kind, ""))
    return Failure("unknown", text[:600],
                   "Try again once. If it repeats, call diagnose() to check every part of the "
                   "connector, or look at %USERPROFILE%\\.reel-analyzer\\server.log.", True, WHY["unknown"])


def remember_ok_url(url: str) -> None:
    """Remember a link that worked, per site, so diagnose() can re-test a known-good link."""
    site = "instagram" if "instagram.com" in url else "youtube"
    with _lock:
        _state.setdefault("last_ok_url", {})[site] = url


# ---------------------------------------------------------------- persistent health record

_lock = threading.Lock()


def _load() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"stages": {}, "events": []}


_state = _load()


def record(stage: str, ok: bool, detail: str = "", fix: str = "") -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with _lock:
        st = _state["stages"].setdefault(stage, {})
        if ok:
            st["last_ok"] = now
        else:
            st["last_error"] = now
            st["last_error_detail"] = detail[:400]
            st["last_error_fix"] = fix
        if not ok or detail:
            _state["events"] = (_state["events"] + [
                {"time": now, "stage": stage, "ok": ok, "detail": detail[:300], "fix": fix}
            ])[-40:]
        try:
            STATE_PATH.write_text(json.dumps(_state, indent=1, ensure_ascii=False), encoding="utf-8")
        except Exception as e:  # health tracking must never break the tool
            log.warning("could not save health state: %s", e)


def snapshot() -> dict:
    with _lock:
        return json.loads(json.dumps(_state))


# ---------------------------------------------------------------- proactive checks

def cookie_status() -> dict:
    """Is the Instagram session present, and when does it expire?"""
    path = CFG.get("cookies_file")
    if not path:
        if CFG.get("cookies_browser"):
            return {"ok": True, "source": f"browser:{CFG['cookies_browser']}"}
        return {"ok": False, "not_configured": True,
                "problem": "Instagram sign-in isn't set up (no cookies_file); Instagram Reels will fail, YouTube is fine."}
    p = Path(path)
    if not p.exists():
        return {"ok": False, "problem": f"Cookies file not found: {p}"}
    session_exp = None
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        cols = line.split("\t")
        if len(cols) >= 7 and "instagram.com" in cols[0] and cols[5] == "sessionid":
            try:
                session_exp = int(cols[4])
            except ValueError:
                pass
    age_days = (time.time() - p.stat().st_mtime) / 86400
    info = {"file": str(p), "exported_days_ago": round(age_days, 1)}
    if session_exp is None:
        return info | {"ok": False, "problem": "No Instagram sessionid cookie in the file: re-export while signed in."}
    days_left = (session_exp - time.time()) / 86400 if session_exp else None
    if days_left is not None:
        info["session_expires_in_days"] = round(days_left, 1)
        if days_left <= 0:
            return info | {"ok": False, "problem": "Instagram session cookie has expired: re-export cookies."}
        if days_left < 3:
            info["warning"] = f"Instagram session cookie expires in {days_left:.1f} days: re-export soon."
    return info | {"ok": True}


def ytdlp_status() -> dict:
    import yt_dlp

    v = yt_dlp.version.__version__
    out = {"version": v}
    try:
        y, m, d = (int(x) for x in v.split(".")[:3])
        age = (date.today() - date(y, m, d)).days
        out["age_days"] = age
        if age > 45:
            out["warning"] = (f"yt-dlp is {age} days old; sites change often. "
                              "Call maintenance(action='update_ytdlp').")
    except Exception:
        pass
    return out


def proactive_warnings(url: str = "") -> list[str]:
    """Things the user should act on. Missing Instagram sign-in only matters for Instagram links."""
    warns = []
    c = cookie_status()
    relevant = "instagram.com" in url or not url or not c.get("not_configured")
    if not c.get("ok") and relevant:
        warns.append(f"Instagram: {c.get('problem')}")
    elif c.get("warning"):
        warns.append(c["warning"])
    y = ytdlp_status()
    if y.get("warning"):
        warns.append(y["warning"])
    return warns


def config_path() -> str:
    return str(CONFIG_PATH)
