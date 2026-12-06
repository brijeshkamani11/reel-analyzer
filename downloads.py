"""Download whole videos from any public link, with the user's choice of quality/format, merged
audio+video verified to be in sync, delivered as a file (and an expiring link for remote users)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

import yt_dlp

import discover
import health
import media
from config import CFG, FFMPEG, FFPROBE, HOME, fmt_ts, log

QUALITIES = {"2160p": 2160, "4k": 2160, "1440p": 1440, "1080p": 1080, "720p": 720, "480p": 480,
             "360p": 360, "240p": 240, "144p": 144}
CONTAINERS = ("mp4", "mkv", "webm", "auto")
MODES = ("video+audio", "video_only", "audio_only")
AUDIO_FORMATS = ("best", "mp3", "m4a", "opus", "wav", "flac")


def download_dir() -> Path:
    if CFG.get("download_dir"):
        d = Path(CFG["download_dir"]).expanduser()
    elif os.environ.get("REEL_ANALYZER_HOME"):
        d = HOME / "downloads"  # Docker / custom data dir: keep everything together
    else:
        d = Path.home() / "Downloads" / "Reel Analyzer"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------- options → yt-dlp

def normalize(opts: dict) -> dict:
    q = str(opts.get("quality") or "best").lower().replace(" ", "")
    if q not in QUALITIES and q not in ("best", "worst"):
        raise ValueError(f"quality must be best, worst or one of {', '.join(QUALITIES)}")
    mode = (opts.get("mode") or "video+audio").lower()
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    container = (opts.get("container") or "mp4").lower()
    if container not in CONTAINERS:
        raise ValueError(f"container must be one of {', '.join(CONTAINERS)}")
    af = (opts.get("audio_format") or ("mp3" if mode == "audio_only" else "best")).lower()
    if af not in AUDIO_FORMATS:
        raise ValueError(f"audio_format must be one of {', '.join(AUDIO_FORMATS)}")
    return {"quality": q, "mode": mode, "container": container, "audio_format": af,
            "subtitles": bool(opts.get("subtitles")), "format_id": (opts.get("format_id") or "").strip(),
            "start": opts.get("start"), "end": opts.get("end"), "item": int(opts.get("item") or 1)}


def ydl_options(o: dict, outdir: Path) -> dict:
    h = QUALITIES.get(o["quality"])
    pp: list[dict] = []
    sort: list[str] = []
    if o["format_id"]:
        fmt = o["format_id"]
    elif o["mode"] == "audio_only":
        fmt = "wa/w" if o["quality"] == "worst" else "ba/b"
        pp.append({"key": "FFmpegExtractAudio", "preferredcodec": o["audio_format"], "preferredquality": "0"})
    elif o["mode"] == "video_only":
        fmt = "wv*/w" if o["quality"] == "worst" else (f"bv*[height<={h}]/bv*" if h else "bv*")
    else:
        if o["quality"] == "worst":
            fmt = "wv*+wa/w"
        elif h:
            fmt = f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"
        else:
            fmt = "bv*+ba/b"
    if o["mode"] != "audio_only" and o["container"] == "mp4":
        sort = [f"res:{h}" if h else "res", "ext:mp4:m4a"]  # prefer streams that fit mp4 without re-encoding
    y = media.ydl_opts(True) | {
        "format": fmt,
        "outtmpl": str(outdir / "%(title).90B [%(id)s].%(ext)s"),
        "windowsfilenames": True,
        "concurrent_fragment_downloads": 4,  # HLS/DASH chunks in parallel
        "fixup": "detect_or_warn",
        "max_filesize": int(float(CFG.get("download_max_gb", 4)) * 1e9),
        "playlist_items": str(o["item"]) if o["item"] >= 1 else f"1:{discover.MAX_ENTRIES}",
        "postprocessors": pp,
    }
    if sort:
        y["format_sort"] = sort
    if o["mode"] != "audio_only" and o["container"] != "auto":
        y["merge_output_format"] = o["container"]
        pp.append({"key": "FFmpegVideoRemuxer", "preferedformat": o["container"]})
    if o["subtitles"] and o["mode"] != "audio_only":
        y |= {"writesubtitles": True, "subtitleslangs": ["en.*", "en", "-live_chat"]}
        pp.append({"key": "FFmpegEmbedSubtitle"})
    if o["start"] is not None or o["end"] is not None:
        from config import parse_time
        a = parse_time(o["start"]) if o["start"] is not None else 0
        b = parse_time(o["end"]) if o["end"] is not None else float("inf")
        y["download_ranges"] = yt_dlp.utils.download_range_func(None, [(a, b)])
        y["force_keyframes_at_cuts"] = True  # exact cut points; keeps A/V aligned at the clip start
    return y


# ---------------------------------------------------------------- A/V sync check + repair

def probe(path: Path) -> dict:
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries",
                        "stream=index,codec_type,codec_name,start_time,duration,width,height,r_frame_rate:"
                        "format=duration,size", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=120)
    return json.loads(r.stdout or "{}")


def sync_report(path: Path) -> dict:
    info = probe(path)
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    rep = {"has_video": bool(v), "has_audio": bool(a), "ok": True, "offset": 0.0, "dur_diff": None,
           "duration": float(info.get("format", {}).get("duration") or 0),
           "video": f"{v.get('codec_name')} {v.get('width')}x{v.get('height')}" if v else None,
           "audio": a.get("codec_name") if a else None}
    if v and a:
        def f(x):
            try:
                return float(x)
            except (TypeError, ValueError):
                return None
        vs, as_ = f(v.get("start_time")) or 0.0, f(a.get("start_time")) or 0.0
        rep["offset"] = round(as_ - vs, 3)
        vd, ad = f(v.get("duration")), f(a.get("duration"))
        if vd and ad:
            rep["dur_diff"] = round(ad - vd, 3)
        rep["ok"] = abs(rep["offset"]) <= 0.1 and (rep["dur_diff"] is None or abs(rep["dur_diff"]) <= 1.0)
    return rep


def fix_sync(path: Path, log_: list[str]) -> dict:
    """Try a lossless re-timestamp first, then resample audio to the video clock."""
    tries = [
        ("re-timestamped (lossless)", ["-map", "0", "-c", "copy", "-avoid_negative_ts", "make_zero",
                                       "-fflags", "+genpts"]),
        ("audio re-synced to video (audio re-encoded)", ["-map", "0", "-c:v", "copy", "-c:s", "copy",
                                                         "-af", "aresample=async=1:first_pts=0",
                                                         "-c:a", "aac", "-b:a", "192k"]),
    ]
    rep = sync_report(path)
    for label, args in tries:
        tmp = path.with_name(path.stem + ".fix" + path.suffix)
        r = subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(path), *args, str(tmp)],
                           capture_output=True, text=True, timeout=3600)
        if r.returncode or not tmp.exists():
            tmp.unlink(missing_ok=True)
            log_.append(f"↺ Sync repair '{label}' failed: {r.stderr[-160:]}")
            continue
        new = sync_report(tmp)
        if new["ok"]:
            tmp.replace(path)
            log_.append(f"↺ Audio/video were out of sync (offset {rep['offset']:+.2f}s); fixed: {label}")
            return new
        tmp.unlink(missing_ok=True)
    log_.append(f"⚠ Audio/video offset {rep['offset']:+.2f}s could not be fully fixed")
    return rep


# ---------------------------------------------------------------- expiring links

_links_lock = threading.Lock()
LINKS = HOME / "links.json"


def _load_links() -> dict:
    try:
        return json.loads(LINKS.read_text(encoding="utf-8"))
    except Exception:
        return {}


def make_link(path: Path) -> str:
    with _links_lock:
        links = {k: v for k, v in _load_links().items() if v["expires"] > time.time()}
        lid = secrets.token_urlsafe(24)
        links[lid] = {"path": str(path), "expires": time.time() + float(CFG.get("download_link_hours", 24)) * 3600}
        LINKS.write_text(json.dumps(links), encoding="utf-8")
        return lid


def resolve_link(lid: str) -> Path | None:
    v = _load_links().get(lid)
    if not v or v["expires"] < time.time():
        return None
    p = Path(v["path"])
    return p if p.is_file() else None


# ---------------------------------------------------------------- jobs

class DownloadJob:
    def __init__(self, url: str, opts: dict, key: str):
        self.url, self.opts, self.key = url, opts, key
        self.started, self.finished = time.time(), None
        self.stage = "queued"
        self.progress = ""
        self.log: list[str] = []
        self.attempts: list[str] = []
        self.files: list[dict] = []
        self.error: media.StageError | None = None
        self.done = threading.Event()
        self.title = ""
        self.dir = download_dir()

    def _hook(self, d: dict) -> None:
        if d.get("status") == "downloading":
            got = d.get("downloaded_bytes") or 0
            tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            frag = (f", chunk {d.get('fragment_index')}/{d.get('fragment_count')}"
                    if d.get("fragment_count") else "")
            pct = f"{got * 100 / tot:.0f}% of {tot / 1e6:.0f} MB" if tot else f"{got / 1e6:.0f} MB"
            spd = f", {d['speed'] / 1e6:.1f} MB/s" if d.get("speed") else ""
            eta = f", ~{int(d['eta'])}s left" if d.get("eta") else ""
            self.progress = f"{pct}{spd}{eta}{frag}"
        elif d.get("status") == "finished":
            self.progress = "download finished; merging/converting"

    def run(self) -> None:
        t0 = time.time()
        try:
            self.stage = "finding the video"
            info, use_url = discover.extract_any(self.url, self.attempts)
            self.title = info.get("title") or ""
            if info.get("is_live"):
                raise media.StageError("download", health.Failure(
                    "live", "This is a live stream that is still broadcasting.",
                    "Wait until the stream ends, then download the replay.", True, health.WHY.get("live", "")))
            if discover.is_drm(info):
                raise media.StageError("download", health.Failure(
                    "drm", "The publisher encrypts this video with DRM.",
                    "It can't be downloaded with this tool; use the publisher's own app/offline feature.",
                    False, health.WHY.get("drm", "")))
            for a in self.attempts:  # show the notable discovery steps (redirects, page-scan finds)
                if a.startswith(("Followed", "Video found via")):
                    self.log.append(f"✓ {a[:200]}")
            self.log.append(f"✓ Found: '{self.title[:70]}' via {info.get('extractor_key') or info.get('extractor')}"
                            f" ({time.time() - t0:.1f}s)")
            self.stage = "downloading"
            finals: list[str] = []
            y = ydl_options(self.opts, self.dir) | {
                "progress_hooks": [self._hook],
                "post_hooks": [lambda p: finals.append(p)],
            }
            t1 = time.time()
            with yt_dlp.YoutubeDL(y) as ydl:
                ret = ydl.download([info.get("webpage_url") or use_url])
            if not finals:
                raise RuntimeError(f"yt-dlp finished (code {ret}) but produced no file; it may exceed "
                                   f"download_max_gb ({CFG.get('download_max_gb', 4)} GB)")
            self.log.append(f"✓ Downloaded {len(finals)} file(s) ({time.time() - t1:.1f}s)")
            self.stage = "checking audio/video sync"
            for p in finals:
                p = Path(p)
                rep = sync_report(p)
                if rep["has_video"] and rep["has_audio"] and not rep["ok"]:
                    rep = fix_sync(p, self.log)
                self.files.append({"path": str(p), "size": p.stat().st_size, "sync": rep,
                                   "link": make_link(p)})
            ok = all(f["sync"]["ok"] for f in self.files)
            both = [f for f in self.files if f["sync"]["has_video"] and f["sync"]["has_audio"]]
            if both:
                self.log.append(("✓" if ok else "⚠") + " Audio/video sync verified" +
                                ("" if ok else " (see warnings)"))
            health.record("download_file", True, f"{self.title[:60]}")
            self.stage = "done"
        except media.StageError as e:
            self.error = e
            self.log.append(f"✗ {e.failure.kind}: {e.failure.message[:160]}")
            health.record("download_file", False, e.failure.message, e.failure.fix)
            self.stage = f"failed: {e.failure.kind}"
        except Exception as e:
            f = health.classify(e)
            if "max_filesize" in str(e).lower() or "larger than max-filesize" in str(e).lower():
                f = health.Failure("too_big", str(e)[:300], "Pick a lower quality or raise download_max_gb.",
                                   False, health.WHY.get("too_big", ""))
            self.error = media.StageError("download", f, self.attempts)
            self.log.append(f"✗ {f.kind}: {f.message[:160]}")
            health.record("download_file", False, f.message, f.fix)
            self.stage = f"failed: {f.kind}"
            log.exception("download job crashed") if f.kind == "unknown" else None
        finally:
            self.finished = time.time()
            self.done.set()


_jobs: dict[str, DownloadJob] = {}
_lock = threading.Lock()


def job_key(url: str, opts: dict) -> str:
    return hashlib.sha1((url.strip() + json.dumps(opts, sort_keys=True)).encode()).hexdigest()[:16]


def get_job(url: str, opts: dict, before_new=None) -> DownloadJob:
    key = job_key(url, opts)
    with _lock:
        j = _jobs.get(key)
        if j and (j.error is None or time.time() - (j.finished or 0) < 30):
            if j.error is None and j.files and not all(Path(f["path"]).exists() for f in j.files):
                pass  # files were deleted: download again
            else:
                return j
        if before_new:
            before_new()
        j = DownloadJob(url, opts, key)
        _jobs[key] = j
    threading.Thread(target=j.run, name=f"dl-{key}", daemon=True).start()
    return j


def human_size(n: int) -> str:
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"


def file_lines(j: DownloadJob, base_url: str | None) -> list[str]:
    out = []
    for f in j.files:
        s = f["sync"]
        p = Path(f["path"])
        desc = ", ".join(x for x in [s.get("video"), s.get("audio"), fmt_ts(s.get("duration") or 0)] if x)
        out.append(f"📁 {p.name}  ({human_size(f['size'])}; {desc})")
        out.append(f"   saved at: {p}")
        if base_url:
            from urllib.parse import quote
            out.append(f"   download link (expires in {CFG.get('download_link_hours', 24)} h): "
                       f"{base_url}/dl/{f['link']}/{quote(p.name)}")
        if s["has_video"] and s["has_audio"]:
            out.append(f"   A/V sync: {'OK' if s['ok'] else 'NOT fully in sync'} "
                       f"(start offset {s['offset']:+.2f}s"
                       + (f", length diff {s['dur_diff']:+.2f}s" if s.get("dur_diff") is not None else "") + ")")
    return out
