"""Find the video(s) behind any public link and describe every available format.

Order of attempts:
  1. resolve short links / redirects (urlsafe.resolve: every hop must be a public address)
  2. yt-dlp's site extractors (YouTube, Instagram, Facebook, Vimeo, X, TikTok, ... 1800+) and its
     generic extractor (HTML5 <video>, embedded players, HLS .m3u8, DASH .mpd, direct files)
  3. if that fails: our own page scan for <video>/<source>, og:video, iframes, JSON-LD, and
     .m3u8/.mpd/.mp4/... URLs inside scripts; each candidate is tried with yt-dlp again
  4. retry 2-3 with browser impersonation for sites that block plain downloaders
"""

from __future__ import annotations

import json
import re
import urllib.request
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import yt_dlp

import health
import media
import urlsafe
from config import fmt_ts, log

MEDIA_EXT = r"m3u8|mpd|mp4|m4v|webm|mov|mkv|ts|flv|ogv|m4a|mp3"
_MEDIA_URL = re.compile(rf"""https?:(?:\\?/){{2}}[^\s"'<>()\\]+?\.(?:{MEDIA_EXT})(?:\?[^\s"'<>()\\]*)?""", re.I)
MAX_ENTRIES = 50
MAX_CANDIDATES = 12


class _Scanner(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found: list[tuple[str, str]] = []  # (url, where)
        self._ld: list[str] = []
        self._in_ld = False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag in ("video", "audio", "source") and a.get("src"):
            self.found.append((a["src"], f"<{tag}>"))
        if tag == "video" and a.get("data-src"):
            self.found.append((a["data-src"], "<video data-src>"))
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream",
                       "twitter:player") and a.get("content"):
                self.found.append((a["content"], f"<meta {key}>"))
        if tag == "iframe" and a.get("src"):
            self.found.append((a["src"], "<iframe> embedded player"))
        if tag == "script" and "ld+json" in a.get("type", ""):
            self._in_ld = True

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_ld = False

    def handle_data(self, data):
        if self._in_ld:
            self._ld.append(data)

    def ld_urls(self) -> list[str]:
        out = []
        for block in self._ld:
            try:
                data = json.loads(block)
            except Exception:
                continue
            stack = [data]
            while stack:
                x = stack.pop()
                if isinstance(x, dict):
                    for k in ("contentUrl", "embedUrl"):
                        if isinstance(x.get(k), str):
                            out.append(x[k])
                    stack.extend(x.values())
                elif isinstance(x, list):
                    stack.extend(x)
        return out


def scan_html(html: str, base: str) -> list[tuple[str, str]]:
    """All likely video URLs in a page, absolute, de-duplicated, best guesses first."""
    sc = _Scanner()
    try:
        sc.feed(html)
    except Exception:
        pass
    found = list(sc.found) + [(u, "JSON-LD") for u in sc.ld_urls()]
    # JSON inside scripts escapes slashes ("https:\/\/cdn...\/index.m3u8"): undo that first
    for m in _MEDIA_URL.finditer(html.replace("\\/", "/").replace("\\u002F", "/")):
        found.append((m.group(0), "link inside page/script"))
    seen, out = set(), []
    for u, where in found:
        u = urljoin(base, unescape(u.strip()))
        if u.startswith("//"):
            u = "https:" + u
        if urlparse(u).scheme in ("http", "https") and u not in seen and not u.startswith(base + "#"):
            seen.add(u)
            out.append((u, where))
    rank = {"m3u8": 0, "mpd": 0, "mp4": 1}
    out.sort(key=lambda x: rank.get(urlparse(x[0]).path.rsplit(".", 1)[-1].lower(), 2))
    return out[:MAX_CANDIDATES]


def _fetch_html(url: str) -> str:
    urlsafe.check_public(url)
    req = urllib.request.Request(url, headers={"User-Agent": urlsafe.UA, "Accept": "text/html,*/*"})
    with urllib.request.urlopen(req, timeout=20) as r:
        if "html" not in r.headers.get("Content-Type", "html"):
            return ""
        return r.read(3_000_000).decode("utf-8", "replace")


def _extract(url: str, impersonate: bool, base: dict | None = None) -> dict:
    opts = (base or media.ydl_opts(True)) | {"extract_flat": "in_playlist", "playlistend": MAX_ENTRIES}
    if impersonate:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        opts["impersonate"] = ImpersonateTarget()  # any available browser fingerprint
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.sanitize_info(ydl.extract_info(url, download=False))


def extract_any(url: str, attempts: list[str]) -> tuple[dict, str]:
    """yt-dlp extraction with redirect resolution, page-scan fallback and impersonation.
    Returns (info, url_that_worked). Raises media.StageError with a classified failure."""
    if media.is_fast_path(url):  # Instagram/YouTube: no redirect probing (saves a request + rate limit)
        final, chain = url.strip(), [url.strip()]
    else:
        try:
            final, chain = urlsafe.resolve(url)
        except urlsafe.UnsafeURL as e:
            raise media.StageError("input", health.Failure("blocked", str(e),
                                   "Use a public web link (not a local/private network address).", False,
                                   health.WHY.get("blocked", ""))) from None
    if len(chain) > 1:
        attempts.append(f"Followed {len(chain) - 1} redirect(s): {' → '.join(c[:70] for c in chain)}")
    last = None
    # 1) normal read, with media.robust's network retry and without-cookies retry
    try:
        info = media.robust(lambda o: _extract(final, False, o), [], "Reading the video page", attempts)
        attempts.append(f"yt-dlp read the page: extractor {info.get('extractor_key') or info.get('extractor')}")
        return info, final
    except media.StageError as e:
        last = e.failure
    # 2) browser impersonation, for sites that block plain downloaders
    if last.kind not in ("auth", "unavailable", "rate_limited", "bot_check", "drm", "live", "too_long"):
        try:
            info = _extract(final, True)
            attempts.append(f"yt-dlp read the page (browser impersonation): "
                            f"extractor {info.get('extractor_key') or info.get('extractor')}")
            return info, final
        except Exception as e:
            last = health.classify(e)
            attempts.append(f"yt-dlp + impersonation: {last.kind}: {last.message[:120]}")
    if media.is_fast_path(url) or last.kind in ("auth", "unavailable", "rate_limited", "bot_check"):
        raise media.StageError("download", last, attempts)
    # Our own page scan for videos yt-dlp didn't see
    try:
        html = _fetch_html(final)
    except Exception as e:
        html = ""
        attempts.append(f"Page scan: couldn't fetch the page ({health.classify(e).kind})")
    cands = scan_html(html, final) if html else []
    if html:
        attempts.append(f"Page scan: {len(cands)} possible video link(s) found")
    for cand, where in cands:
        try:
            urlsafe.check_public(cand)
            info = _extract(cand, False)
            attempts.append(f"Video found via {where}: {cand[:90]}")
            info.setdefault("webpage_url", cand)
            info["_found_on_page"] = final
            return info, cand
        except Exception as e:
            attempts.append(f"Candidate {where} failed ({health.classify(e).kind}): {cand[:80]}")
    if last and last.kind not in ("extractor_broken", "unknown"):
        raise media.StageError("discover", last, attempts)
    raise media.StageError("discover", health.Failure(
        "no_video_found", f"No downloadable video was found at {final[:150]}",
        "Open the page in a browser and make sure the video plays without logging in; if it needs "
        "a login, it can't be downloaded. If it plays, copy the video's own link (right-click the "
        "video → Copy video address) or report the site in an issue.", False,
        health.WHY.get("no_video_found", "")), attempts)


def unique_entries(info: dict) -> list[dict]:
    """Playlist/page entries, with repeated references to the same file removed."""
    out, seen = [], set()
    for e in info.get("entries") or []:
        k = e and (e.get("url") or e.get("webpage_url") or e.get("id"))
        if e and k not in seen:
            seen.add(k)
            out.append(e)
    return out


def single_video(info: dict, attempts: list[str], notes: list[str], item: int = 1) -> dict:
    """If the link is a page/playlist, fetch the full info of one video (default the first)."""
    entries = unique_entries(info)
    if not entries:
        return info
    if len(entries) > 1:
        notes.append(f"This link has {len(entries)} videos; used #{item}. Use find_videos to list them.")
    e = entries[min(max(item, 1), len(entries)) - 1]
    sub, used = extract_any(e.get("url") or e.get("webpage_url"), attempts)
    sub.setdefault("webpage_url", used)
    return sub


# ---------------------------------------------------------------- describing formats

_DRM_HINT = ("/drm/", "skd://", ",cbcs", "/cenc/", "widevine", "playready", "fairplay")


def is_drm(info: dict) -> bool:
    """True if the publisher encrypts the video. yt-dlp doesn't always flag it (e.g. some Vimeo HLS
    streams), so also look for DRM markers in the stream URLs."""
    if info.get("has_drm"):
        return True
    for f in info.get("formats") or []:
        if f.get("has_drm"):
            return True
        urls = f"{f.get('url') or ''} {f.get('manifest_url') or ''}".lower()
        if any(h in urls for h in _DRM_HINT):
            return True
    return False

def _size(f: dict) -> int | None:
    return f.get("filesize") or f.get("filesize_approx")


def _mb(n) -> str:
    return f"{n / 1e6:.0f} MB" if n else "size ?"


def summarize_formats(info: dict) -> dict:
    fmts = info.get("formats") or ([info] if info.get("url") else [])
    video, audio, combined = {}, [], []
    for f in fmts:
        vc, ac = f.get("vcodec") or "none", f.get("acodec") or "none"
        proto = f.get("protocol") or "https"
        if vc != "none" and f.get("height"):
            key = f["height"]
            best = video.get(key)
            if not best or (f.get("tbr") or 0) > (best.get("tbr") or 0):
                video[key] = f
            if ac != "none":
                combined.append(f)
        elif vc == "none" and ac != "none":
            audio.append(f)
        elif vc == "none" and ac == "none" and proto.startswith(("m3u8", "http")) and not f.get("height"):
            combined.append(f)  # unknown stream (often HLS master): treat as combined
    lines = []
    for h in sorted(video, reverse=True):
        f = video[h]
        lines.append(f"{h}p{int(f['fps']) if f.get('fps') else ''} {f.get('ext')} "
                     f"{(f.get('vcodec') or '?').split('.')[0]} "
                     f"{'+audio' if (f.get('acodec') or 'none') != 'none' else 'video-only'} "
                     f"[{f.get('protocol', 'https')}] {_mb(_size(f))} (id {f.get('format_id')})")
    alines = []
    for f in sorted(audio, key=lambda x: x.get("abr") or 0, reverse=True)[:6]:
        alines.append(f"{f.get('ext')} {(f.get('acodec') or '?').split('.')[0]} {int(f.get('abr') or 0)}kbps"
                      f"{' ' + f['language'] if f.get('language') else ''} {_mb(_size(f))} (id {f.get('format_id')})")
    return {
        "qualities": sorted(video, reverse=True),
        "video_lines": lines,
        "audio_lines": alines,
        "needs_merge": bool(video) and bool(audio) and not any(
            (f.get("acodec") or "none") != "none" for f in video.values()),
        "protocols": sorted({(f.get("protocol") or "https").split("+")[0] for f in fmts}),
        "subtitles": sorted((info.get("subtitles") or {}).keys())[:20],
        "auto_captions": len(info.get("automatic_captions") or {}),
    }


def describe(info: dict, url_used: str) -> str:
    """Human-readable report of everything found at the link."""
    lines = []
    entries = [e for e in (info.get("entries") or []) if e]
    if info.get("_type") == "playlist" or entries:
        uniq, seen = [], set()
        for e in entries:  # pages often reference the same file twice (e.g. two <source> tags)
            k = e.get("url") or e.get("webpage_url") or e.get("id")
            if k not in seen:
                seen.add(k)
                uniq.append(e)
        if len(uniq) < len(entries):
            lines.append(f"({len(entries) - len(uniq)} duplicate reference(s) to the same file hidden)")
        entries = uniq
        lines.append(f"Playlist / page with {len(entries)} video(s): \"{info.get('title') or ''}\"")
        for i, e in enumerate(entries[:MAX_ENTRIES], 1):
            lines.append(f"  {i}. {e.get('title') or e.get('id')} ({fmt_ts(e.get('duration') or 0)}) "
                         f"{e.get('url') or e.get('webpage_url') or ''}")
        lines.append("Use download_video with item=<number> to pick one (or item=0 for all, up to 50).")
        return "\n".join(lines)
    s = summarize_formats(info)
    lines += [
        f"Title: {info.get('title') or '-'}",
        f"Site/extractor: {info.get('extractor_key') or info.get('extractor') or '-'}",
        f"Duration: {fmt_ts(info.get('duration') or 0)}" + ("  · LIVE STREAM" if info.get("is_live") else ""),
        f"Link used: {url_used}" + (f"  (found on {info['_found_on_page']})" if info.get("_found_on_page") else ""),
        f"Delivery: {', '.join(s['protocols'])}"
        + ("  (HLS/DASH: downloaded in chunks and joined)" if any(p.startswith(("m3u8", "http_dash", "dash"))
                                                                for p in s["protocols"]) else ""),
    ]
    if is_drm(info):
        lines.append("🔒 DRM-protected: the publisher encrypts this video, so it can't be downloaded "
                     "(analysis/download will be refused).")
    lines.append("")
    lines.append(f"Video qualities: {', '.join(f'{q}p' for q in s['qualities']) or 'single stream'}")
    lines += [f"  - {l}" for l in s["video_lines"][:12]]
    if s["audio_lines"]:
        lines.append("Audio tracks:")
        lines += [f"  - {l}" for l in s["audio_lines"]]
    if s["needs_merge"]:
        lines.append("Note: video and audio come as separate streams; they'll be merged in sync automatically.")
    if s["subtitles"] or s["auto_captions"]:
        auto = f" (+{s['auto_captions']} auto-caption languages)" if s["auto_captions"] else ""
        lines.append(f"Subtitles: {', '.join(s['subtitles']) or 'none'}{auto}")
    lines += ["", "Download options: quality (best/2160p/1440p/1080p/720p/480p/360p/worst), "
              "container (mp4/mkv/webm), mode (video+audio / video_only / audio_only), "
              "audio_format (mp3/m4a/opus/wav), subtitles, start/end clip, or an exact format_id."]
    return "\n".join(lines)
