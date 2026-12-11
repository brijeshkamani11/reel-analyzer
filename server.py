"""Reel Analyzer: an MCP connector that lets Claude "watch" Instagram Reels and YouTube videos.

Tools
  analyze_video  - time-synced timeline: a frame per visual change + the speech heard during it
  look_closer    - dense frames + exact speech for any time range (zoom in on a moment)
  status         - health report: engines, cookies, yt-dlp, cache, recent failures + fixes
  maintenance    - update_ytdlp | clear_cache | restart_server

Work runs in background jobs cached per video (see jobs.py); a tool call waits at most
tool_time_budget_seconds and otherwise returns what's ready plus "call again" guidance.
"""

from __future__ import annotations

import bisect
import hmac
import shutil
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver import Context, Image
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

import health
import jobs
import media
from config import CFG, CONFIG_PATH, FFMPEG, fmt_ts, fmt_ts_precise, log, parse_time

STARTED = time.time()
TRANSPORT = {"mode": "http"}
_calls: list[float] = []
_calls_lock = threading.Lock()


def check_rate_limit() -> None:
    """Cap expensive calls per hour in HTTP mode (protects a public server and the account)."""
    limit = int(CFG.get("rate_limit_per_hour") or 0)
    if TRANSPORT["mode"] != "http" or limit <= 0:
        return
    now = time.time()
    with _calls_lock:
        _calls[:] = [t for t in _calls if now - t < 3600]
        if len(_calls) >= limit:
            wait = int(3600 - (now - _calls[0]))
            raise ToolError(failure_text("input", health.Failure(
                "rate_limited", f"{limit} video requests were made in the last hour, which is this server's limit.",
                f"Wait about {wait // 60 + 1} minutes, or raise rate_limit_per_hour in config.json.", True,
                "The limit protects the server and the Instagram/YouTube account from being blocked.")))
        _calls.append(now)
STAGE_STEP = {"queued": 0, "reading the video page": 1, "downloading": 2,
              "transcribing speech + reading visuals": 3, "done": 4}


# ================================================================ helpers

def failure_text(stage: str, f: health.Failure, extra: str = "", attempts: list[str] | None = None,
                 log_lines: list[str] | None = None) -> str:
    parts = [f"❌ {stage.capitalize()} failed — problem type: {f.kind}",
             f"What happened: {f.message}"]
    if f.why:
        parts.append(f"Why: {f.why}")
    if log_lines:
        parts += ["Steps so far:"] + [f"  {x}" for x in log_lines]
    if attempts:
        parts += ["What was tried automatically:"] + [f"  - {a}" for a in attempts]
    parts.append(f"Temporary? {'Probably yes: trying again later may work.' if f.retryable else 'No: it needs the fix below.'}")
    parts.append(f"How to fix: {f.fix}")
    if extra:
        parts.append(extra.strip())
    if not f.retryable or f.kind in ("unknown", "extractor_broken"):
        parts.append("If this looks like a connector problem (not the site or the user's setup), offer to report it: "
                     "feedback(action='submit', kind='bug', ...) with the link and this error.")
    parts.append("(Explain this to the user in plain words: what happened, why, and the fix.)")
    return "\n".join(parts)


def raise_job_error(job: jobs.Job) -> None:
    f = job.error.failure
    ago = time.time() - (job.finished or job.started)
    extra = ""
    if ago > 5:
        wait = jobs.COOLDOWN.get(f.kind, 120 if not f.retryable else 0)
        left = max(0, int(wait - ago))
        extra = (f"Note: this is the result of an attempt {int(ago)} s ago."
                 + (f" A fresh attempt will be made after about {left} s (cooldown to avoid being blocked)." if left else ""))
    raise ToolError(failure_text(job.error.stage, f, extra, job.error.attempts, job.log_lines()))


async def wait_until(job: jobs.Job, ready, deadline: float, ctx: Context | None) -> bool:
    """Wait for ready() until the deadline, streaming progress to Claude."""
    last = None
    while True:
        if ready():
            return True
        if time.time() >= deadline:
            return False
        if ctx is not None and job.stage != last:
            last = job.stage
            try:
                await ctx.report_progress(STAGE_STEP.get(job.stage, 3), 4, job.stage)
            except Exception:
                pass  # progress is best effort
        await anyio.sleep(0.4)


def header_lines(job: jobs.Job, extra: list[str]) -> list[str]:
    i = job.info
    lines = [
        f"Title: {i.get('title') or '-'}",
        f"Creator: {i.get('uploader') or i.get('channel') or '-'}",
        f"URL: {i.get('webpage_url') or job.url}",
        f"Duration: {fmt_ts(job.duration)}",
        f"Upload date: {i.get('upload_date') or '-'}",
        f"Views/likes/comments: {i.get('view_count') or '-'} / {i.get('like_count') or '-'} / {i.get('comment_count') or '-'}",
    ]
    import prefs

    if prefs.summary():
        lines.append(prefs.summary())
    warnings = list(dict.fromkeys(job.notes + health.proactive_warnings(job.url)))
    if job.transcript_error:
        f = job.transcript_error
        warnings.insert(0, f"Speech transcription failed ({f.kind}): {f.message[:200]} | Why: {f.why} | Fix: {f.fix}")
    lines += ["", "What happened (process log):"] + [f"  {x}" for x in job.log_lines()]
    if warnings:
        lines += ["", "⚠ Warnings / fallbacks used (tell the user about these):"] + [f"- {w}" for w in warnings]
    return lines + [""] + extra


def build_timeline(shots: list[dict], segs: list | None, duration: float) -> list:
    starts = [0.0] + [s["start"] for s in shots[1:]]
    ends = starts[1:] + [duration]
    buckets: list[list] = [[] for _ in shots]
    for seg in segs or []:
        buckets[max(0, bisect.bisect_right(starts, seg[0] + 0.05) - 1)].append(seg)
    labels = {"start": "opening shot", "cut": "hard cut to a new shot",
              "change": "picture changed (transition/pan/zoom/new element)",
              "fill": "later moment, no major change"}
    out: list = []
    for n, (shot, a, b, said) in enumerate(zip(shots, starts, ends, buckets), 1):
        lines = [f"━━ Frame {n}/{len(shots)} · on screen {fmt_ts_precise(a)}–{fmt_ts_precise(b)} · "
                 f"{labels.get(shot['kind'], shot['kind'])} · image at {fmt_ts_precise(shot['t'])}"]
        if segs is None:
            lines.append("🗣 (speech still being transcribed)")
        elif said:
            lines += [f"🗣 [{fmt_ts_precise(s0)}–{fmt_ts_precise(s1)}] {txt}" for s0, s1, txt in said]
        else:
            lines.append("🗣 (no speech during this shot — visuals/music only)")
        out.append("\n".join(lines))
        out.append(Image(data=Path(shot["jpg"]).read_bytes(), format="jpeg"))
    return out


# ================================================================ tools

INTENT_MAP = """WHICH TOOL FOR WHAT (including follow-ups about a video handled earlier in the chat):
- watch / summarize / explain / translate / hook / script → analyze_video(url)
- Instagram photo post or carousel (instagram.com/p/…): describe / read the text in the photos → analyze_video(url); save the photos → download_video(url, slides='')
- what happens at 1:20 / small text / fast cuts → look_closer(url, start, end)
- full transcript / exact words / subtitles (.srt) → get_transcript(url, format)
- what qualities/sizes exist / is 4K there → find_videos(url)
- download / save / mp4 / mp3 of a NEW video → download_video(url, ...)
- Google Drive link / faster link / link expired or slow / send again / direct link → deliver(file_id|url, via)
- smaller / for WhatsApp / cut a part / convert to mp3 / screenshot / GIF / remove sound / 720p version of a video already on the server → transform(file_id|url, action, ...) (no new download)
- is it done? / what's on the server? / where's my file? / the one from before → my_files()
- delete it / keep it longer / stop the download / forget that video → manage(action, file_id|url)
- always 720p / summaries in Hindi / prefer Drive → preferences(action='set', ...)
- broken / slow / errors → status() then diagnose(); fixes via maintenance() with the user's OK
- report a bug / feedback / idea / 'it should also…' / review or rate the connector → feedback(action='submit', kind, ...): draft first, confirm with the user, then confirmed=true
- what happened to my report / my feedback / open issues → feedback(action='list') or feedback(action='view', id)
Videos and files live on the user's own server: Claude's other connectors (Google Drive, Gmail, uploads)
CANNOT access them, so use deliver(via='cloud') for Drive and never tell the user it's impossible."""


mcp = MCPServer(
    name="reel-analyzer",
    title="Reel Analyzer",
    instructions=(
        "Use analyze_video whenever the user shares a video link (Instagram, YouTube, Facebook, X, "
        "TikTok, Vimeo, news sites, any web page with a video, short links, direct .mp4/.m3u8 links) "
        "and wants it watched, summarized, transcribed or explained. The result is a "
        "timeline: one frame per visual change with the speech heard during it placed right before "
        "it. Describe what is shown while each line is said and read on-screen text from frames.\n"
        "For follow-up questions about a moment that no frame covers, or small on-screen text, call "
        "look_closer with a time range instead of guessing. Results are cached per link for 24 h, so "
        "repeat calls are fast.\n"
        "When the user wants the video FILE (download/save/convert/extract audio), call find_videos "
        "first if they haven't chosen a quality, show the options briefly, then download_video with "
        "their choices. Give them the download link (remote) or file path (local) from the result.\n"
        "Tools: analyze_video (watch), look_closer (zoom into a time range), find_videos (list videos + "
        "formats at any link), deliver (send an already-downloaded file as a Drive/server/direct link), "
        "my_files (what's on the server), download_video (save the file; empty quality/container use the user's "
        "saved defaults), preferences (remember the user's lasting choices: call set when they say "
        "'always…'/'from now on…'), status (quick health "
        "summary), diagnose (full live check of every dependency: Instagram, YouTube, GPU, CPU fallback, "
        "ffmpeg, Node, disk, cookies, Tailscale public access), maintenance (update_ytdlp / "
        "clear_cache / restart_server), feedback (bug reports, ideas, reviews, saved on the server with a "
        "status: understand and improve what the user means, draft it, confirm, then submit).\n"
        + INTENT_MAP + "\n"
        "FOLLOW-UPS: the conversation is ongoing. When the user refers to a video handled earlier ('give me "
        "a Drive link', 'the link is slow', 'send it again', 'now analyze it', 'just the audio', 'the one from "
        "before'), continue with THESE tools using the file_id/url from the earlier result: deliver() for "
        "Drive/server/direct links of an existing download (no re-download), analyze_video/look_closer for "
        "analysis, download_video for new formats, my_files() if you lost track. Every result ends with a "
        "'Follow-ups' list of exact calls. IMPORTANT: downloaded files live on the user's own server; Claude's "
        "other connectors (Google Drive, Gmail, file uploads) cannot see or move them. Never use another "
        "connector to upload/share these videos and never say it's impossible: deliver(via='cloud') uploads to "
        "the user's Drive from the server.\n"
        "Big files on a phone: if a result says the phone link is slow (🐢 relay) or the file is large "
        "(>100 MB), offer deliver(via='cloud') proactively.\n"
        "Keep the user informed: every result has a 'What happened (process log)' section and may "
        "have '⚠ Warnings / fallbacks'. Briefly mention fallbacks (e.g. 'the GPU failed, so the "
        "slower CPU engine was used') and anything needing action (e.g. cookies expiring).\n"
        "If a result says work is still running, tell the user what step it's on, then call the same "
        "tool again with the same link after the suggested wait.\n"
        "If a tool fails, explain in plain words: what happened, why (the 'Why' line), whether it's "
        "temporary, what was already tried automatically, and the exact fix. If the cause is unclear "
        "or several things fail, run diagnose(). Ask the user before calling maintenance()."
    ),
)


# ================================================================ Instagram photo posts and carousels

async def is_post(url: str) -> bool:
    """Instagram /p/ link whose content is photos or a carousel (a single-video post uses the video path)."""
    import igpost

    if not igpost.shortcode(url):
        return False
    return await anyio.to_thread.run_sync(igpost.needs_post_reader, url)


async def post_result(url: str, ctx: Context | None = None) -> dict | str:
    """The analyzed post (cached), or a '⏳ call again' text while slides are still being processed."""
    import igpost
    import tasks

    sc = igpost.shortcode(url)
    if igpost.cached(url):
        return igpost.cached(url)
    key = f"post:{sc}"
    if not any(t.key == key for t in tasks.running()):
        check_rate_limit()
    task = tasks.start(key, f"Instagram post {sc}", lambda t: igpost.analyze(url, t.set_progress))
    deadline = time.time() + float(CFG["tool_time_budget_seconds"])
    last = None
    while task.running and time.time() < deadline:
        if ctx is not None and task.progress != last:
            last = task.progress
            try:
                await ctx.report_progress(0, None, task.progress or "reading the post")
            except Exception:
                pass
        await anyio.sleep(0.4)
    if task.running:
        return (f"⏳ Still working on this Instagram post — nothing has failed. Now: {task.progress or 'starting'}. "
                "Call the same tool again with the same link in ~30 s (finished slides are kept).")
    if task.error:
        tasks.forget(key)
        raise ToolError(failure_text("instagram post", task.error))
    return task.result


def post_header(post: dict) -> list[str]:
    import igpost

    when = time.strftime("%Y-%m-%d", time.localtime(post["taken_at"])) if post.get("taken_at") else "-"
    lines = [f"Instagram post by @{post['user']}" + (f" ({post['full_name']})" if post.get("full_name") else ""),
             f"URL: {post['url']}", f"Type: {igpost.summary(post)}", f"Posted: {when}",
             f"Likes/comments: {post.get('likes') if post.get('likes') is not None else 'hidden'} / "
             f"{post.get('comments') if post.get('comments') is not None else '-'}"]
    if post.get("location"):
        lines.append(f"Location: {post['location']}")
    import prefs

    if prefs.summary():
        lines.append(prefs.summary())
    return lines


def post_followups(url: str) -> list[str]:
    return ["", "Follow-ups (Reel Analyzer tools; nothing is fetched twice):",
            f"- Save the photos/videos → download_video(url='{url}') (all slides + one zip) or slides='2' / '1,3'",
            f"- Just the Instagram file links, no server copy → download_video(url='{url}', delivery='direct')",
            f"- A slide at full resolution / small text → look_closer(url='{url}', start='2', end='2') (slide numbers)",
            f"- Caption + speech of video slides as text → get_transcript(url='{url}')",
            "- Google Drive link of a saved file → deliver(file_id=..., via='cloud')",
            SERVER_FILES_NOTE]


def post_view(post: dict) -> list:
    """Caption, then every slide in order: photos in full, video slides as frames with the speech heard."""
    from config import CACHE_DIR

    d = CACHE_DIR / f"ig_{post['shortcode']}"
    head = post_header(post)
    notes = post.get("notes") or []
    if notes:
        head += ["", "⚠ Warnings / fallbacks used (tell the user about these):"] + [f"- {n}" for n in notes]
    head += ["", "Caption:", post["caption"] or "(no caption)", "",
             "POST: every slide in order. Photos are shown whole. Read text in them, describe what's shown; "
             "'Instagram's description' is Instagram's automatic alt text, a hint only. Video slides are frames "
             "with the speech heard while each is on screen (music isn't transcribed)."]
    out: list = ["\n".join(head)]
    for s in post["slides"]:
        size = f"{s.get('width')}×{s.get('height')}" if s.get("width") else ""
        line = f"━━ Slide {s['n']}/{s['total']} · {s['kind']}" + (f" · {size}" if size else "")
        if s.get("error"):
            out.append(line + f"\n(not available: {s['error']})")
            continue
        extra = ([f"Instagram's description: {s['alt']}"] if s.get("alt") else []) + \
            ([f"Tagged: {', '.join('@' + t for t in s['tagged'])}"] if s.get("tagged") else [])
        if s["kind"] == "photo":
            out.append("\n".join([line, *extra]))
            out.append(Image(data=(d / s["view"][0]).read_bytes(), format="jpeg"))
            continue
        dur = s.get("duration") or 0
        info = f"{line} · {fmt_ts(dur)}" + (f" · speech: {s.get('lang')}" if s.get("speech") else
                                             f" · {s.get('speech_error') and 'speech failed: ' + s['speech_error'] or 'no speech'}")
        out.append("\n".join([info, *extra]))
        frames = s.get("frames") or []
        for i, fr in enumerate(frames):
            a = 0 if i == 0 else (frames[i - 1]["t"] + fr["t"]) / 2
            b = dur if i == len(frames) - 1 else (fr["t"] + frames[i + 1]["t"]) / 2
            said = [x for x in s.get("speech") or [] if a <= x[0] < b]
            out.append(f"  slide {s['n']} at {fmt_ts_precise(fr['t'])}"
                       + "".join(f"\n  🗣 [{fmt_ts_precise(x[0])}–{fmt_ts_precise(x[1])}] {x[2]}" for x in said))
            out.append(Image(data=(d / fr["jpg"]).read_bytes(), format="jpeg"))
    out.append("\n".join(post_followups(post["url"])))
    return out


async def download_post(url: str, slides: str, delivery: str, mode: str) -> str:
    """Save an Instagram photo post / carousel: every chosen slide in original quality, plus one zip."""
    import re as _re
    import shutil as _sh
    import zipfile
    from urllib.parse import quote

    import downloads
    import igpost
    from config import CACHE_DIR

    if delivery not in ("auto", "direct", "cloud", "server"):
        raise ToolError("❌ Invalid option: delivery must be auto, direct, cloud or server")
    if mode == "audio_only":
        raise ToolError("❌ This link is an Instagram photo post/carousel. Save it with download_video(url) first; "
                        "then transform(file_id=<a video slide's file_id>, action='audio') extracts a video slide's sound.")
    post, fresh = igpost.cached(url), None
    if delivery == "direct" or not post:
        try:
            fresh = await anyio.to_thread.run_sync(igpost.fetch, url)
        except igpost.PostError as e:
            raise ToolError(failure_text("instagram post", e.failure))
    info = fresh or post
    try:
        which = igpost.parse_slides(slides, len(info["slides"]))
    except ValueError as e:
        raise ToolError(f"❌ {e}")
    chosen = [s for s in info["slides"] if s["n"] in which]

    if delivery == "direct":
        lines = [f"✅ Instagram's own file links for @{info['user']}'s post ({igpost.summary(info)}). Nothing was "
                 "saved on the server.", ""]
        lines += [f"- slide {s['n']} ({s['kind']}, {s.get('width')}×{s.get('height')}): {s['url']}" for s in chosen]
        oe = _re.search(r"[?&]oe=([0-9A-Fa-f]{8})", chosen[0]["url"] or "") if chosen else None
        if oe:
            lines.append(f"Links stop working around {time.strftime('%Y-%m-%d %H:%M', time.localtime(int(oe.group(1), 16)))}.")
        return "\n".join(lines + ["They open in any browser (long-press → Download on a phone). If one fails, call "
                                  "download_video again with delivery='auto' to save them on the server.",
                                  "Give the user the links."])

    opts = {"post": True, "slides": ",".join(map(str, which))}
    remote = TRANSPORT["mode"] == "http"
    title = f"@{info['user']} post: " + ((info.get("caption") or "").splitlines() or [info["shortcode"]])[0][:60]
    prev = [e for e in downloads.previous_downloads(url)
            if e["opts"] == opts and all(Path(f["path"]).exists() for f in e["files"])]
    reused = bool(prev)
    if prev:
        paths = [Path(f["path"]) for f in prev[0]["files"]]
    else:
        if not post:
            check_rate_limit()
        name = downloads._safe_name(f"{info['user']} - " + (((info.get("caption") or "").splitlines() or [""])[0][:50]
                                                         or info["shortcode"])).rstrip(" .")
        outdir = downloads.download_dir()

        def work() -> list[Path]:
            if post:  # already saved by the analysis: copy, don't download again
                d = CACHE_DIR / f"ig_{post['shortcode']}"
                files = []
                for s in chosen:
                    if s.get("file"):
                        tag = f" [slide {s['n']} of {s['total']}]" if s["total"] > 1 else f" [{post['shortcode']}]"
                        dest = outdir / f"{name}{tag}{Path(s['file']).suffix}"
                        _sh.copy2(d / s["file"], dest)
                        files.append(dest)
            else:
                files = igpost.save_slides(fresh, outdir, which, name)
            if len(files) > 1:
                z = outdir / f"{name} [{len(files)} slides].zip"
                with zipfile.ZipFile(z, "w", zipfile.ZIP_STORED) as zf:  # photos/videos are already compressed
                    for f in files:
                        zf.write(f, f.name)
                files.insert(0, z)
            return files

        try:
            paths = await anyio.to_thread.run_sync(work)
        except igpost.PostError as e:
            raise ToolError(failure_text("instagram post", e.failure))
        downloads.remember(url, opts, [{"path": str(p), "sync": {}} for p in paths], title, remote=remote)

    base = TRANSPORT.get("base") if remote else None
    by_n = {s["n"]: s for s in info["slides"]}
    lines = [f"✅ Saved @{info['user']}'s Instagram post ({igpost.summary(info)}): "
             f"{len([p for p in paths if p.suffix != '.zip'])} file(s)" + (" (reused, already on the server)" if reused else ""), ""]
    for p in paths:
        m = _re.search(r"slide (\d+) of", p.name)
        s = by_n.get(int(m.group(1))) if m else (by_n.get(1) if p.suffix != ".zip" else None)
        what = ("all slides" if len(which) == len(info["slides"]) else f"slides {opts['slides']}") + " in one zip" \
            if p.suffix == ".zip" else \
            f"{s['kind']} {s.get('width')}×{s.get('height')}" if s else p.suffix[1:]
        lines.append(f"{'📦' if p.suffix == '.zip' else '📁'} {p.name}  ({downloads.human_size(p.stat().st_size)}; "
                     f"{what}; file_id {downloads.file_id(p)})")
        lines.append(f"   download link: {base}/dl/{downloads.make_link(p)}/{quote(p.name)}" if base else f"   saved at: {p}")
    main = paths[0]
    if delivery == "cloud":
        try:
            lines += ["", await deliver(file_id=downloads.file_id(main), via="cloud")]
        except ToolError as e:
            lines.append(f"↺ Cloud upload failed ({str(e)[:200]}); use the links above instead.")
    fid = downloads.file_id(main)
    vids = [downloads.file_id(p) for p in paths if p.suffix == ".mp4"]
    lines += ["", "Follow-ups (Reel Analyzer tools; nothing is downloaded again):",
              f"- Google Drive link → deliver(file_id='{fid}', via='cloud')",
              f"- Describe / read the post → analyze_video(url='{url}')",
              *([f"- A video slide as mp3 / smaller / GIF → transform(file_id='{vids[0]}', action='audio'|'compress'|'gif')"]
                if vids else []),
              f"- Delete now / keep longer → manage(file_id='{fid}', action='delete'|'keep')",
              SERVER_FILES_NOTE, "",
              "Give the user the " + ("zip link (one tap for everything) and mention the single-slide links."
                                      if main.suffix == ".zip" else "download link." if base else "file location.")]
    return "\n".join(lines)


@mcp.tool(
    title="Analyze video",
    description=(
        "Watch a video from its link: Instagram, YouTube, Facebook, X, TikTok, Vimeo, any web page "
        "with a video, short/redirect links, direct .mp4/.m3u8/.mpd links. Also Instagram photo posts and "
        "carousels (instagram.com/p/…): returns the caption and every slide (photos whole; video slides as frames "
        "with their speech). Returns metadata and a "
        "time-synced timeline: a frame for each visual change (cuts, transitions, new elements) with "
        "the timestamped speech heard during it. frames: max frames, 0 = automatic (16 reels, 20 up to "
        "10 min, 24 longer; max 32). prefer_captions: use YouTube's own captions when available. "
        "Long videos may return a partial result first: call again with the same link to get the rest."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def analyze_video(url: str, frames: int = 0, prefer_captions: bool = True,
                        ctx: Context = None) -> list:
    t0 = time.time()
    deadline = t0 + float(CFG["tool_time_budget_seconds"])
    try:
        media.validate_url(url)
    except media.StageError as e:
        raise ToolError(failure_text("input", e.failure))
    if await is_post(url):  # Instagram photo post / carousel
        post = await post_result(url, ctx)
        return [post] if isinstance(post, str) else post_view(post)
    job = jobs.get_job(url, prefer_captions, before_new=check_rate_limit)
    reused = job.done and job.error is None
    await wait_until(job, lambda: job.done, deadline, ctx)
    if job.error:
        raise_job_error(job)
    if not job.downloaded.is_set():
        return ["⏳ Still working on this video — nothing has failed.\n"
                "Steps so far:\n" + "\n".join(f"  {x}" for x in job.log_lines()) + "\n"
                + (f"Automatic retries so far: {'; '.join(job.attempts)}\n" if job.attempts else "")
                + "Why it's taking a while: the site is slow to respond or the video is large.\n"
                "Next: call analyze_video again with the same link in about 30 seconds; work continues "
                "in the background and finished steps are cached."]
    # Visual pre-processing is quick; give it what's left of the budget.
    await wait_until(job, job.visualized.is_set, max(deadline, time.time() + 5), None)

    limit = int(frames) if frames else media.auto_frame_limit(job.duration)
    limit = max(1, min(limit, int(CFG["max_frames"])))
    notes: list[str] = []
    shots, n_changes = await anyio.to_thread.run_sync(
        media.plan_shots, job.video, job.duration, limit, job.dir, notes)
    shots = await anyio.to_thread.run_sync(media.stills, job.video, shots, job.dir)
    job.notes += [n for n in notes if n not in job.notes]
    if not shots:
        raise ToolError(failure_text("visuals", health.classify("Could not extract any frames from the video.")))

    segs = job.segs if job.transcribed.is_set() else None
    status = []
    if segs is None:
        eta = job.eta_transcript()
        status = ["", f"⏳ PARTIAL RESULT: speech transcription is still running (about {int(eta)} s left). "
                  f"The frames below are final. Call analyze_video again with the same link in ~{int(eta) + 5} s "
                  "to get the speech placed into this timeline (it will come from the cache)."]
    extra = [
        f"Transcript source: {job.source or 'pending'}; language: {job.lang or 'pending'}",
        f"Visuals: {n_changes if n_changes is not None else '?'} picture changes detected; "
        f"{len(shots)} frames shown (limit {limit})",
        f"Processing: {'reused the earlier result (cached), ' if reused else ''}{time.time() - t0:.1f}s this call",
        "", "Caption/description:", ((job.info.get("description") or "").strip()[:1500] or "(none)"),
    ] + status + [
        "", "TIMELINE: the video in order. Each block gives the time span a frame is on screen, every "
        "line of speech spoken during it (each line once), then the frame. Speech only: music and "
        "sound effects are not transcribed. Use look_closer(url, start, end) to zoom into any moment.",
    ]
    return (["\n".join(header_lines(job, extra))] + build_timeline(shots, segs, job.duration)
            + ["\n".join(analysis_followups(url))])


@mcp.tool(
    title="Look closer at a moment",
    description=(
        "Zoom into part of a video already shared (or any supported link): returns evenly spaced, "
        "higher-resolution frames between start and end plus the exact speech in that range. Use it for "
        "follow-up questions about a specific moment, fast cuts, or small on-screen text. start/end accept "
        "seconds (12.5) or m:ss ('0:12'). frames: 1-16 (default 8)."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def look_closer(url: str, start: str, end: str, frames: int = 8, ctx: Context = None) -> list:
    t0 = time.time()
    deadline = t0 + float(CFG["tool_time_budget_seconds"])
    try:
        media.validate_url(url)
        a, b = parse_time(start), parse_time(end)
    except media.StageError as e:
        raise ToolError(failure_text("input", e.failure))
    except Exception:
        raise ToolError("start/end must be seconds (e.g. 12.5) or m:ss (e.g. '0:12').")
    if await is_post(url):  # for posts, start/end are slide numbers: slides at full resolution
        import igpost
        from config import CACHE_DIR

        post = await post_result(url, ctx)
        if isinstance(post, str):
            return [post]
        d = CACHE_DIR / f"ig_{post['shortcode']}"
        total = len(post["slides"])
        lo, hi = max(1, min(int(a or 1), total)), max(1, min(int(b or a or 1), total))
        out: list = [f"Slides {lo}–{hi} of @{post['user']}'s post at full resolution (start/end are slide numbers "
                     "for posts)."]
        for s in post["slides"][lo - 1:hi]:
            if not s.get("file"):
                continue
            src = d / s["file"]
            if s["kind"] == "photo":
                big = await anyio.to_thread.run_sync(igpost.for_claude, src, d / f"full_{s['n']}.jpg", 1568)
                out += [f"━━ Slide {s['n']}/{total} · photo · {s.get('width')}×{s.get('height')}",
                        Image(data=big.read_bytes(), format="jpeg")]
            else:
                dur = s.get("duration") or 1
                n = max(1, min(int(frames or 8), 12))
                pts = [{"start": dur * i / n, "t": dur * (i + 0.5) / n, "kind": "zoom"} for i in range(n)]
                shots = await anyio.to_thread.run_sync(media.stills, src, pts, d / f"v{s['n']}", 1024)
                out.append(f"━━ Slide {s['n']}/{total} · video · {fmt_ts(dur)}: {len(shots)} frames, 1024 px")
                for x in shots:
                    said = [y for y in s.get("speech") or [] if y[0] <= x["t"] < y[1]]
                    out += [f"  at {fmt_ts_precise(x['t'])}" + (f" 🗣 {said[0][2]}" if said else ""),
                            Image(data=Path(x["jpg"]).read_bytes(), format="jpeg")]
        return out
    job = jobs.get_job(url, before_new=check_rate_limit)
    await wait_until(job, job.downloaded.is_set, deadline, ctx)
    if job.error:
        raise_job_error(job)
    if not job.downloaded.is_set():
        return ["⏳ The video is still being fetched — nothing has failed.\nSteps so far:\n"
                + "\n".join(f"  {x}" for x in job.log_lines()) + "\nCall look_closer again in ~30 s."]
    a, b = max(0.0, min(a, job.duration)), max(0.0, min(b, job.duration))
    if b <= a:
        b = min(job.duration, a + 2.0)
        a = max(0.0, b - 2.0)
    n = max(1, min(int(frames or 8), 16, int((b - a) * 8) or 1))
    points = [{"start": a + (b - a) * i / n, "t": a + (b - a) * (i + 0.5) / n, "kind": "zoom"} for i in range(n)]
    shots = await anyio.to_thread.run_sync(media.stills, job.video, points, job.dir, 1024)
    # Give the transcript a little time if it's nearly done.
    await wait_until(job, job.transcribed.is_set, min(deadline, time.time() + 10), None)
    segs = job.segs if job.transcribed.is_set() else None
    out = [f"Close look at {fmt_ts_precise(a)}–{fmt_ts_precise(b)} of \"{job.info.get('title') or job.url}\" "
           f"({len(shots)} frames, 1024 px)."
           + ("" if segs is not None else "\n⏳ Speech for this range is still being transcribed; frames only for now.")]
    shown: set = set()
    for i, s in enumerate(shots):
        lo = s["start"]
        hi = shots[i + 1]["start"] if i + 1 < len(shots) else b
        line = f"━━ {fmt_ts_precise(s['t'])}  (slice {fmt_ts_precise(lo)}–{fmt_ts_precise(hi)})"
        said = [x for x in (segs or []) if x[0] < hi and x[1] > lo and tuple(x) not in shown]
        shown.update(tuple(x) for x in said)
        if segs is not None and not said:
            line += "\n🗣 (same line continues / no new speech)"
        if said:
            line += "\n" + "\n".join(f"🗣 [{fmt_ts_precise(x[0])}–{fmt_ts_precise(x[1])}] {x[2]}" for x in said)
        out += [line, Image(data=Path(s["jpg"]).read_bytes(), format="jpeg")]
    return out


@mcp.tool(
    title="Find videos at a link",
    description=(
        "Inspect any public link (site page, short/redirect link, web page with an embedded player, "
        "direct .mp4/.m3u8/.mpd) and list the video(s) found with every available quality, codec, "
        "audio track, subtitle language and delivery type (direct, HLS, DASH). Use before "
        "download_video so the user can choose."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def find_videos(url: str) -> str:
    import discover

    try:
        media.validate_url(url)
    except media.StageError as e:
        raise ToolError(failure_text("input", e.failure))
    if await is_post(url):
        import igpost

        try:
            post = igpost.cached(url) or await anyio.to_thread.run_sync(igpost.fetch, url)
        except igpost.PostError as e:
            raise ToolError(failure_text("instagram post", e.failure))
        lines = post_header(post) + ["", "Slides (original quality):"]
        for s in post["slides"]:
            lines.append(f"- slide {s['n']}: {s['kind']} {s.get('width')}×{s.get('height')}"
                         + (f", {fmt_ts(s['duration'])}" if s["kind"] == "video" and s.get("duration") else ""))
        return "\n".join(lines + [
            "", "download_video(url) saves every slide in original quality (plus one zip when there are several); "
                "slides='2' or '1,3' picks some; delivery='direct' gives Instagram's own file links."])
    attempts: list[str] = []
    t0 = time.time()
    try:
        info, used = await anyio.to_thread.run_sync(discover.extract_any, url, attempts)
    except media.StageError as e:
        raise ToolError(failure_text(e.stage, e.failure, attempts=e.attempts or attempts))
    import downloads
    import prefs

    report = discover.describe(info, used)
    prev = downloads.previous_downloads(url)
    extra = []
    if prev:
        extra.append("Already downloaded before (reused instantly if asked again with the same options): "
                     + "; ".join(f"{e['opts']['quality']} {e['opts']['mode']} → {Path(e['files'][0]['path']).name}"
                                 for e in prev[:3]))
    if downloads.analysis_copy(url):
        extra.append("An analyzed copy exists: audio-only downloads can be extracted from it instantly.")
    import delivery as dlv

    if not (info.get("entries") or []):
        d = dlv.direct_link(info, "best")
        works, check = await anyio.to_thread.run_sync(dlv.verify_direct, d) if d else (False, "")
        if d and works:
            extra.append(f"Direct link (fastest delivery, no server download): available"
                         f"{' up to ' + str(d['height']) + 'p' if d.get('height') else ''} with download_video(delivery='direct')")
        elif d:
            extra.append(f"Direct link: not usable ({check}); delivery goes through the server.")
        else:
            extra.append("Direct link: not available (separate audio/video streams or chunks); delivery goes through the server.")
    if prefs.summary():
        extra.append(prefs.summary())
    return (f"{report}\n" + ("\n" + "\n".join(extra) + "\n" if extra else "")
            + f"\nWhat happened ({time.time() - t0:.1f}s):\n" + "\n".join(f"  • {a}" for a in attempts))


@mcp.tool(
    title="Download video",
    description=(
        "Download the whole video (or audio) from any public link to a file, merging separate "
        "video+audio streams and verifying they're in sync. Options: quality best|2160p|1440p|1080p|"
        "720p|480p|360p|240p|worst; container mp4|mkv|webm|auto; mode video+audio|video_only|"
        "audio_only; audio_format mp3|m4a|opus|wav|flac|best (audio_only); subtitles true to embed; "
        "start/end ('1:20') to save only a clip; item = which video on a page/playlist (0 = all); "
        "Instagram photo posts and carousels: saves every photo/video slide in original quality (plus a zip), "
        "slides = '2' / '1,3' / '2-4' to pick some; "
        "format_id = exact format from find_videos. delivery: auto (default: saved on the server + "
        "download link, plus the site's direct link when one exists) | direct (no server download: just "
        "the site's own file link, fastest, when the video is a single file) | cloud (upload to the "
        "user's cloud drive and return a share link; needs one-time setup) | server. Returns the "
        "saved file path and, for remote users, an expiring download link. Big files may need a second "
        "call to collect the result. DRM-protected and still-live streams are refused."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
)
async def download_video(url: str, quality: str = "", container: str = "", mode: str = "video+audio",
                         audio_format: str = "", subtitles: bool = False, start: str = "", end: str = "",
                         item: int = 1, format_id: str = "", delivery: str = "auto", slides: str = "",
                         ctx: Context = None) -> str:
    import delivery as dlv
    import downloads
    import prefs

    if await is_post(url):
        return await download_post(url, slides, (delivery or prefs.load().get("default_delivery") or "auto").lower(),
                                   mode)
    p = prefs.load()  # empty options fall back to the user's saved defaults
    quality = quality or p["default_quality"] or "best"
    container = container or p["default_container"] or "mp4"
    if mode == "audio_only":
        audio_format = audio_format or p["default_audio_format"] or "mp3"
    delivery = (delivery or p.get("default_delivery") or "auto").lower()
    if delivery not in ("auto", "direct", "cloud", "server"):
        raise ToolError("❌ Invalid option: delivery must be auto, direct, cloud or server")
    try:
        media.validate_url(url)
        opts = downloads.normalize({"quality": quality, "container": container, "mode": mode,
                                    "audio_format": audio_format, "subtitles": subtitles,
                                    "start": start or None, "end": end or None, "item": item,
                                    "format_id": format_id})
    except media.StageError as e:
        raise ToolError(failure_text("input", e.failure))
    except ValueError as e:
        raise ToolError(f"❌ Invalid option: {e}")

    direct_note = ""
    if delivery == "direct":
        # Fastest: hand over the site's own file URL; nothing is downloaded to the server.
        why_not = ""
        if mode != "video+audio" or start or end or format_id or opts["container"] not in ("mp4", "auto"):
            why_not = "the chosen options (clip, audio-only, container or exact format) need processing on the server"
        else:
            notes: list[str] = []
            try:
                info, _ = await anyio.to_thread.run_sync(lambda: media.fetch_info(url, False, notes, [], item))
            except media.StageError as e:
                raise ToolError(failure_text(e.stage, e.failure, attempts=e.attempts))
            d = dlv.direct_link(info, opts["quality"])
            works, check = await anyio.to_thread.run_sync(dlv.verify_direct, d) if d else (False, "")
            if d and works:
                return "\n".join([f"✅ Direct link ready: {info.get('title') or url}", "", *dlv.describe_direct(d),
                                  f"   (Tested from the server: it opens. {check})", "",
                                  "Nothing was downloaded to the server. If the link doesn't open (expired or "
                                  "network-locked), call download_video again with delivery='auto'.",
                                  "Give the user the direct link and its notes."])
            why_not = (f"the site's file link doesn't work outside its own player ({check})" if d else
                       "this site delivers video and audio as separate streams or in chunks (HLS/DASH), "
                       "so they must be merged on the server")
        direct_note = f"↺ No direct link possible ({why_not}); downloaded via the server instead."
    t0 = time.time()
    job = downloads.get_job(url, opts, before_new=check_rate_limit, remote=TRANSPORT["mode"] == "http")
    deadline = t0 + float(CFG["tool_time_budget_seconds"])
    last = None
    while not job.done.is_set() and time.time() < deadline:
        if ctx is not None and (job.stage, job.progress[:12]) != last:
            last = (job.stage, job.progress[:12])
            try:
                await ctx.report_progress(0, None, f"{job.stage} {job.progress}".strip())
            except Exception:
                pass
        await anyio.sleep(0.5)
    steps = "\n".join(f"  {x}" for x in job.log) or "  (starting)"
    if not job.done.is_set():
        return (f"⏳ Still downloading — nothing has failed.\nVideo: {job.title or job.url}\n"
                f"Now: {job.stage} {job.progress}\nSteps so far:\n{steps}\n"
                "Call download_video again with the same link and options in ~30-60 s to get the file "
                "(the download keeps running in the background).")
    if job.error:
        raise ToolError(failure_text(job.error.stage, job.error.failure,
                                     attempts=job.error.attempts or job.attempts, log_lines=job.log))
    base = TRANSPORT.get("base") if TRANSPORT["mode"] == "http" else None
    extra: list[str] = [direct_note] if direct_note else []
    if delivery == "cloud":
        ok, msg = dlv.cloud_ready()
        if not ok:
            extra.append(f"↺ Cloud delivery not available: {msg}")
        else:  # same upload path as deliver(): background task with progress, link reused later
            for f in job.files:
                try:
                    extra += ["", (await deliver(file_id=downloads.file_id(f["path"]), via="cloud"))]
                except ToolError as e:
                    extra.append(f"↺ Cloud upload failed ({str(e)[:200]}); use the server link instead.")
    elif delivery == "auto" and base and job.info and opts["mode"] == "video+audio" and not (start or end):
        d = dlv.direct_link(job.info, opts["quality"])
        got = max((dlv.height_of(f["sync"].get("video")) for f in job.files), default=0)
        if d and (d.get("height") or got) >= got:  # same quality or better (unknown height = same file)...
            works, _ = await anyio.to_thread.run_sync(dlv.verify_direct, d)
            if works:  # ...and it actually opens outside the site's player
                extra += ["", "Alternative, fastest for the same quality (tested: opens):", *dlv.describe_direct(d)]
    if base and delivery in ("auto", "server"):
        note = dlv.tailnet_note()
        if note:
            extra.append(note)
    warn = [l for l in job.log + extra if l.startswith(("⚠", "↺"))]
    return "\n".join([
        f"✅ Downloaded: {job.title}",
        f"Options: quality {opts['quality']}, {opts['mode']}, container {opts['container']}, delivery {delivery}"
        + (f", audio {opts['audio_format']}" if opts["mode"] == "audio_only" else "")
        + (f", clip {start or '0'}–{end or 'end'}" if (start or end) else ""),
        "", *downloads.file_lines(job, base), *extra, "",
        "What happened:", steps,
        *(download_followups(url, downloads.file_id(job.files[0]["path"]), bool(base)) if job.files else []), "",
        "Tell the user where the file is"
        + (" and give them the download link (it opens in a phone browser)." if base else ".")
        + (" Mention the notes above (sync repair, fallbacks, delivery tips) briefly." if warn or extra else ""),
    ])


SERVER_FILES_NOTE = ("Files are stored on the user's own Reel Analyzer server. Claude's other connectors (Google "
                     "Drive, Gmail, etc.) CANNOT access them. Use deliver() to send a file to Drive/the phone.")


def download_followups(url: str, fid: str, remote: bool) -> list[str]:
    lines = ["", "Follow-ups (use these Reel Analyzer tools; nothing is downloaded again):",
             f"- Google Drive link → deliver(file_id='{fid}', via='cloud')",
             f"- New/faster download link → deliver(file_id='{fid}', via='server') or via='direct'",
             f"- Smaller for WhatsApp → transform(file_id='{fid}', action='compress', target_mb=16)",
             f"- Only a part → transform(file_id='{fid}', action='clip', start='1:00', end='1:30')",
             f"- MP3 / screenshot / GIF / no sound → transform(file_id='{fid}', action='audio'|'frame'|'gif'|'mute')",
             f"- Analyze/summarize → analyze_video(url='{url}') · full transcript/subtitles → get_transcript(url='{url}')",
             f"- Delete now / keep longer → manage(file_id='{fid}', action='delete'|'keep')",
             "- What's on the server → my_files()",
             SERVER_FILES_NOTE]
    return lines


def analysis_followups(url: str) -> list[str]:
    return ["", "Follow-ups (use these Reel Analyzer tools):",
            f"- A moment in detail → look_closer(url='{url}', start, end)",
            f"- Full transcript / subtitle file → get_transcript(url='{url}', format='text'|'srt')",
            f"- Save the video → download_video(url='{url}') (then deliver(...) for a Drive link)",
            f"- MP3 / screenshot / GIF from this video → transform(url='{url}', action='audio'|'frame'|'gif') (no new download)",
            "- Follow-up questions keep the analysis cached; repeat calls are instant."]





@mcp.tool(
    title="Deliver an existing file",
    description=(
        "Send a video that is ALREADY downloaded on the user's Reel Analyzer server another way, without "
        "downloading it again. Use for follow-ups like 'give me a Google Drive link', 'the link is slow', "
        "'send it again', 'direct link'. file_id comes from download_video/my_files results; or pass the video's "
        "url. via: cloud (upload to the user's Google Drive/OneDrive via the server and return a share link) | "
        "server (fresh download link) | direct (the site's own file link, if it allows). Files live on the server: "
        "Claude's own Google Drive or other connectors cannot access them, so always use this tool for Drive."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
)
async def deliver(file_id: str = "", url: str = "", via: str = "cloud") -> str:
    import delivery as dlv
    import downloads

    via = (via or "cloud").lower()
    if via not in ("cloud", "server", "direct"):
        raise ToolError("❌ via must be cloud, server or direct")
    f = downloads.find_file(file_id, url)
    if not f:
        raise ToolError("❌ No downloaded file matches that "
                        f"{'file_id' if file_id else 'link'} on the server: it was never downloaded or was already "
                        "cleaned up. Call download_video(url=..., delivery='" + via + "') to download it again. "
                        "Use my_files() to see what's available.")
    name, size = f["path"].name, downloads.human_size(f["path"].stat().st_size)
    head = [f"✅ {f['title']} ({size}; file_id {f['id']})"]
    if via == "cloud":
        ok, msg = dlv.cloud_ready()
        if not ok:
            raise ToolError(f"❌ Cloud delivery isn't set up on the server. {msg}")
        keep = float(CFG.get("cloud_keep_hours", 24)) * 3600
        if f.get("cloud") and time.time() - (f.get("cloud_at") or 0) < keep:
            link, note = f["cloud"], "(already uploaded earlier; same link)"
        else:
            import tasks

            def upload(task, path=f["path"]):
                link = dlv.cloud_upload(path, task.set_progress)
                downloads.set_file_field(path, cloud=link, cloud_at=time.time())
                return link

            task = tasks.start(f"cloud:{f['id']}", f"cloud upload: {f['title'][:40]}", upload)
            deadline = time.time() + float(CFG["tool_time_budget_seconds"])
            while task.running and time.time() < deadline:
                await anyio.sleep(0.5)
            if task.running:
                return "\n".join(head + [
                    f"⏳ Uploading to Google Drive — nothing has failed. Now: {task.progress or 'starting'} "
                    f"({int(time.time() - task.started)} s so far; home upload speed is the limit).",
                    f"Tell the user it's uploading, then call deliver(file_id='{f['id']}', via='cloud') again in "
                    "about 60 s to get the link (the upload keeps running; nothing restarts)."])
            if task.error:
                tasks.forget(task.key)  # allow a fresh attempt next time
                raise ToolError(failure_text("delivery", health.Failure(
                    "unknown", f"Upload to the cloud drive failed: {task.error.message[:300]}",
                    "Run diagnose (Cloud delivery line). The server link still works: deliver(via='server').",
                    True, "The cloud drive didn't accept the upload (sign-in expired, full, or network).")))
            link = task.result
            note = f"(uploaded in {int((task.finished or time.time()) - task.started)} s)"
        return "\n".join(head + [f"☁ Google Drive/cloud link {note}: {link}",
                                 f"   Opens without signing in; deleted from the cloud {int(keep / 3600)} h after upload.",
                                 "Give the user this link."])
    if via == "server":
        base = TRANSPORT.get("base") if TRANSPORT["mode"] == "http" else None
        from urllib.parse import quote
        lid = downloads.make_link(f["path"])
        lines = head + ([f"⬇ Download link: {base}/dl/{lid}/{quote(name)}"] if base else [f"📁 File: {f['path']}"])
        note = dlv.tailnet_note() if base else ""
        return "\n".join(lines + ([note] if note else []) + ["Give the user the link (or path)."])
    # direct
    if not f.get("url"):
        raise ToolError("❌ This file was downloaded before links were recorded, so a direct link can't be looked "
                        "up. Use via='cloud' or via='server'.")
    notes: list[str] = []
    try:
        info, _ = await anyio.to_thread.run_sync(lambda: media.fetch_info(f["url"], False, notes, []))
    except media.StageError as e:
        raise ToolError(failure_text(e.stage, e.failure, attempts=e.attempts))
    d = dlv.direct_link(info, f["opts"].get("quality", "best"))
    works, check = await anyio.to_thread.run_sync(dlv.verify_direct, d) if d else (False, "")
    if not (d and works):
        why = check or "the site delivers separate audio/video streams or chunks"
        raise ToolError(f"❌ No working direct link for this video ({why}). Use deliver(file_id='{f['id']}', "
                        "via='cloud') for a fast Drive link instead.")
    return "\n".join(head + dlv.describe_direct(d) + ["Give the user the direct link and its notes."])


def _source_for(file_id: str, url: str):
    """The best file on the server for this video: a download, else the analysis copy. Returns
    (path, title, url, note) or None."""
    import downloads

    f = downloads.find_file(file_id, url)
    if f:
        return f["path"], f["title"], f.get("url") or url, "", f["key"]
    if url:
        cached = downloads.analysis_copy(url)
        if cached:
            jobs.touch(jobs.video_key(url))
            return cached[0], cached[1], url, "Made from the analyzed copy (about 720p, modest quality).", \
                jobs.video_key(url)
    return None


@mcp.tool(
    title="Edit or convert a video",
    description=(
        "Edit/convert a video already on the user's server (downloaded or analyzed), with NO new download. "
        "action: clip (start, end) | compress (target_mb, e.g. 16 for WhatsApp, or height) | resize (height) | "
        "audio (audio_format mp3/m4a/opus/wav/flac; optional start/end) | mute (remove sound) | frame (screenshot "
        "at 'at', e.g. '0:42') | gif (start, end; max 30 s; optional width). Use for follow-ups like 'make it "
        "smaller', 'send only 1:00–1:30', 'as mp3', 'screenshot at 0:42', 'make a GIF'. Identify the video by "
        "file_id (from earlier results / my_files) or url. Returns the new file with a link; deliver() can then "
        "send it to Drive. Long edits continue in the background: call again with the same arguments."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
async def transform(action: str, file_id: str = "", url: str = "", start: str = "", end: str = "",
                    target_mb: float = 0, height: int = 0, audio_format: str = "", at: str = "",
                    width: int = 0) -> list:
    import downloads
    import edits
    import tasks

    src = _source_for(file_id, url)
    if not src:
        raise ToolError("❌ That video isn't on the server (never downloaded/analyzed, or already cleaned up). "
                        "Call download_video(url=...) first, then transform. my_files() shows what's there.")
    path, title, vurl, note, skey = src
    if path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".zip"):
        raise ToolError(f"❌ {path.name} is a photo/zip from an Instagram post; transform edits videos and audio. "
                        "Pick a video slide's file_id (my_files lists them), or deliver() to send the photos.")
    params = {"start": start, "end": end, "target_mb": target_mb, "height": height, "audio_format": audio_format,
              "at": at, "width": width}
    try:
        duration = downloads.sync_report(path)["duration"] or media.probe_duration(path)
        args, out, desc = edits.plan(path, title, action, params, duration, downloads.download_dir())
    except ValueError as e:
        raise ToolError(f"❌ {e}")
    a = parse_time(start) if start else 0
    b = parse_time(end) if end else duration
    total = 1 if action == "frame" else max(1.0, b - a)

    def work(task):
        made = edits.run(args, out, total, task.set_progress)
        target = float(target_mb or 0)
        if action == "compress" and target and made.stat().st_size > target * 1e6:
            # still too big (complex video): re-encode once with a proportionally lower bitrate
            factor = target * 1e6 / made.stat().st_size * 0.95
            task.set_progress(f"first pass was {made.stat().st_size / 1e6:.1f} MB; re-encoding smaller")
            args2, _, _ = edits.plan(path, title, action, {**params, "_factor": factor}, duration,
                                     downloads.download_dir())
            made = edits.run(args2, out, total, task.set_progress)
        rep = downloads.sync_report(made) if made.suffix in (".mp4", ".mkv", ".webm") else \
            {"has_video": made.suffix == ".gif", "has_audio": made.suffix not in (".gif", ".jpg"), "ok": True,
             "offset": 0, "duration": total}
        downloads.remember(vurl, {"transform": action, **params}, [{"path": str(made), "sync": rep}],
                           f"{title} ({desc})", remote=TRANSPORT["mode"] == "http", key=skey)
        return made

    key = f"edit:{downloads.file_id(path)}:{action}:{json.dumps(params, sort_keys=True)}"
    task = tasks.start(key, f"edit: {action} {title[:30]}", work)
    deadline = time.time() + float(CFG["tool_time_budget_seconds"])
    while task.running and time.time() < deadline:
        await anyio.sleep(0.5)
    if task.running:
        return [f"⏳ Working on it ({desc}) — nothing has failed. Progress: {task.progress or 'starting'}. "
                "Call transform again with the same arguments in ~30-60 s to get the file."]
    if task.error:
        tasks.forget(key)
        raise ToolError(failure_text("edit", task.error))
    made: Path = task.result
    fid = downloads.file_id(made)
    base = TRANSPORT.get("base") if TRANSPORT["mode"] == "http" else None
    from urllib.parse import quote
    lines = [f"✅ {desc}: {made.name} ({downloads.human_size(made.stat().st_size)}; file_id {fid})"]
    if note:
        lines.append(f"Note: {note} For best quality, download_video(url) first and transform that.")
    if base:
        lines.append(f"⬇ Download link: {base}/dl/{downloads.make_link(made)}/{quote(made.name)}")
    else:
        lines.append(f"📁 Saved at: {made}")
    lines += download_followups(vurl, fid, bool(base))
    out_items: list = ["\n".join(lines)]
    if made.suffix == ".jpg":
        out_items.append(Image(data=made.read_bytes(), format="jpeg"))
    return out_items


@mcp.tool(
    title="Get the transcript",
    description=(
        "Full speech transcript of a video (from its analysis; runs the analysis if needed). format: text "
        "(timestamped lines, default) | plain (no timestamps) | srt | vtt (subtitle files, saved with a download "
        "link). Use for 'full transcript', 'what exactly did they say', 'subtitles file', or to translate/quote it."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def get_transcript(url: str, format: str = "text", ctx: Context = None) -> str:
    import downloads

    fmt = (format or "text").lower()
    if fmt not in ("text", "plain", "srt", "vtt"):
        raise ToolError("❌ format must be text, plain, srt or vtt")
    try:
        media.validate_url(url)
    except media.StageError as e:
        raise ToolError(failure_text("input", e.failure))
    if await is_post(url):  # photo post / carousel: caption + speech of its video slides
        import igpost

        post = await post_result(url, ctx)
        return post if isinstance(post, str) else igpost.transcript_text(post)
    job = jobs.get_job(url, True, before_new=check_rate_limit)
    deadline = time.time() + float(CFG["tool_time_budget_seconds"])
    await wait_until(job, lambda: job.transcribed.is_set(), deadline, ctx)
    if job.error:
        raise_job_error(job)
    if not job.transcribed.is_set():
        return (f"⏳ Transcribing — nothing has failed (about {int(job.eta_transcript())} s left). "
                "Call get_transcript again with the same arguments shortly.")
    segs = job.segs or []
    title = job.info.get("title") or url
    if not segs:
        return f"No speech was found in '{title}' (music/visuals only, or no audio)."

    def ts(s, sep):
        h, rem = divmod(max(s, 0.0), 3600)
        m, sec = divmod(rem, 60)
        return f"{int(h):02d}:{int(m):02d}:{int(sec):02d}{sep}{int((sec % 1) * 1000):03d}"

    if fmt in ("text", "plain"):
        body = "\n".join((f"[{fmt_ts(a)}] " if fmt == "text" else "") + t for a, _, t in segs)
        head = f"Transcript of '{title}' ({len(segs)} lines; source: {job.source}; language {job.lang}):\n"
        if len(body) <= 40000:
            return head + body
        fmt = "txt_long"
    # subtitle/long-text file
    outdir = downloads.download_dir()
    stem = "".join("_" if c in '<>:"/\\|?*' else c for c in title)[:80]
    if fmt == "srt":
        content = "\n".join(f"{i}\n{ts(a, ',')} --> {ts(b, ',')}\n{t}\n" for i, (a, b, t) in enumerate(segs, 1))
        out = outdir / f"{stem}.srt"
    elif fmt == "vtt":
        content = "WEBVTT\n\n" + "\n".join(f"{ts(a, '.')} --> {ts(b, '.')}\n{t}\n" for a, b, t in segs)
        out = outdir / f"{stem}.vtt"
    else:
        content = "\n".join(f"[{fmt_ts(a)}] {t}" for a, _, t in segs)
        out = outdir / f"{stem} (transcript).txt"
    out = downloads.free_path(out, downloads.video_key(url))  # never replace another video's or the user's file
    out.write_text(content, encoding="utf-8")
    downloads.remember(url, {"transcript": fmt}, [{"path": str(out), "sync": {}}], f"{title} ({fmt} transcript)",
                       remote=TRANSPORT["mode"] == "http")
    base = TRANSPORT.get("base") if TRANSPORT["mode"] == "http" else None
    from urllib.parse import quote
    where = f"{base}/dl/{downloads.make_link(out)}/{quote(out.name)}" if base else str(out)
    return (f"✅ {fmt.upper() if fmt != 'txt_long' else 'Transcript'} file for '{title}' ({len(segs)} lines; "
            f"file_id {downloads.file_id(out)}): {where}\n"
            + ("Preview:\n" + "\n".join(content.splitlines()[:12]) if fmt != "txt_long" else
               "The transcript is long, so it was saved as a file; the first lines:\n" + content[:2000]))


@mcp.tool(
    title="Manage files and jobs",
    description=(
        "action: delete (remove a downloaded file from the PC and its cloud copy now) | keep (keep a file longer "
        "than the automatic 24 h cleanup: days, default 7) | cancel (stop a download that is still running for "
        "that url) | forget (delete the cached analysis of a url). Identify by file_id or url. Use for 'delete "
        "it', 'keep this one', 'stop downloading', 'remove everything about that video'."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True),
)
async def manage(action: str, file_id: str = "", url: str = "", days: int = 7) -> str:
    import downloads

    action = (action or "").lower()
    if action == "cancel":
        key = jobs.video_key(url) if url else ""
        hits = [j for j in downloads.running_jobs() if not url or jobs.video_key(j.url) == key]
        if not hits:
            return "Nothing is downloading for that video right now."
        for j in hits:
            j.cancel_requested = True
        return f"⏹ Cancelling {len(hits)} running download(s); partial files are discarded."
    if action == "forget":
        if not url:
            raise ToolError("❌ forget needs the video's url")
        d = jobs.CACHE_DIR / jobs.video_key(url)
        jobs._jobs.pop(d.name, None)
        shutil.rmtree(d, ignore_errors=True)
        return "🗑 Deleted the cached analysis (transcript, frames, analysis copy) for that video."
    targets = ([downloads.find_file(file_id)] if file_id else
               [f for f in downloads.list_files() if url and f["key"] == jobs.video_key(url)])
    targets = [t for t in targets if t]
    if not targets:
        raise ToolError("❌ No matching file on the server. my_files() lists what's there.")
    if action == "delete":
        out = []
        for t in targets:
            removed = await anyio.to_thread.run_sync(downloads.delete_file, t["path"])
            out.append(f"🗑 {t['title'][:60]}: deleted {', '.join(removed) or 'nothing (already gone)'}")
        return "\n".join(out)
    if action == "keep":
        until = time.time() + max(1, int(days)) * 86400
        for t in targets:
            downloads.set_file_field(t["path"], keep_until=until)
        return (f"📌 Kept {len(targets)} file(s) for {int(days)} more day(s) "
                f"(until {time.strftime('%Y-%m-%d %H:%M', time.localtime(until))}); cloud copies still follow "
                "cloud_keep_hours.")
    raise ToolError("❌ action must be delete, keep, cancel or forget")


@mcp.tool(
    title="My files on the server",
    description=(
        "List videos already on the user's Reel Analyzer server: downloads (file_id, title, size, links, how long "
        "they're kept) and analyzed videos (cached for follow-ups). Use when the user refers to an earlier video "
        "('the one from before', 'send it again', 'that SRK video') or asks what's stored."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
async def my_files() -> str:
    import downloads

    import tasks

    now = time.time()
    keep = float(CFG.get("download_keep_hours_after_fetch", 24)) * 3600
    maxu = float(CFG.get("download_unfetched_max_days", 7)) * 86400
    busy = [f"- downloading: {j.title or j.url} — {j.stage} {j.progress}" for j in downloads.running_jobs()]
    busy += [f"- analyzing: {j.info.get('title') or j.url} — {j.stage}" for j in jobs._jobs.values() if not j.done]
    busy += [f"- {t.label} — {t.progress or 'working'}" for t in tasks.running()]
    lines = (["In progress (call the same tool again to collect results):", *busy, ""] if busy else []) + \
        ["Downloads on the server (newest first):"]
    for f in downloads.list_files()[:30]:
        if f["remote"]:
            left = (f["fetched"] + keep - now) if f["fetched"] else (f["created"] + maxu - now)
            when = (f"downloaded by the user; deleted in {fmt_ts(max(0, left))}" if f["fetched"]
                    else f"not downloaded yet; kept up to {fmt_ts(max(0, left))}")
        else:
            when = "local file (kept)"
        o = f["opts"]
        kind = ("Instagram post " + ("zip of all slides" if f["path"].suffix == ".zip" else "slide")
                if o.get("post") else
                f"edit: {o['transform']}" if o.get("transform") else f"{o['transcript']} transcript"
                if o.get("transcript") else f"{o.get('quality')} {o.get('mode')}")
        lines.append(f"- {f['id']}: {f['title'][:70]} | {downloads.human_size(f['path'].stat().st_size)} | "
                     f"{kind} | {when}" + (" | ☁ in cloud" if f.get("cloud") else "")
                     + (f" | {f['url']}" if str(f.get("url", "")).startswith("http") else ""))
    if len(lines) == 1:
        lines.append("- (none)")
    lines.append("")
    lines.append("Analyzed videos (cached; deleted 24 h after last use):")
    from config import CACHE_DIR
    found = False
    for d in sorted(CACHE_DIR.glob("*/meta.json"), key=lambda p: jobs.last_used(p.parent), reverse=True)[:20]:
        try:
            m = json.loads(d.read_text(encoding="utf-8"))
        except Exception:
            continue
        found = True
        age = now - jobs.last_used(d.parent)
        lines.append(f"- {(m['info'].get('title') or d.parent.name)[:70]} | {fmt_ts(m.get('duration') or 0)} | "
                     f"last used {fmt_ts(age)} ago | {m['info'].get('webpage_url') or ''}")
    for d in sorted(CACHE_DIR.glob("ig_*/post.json"), key=lambda p: jobs.last_used(p.parent), reverse=True)[:20]:
        try:
            m = json.loads(d.read_text(encoding="utf-8"))
        except Exception:
            continue
        found = True
        import igpost

        lines.append(f"- Instagram post by @{m['user']} ({igpost.summary(m)}) | "
                     f"last used {fmt_ts(now - jobs.last_used(d.parent))} ago | {m['url']}")
    if not found:
        lines.append("- (none)")
    lines += ["", "Use deliver(file_id=..., via='cloud'|'server'|'direct') to send a download again, or "
                  "analyze_video/look_closer with the url for analyzed videos.", SERVER_FILES_NOTE]
    return "\n".join(lines)


@mcp.tool(
    title="Preferences",
    description=(
        "Remember the user's choices across chats (stored on their server). action: get | set | reset. "
        "For set, pass only what changes: default_quality (e.g. 720p), default_container (mp4/mkv/webm), "
        "default_audio_format (mp3/m4a/...), summary_language (answer language for video summaries), "
        "analysis_focus (what they usually want from an analysis), confirm_download_over_mb, "
        "default_delivery (auto/direct/cloud/server), notes. "
        "Call set when the user states a lasting preference ('always 720p', 'summaries in Hindi')."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
async def preferences(action: str = "get", default_quality: str | None = None, default_container: str | None = None,
                      default_audio_format: str | None = None, summary_language: str | None = None,
                      analysis_focus: str | None = None, confirm_download_over_mb: int | None = None,
                      default_delivery: str | None = None, notes: str | None = None) -> str:
    import downloads
    import prefs

    action = action.strip().lower()
    if action == "reset":
        return "Preferences reset to defaults:\n" + json.dumps(prefs.reset(), indent=2)
    if action == "set":
        try:
            if default_quality:
                downloads.normalize({"quality": default_quality})
            if default_container:
                downloads.normalize({"container": default_container})
            if default_audio_format:
                downloads.normalize({"mode": "audio_only", "audio_format": default_audio_format})
            if default_delivery and default_delivery.lower() not in ("auto", "direct", "cloud", "server"):
                raise ValueError("default_delivery must be auto, direct, cloud or server")
        except ValueError as e:
            raise ToolError(f"❌ Invalid preference: {e}")
        new = prefs.update({"default_quality": default_quality, "default_container": default_container,
                            "default_audio_format": default_audio_format, "summary_language": summary_language,
                            "analysis_focus": analysis_focus, "confirm_download_over_mb": confirm_download_over_mb,
                            "default_delivery": default_delivery and default_delivery.lower(), "notes": notes})
        return "Saved. Current preferences:\n" + json.dumps(new, indent=2, ensure_ascii=False)
    return "Current preferences:\n" + json.dumps(prefs.load(), indent=2, ensure_ascii=False)


FEEDBACK_HOWTO = (
    "HOW TO REPORT WELL (do this before confirmed=true):\n"
    "1. Understand: restate in plain words what the user means. If they're angry or vague ('it's useless', "
    "'Drive thing broke'), work out the real problem from the chat: which video, which request, what came back.\n"
    "2. Improve: write a clear title (what + where, under 80 chars), a 1-2 sentence summary, and for bugs "
    "expected vs actual; for ideas, what it should do and why it helps. Fill url/file_id/tool from the chat. "
    "Put the user's original message in user_words unchanged.\n"
    "3. Ask only for what's missing, in ONE short message (they may be on a phone).\n"
    "4. Show the user the short draft and ask 'Send this?'. On yes, call again with the same fields and confirmed=true.\n"
    "5. After saving, tell them the id (FB-…) and that they can ask 'what happened to my report?' any time."
)


@mcp.tool(
    title="Feedback, reviews and problem reports",
    description=(
        "Let the user report a problem, suggest a feature or improvement, ask a question, or review/rate the "
        "connector. Reports are saved on the user's server with a status that changes over time: pending, "
        "in_review, acknowledged, planned, done, not_possible, ignored, duplicate. "
        "action: submit (kind: bug | feature | improvement | review | question; without confirmed=true it only "
        "returns a DRAFT plus what's missing, nothing is saved) | list (status: open/pending/done/…, kind) | "
        "view (id) | update (id, status, note: change status, ONLY when the server's owner asks) | "
        "export (id: a pre-filled GitHub issue link so the project's maintainers see it; only if the user wants). "
        "Use for 'report this', 'this is a bug', 'it should also…', 'I wish it could…', 'feedback', 'rate it', "
        "'what happened to my report?'. Before submitting, understand and improve the user's report: clear title, "
        "summary, expected vs actual, the link/file involved, and confirm the draft with them."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
)
async def feedback(action: str = "submit", kind: str = "", title: str = "", summary: str = "",
                   user_words: str = "", expected: str = "", actual: str = "", steps: str = "", url: str = "",
                   file_id: str = "", tool: str = "", severity: str = "normal", rating: int = 0,
                   confirmed: bool = False, id: str = "", status: str = "", note: str = "") -> str:
    import feedback as fb

    action = (action or "submit").strip().lower()
    if action == "list":
        try:
            items = fb.list_items(status, kind.strip().lower())
        except ValueError as e:
            raise ToolError(f"❌ {e}")
        c = fb.counts()
        head = ("Feedback on this server: " + (", ".join(f"{v} {k}" for k, v in c.items()) or "none yet"))
        body = [fb.render(i) for i in items[:30]] or ["- (no reports match)"]
        return "\n".join([head, *body, "", "feedback(action='view', id='FB-…') shows one report with its history."])
    if action in ("view", "update", "export"):
        if not id:
            raise ToolError(f"❌ {action} needs the report id (FB-0001). feedback(action='list') shows them.")
        if action == "update":
            if not (status or note):
                raise ToolError("❌ update needs a status and/or a note. Statuses: " + ", ".join(fb.STATUSES))
            try:
                dup = note.strip().split()[0] if status and fb.normalize_status(status) == "duplicate" and \
                    note.strip().upper().startswith("FB-") else ""
                it = fb.update(id, status, note, duplicate_of=dup)
            except ValueError as e:
                raise ToolError(f"❌ {e}")
            except KeyError:
                raise ToolError(f"❌ No report {id}. feedback(action='list') shows them.")
            return "Updated.\n" + fb.render(it, full=True)
        it = fb.get(id)
        if not it:
            raise ToolError(f"❌ No report {id}. feedback(action='list') shows them.")
        if action == "view":
            return fb.render(it, full=True)
        return ("Pre-filled GitHub issue for the project's maintainers (secrets and personal paths removed). Give "
                "the user this link: opening it shows the issue for them to review and submit with their own "
                f"GitHub account; nothing is sent automatically.\n{fb.issue_link(it)}")
    if action != "submit":
        raise ToolError("❌ action must be submit, list, view, update or export")

    kind = (kind or "").strip().lower()
    if kind not in fb.KINDS:
        raise ToolError("❌ kind must be one of: " + "; ".join(f"{k} ({v})" for k, v in fb.KINDS.items()))
    severity = (severity or "normal").strip().lower()
    if severity not in fb.SEVERITIES:
        severity = "normal"
    rating = max(0, min(5, int(rating or 0)))
    fields = dict(summary=summary, expected=expected, actual=actual, steps=steps, url=url, tool=tool, rating=rating)
    gaps = fb.missing(kind, fields)
    if not title.strip():
        gaps.insert(0, "a short title (what + where)")
    dupes = fb.similar(title, summary)

    if not confirmed:
        draft = {"id": "FB-(new)", "kind": kind, "title": title or "(title needed)", "summary": summary or "(needed)",
                 "user_words": user_words, "expected": expected, "actual": actual, "steps": steps, "url": url,
                 "file_id": file_id, "tool": tool, "severity": severity, "rating": rating, "status": "pending",
                 "updated": time.time(), "history": [], "context": fb.auto_context(url)}
        lines = ["📝 DRAFT report: nothing is saved yet.", fb.render(draft, full=True).split("\nHistory:")[0], ""]
        if gaps:
            lines += ["Still missing (ask the user in ONE short message):"] + [f"- {g}" for g in gaps] + [""]
        if dupes:
            lines += ["Similar open reports already exist; ask whether this is the same thing (then add a note with "
                      "feedback(action='update', id=…, note=…) instead of a new report):"]
            lines += [f"- {fb.render(d)}" for d in dupes[:3]] + [""]
        lines += [FEEDBACK_HOWTO]
        return "\n".join(lines)

    if not title.strip() or len(summary.split()) < 3:
        raise ToolError("❌ A report needs at least a title and a short summary. Draft it with the user first "
                        "(call without confirmed=true to see what's missing).")
    it = fb.add(kind, title, summary, user_words, expected, actual, steps, url, file_id, tool, severity, rating)
    out = [f"✅ Saved as {it['id']} (status: pending, {fb.STATUSES['pending']}).", fb.render(it, full=True), ""]
    if gaps:
        out.append("Saved without: " + "; ".join(gaps) + ". The user can add details later; use "
                   f"feedback(action='update', id='{it['id']}', note=…).")
    out += [f"Tell the user the id {it['id']} and that they can ask 'what happened to my report?' any time "
            f"(feedback(action='view', id='{it['id']}')).",
            f"If they want the project's maintainers to see it too: feedback(action='export', id='{it['id']}') "
            "gives a pre-filled GitHub issue link they can submit themselves."]
    return "\n".join(out)


# ================================================================ prompts (shortcuts in Claude's "+" / connector menu)

@mcp.prompt(title="Analyze a video", description="Watch a video link and explain it (speech + visuals in sync)")
def analyze_a_video(url: str, focus: str = "") -> str:
    return (f"Watch this video with the reel-analyzer tools: {url}\n"
            + (f"What I want from it: {focus}\n" if focus else
               "Give me: a 2-3 line summary, the hook (first 3 seconds), what's said vs. what's shown "
               "(key on-screen text), the structure/beats with timestamps, and the call to action.\n")
            + "Use look_closer if a moment needs a sharper look. Mention any warnings or fallbacks briefly.")


@mcp.prompt(title="Download a video", description="Save a video from any link, choosing quality/format")
def download_a_video(url: str, wishes: str = "") -> str:
    return (f"Download this video with the reel-analyzer tools: {url}\n"
            + (f"My wishes: {wishes}\n" if wishes else
               "Use my saved preferences if I have any; otherwise the best quality as mp4.\n")
            + "If the choice isn't obvious or the file looks large, call find_videos first and show me the "
              "options in one short list. Then download_video and give me the download link or file path.")


@mcp.prompt(title="Extract audio", description="Save only the audio of a video as mp3/m4a/...")
def extract_audio(url: str, audio_format: str = "mp3", clip: str = "") -> str:
    return (f"Extract the audio from {url} as {audio_format} using download_video with mode=audio_only"
            + (f", only the part {clip} (use start/end)" if clip else "") + ". Then give me the link or path.")


@mcp.prompt(title="Fix the video connector", description="Check what's wrong and how to fix it")
def fix_the_connector() -> str:
    return ("Run diagnose on the reel-analyzer connector. Tell me in plain words what's OK, what's broken, why "
            "it matters and the exact fix. If a maintenance action would fix it, ask me before running it.")


@mcp.prompt(title="Send feedback or report a problem",
            description="Report a bug, suggest a feature, or review the video connector")
def send_feedback(what: str = "") -> str:
    return ((f"I want to give feedback on the reel-analyzer connector: {what}\n" if what else
             "I want to give feedback on the reel-analyzer connector (a problem, an idea, or a review).\n")
            + "Work out what I mean from this chat (which video, which request, what went wrong), improve it into "
              "a clear report, ask me only for what's missing, show me the short draft, and after I say yes save "
              "it with feedback(action='submit', confirmed=true). Tell me the report id.")


@mcp.tool(
    title="Connector health status",
    description=(
        "Health report for the Reel Analyzer connector: transcription engines, Instagram cookies "
        "(expiry), yt-dlp version, cache, last success/failure of each stage and recent errors with "
        "how to fix them. check_url (optional): also test reading that link's page right now."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def status(check_url: str = "") -> str:
    snap = health.snapshot()
    lines = [
        f"Reel Analyzer up {fmt_ts(time.time() - STARTED)}; config: {CONFIG_PATH}",
        f"Transcription: {'GPU whisper.cpp (device ' + str(CFG['gpu_device']) + ')' if media.gpu_available() else 'CPU only'}"
        f"{' — GPU files missing!' if CFG.get('engine') == 'gpu' and not media.gpu_available() else ''}",
        f"ffmpeg: {'ok' if FFMPEG else 'MISSING'}; node (YouTube challenges): {'ok' if media.NODE else 'missing'}",
        f"yt-dlp: {health.ytdlp_status()}",
        f"Instagram cookies: {health.cookie_status()}",
        f"Cache: {jobs.cache_summary()}",
        "", "Stages (last ok / last error):",
    ]
    for stage, st in sorted(snap.get("stages", {}).items()):
        lines.append(f"- {stage}: ok {st.get('last_ok', 'never')} / error {st.get('last_error', 'never')}"
                     + (f" → {st.get('last_error_detail', '')[:160]} | fix: {st.get('last_error_fix', '')}"
                        if st.get("last_error", "") > st.get("last_ok", "") else ""))
    errs = [e for e in snap.get("events", []) if not e["ok"]][-5:]
    if errs:
        lines += ["", "Recent errors:"] + [f"- {e['time']} {e['stage']}: {e['detail'][:160]} | fix: {e['fix']}" for e in errs]
    if check_url:
        try:
            media.validate_url(check_url)
            notes: list[str] = []
            info, cap = await anyio.to_thread.run_sync(media.fetch_info, check_url, True, notes)
            lines += ["", f"Live check OK: '{info.get('title')}' ({fmt_ts(info.get('duration') or 0)}), "
                      f"captions: {'yes' if cap else 'no'}" + (f"; notes: {notes}" if notes else "")]
        except media.StageError as e:
            lines += ["", "Live check FAILED:", failure_text(e.stage, e.failure)]
    import feedback as fb

    c = fb.counts()
    open_n = sum(v for k, v in c.items() if k in fb.OPEN)
    lines += ["", f"Feedback reports: {open_n} open" + (f" ({', '.join(f'{v} {k}' for k, v in c.items())})" if c else "")
              + " — feedback(action='list')"]
    warns = health.proactive_warnings()
    lines += ["", "Action needed: " + (" | ".join(warns) if warns else "none")]
    return "\n".join(lines)


@mcp.tool(
    title="Diagnose (full live check)",
    description=(
        "Full live checkup of everything the connector depends on (takes ~10-20 s): server, ffmpeg, "
        "Node, disk, yt-dlp, Instagram cookies, a live Instagram test, a live YouTube test, the GPU "
        "engine (self-test), the CPU fallback, and public access through Tailscale Funnel. Each part is "
        "OK / WARN / FAIL with why it matters and how to fix it. Use when something fails or the user "
        "asks whether everything works."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def diagnose(ctx: Context = None) -> str:
    import doctor

    if ctx is not None:
        try:
            await ctx.report_progress(0, 1, "running live checks")
        except Exception:
            pass
    return await anyio.to_thread.run_sync(doctor.run_all, STARTED)


def _schedule_exit(code: int, delay: float = 1.5) -> None:
    threading.Timer(delay, lambda: os._exit(code)).start()


@mcp.tool(
    title="Maintenance",
    description=(
        "Fix-it actions for the connector (ask the user first). action: "
        "'update_ytdlp' (update the downloader when sites change, then auto-restart), "
        "'clear_cache' (delete cached videos), 'restart_server' (reload settings/cookies)."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True),
)
async def maintenance(action: str) -> str:
    action = action.strip().lower()
    if action == "clear_cache":
        return f"Cleared {jobs.clear_cache()} cached videos (videos still processing were kept)."
    if action == "restart_server":
        _schedule_exit(3)
        return "Restarting the server now; it will be back in ~10 seconds. Settings and cookies are reloaded."
    if action == "update_ytdlp":
        uv = os.environ.get("REEL_UV")
        if not uv:
            raise ToolError("Can't find uv (REEL_UV not set): the server must be started with start.ps1.")
        before = health.ytdlp_status()["version"]

        def run():
            cwd = Path(__file__).parent
            r1 = subprocess.run([uv, "lock", "--upgrade-package", "yt-dlp", "--upgrade-package", "yt-dlp-ejs"],
                                cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=300)
            r2 = subprocess.run([uv, "sync"], cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=600)
            ver = subprocess.run([sys.executable, "-c", "import yt_dlp.version as v; print(v.__version__)"],
                                 capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=60)
            return r1, r2, ver.stdout.strip()

        r1, r2, after = await anyio.to_thread.run_sync(run)
        if r1.returncode or r2.returncode:
            health.record("maintenance", False, (r1.stderr + r2.stderr)[-400:], "Run start.ps1 manually and check the output.")
            raise ToolError(f"yt-dlp update failed:\n{(r1.stderr + r2.stderr)[-800:]}")
        health.record("maintenance", True, f"yt-dlp {before} -> {after}")
        if after != before:
            _schedule_exit(3)
            return f"yt-dlp updated {before} → {after}. Restarting the server to load it (~10 s); then retry the link."
        return f"yt-dlp is already the latest ({after}). No restart needed."
    raise ToolError("Unknown action. Use one of: update_ytdlp, clear_cache, restart_server.")


# ================================================================ entry point

def cleanup_once() -> dict:
    """Retention: analysis data 24 h after last use; remote downloads 24 h after they were downloaded
    (kept until then, max download_unfetched_max_days); cloud copies after cloud_keep_hours; dead links."""
    import delivery
    import downloads

    report = {"analysis": jobs.prune_cache(), "downloads": downloads.cleanup_downloads(),
              "links": downloads.prune_links(), "cloud": []}
    try:
        report["cloud"] = delivery.cloud_cleanup()
    except Exception as e:
        log.warning("cloud cleanup failed: %s", e)
        health.record("cleanup", False, f"cloud cleanup failed: {e}", "Run diagnose; check the rclone sign-in.")
    removed = {k: v for k, v in report.items() if v}
    if removed:
        log.info("cleanup removed: %s", removed)
        health.record("cleanup", True, f"removed {sum(len(v) if isinstance(v, list) else v for v in removed.values())} "
                                       f"item(s): " + "; ".join(f"{k}: {v if isinstance(v, int) else len(v)}" for k, v in removed.items()))
    return report


def start_cleanup_loop() -> None:
    def loop():
        while True:
            try:
                cleanup_once()
            except Exception:
                log.exception("cleanup failed")
            time.sleep(max(5, int(CFG.get("cleanup_interval_minutes", 30))) * 60)

    threading.Thread(target=loop, name="cleanup", daemon=True).start()


class Gate:
    """ASGI front door for HTTP mode.
    /healthz                         → 200 {"ok": true} (no secrets; for Docker/monitoring)
    /mcp + 'Authorization: Bearer T' → the MCP endpoint (for clients that support headers)
    /<T>/mcp                         → the MCP endpoint (for claude.ai custom connectors: URL only)
    anything else                    → 404 / 401"""

    def __init__(self, app, token: str):
        self.app, self.token = app, token

    async def _reply(self, send, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
        await send({"type": "http.response.body", "body": data})

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"].rstrip("/") or "/"
            headers = dict(scope.get("headers") or [])
            if path == "/healthz":
                return await self._reply(send, 200, {"ok": True, "uptime_s": int(time.time() - STARTED),
                                                     "gpu": media.gpu_available()})
            if path.startswith("/dl/") and scope["method"] in ("GET", "HEAD"):
                # /dl/<unguessable id>/<filename>: finished downloads for remote users (expiring)
                import downloads
                from starlette.responses import FileResponse

                parts = path.split("/")
                file = downloads.resolve_link(parts[2]) if len(parts) >= 3 else None
                if not file:
                    return await self._reply(send, 404, {"error": "link expired or not found"})
                if scope["method"] == "GET":
                    downloads.mark_fetched(file)  # download started: the 24 h deletion clock begins
                return await FileResponse(file, filename=file.name)(scope, receive, send)
            if path == "/mcp" or path == f"/{self.token}/mcp":
                if path == "/mcp":
                    auth = headers.get(b"authorization", b"").decode()
                    if not hmac.compare_digest(auth.encode(), f"Bearer {self.token}".encode()):
                        return await self._reply(send, 401, {"error": "missing or wrong 'Authorization: Bearer <token>'"})
                    new = f"/{self.token}/mcp"
                    scope = dict(scope, path=new, raw_path=new.encode())
                host = (headers.get(b"x-forwarded-host") or headers.get(b"host") or b"").decode().split(",")[0].strip()
                if host:  # remember how Claude reaches us, to build download links that work for it
                    local = host.startswith(("127.0.0.1", "localhost", "[::1]"))
                    TRANSPORT["base"] = CFG.get("public_url") or f"{'http' if local else 'https'}://{host}"
        await self.app(scope, receive, send)


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Reel Analyzer MCP server")
    ap.add_argument("--stdio", action="store_true",
                    help="talk MCP over stdin/stdout (Claude Desktop / Claude Code local servers)")
    ap.add_argument("--print-url", action="store_true", help="print the secret URL path and exit")
    ap.add_argument("--print-token", action="store_true", help="print the bearer token and exit")
    args = ap.parse_args()

    # stdout is the protocol channel in stdio mode, so logs always go to stderr.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.print_url:
        print(f"/{CFG['token']}/mcp")
        return
    if args.print_token:
        print(CFG["token"])
        return
    if not FFMPEG:
        sys.exit("ffmpeg not found on PATH. Install it: Windows 'winget install Gyan.FFmpeg', "
                 "macOS 'brew install ffmpeg', Debian/Ubuntu 'sudo apt install ffmpeg'.")
    log.info("Data dir: %s", CONFIG_PATH.parent)
    log.info("Transcription engine: %s", "GPU (whisper.cpp)" if media.gpu_available() else "CPU (faster-whisper)")
    if not media.gpu_available():
        threading.Thread(target=media.get_cpu_model, daemon=True).start()
    start_cleanup_loop()  # runs now and every cleanup_interval_minutes
    for w in health.proactive_warnings():
        log.warning("ACTION NEEDED: %s", w)

    if args.stdio:
        TRANSPORT["mode"] = "stdio"
        log.info("Serving MCP over stdio")
        mcp.run("stdio")
        return

    TRANSPORT["mode"] = "http"
    app = mcp.streamable_http_app(
        streamable_http_path=f"/{CFG['token']}/mcp",
        stateless_http=True,
        # Access control is the secret token (in the path or a Bearer header); the Host header
        # varies with the tunnel/proxy, so DNS-rebinding host checks are off.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    host, port = CFG["host"], int(CFG["port"])
    log.info("Listening on http://%s:%s  (MCP: /<token>/mcp or /mcp + Bearer token; health: /healthz)", host, port)
    uvicorn.run(Gate(app, CFG["token"]), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
