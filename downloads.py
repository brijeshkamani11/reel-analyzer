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
    y = {  # base options (cookies, Node, retries) are added by media.fetch_files
        "format": fmt,
        "outtmpl": str(outdir / "%(title).90B [%(id)s].%(ext)s"),
        "windowsfilenames": True,
        "concurrent_fragment_downloads": 4,  # HLS/DASH chunks in parallel
        "fixup": "detect_or_warn",
        "max_filesize": int(float(CFG.get("download_max_gb", 4)) * 1e9),
        "postprocessors": pp,
    }
    if o["item"] == 0:  # every video on a page/playlist
        y["playlist_items"] = f"1:{discover.MAX_ENTRIES}"
        y["noplaylist"] = False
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
                       capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=120)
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
    """Repair an audio/video offset, cheapest and most portable approach first:
    1. shift the audio by the measured offset (lossless remux with -itsoffset)
    2. regenerate timestamps (lossless)
    3. resample the audio to the video clock (audio re-encoded)
    Every attempt has a time limit, so a stuck ffmpeg (seen with some ffmpeg builds) can't hang the job."""
    rep = sync_report(path)
    src = str(path)
    tries = []
    if rep["offset"]:
        tries.append(("audio shifted by the measured offset (lossless)",
                      ["-i", src, "-itsoffset", f"{-rep['offset']:.3f}", "-i", src,
                       "-map", "0:v", "-map", "1:a", "-map", "0:s?", "-c", "copy"]))
    tries += [
        ("re-timestamped (lossless)", ["-i", src, "-map", "0", "-c", "copy", "-avoid_negative_ts", "make_zero"]),
        ("audio re-synced to video (audio re-encoded)", ["-i", src, "-map", "0", "-c:v", "copy", "-c:s", "copy",
                                                         "-af", "aresample=async=1:first_pts=0",
                                                         "-c:a", "aac", "-b:a", "192k"]),
    ]
    limit = max(60.0, 6 * (rep.get("duration") or 60) + 30)  # seconds per attempt
    for label, args in tries:
        tmp = path.with_name(path.stem + ".fix" + path.suffix)
        try:
            r = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", *args, str(tmp)],
                               capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=limit)
        except subprocess.TimeoutExpired:
            tmp.unlink(missing_ok=True)
            log_.append(f"↺ Sync repair '{label}' took over {int(limit)}s and was stopped; trying the next method")
            continue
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
    """A link that works as long as the file is kept (until downloaded + 24 h, max download_unfetched_max_days)."""
    with _links_lock:
        links = {k: v for k, v in _load_links().items() if v["expires"] > time.time() and Path(v["path"]).exists()}
        lid = secrets.token_urlsafe(24)
        life = float(CFG.get("download_unfetched_max_days", 7)) * 86400 + \
            float(CFG.get("download_keep_hours_after_fetch", 24)) * 3600
        links[lid] = {"path": str(path), "expires": time.time() + life}
        LINKS.write_text(json.dumps(links), encoding="utf-8")
        return lid


def resolve_link(lid: str) -> Path | None:
    v = _load_links().get(lid)
    if not v or v["expires"] < time.time():
        return None
    p = Path(v["path"])
    return p if p.is_file() else None


def prune_links() -> int:
    with _links_lock:
        links = _load_links()
        keep = {k: v for k, v in links.items() if v["expires"] > time.time() and Path(v["path"]).exists()}
        if len(keep) != len(links):
            LINKS.write_text(json.dumps(keep), encoding="utf-8")
        return len(links) - len(keep)


# ---------------------------------------------------------------- reuse (shared with analyze_video)

_index_lock = threading.Lock()
INDEX = HOME / "download_index.json"


def video_key(url: str) -> str:
    import jobs
    return jobs.video_key(url)


def _load_index() -> dict:
    try:
        return json.loads(INDEX.read_text(encoding="utf-8"))
    except Exception:
        return {}


def remember(url: str, opts: dict, files: list[dict], title: str, remote: bool = True,
             key: str | None = None) -> None:
    """Record a finished download. remote=True: made for a remote user (phone / claude.ai over HTTP),
    so the retention rules apply; remote=False: a local user's own saved file, never auto-deleted.
    key: group under this video (for edits of files whose original link wasn't recorded)."""
    key = key or video_key(url)
    with _index_lock:
        idx = _load_index()
        entries = [e for e in idx.get(key, []) if e["opts"] != opts]
        entries.append({"opts": opts, "title": title, "created": time.time(), "remote": remote, "url": url,
                        "files": [{"path": f["path"], "sync": f["sync"], "fetched": None} for f in files]})
        idx[key] = entries[-10:]
        INDEX.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")


def file_id(path: Path | str) -> str:
    """Short stable ID for a downloaded file, used by deliver()/my_files()."""
    return hashlib.sha1(str(path).encode()).hexdigest()[:10]


def list_files() -> list[dict]:
    """Every downloaded file still on disk, newest first, with its index entry."""
    out = []
    for key, entries in _load_index().items():
        for e in entries:
            for f in e["files"]:
                p = Path(f["path"])
                if p.is_file():
                    out.append({"id": file_id(p), "key": key, "path": p, "title": e["title"], "opts": e["opts"],
                                "url": e.get("url", ""),
                                "created": e.get("created", 0), "remote": e.get("remote", True),
                                "fetched": f.get("fetched"), "cloud": f.get("cloud"), "cloud_at": f.get("cloud_at"),
                                "sync": f.get("sync", {})})
    return sorted(out, key=lambda x: x["created"], reverse=True)


def free_path(path: Path, key: str) -> Path:
    """A path to write a new file for video `key` without replacing anything else: `path` itself when it's free or
    already holds this video's own earlier output (rewriting it gives the same file again), otherwise the first free
    `name (2).ext`, `name (3).ext`, ... The download folder is shared with the user's own files and with other
    videos that have the same title."""
    own = {f["path"] for f in list_files() if f["key"] == key}
    candidate, n = path, 1
    while candidate.exists() and candidate not in own:
        n += 1
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
    return candidate


def find_file(fid: str = "", url: str = "") -> dict | None:
    """By file ID, or the newest full download of a link (falls back to any download of it)."""
    files = list_files()
    if fid:
        return next((f for f in files if f["id"] == fid.strip()), None)
    if url:
        mine = [f for f in files if f["key"] == video_key(url)]
        full = [f for f in mine if f["opts"].get("mode") == "video+audio" and f["opts"].get("start") is None]
        return (full or mine or [None])[0]
    return None


def set_file_field(path: Path, **fields) -> None:
    with _index_lock:
        idx = _load_index()
        for entries in idx.values():
            for e in entries:
                for f in e["files"]:
                    if Path(f["path"]) == path:
                        f.update(fields)
        INDEX.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")


def mark_fetched(path: Path) -> None:
    """The user started downloading this file through its link: start the 24 h deletion clock."""
    with _index_lock:
        idx = _load_index()
        changed = False
        for entries in idx.values():
            for e in entries:
                for f in e["files"]:
                    if Path(f["path"]) == path and not f.get("fetched"):
                        f["fetched"] = time.time()
                        changed = True
        if changed:
            INDEX.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")


def cleanup_downloads(now: float | None = None) -> list[str]:
    """Retention for files made for remote users:
      - not downloaded yet → kept (up to download_unfetched_max_days, so forgotten files don't pile up)
      - downloaded through its link → deleted download_keep_hours_after_fetch (24 h) later
    Local users' files (stdio / same computer) are their own saves and are never touched."""
    now = now or time.time()
    keep_after = float(CFG.get("download_keep_hours_after_fetch", 24)) * 3600
    max_unfetched = float(CFG.get("download_unfetched_max_days", 7)) * 86400
    removed: list[str] = []
    with _index_lock:
        idx = _load_index()
        for key in list(idx):
            kept_entries = []
            for e in idx[key]:
                if e.get("remote", True):
                    for f in e["files"]:
                        p = Path(f["path"])
                        if f.get("keep_until", 0) > now:  # the user asked to keep it longer
                            continue
                        fetched = f.get("fetched")
                        expired = (fetched and now - fetched > keep_after) or \
                                  (not fetched and now - e.get("created", now) > max_unfetched)
                        if expired and p.exists():
                            try:
                                p.unlink()
                                removed.append(p.name)
                            except OSError as err:
                                log.warning("couldn't delete %s: %s", p, err)
                if any(Path(f["path"]).exists() for f in e["files"]):
                    kept_entries.append(e)
            if kept_entries:
                idx[key] = kept_entries
            else:
                idx.pop(key)
        INDEX.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
    return removed


def previous_downloads(url: str) -> list[dict]:
    """Earlier downloads of this video whose files still exist (newest first)."""
    out = []
    for e in reversed(_load_index().get(video_key(url), [])):
        if e["files"] and all(Path(f["path"]).is_file() for f in e["files"]):
            out.append(e)
    return out


def full_av_copy(url: str) -> Path | None:
    """An earlier full (not clipped) video+audio download, usable by analyze_video."""
    for e in previous_downloads(url):
        o = e["opts"]
        if o.get("mode") == "video+audio" and o.get("start") is None and o.get("end") is None \
                and len(e["files"]) == 1 and e["files"][0]["sync"].get("has_audio"):
            return Path(e["files"][0]["path"])
    return None


def analysis_copy(url: str) -> tuple[Path, str] | None:
    """The video analyze_video already downloaded for this link (cache), with its title."""
    from config import CACHE_DIR
    try:
        meta = json.loads((CACHE_DIR / video_key(url) / "meta.json").read_text(encoding="utf-8"))
        p = CACHE_DIR / video_key(url) / meta["video"]
        return (p, meta["info"].get("title") or p.stem) if p.is_file() else None
    except Exception:
        return None


def _safe_name(title: str) -> str:
    bad = '<>:"/\\|?*\n\r\t'
    return "".join("_" if c in bad else c for c in title)[:90].strip() or "video"


def audio_from_copy(src: Path, title: str, o: dict, outdir: Path) -> Path:
    """Extract (and optionally clip) audio from a local file with ffmpeg."""
    from config import parse_time
    ext = {"best": "m4a", "mp3": "mp3", "m4a": "m4a", "opus": "opus", "wav": "wav", "flac": "flac"}[o["audio_format"]]
    codec = {"mp3": ["-c:a", "libmp3lame", "-q:a", "2"], "m4a": ["-c:a", "aac", "-b:a", "192k"],
             "opus": ["-c:a", "libopus", "-b:a", "128k"], "wav": ["-c:a", "pcm_s16le"],
             "flac": ["-c:a", "flac"]}[ext]
    clip = []
    if o.get("start") is not None:
        clip += ["-ss", str(parse_time(o["start"]))]
    if o.get("end") is not None:
        clip += ["-to", str(parse_time(o["end"]))]
    out = outdir / f"{_safe_name(title)}.{ext}"
    r = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", *clip, "-i", str(src), "-vn", *codec, str(out)],
                       capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=1800)
    if r.returncode or not out.exists():
        raise RuntimeError(f"ffmpeg audio extraction failed: {r.stderr[-200:]}")
    return out


# ---------------------------------------------------------------- jobs

class DownloadJob:
    def __init__(self, url: str, opts: dict, key: str, remote: bool = True):
        self.url, self.opts, self.key, self.remote = url, opts, key, remote
        self.started, self.finished = time.time(), None
        self.stage = "queued"
        self.progress = ""
        self.log: list[str] = []
        self.attempts: list[str] = []
        self.files: list[dict] = []
        self.error: media.StageError | None = None
        self.done = threading.Event()
        self.title = ""
        self.info: dict = {}
        self.dir = download_dir()

    cancel_requested = False

    def _hook(self, d: dict) -> None:
        if self.cancel_requested:  # manage(action='cancel'): stop yt-dlp at the next chunk
            raise yt_dlp.utils.DownloadCancelled("Cancelled by the user")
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

    def _finish_local(self, path: Path, note: str) -> None:
        rep = sync_report(path)
        self.files.append({"path": str(path), "size": path.stat().st_size, "sync": rep, "link": make_link(path)})
        self.log.append(note)
        remember(self.url, self.opts, self.files, self.title, self.remote)
        health.record("download_file", True, f"{self.title[:60]} (reused)")
        self.stage = "done"

    def run(self) -> None:
        t0 = time.time()
        try:
            # Reuse: audio-only requests can be served from the copy analyze_video already has.
            if self.opts["mode"] == "audio_only" and not self.opts["format_id"] and CFG.get("reuse_analysis_copy", True):
                cached = analysis_copy(self.url)
                if cached and sync_report(cached[0])["has_audio"]:
                    import jobs
                    jobs.touch(video_key(self.url))  # using the analysis copy counts as a use
                    self.title = cached[1]
                    self.stage = "extracting audio from the analyzed copy"
                    out = audio_from_copy(cached[0], self.title, self.opts, self.dir)
                    return self._finish_local(out, f"✓ Reused the copy from your earlier analysis: no new download "
                                                   f"({time.time() - t0:.1f}s). Its audio may be a lower bitrate than "
                                                   "the best available; ask again with format_id for maximum quality.")
            self.stage = "finding the video"
            notes: list[str] = []
            if self.opts["item"] == 0:  # every video on the page/playlist
                info, target = discover.extract_any(self.url, self.attempts)
            else:  # the shared page reader (same as analyze_video): one video, DRM/live/length checks
                info, _ = media.fetch_info(self.url, False, notes, self.attempts, item=self.opts["item"])
                target = info["webpage_url"]
            self.title = info.get("title") or ""
            self.info = info  # kept so delivery can offer the site's direct link without another request
            for a in self.attempts:  # show the notable discovery steps (redirects, page-scan finds)
                if a.startswith(("Followed", "Video found via")):
                    self.log.append(f"✓ {a[:200]}")
            self.log.append(f"✓ Found: '{self.title[:70]}' via {info.get('extractor_key') or info.get('extractor')}"
                            f" ({time.time() - t0:.1f}s)")
            self.stage = "downloading"
            y = ydl_options(self.opts, self.dir)
            fmt, sort = y.pop("format"), y.pop("format_sort", [])
            formats = [(fmt, sort)]
            if not self.opts["format_id"] and self.opts["mode"] == "video+audio":
                h = QUALITIES.get(self.opts["quality"])
                formats.append((f"b[height<={h}]/b" if h else "b", []))  # single-file fallback
            t1 = time.time()
            # the shared file fetcher (same as analyze_video): retries, without-cookies retry, format fallback
            finals = media.fetch_files(target, formats, y | {"progress_hooks": [self._hook]}, notes,
                                       self.attempts, "Downloading")
            self.log += [f"↺ {n}" for n in notes]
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
            remember(self.url, self.opts, self.files, self.title, self.remote)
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


def get_job(url: str, opts: dict, before_new=None, remote: bool = True) -> DownloadJob:
    key = job_key(url, opts)
    with _lock:
        j = _jobs.get(key)
        if j and (j.error is None or time.time() - (j.finished or 0) < 30):
            if j.error is None and j.files and not all(Path(f["path"]).exists() for f in j.files):
                pass  # files were deleted: download again
            else:
                return j
        # Same video + same options downloaded before (even before a restart) and still on disk: reuse.
        for e in previous_downloads(url):
            if e["opts"] == opts:
                j = DownloadJob(url, opts, key, remote)
                j.title = e["title"]
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["created"]))
                for f in e["files"]:
                    p = Path(f["path"])
                    j.files.append({"path": str(p), "size": p.stat().st_size, "sync": f["sync"], "link": make_link(p)})
                j.log.append(f"✓ Already downloaded on {when} with the same options: reused, no new download")
                j.stage, j.finished = "done", time.time()
                j.done.set()
                _jobs[key] = j
                return j
        if before_new:
            before_new()
        j = DownloadJob(url, opts, key, remote)
        _jobs[key] = j
    threading.Thread(target=j.run, name=f"dl-{key}", daemon=True).start()
    return j


def running_jobs() -> list[DownloadJob]:
    return [j for j in _jobs.values() if not j.done.is_set()]


def delete_file(path: Path) -> list[str]:
    """Delete a downloaded file from the PC (and its cloud copy) and forget it. Returns what was removed."""
    removed = []
    import delivery
    entry = next((f for f in list_files() if f["path"] == path), None)
    if entry and entry.get("cloud"):
        ok, remote = delivery.cloud_ready()
        if ok:
            r = subprocess.run([delivery.rclone_exe(), *delivery.rclone_config(), "deletefile",
                                f"{remote.rstrip('/')}/{path.name}"],
                               capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=120)
            if r.returncode == 0:
                removed.append("cloud copy")
    if path.exists():
        path.unlink()
        removed.append("file on the PC")
    with _index_lock:
        idx = _load_index()
        for key in list(idx):
            idx[key] = [e for e in idx[key] if not any(Path(f["path"]) == path for f in e["files"])]
            if not idx[key]:
                idx.pop(key)
        INDEX.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
    return removed


def human_size(n: int) -> str:
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"


def file_lines(j: DownloadJob, base_url: str | None) -> list[str]:
    out = []
    for f in j.files:
        s = f["sync"]
        p = Path(f["path"])
        desc = ", ".join(x for x in [s.get("video"), s.get("audio"), fmt_ts(s.get("duration") or 0)] if x)
        out.append(f"📁 {p.name}  ({human_size(f['size'])}; {desc}; file_id {file_id(p)})")
        out.append(f"   saved at: {p}")
        if base_url:
            from urllib.parse import quote
            out.append(f"   download link (kept until you download it, max {CFG.get('download_unfetched_max_days', 7)} days; deleted {CFG.get('download_keep_hours_after_fetch', 24)} h after download): "
                       f"{base_url}/dl/{f['link']}/{quote(p.name)}")
        if s["has_video"] and s["has_audio"]:
            out.append(f"   A/V sync: {'OK' if s['ok'] else 'NOT fully in sync'} "
                       f"(start offset {s['offset']:+.2f}s"
                       + (f", length diff {s['dur_diff']:+.2f}s" if s.get("dur_diff") is not None else "") + ")")
    return out
