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

mcp = MCPServer(
    name="reel-analyzer",
    title="Reel Analyzer",
    instructions=(
        "Use analyze_video whenever the user shares an Instagram Reel, YouTube Short or YouTube "
        "video link and wants it watched, summarized, transcribed or explained. The result is a "
        "timeline: one frame per visual change with the speech heard during it placed right before "
        "it. Describe what is shown while each line is said and read on-screen text from frames.\n"
        "For follow-up questions about a moment that no frame covers, or small on-screen text, call "
        "look_closer with a time range instead of guessing. Results are cached per link for 24 h, so "
        "repeat calls are fast.\n"
        "Tools: analyze_video (watch), look_closer (zoom into a time range), status (quick health "
        "summary), diagnose (full live check of every dependency: Instagram, YouTube, GPU, CPU fallback, "
        "ffmpeg, Node, disk, cookies, Tailscale public access), maintenance (update_ytdlp / "
        "clear_cache / restart_server).\n"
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


@mcp.tool(
    title="Analyze video",
    description=(
        "Watch an Instagram Reel or YouTube video/Short from its link. Returns metadata and a "
        "time-synced timeline: a frame for each visual change (cuts, transitions, new elements) with "
        "the timestamped speech heard during it. frames: max frames, 0 = automatic (16 reels, 20 up to "
        "10 min, 24 longer; max 32). prefer_captions: use YouTube's own captions when available. "
        "Long videos may return a partial result first: call again with the same link to get the rest."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
)
async def analyze_video(url: str, frames: int = 0, prefer_captions: bool = True,
                        ctx: Context = None) -> list:
    t0 = time.time()
    deadline = t0 + float(CFG["tool_time_budget_seconds"])
    try:
        media.validate_url(url)
    except media.StageError as e:
        raise ToolError(failure_text("input", e.failure))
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
    return ["\n".join(header_lines(job, extra))] + build_timeline(shots, segs, job.duration)


@mcp.tool(
    title="Look closer at a moment",
    description=(
        "Zoom into part of a video already shared (or any supported link): returns evenly spaced, "
        "higher-resolution frames between start and end plus the exact speech in that range. Use it for "
        "follow-up questions about a specific moment, fast cuts, or small on-screen text. start/end accept "
        "seconds (12.5) or m:ss ('0:12'). frames: 1-16 (default 8)."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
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
    title="Connector health status",
    description=(
        "Health report for the Reel Analyzer connector: transcription engines, Instagram cookies "
        "(expiry), yt-dlp version, cache, last success/failure of each stage and recent errors with "
        "how to fix them. check_url (optional): also test reading that link's page right now."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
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
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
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
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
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
                                cwd=cwd, capture_output=True, text=True, timeout=300)
            r2 = subprocess.run([uv, "sync"], cwd=cwd, capture_output=True, text=True, timeout=600)
            ver = subprocess.run([sys.executable, "-c", "import yt_dlp.version as v; print(v.__version__)"],
                                 capture_output=True, text=True, timeout=60)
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
            if path == "/healthz":
                return await self._reply(send, 200, {"ok": True, "uptime_s": int(time.time() - STARTED),
                                                     "gpu": media.gpu_available()})
            if path == "/mcp":
                auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode()
                if not hmac.compare_digest(auth.encode(), f"Bearer {self.token}".encode()):
                    return await self._reply(send, 401, {"error": "missing or wrong 'Authorization: Bearer <token>'"})
                new = f"/{self.token}/mcp"
                scope = dict(scope, path=new, raw_path=new.encode())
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
    jobs.prune_cache()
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
