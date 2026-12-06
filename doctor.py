"""diagnose(): live check of every part and external service the connector depends on.

Each check reports OK / WARN / FAIL with what it found, why it matters and how to fix it.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import health
import jobs
import media
from config import CFG, FFMPEG, FFPROBE, HOME, NODE, find_whispercpp, gpu_model_path


def _tailscale() -> Path | None:
    for cand in (shutil.which("tailscale"), r"C:\Program Files\Tailscale\tailscale.exe",
                 "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        if cand and Path(cand).exists():
            return Path(cand)
    return None
YT_TEST = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"  # long-lived public video


def _r(name, state, detail, why="", fix=""):
    return {"name": name, "state": state, "detail": detail, "why": why, "fix": fix}


def _run(cmd, timeout=30):
    return subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=timeout, errors="replace")


# ---------------------------------------------------------------- individual checks

def check_server(started: float):
    detail = f"up {int(time.time() - started)} s"
    state, fix = "OK", ""
    logf = HOME / "server.log"
    if logf.exists():
        text = logf.read_text(encoding="utf-8", errors="replace")
        since = datetime.now() - timedelta(hours=24)
        crashes = [m for m in re.findall(r"==== exit (-?\d+) at (\S+) ====", text)
                   if m[0] not in ("0", "3") and datetime.fromisoformat(m[1]) > since]
        detail += f"; unexpected exits in last 24 h: {len(crashes)}"
        if crashes:
            state = "WARN"
            fix = "The supervisor restarted it automatically. If this keeps happening, check server.log."
    return _r("Server process", state, detail, "The connector only works while this process runs.", fix)


def check_binaries():
    out = []
    for name, path, why in (("ffmpeg", FFMPEG, "Needed to read video, audio and frames."),
                            ("ffprobe", FFPROBE, "Needed to measure video length.")):
        if not path:
            out.append(_r(name, "FAIL", "not found", why, "Install with: winget install Gyan.FFmpeg"))
            continue
        try:
            v = _run([path, "-version"]).stdout.splitlines()[0][:60]
            out.append(_r(name, "OK", v))
        except Exception as e:
            out.append(_r(name, "FAIL", str(e)[:120], why, "Reinstall FFmpeg."))
    if NODE:
        v = _run([NODE, "--version"]).stdout.strip()
        out.append(_r("Node.js", "OK", v))
    else:
        out.append(_r("Node.js", "WARN", "not found",
                      "YouTube requires solving a JavaScript challenge; without Node some videos fail.",
                      "Install Node.js LTS (winget install OpenJS.NodeJS.LTS) and restart the server."))
    return out


def check_disk():
    free = shutil.disk_usage(HOME).free / 1e9
    cache = jobs.cache_summary()
    state = "OK" if free > 5 else "WARN" if free > 1 else "FAIL"
    return _r("Disk space", state, f"{free:.1f} GB free; cache {cache['size_mb']} MB in {cache['videos']} videos",
              "Videos are downloaded and cached on disk." if state != "OK" else "",
              "Free up disk space or call maintenance(action='clear_cache')." if state != "OK" else "")


def check_ytdlp():
    s = health.ytdlp_status()
    if s.get("warning"):
        return _r("yt-dlp (downloader)", "WARN", f"version {s['version']}", s["warning"],
                  "Call maintenance(action='update_ytdlp').")
    return _r("yt-dlp (downloader)", "OK", f"version {s['version']} ({s.get('age_days', '?')} days old)")


def check_cookies():
    c = health.cookie_status()
    if c.get("not_configured"):
        return _r("Instagram sign-in (cookies)", "WARN", "not set up yet",
                  "Instagram Reels need a signed-in session; YouTube works without it.",
                  "python install.py --cookies <cookies.txt>  (Docker: REEL_COOKIES_FILE) — see README → Instagram sign-in.")
    if not c.get("ok"):
        return _r("Instagram sign-in (cookies)", "FAIL", c.get("problem", ""), health.WHY["auth"],
                  "Re-export instagram_cookies.txt (README → Instagram sign-in), then maintenance(action='restart_server').")
    d = (f"session valid for {c.get('session_expires_in_days')} more days; "
         f"file exported {c.get('exported_days_ago')} days ago")
    if c.get("warning"):
        return _r("Instagram sign-in (cookies)", "WARN", d, c["warning"], "Re-export cookies soon.")
    return _r("Instagram sign-in (cookies)", "OK", d)


def _live(name, url):
    t = time.time()
    try:
        notes: list[str] = []
        info, cap = media.fetch_info(url, False, notes)
        detail = f"read '{(info.get('title') or '')[:50]}' in {time.time() - t:.1f}s"
        if notes:
            return _r(name, "WARN", detail + "; " + "; ".join(notes), "It worked only through a fallback.", "")
        return _r(name, "OK", detail)
    except media.StageError as e:
        f = e.failure
        return _r(name, "FAIL", f"{f.kind}: {f.message[:160]}", f.why, f.fix)


def check_youtube():
    return _live("YouTube (live test)", YT_TEST)


def check_instagram():
    url = health.snapshot().get("last_ok_url", {}).get("instagram")
    if not url:
        return _r("Instagram (live test)", "WARN", "no Instagram link has worked yet, so there is nothing to re-test",
                  "", "Share any reel once; later checks will re-test it.")
    return _live("Instagram (live test)", url)


def check_gpu():
    if CFG.get("engine") == "cpu":
        return _r("GPU transcription", "WARN", "disabled in config (engine = cpu)", "", "")
    if not media.gpu_available():
        state = "FAIL" if CFG.get("engine") == "gpu" else "WARN"
        return _r("GPU transcription", state, "whisper.cpp or its model is not installed (CPU engine in use)",
                  "The CPU engine works but is slower and less accurate for non-English speech.",
                  "Run: python install.py   (it detects your GPU and sets this up)")
    wav = HOME / "selftest_1s.wav"
    if not wav.exists():
        _run([FFMPEG, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "1",
              "-c:a", "pcm_s16le", str(wav)])
    t = time.time()
    try:
        with media._gpu_lock:
            # no -np here: the device lines it would hide are how we confirm Vulkan is used
            r = _run([find_whispercpp(), "-m", gpu_model_path(), "-f", str(wav), "-dev", str(CFG["gpu_device"]),
                      "-nt"], timeout=120)
    except subprocess.TimeoutExpired:
        return _r("GPU transcription", "FAIL", "self-test timed out after 120 s",
                  "The GPU or its driver is stuck.", "Restart the PC; update the AMD driver if it repeats.")
    backend = re.search(r"using (Vulkan|CUDA|Metal|BLAS|SYCL)\d* backend", r.stderr)
    dev = (re.search(rf"ggml_vulkan: {CFG['gpu_device']} = ([^|]+)", r.stderr)
           or re.search(rf"Device {CFG['gpu_device']}: ([^,\n]+)", r.stderr))
    if r.returncode != 0 or not backend:
        return _r("GPU transcription", "FAIL", f"exit {r.returncode}; no GPU backend in use",
                  "Speech will fall back to the CPU engine (slower, less accurate).",
                  "Update the graphics driver; check gpu_device in config.json, or re-run python install.py.")
    name = dev.group(1).strip() if dev else backend.group(1)
    return _r("GPU transcription", "OK", f"{name} via {backend.group(1)} — self-test {time.time() - t:.1f}s")


def check_cpu_engine():
    found = list((HOME / "models").glob(f"models--Systran--faster-whisper-{CFG['whisper_model']}"))
    if found:
        return _r("CPU transcription (fallback)", "OK", f"faster-whisper {CFG['whisper_model']} model present")
    return _r("CPU transcription (fallback)", "WARN", "model not downloaded yet",
              "If the GPU fails, the first fallback will first download the model (~480 MB).", "")


def _probe(name: str, base: str):
    try:
        urllib.request.urlopen(f"{base.rstrip('/')}/diagnose-probe", timeout=15)
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:
        return _r(name, "FAIL", f"{base} is unreachable: {e}",
                  "Claude (web/phone) can't reach the server.", "Check the tunnel/proxy and the server's internet.")
    # wrong path on purpose: 404 proves the public address reaches this server without exposing the token
    return _r(name, "OK" if code == 404 else "WARN", f"{base} → server answered ({code})")


def check_public_access():
    name = "Public access (for claude.ai / phone)"
    if CFG.get("public_url"):
        return _probe(name, CFG["public_url"])
    ts = _tailscale()
    if not ts:
        return _r(name, "WARN", "no public address configured (no Tailscale; public_url not set)",
                  "Fine for Claude Code / Claude Desktop on this machine. claude.ai and the phone app need "
                  "a public HTTPS address.", "See README → 'Claude app / claude.ai'.")
    TAILSCALE = ts
    name = "Public access (Tailscale Funnel)"
    try:
        st = json.loads(_run([str(TAILSCALE), "status", "--json"]).stdout)
        host = (st.get("Self", {}).get("DNSName") or "").rstrip(".")
        online = st.get("Self", {}).get("Online")
        funnel = _run([str(TAILSCALE), "funnel", "status"]).stdout
    except Exception as e:
        return _r(name, "FAIL", f"tailscale not responding: {e}",
                  "claude.ai / the phone reach this PC through the Funnel address.", "Open Tailscale and make sure it's connected.")
    if not online:
        return _r(name, "FAIL", "Tailscale is logged out or offline",
                  "claude.ai / the phone can't reach this PC.", "Open Tailscale and log in.")
    if "Funnel on" not in funnel or str(CFG["port"]) not in funnel:
        return _r(name, "WARN", "Tailscale is installed but Funnel is off for this port",
                  "Only matters for claude.ai / the phone app.", f"Run: tailscale funnel --bg {CFG['port']}")
    return _probe(name, f"https://{host}")


def check_cloud():
    import delivery

    name = "Cloud delivery (rclone)"
    if not CFG.get("cloud_remote"):
        return _r(name, "OK", "not set up (optional: delivery='cloud')")
    ok, msg = delivery.cloud_ready()
    if not ok:
        return _r(name, "FAIL", msg, "delivery='cloud' won't work; downloads still use the server link.",
                  "Install rclone / set cloud_remote; see README → Getting the file to your phone fast.")
    root = CFG["cloud_remote"].split(":", 1)[0] + ":"
    try:
        r = _run([delivery.rclone_exe(), *delivery.rclone_config(), "about", root], timeout=45)
    except subprocess.TimeoutExpired:
        return _r(name, "WARN", "the cloud drive didn't answer within 45 s", "", "Check the PC's internet.")
    if r.returncode:
        err = " | ".join(l for l in r.stderr.splitlines() if "NOTICE" not in l)[-200:]
        return _r(name, "FAIL", f"can't reach {root} ({err})",
                  "The sign-in may have expired or been revoked.",
                  f"Reconnect: rclone --config \"{HOME / 'rclone.conf'}\" config reconnect {root}")
    free = next((l.split(":", 1)[1].strip() for l in r.stdout.splitlines() if l.startswith("Free")), "?")
    if "shared Google Drive client_id" in r.stderr:
        return _r(name, "WARN", f"{CFG['cloud_remote']} works ({free} free), but uses rclone's shared Google sign-in app",
                  "rclone's shared Google app is being retired during 2026 and may stop working suddenly.",
                  "Create your own free client ID (https://rclone.org/drive/#making-your-own-client-id), then "
                  f"rclone --config \"{HOME / 'rclone.conf'}\" config update {root.rstrip(':')} client_id <id> client_secret <secret>")
    return _r(name, "OK", f"{CFG['cloud_remote']} reachable ({free} free)")


# ---------------------------------------------------------------- run all

def run_all(started: float) -> str:
    checks = [lambda: check_server(started), check_binaries, check_disk, check_ytdlp, check_cookies,
              check_youtube, check_instagram, check_gpu, check_cpu_engine, check_public_access, check_cloud]
    results = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for r in pool.map(lambda f: f(), checks):
            results += r if isinstance(r, list) else [r]
    icon = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌"}
    lines = ["Reel Analyzer — full live check of every part it depends on:", ""]
    for r in results:
        lines.append(f"{icon[r['state']]} {r['name']}: {r['detail']}")
        if r["state"] != "OK" and r["why"]:
            lines.append(f"     why it matters: {r['why']}")
        if r["state"] != "OK" and r["fix"]:
            lines.append(f"     fix: {r['fix']}")
    n = {s: sum(1 for r in results if r["state"] == s) for s in ("OK", "WARN", "FAIL")}
    lines += ["", f"Overall: {n['OK']} OK, {n['WARN']} warnings, {n['FAIL']} failures."]
    if n["FAIL"]:
        lines.append("Something is broken: tell the user which part, why it matters, and the fix above.")
    for r in results:
        health.record(f"diagnose:{r['name']}", r["state"] == "OK", "" if r["state"] == "OK" else r["detail"], r["fix"])
    return "\n".join(lines)
