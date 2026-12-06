"""Download, transcription and visual analysis, each with retries and fallbacks."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

import health
from config import CFG, FFMPEG, FFPROBE, HOME, NODE, find_whispercpp, fmt_ts, gpu_model_path, log

Seg = tuple[float, float, str]  # (start s, end s, text)

FAST_PATH_HOSTS = {  # handled directly; any other public link goes through discover.py
    "instagram.com", "www.instagram.com", "m.instagram.com",
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
}


def is_fast_path(url: str) -> bool:
    return (urlparse(url.strip()).hostname or "").lower() in FAST_PATH_HOSTS


class StageError(Exception):
    """A stage failed after all retries/fallbacks; carries the classified failure."""

    def __init__(self, stage: str, failure: health.Failure, attempts: list[str] | None = None):
        super().__init__(failure.message)
        self.stage, self.failure, self.attempts = stage, failure, attempts or []


def validate_url(url: str) -> str:
    """Any public http(s) link. Links that resolve to private/local addresses are refused."""
    import urlsafe

    url = url.strip()
    if is_fast_path(url):
        return url
    try:
        urlsafe.check_public(url)
    except urlsafe.UnsafeURL as e:
        raise StageError("input", health.classify(str(e))) from None
    return url


# ================================================================ download

def ydl_opts(use_cookies: bool = True) -> dict:
    opts: dict = {
        "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
        "socket_timeout": 20, "retries": 10, "fragment_retries": 10, "extractor_retries": 3,
    }
    if FFMPEG:
        opts["ffmpeg_location"] = str(Path(FFMPEG).parent)
    if NODE:  # YouTube needs a JS runtime to solve its player challenges
        opts["js_runtimes"] = {"node": {"path": NODE}}
    if use_cookies:
        if CFG.get("cookies_file"):
            opts["cookiefile"] = CFG["cookies_file"]
        elif CFG.get("cookies_browser"):
            opts["cookiesfrombrowser"] = (CFG["cookies_browser"],)
    return opts


def _has_cookies() -> bool:
    return bool(CFG.get("cookies_file") or CFG.get("cookies_browser"))


def site_cookies(domain: str) -> dict:
    """name -> value of the user's cookies for a site (cookies_file or browser), via yt-dlp's loader,
    for direct API reads such as Instagram photo posts."""
    if not _has_cookies():
        return {}
    try:
        with yt_dlp.YoutubeDL(ydl_opts(True)) as y:
            return {c.name: c.value for c in y.cookiejar if domain in (c.domain or "")}
    except Exception as e:
        log.warning("could not load cookies for %s: %s", domain, e)
        return {}


def robust(call, notes: list[str], what: str, attempts: list[str] | None = None):
    """Run call(opts) with: one quick retry for transient errors, then (for auth errors) one
    attempt without cookies, since a public post may still load. Every attempt is logged in
    `attempts` (shown to the user on failure). Raises StageError."""
    attempts = attempts if attempts is not None else []
    variants = [True] + ([False] if _has_cookies() else [])
    last: health.Failure | None = None
    for use_cookies in variants:
        for attempt in range(2):
            label = f"{what} ({'with' if use_cookies else 'without'} your cookies, try {attempt + 1})"
            t = time.time()
            try:
                result = call(ydl_opts(use_cookies))
                if attempts:  # earlier attempts failed: say what finally worked
                    attempts.append(f"{label}: OK after {time.time() - t:.1f}s")
                if not use_cookies:
                    notes.append(f"{what}: worked only WITHOUT your Instagram cookies; they may be expired.")
                return result
            except Exception as e:
                last = health.classify(e)
                attempts.append(f"{label}: failed after {time.time() - t:.1f}s ({last.kind})")
                log.warning("%s failed (%s, cookies=%s, try %d): %s", what, last.kind, use_cookies, attempt + 1, last.message[:200])
                if attempt == 0 and last.kind in ("network", "unknown"):
                    time.sleep(3)
                    continue
                break
        if last and last.kind != "auth":
            break
        if last and use_cookies and len(variants) > 1:
            attempts.append("→ sign-in was rejected, so trying once without cookies in case the post is public")
    raise StageError("download", last or health.classify(f"{what} failed"), attempts)


def pick_caption(info: dict) -> tuple[str, str] | None:
    """Return (lang, vtt_url) for the best existing YouTube caption track, if any."""
    lang = (info.get("language") or "").split("-")[0]
    subs = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}

    def vtt(tracks):
        for t in tracks or []:
            if t.get("ext") == "vtt":
                return t.get("url")
        return None

    for key in [k for k in (lang, "en") if k]:
        for k, tracks in subs.items():
            if k.split("-")[0] == key and (u := vtt(tracks)):
                return k, u
    for k, tracks in auto.items():  # original-language auto captions
        if k.endswith("-orig") and (u := vtt(tracks)):
            return k, u
    if lang and (u := vtt(auto.get(lang))):
        return lang, u
    return None


_TAG = re.compile(r"<[^>]+>")


def _vtt_time(s: str) -> float:
    parts = [float(x) for x in s.strip().split()[0].split(":")]
    return sum(v * 60**i for i, v in enumerate(reversed(parts)))


def parse_vtt(text: str) -> list[Seg]:
    out: list[Seg] = []
    prev: list[str] = []  # auto-captions repeat the previous cue's line at the top of the next
    span, cue = None, []

    def flush():
        nonlocal prev
        if span and cue:
            out.append((span[0], span[1], " ".join(cue)))
            prev = cue

    for line in text.splitlines():
        if "-->" in line:
            flush()
            a, b = line.split("-->")
            span, cue = (_vtt_time(a), _vtt_time(b)), []
            continue
        clean = _TAG.sub("", line).strip()
        if not clean or clean.startswith(("WEBVTT", "Kind:", "Language:")) or span is None:
            continue
        if clean in prev or clean in cue:
            continue
        cue.append(clean)
    flush()
    return out


def get_caption(info: dict, notes: list[str]) -> tuple[str, list[Seg]] | None:
    """The site's own captions (YouTube and others), if any. Optional: failures fall back to Whisper."""
    c = pick_caption(info)
    if not c:
        return None
    try:
        import urlsafe
        urlsafe.check_public(c[1])
        with yt_dlp.YoutubeDL(ydl_opts(True)) as ydl:  # same cookies/headers as the page read
            raw = ydl.urlopen(c[1]).read().decode("utf-8", "replace")
        segs = parse_vtt(raw)
        return (c[0], segs) if segs else None
    except Exception as e:
        notes.append(f"Site captions couldn't be fetched ({health.classify(e).kind}); used speech recognition instead.")
        return None


def fetch_info(url: str, want_captions: bool, notes: list[str],
               attempts: list[str] | None = None, item: int = 1) -> tuple[dict, tuple[str, list[Seg]] | None]:
    """THE page reader for every site (used by analyze_video, download_video, find_videos, diagnose):
    redirects + page scan + impersonation (discover.extract_any), one video picked when a page has
    several, DRM/live/length checks, and the site's captions when wanted."""
    import discover

    attempts = attempts if attempts is not None else []
    info, used = discover.extract_any(url, attempts)
    info = discover.single_video(info, attempts, notes, item)
    info.setdefault("webpage_url", used)
    if info.get("is_live"):
        raise StageError("download", health.Failure(
            "live", "This is a live stream that is still broadcasting.",
            "Wait until the stream ends, then use the replay link.", True, health.WHY["live"]), attempts)
    if discover.is_drm(info):
        raise StageError("download", health.Failure(
            "drm", "The publisher encrypts this video with DRM.",
            "It can't be analyzed or downloaded with this tool; use the publisher's own app.", False,
            health.WHY["drm"]), attempts)
    dur = info.get("duration") or 0
    if dur and dur > CFG["max_duration_seconds"]:
        raise StageError("download", health.classify(
            f"Video is {fmt_ts(dur)} long; the limit is {fmt_ts(CFG['max_duration_seconds'])}."), attempts)
    caption = get_caption(info, notes) if want_captions else None
    return info, caption


def fetch_files(target: str, formats: list[tuple[str, list[str]]], extra: dict, notes: list[str],
                attempts: list[str], label: str) -> list[Path]:
    """THE file fetcher (used by analyze_video and download_video). Tries each (format, sort) in order;
    each try gets robust()'s network retry and without-cookies retry. Returns the final files
    (after merging/converting)."""
    last: StageError | None = None
    for i, (fmt, sort) in enumerate(formats):
        finals: list[str] = []

        def call(opts, fmt=fmt, sort=sort):
            finals.clear()
            o = opts | extra | {"format": fmt, "post_hooks": [finals.append]}
            if sort:
                o["format_sort"] = sort
            with yt_dlp.YoutubeDL(o) as ydl:
                ydl.download([target])
            files = [Path(p) for p in finals if Path(p).is_file()]
            if not files:
                raise RuntimeError("Download produced no file (it may be larger than download_max_gb).")
            return files

        tag = f" (format option {i + 1} of {len(formats)})" if len(formats) > 1 else ""
        try:
            files = robust(call, notes, label + tag, attempts)
            if i:
                notes.append(f"Preferred format failed; used fallback format #{i + 1} ({fmt}).")
            return files
        except StageError as e:
            last = e
            if e.failure.kind not in ("extractor_broken", "unknown"):
                break  # auth/unavailable/rate limits won't be fixed by another format
            if i + 1 < len(formats):
                attempts.append("→ trying a different format")
    raise last  # type: ignore[misc]


def download_video(info: dict, url: str, workdir: Path, need_audio: bool, notes: list[str],
                   attempts: list[str] | None = None) -> Path:
    """analyze_video's preset for fetch_files: a light copy (~720p, modest bitrate) for watching."""
    for old in workdir.glob("video.*"):
        old.unlink(missing_ok=True)
    # "res" is the SHORT side, so this works for portrait reels too.
    formats = [
        ("bv*+ba/b" if need_audio else "bv*/b", ["res:720", "br:600"]),
        ("b", ["res:720"]),  # single progressive file
        ("bv*+ba/b", []),  # anything at all
    ]
    extra = {"merge_output_format": "mp4", "outtmpl": str(workdir / "video.%(ext)s")}
    return fetch_files(info.get("webpage_url") or url, formats, extra, notes,
                       attempts if attempts is not None else [], "Downloading the video")[0]


def probe_duration(path: Path) -> float:
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=60,
        )
        return float(out.stdout.strip() or 0)
    except Exception:
        return 0.0


# ================================================================ transcription

_model = None
_model_lock = threading.Lock()
_gpu_lock = threading.Lock()  # one GPU job at a time (4 GB VRAM)


def get_cpu_model():
    global _model
    with _model_lock:
        if _model is None:
            from faster_whisper import WhisperModel

            t = time.time()
            _model = WhisperModel(CFG["whisper_model"], device="cpu", compute_type="int8",
                                  cpu_threads=int(CFG["cpu_threads"]), download_root=str(HOME / "models"))
            log.info("Loaded CPU whisper model %s in %.1fs", CFG["whisper_model"], time.time() - t)
        return _model


def gpu_available() -> bool:
    exe = find_whispercpp()
    return (CFG.get("engine") in ("gpu", "auto") and bool(exe) and Path(exe).is_file()
            and Path(gpu_model_path()).is_file())


def _wav(path: Path) -> Path:
    wav = path.with_name("audio.wav")
    if not wav.exists():
        subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", str(wav)], capture_output=True, stdin=subprocess.DEVNULL, timeout=600, check=True)
    return wav


def transcribe_gpu(path: Path, duration: float) -> tuple[list[Seg], str]:
    wav = _wav(path)
    if wav.stat().st_size < 3300:  # header + < 0.1 s
        return [], "n/a (no audio track)"
    base = path.with_name("whisper")
    cmd = [find_whispercpp(), "-m", gpu_model_path(), "-f", str(wav), "-l", "auto",
           "-t", str(CFG["cpu_threads"]), "-dev", str(CFG["gpu_device"]),
           "-bs", str(CFG["gpu_beam_size"]), "-mc", "0", "-np", "-oj", "-of", str(base)]
    if CFG.get("gpu_no_fallback", True):
        cmd.append("-nf")
    timeout = max(120.0, duration * float(CFG.get("gpu_timeout_factor", 2.0)))
    with _gpu_lock:
        r = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
    out = base.with_suffix(".json")
    if r.returncode != 0 or not out.exists():
        raise RuntimeError(f"whisper.cpp exited {r.returncode}: {r.stderr.decode('utf-8', 'replace')[-400:]}")
    data = json.loads(out.read_bytes().decode("utf-8", "replace"))
    segs: list[Seg] = []
    last = ""
    for seg in data.get("transcription", []):
        a, b = seg["offsets"]["from"], seg["offsets"]["to"]
        text = seg["text"].replace("�", "").strip()
        if b <= a or not text or text == last:  # zero-length fragments / repeats
            continue
        segs.append((a / 1000, b / 1000, text))
        last = text
    return segs, data.get("result", {}).get("language", "?")


def transcribe_cpu(path: Path) -> tuple[list[Seg], str]:
    import numpy as np

    out = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000",
                          "-f", "s16le", "-"], capture_output=True, stdin=subprocess.DEVNULL, timeout=600, check=True)
    audio = np.frombuffer(out.stdout, np.int16).astype(np.float32) / 32768.0
    if audio.size < 1600:
        return [], "n/a (no audio track)"

    def run(vad: bool):
        segments, info = get_cpu_model().transcribe(audio, vad_filter=vad, beam_size=1,
                                                    condition_on_previous_text=False)
        return [(s.start, s.end, s.text.strip()) for s in segments if s.text.strip()], info

    lines, info = run(True)
    note = ""
    if not lines:  # voice filter drops singing / speech over loud music; retry without it
        lines, info = run(False)
        if lines:
            note = " [no clear speech found; this pass may be song lyrics or misheard noise]"
    return lines, f"{info.language} (p={info.language_probability:.2f}){note}"


def transcribe(path: Path, duration: float, notes: list[str]) -> tuple[list[Seg], str, str]:
    """GPU first; on any GPU failure or timeout, fall back to the CPU engine."""
    if gpu_available():
        try:
            segs, lang = transcribe_gpu(path, duration)
            health.record("transcribe_gpu", True)
            return segs, lang, f"whisper.cpp GPU {Path(gpu_model_path()).stem}"
        except Exception as e:
            kind = "timed out" if isinstance(e, subprocess.TimeoutExpired) else "failed"
            fix = ("Check the GPU driver; if it persists set engine to 'cpu' in config.json. "
                   "Rebuild steps are in README.md.")
            health.record("transcribe_gpu", False, f"{kind}: {e}", fix)
            notes.append(f"GPU transcription {kind}; used the CPU engine instead (slower, less accurate for Hindi).")
    elif CFG.get("engine") == "gpu":
        notes.append("GPU engine files are missing; used the CPU engine.")
    try:
        segs, lang = transcribe_cpu(path)
        health.record("transcribe_cpu", True)
        return segs, lang, f"faster-whisper CPU {CFG['whisper_model']}"
    except Exception as e:
        f = health.classify(e)
        health.record("transcribe_cpu", False, f.message, "See server.log.")
        raise StageError("transcribe", f)


# ================================================================ visuals

def auto_frame_limit(duration: float) -> int:
    return 16 if duration <= 90 else 20 if duration <= 600 else 24


def visual_signal(path: Path, cache: Path):
    """32x32 grayscale thumbnails at sample_fps (cached as thumbs.npy)."""
    import numpy as np

    fps = float(CFG.get("sample_fps", 4))
    npy = cache / f"thumbs_{fps:g}.npy"
    if npy.exists():
        return np.load(npy), fps
    r = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-i", str(path), "-an",
                        "-vf", f"fps={fps},scale=32:32,format=gray", "-f", "rawvideo", "-"],
                       capture_output=True, stdin=subprocess.DEVNULL, timeout=900)
    n = len(r.stdout) // 1024
    if n == 0:
        raise RuntimeError(f"no frames decoded: {r.stderr.decode('utf-8', 'replace')[-300:]}")
    thumbs = np.frombuffer(r.stdout[: n * 1024], np.uint8).reshape(n, 1024).astype(np.int16)
    np.save(npy, thumbs)
    return thumbs, fps


def keyframes(thumbs, fps: float, change: float) -> list[dict]:
    """Keep a frame whenever the picture has drifted `change` from the last kept one (catches hard
    cuts AND gradual transitions/pans), placed at the steadiest moment just after the change."""
    import numpy as np

    step = np.r_[0, np.abs(np.diff(thumbs, axis=0)).mean(axis=1)]
    cut_level = float(CFG.get("cut_threshold", 20))
    settle = max(1, int(fps * 1.5))
    kept = [{"start": 0.0, "i": 0, "kind": "start"}]
    ref, i = thumbs[0], 1
    while i < len(thumbs):
        if np.abs(thumbs[i] - ref).mean() >= change:
            window = range(i, min(i + settle, len(thumbs)))
            j = min(window, key=lambda k: step[k + 1] if k + 1 < len(step) else 0)
            kept.append({"start": i / fps, "i": j, "kind": "cut" if step[i] >= cut_level else "change"})
            ref, i = thumbs[j], j + 1
        else:
            i += 1
    for k in kept:
        k["t"] = k["i"] / fps + 0.5 / fps
    return kept


def add_fills(points: list[dict], duration: float) -> list[dict]:
    gap_max = float(CFG.get("fill_gap_seconds", 12))
    out = []
    bounds = points + [{"start": duration, "t": duration}]
    for p, q in zip(bounds, bounds[1:]):
        out.append(p)
        gap = q["start"] - p["t"]
        if gap > gap_max:
            k = int(gap // gap_max)
            for j in range(1, k + 1):
                t = p["t"] + gap * j / (k + 1)
                out.append({"start": t, "t": t, "kind": "fill"})
    return out


def reduce_points(points: list[dict], limit: int) -> list[dict]:
    pts = sorted(points, key=lambda p: p["start"])
    while len(pts) > limit and len(pts) > 1:
        i = min(range(1, len(pts)), key=lambda k: pts[k]["start"] - pts[k - 1]["start"])
        drop = i if (pts[i]["kind"] == "fill" or pts[i - 1]["kind"] != "fill" or i - 1 == 0) else i - 1
        pts.pop(drop)
    return pts


def even_points(duration: float, n: int) -> list[dict]:
    return [{"start": duration * i / n, "t": duration * (i + 0.5) / n, "kind": "start" if i == 0 else "fill"}
            for i in range(n)]


def plan_shots(path: Path, duration: float, limit: int, cache: Path, notes: list[str]) -> tuple[list[dict], int | None]:
    try:
        thumbs, fps = visual_signal(path, cache)
        change = float(CFG.get("change_threshold", 14))
        shots = keyframes(thumbs, fps, change)
        raw = len(shots) - 1
        while len(shots) > limit and change < 120:
            change *= 1.25
            shots = keyframes(thumbs, fps, change)
        health.record("visuals", True)
        return reduce_points(add_fills(shots, duration), limit), raw
    except Exception as e:
        health.record("visuals", False, str(e), "See server.log; frames fell back to even spacing.")
        notes.append("Change detection failed; frames are evenly spaced instead.")
        return even_points(duration, min(limit, 8)), None


def still(path: Path, t: float, cache: Path, side: int | None = None) -> Path | None:
    """One JPEG at time t (cached by timestamp)."""
    side = side or int(CFG["frame_long_side_px"])
    jpg = cache / f"frame_{int(t * 1000):08d}_{side}.jpg"
    if jpg.exists():
        return jpg
    scale = f"scale='if(gt(iw,ih),{side},-2)':'if(gt(iw,ih),-2,{side})'"
    for seek in (t, max(0.0, t - 0.5)):  # retry slightly earlier (seeking past the last frame)
        subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-ss", f"{seek:.3f}", "-i", str(path), "-frames:v", "1",
                        "-vf", scale, "-q:v", "4", "-y", str(jpg)], capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
        if jpg.exists() and jpg.stat().st_size > 0:
            return jpg
    return None


def stills(path: Path, shots: list[dict], cache: Path, side: int | None = None) -> list[dict]:
    def one(s):
        p = still(path, s["t"], cache, side)
        return s | {"jpg": str(p)} if p else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [s for s in pool.map(one, shots) if s]
