"""One background job per video, shared by every tool call for that link, cached on disk."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import health
import media
from config import CACHE_DIR, CFG, fmt_ts, log

INFO_KEYS = ("title", "uploader", "channel", "webpage_url", "upload_date", "view_count",
             "like_count", "comment_count", "description", "duration", "extractor_key", "id")
COOLDOWN = {"rate_limited": 600, "bot_check": 900, "auth": 30, "network": 20}  # seconds before re-trying


def video_key(url: str) -> str:
    p = urlparse(url.strip())
    host, path = (p.hostname or "").lower(), p.path
    if "instagram.com" in host and (m := re.search(r"/(?:reels?|p|tv)/([A-Za-z0-9_-]+)", path)):
        return f"ig_{m.group(1)}"
    if host == "youtu.be" and path.strip("/"):
        return f"yt_{path.strip('/').split('/')[0]}"
    if "youtube.com" in host:
        if v := parse_qs(p.query).get("v"):
            return f"yt_{v[0]}"
        if m := re.search(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]+)", path):
            return f"yt_{m.group(1)}"
    return "u_" + hashlib.sha1(url.encode()).hexdigest()[:16]


class Job:
    def __init__(self, url: str, key: str):
        self.url, self.key = url, key
        self.dir = CACHE_DIR / key
        self.dir.mkdir(parents=True, exist_ok=True)
        self.stage = "queued"
        self.started = time.time()
        self.finished: float | None = None
        self.notes: list[str] = []
        self.info: dict = {}
        self.duration = 0.0
        self.video: Path | None = None
        self.error: media.StageError | None = None  # download failure (fatal)
        self.segs: list | None = None
        self.lang = self.source = ""
        self.transcript_error: health.Failure | None = None
        self.transcript_started: float | None = None
        self.n_changes: int | None = None
        self.downloaded = threading.Event()
        self.transcribed = threading.Event()
        self.visualized = threading.Event()
        self.from_cache = False
        self.attempts: list[str] = []  # every network attempt (shown when something fails)
        self.log: list[dict] = []  # process log: what happened, step by step

    def step(self, name: str, status: str, secs: float | None = None, detail: str = "") -> None:
        """status: ok | fallback | failed | skipped"""
        self.log.append({"step": name, "status": status, "secs": None if secs is None else round(secs, 1),
                         "detail": detail})

    def log_lines(self) -> list[str]:
        icon = {"ok": "✓", "fallback": "↺", "failed": "✗", "skipped": "–"}
        lines = []
        for e in self.log:
            t = f" ({e['secs']}s)" if e.get("secs") is not None else ""
            lines.append(f"{icon.get(e['status'], '•')} {e['step']}{t}" + (f" — {e['detail']}" if e["detail"] else ""))
        if not self.done:
            el = time.time() - self.started
            now = f"… now: {self.stage} ({el:.0f}s so far"
            if self.downloaded.is_set() and not self.transcribed.is_set():
                now += f", speech about {self.eta_transcript():.0f}s left"
            lines.append(now + ")")
        return lines

    # ---------------------------------------------------------------- persistence
    def save(self, name: str, data) -> None:
        (self.dir / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def load_from_disk(self) -> bool:
        try:
            meta = json.loads((self.dir / "meta.json").read_text(encoding="utf-8"))
            tr = json.loads((self.dir / "transcript.json").read_text(encoding="utf-8"))
            video = self.dir / meta["video"]
            if not video.exists() or time.time() - last_used(self.dir) > CFG["cache_hours"] * 3600:
                return False
        except Exception:
            return False
        self.info, self.duration, self.video = meta["info"], meta["duration"], video
        self.segs, self.lang, self.source = [tuple(s) for s in tr["segs"]], tr["lang"], tr["source"]
        self.notes = meta.get("notes", []) + tr.get("notes", [])
        self.n_changes = meta.get("n_changes")
        self.log = meta.get("log", [])
        when = time.strftime("%H:%M", time.localtime(meta["created"]))
        self.step("Served from cache", "ok", None, f"processed at {when}; no download or transcription needed")
        self.stage, self.finished, self.from_cache = "done", meta["created"], True
        for ev in (self.downloaded, self.transcribed, self.visualized):
            ev.set()
        return True

    # ---------------------------------------------------------------- state
    @property
    def done(self) -> bool:
        return self.error is not None or (self.transcribed.is_set() and self.visualized.is_set())

    def eta_transcript(self) -> float:
        if self.transcribed.is_set():
            return 0.0
        speed = 0.35 if media.gpu_available() else 1.5  # seconds of work per second of audio
        total = 8 + (self.duration or 60) * speed
        elapsed = time.time() - (self.transcript_started or time.time())
        return max(5.0, total - elapsed)

    # ---------------------------------------------------------------- pipeline
    def run(self, want_captions: bool) -> None:
        try:
            self._run(want_captions)
        finally:
            if self.error is not None and not (self.dir / "meta.json").exists():
                shutil.rmtree(self.dir, ignore_errors=True)  # don't keep half-downloaded failures

    def _fail(self, e: media.StageError, step: str, secs: float) -> None:
        self.error = e
        self.step(step, "failed", secs, f"{e.failure.kind}: {e.failure.message[:160]}")
        health.record("download", False, e.failure.message, e.failure.fix)
        self.stage, self.finished = f"failed: {e.failure.kind}", time.time()
        for ev in (self.downloaded, self.transcribed, self.visualized):
            ev.set()

    def _run(self, want_captions: bool) -> None:
        from urllib.parse import urlparse

        if self.key.startswith("ig_"):
            site = "Instagram"
        elif self.key.startswith("yt_"):
            site = "YouTube"
        else:
            site = (urlparse(self.url).hostname or "web").removeprefix("www.")
        cookies = "with your Instagram cookies" if site == "Instagram" and media._has_cookies() else "no sign-in"
        t = time.time()
        try:
            self.stage = f"reading the {site} page"
            # the shared page reader (same one download_video and find_videos use)
            info, caption = media.fetch_info(self.url, want_captions, self.notes, self.attempts)
            self.info = {k: info.get(k) for k in INFO_KEYS}
            self.step(f"Read the {site} page ({cookies})", "ok", time.time() - t,
                      f"'{(info.get('title') or '')[:60]}', {fmt_ts(info.get('duration') or 0)}"
                      + ("; site captions found" if caption else ""))
        except media.StageError as e:
            return self._fail(e, f"Read the {site} page ({cookies})", time.time() - t)
        except Exception as e:  # unexpected error: still fail cleanly
            log.exception("page read crashed")
            return self._fail(media.StageError("download", health.classify(e), self.attempts),
                              f"Read the {site} page", time.time() - t)
        t = time.time()
        try:
            import downloads

            existing = downloads.full_av_copy(self.url) if CFG.get("reuse_downloads", True) else None
            if existing:
                # A full video+audio download of this link already exists: use it, no second download.
                self.video = self.dir / f"video{existing.suffix}"
                try:
                    os.link(existing, self.video)  # same drive: instant, no extra space
                except OSError:
                    shutil.copy2(existing, self.video)
                self.step("Reused your downloaded file (no new download)", "ok", time.time() - t, existing.name[:80])
            else:
                self.stage = "downloading the video"
                self.video = media.download_video(info, self.url, self.dir, need_audio=caption is None,
                                                  notes=self.notes, attempts=self.attempts)
                mb = self.video.stat().st_size / 1e6
                fallback = any("fallback format" in n for n in self.notes)
                self.step("Downloaded the video", "fallback" if fallback else "ok", time.time() - t,
                          f"{mb:.1f} MB" + (" (video only; captions cover speech)" if caption else "")
                          + ("; preferred format failed, used a fallback" if fallback else ""))
            self.duration = float(info.get("duration") or media.probe_duration(self.video))
            health.record("download", True)
            health.remember_ok_url(self.url)
        except media.StageError as e:
            return self._fail(e, "Download the video", time.time() - t)
        except Exception as e:
            log.exception("download crashed")
            return self._fail(media.StageError("download", health.classify(e), self.attempts),
                              "Download the video", time.time() - t)
        self.downloaded.set()
        self.stage = "transcribing speech + reading visuals"

        def do_transcript():
            self.transcript_started = t0 = time.time()
            notes: list[str] = []
            try:
                if caption:
                    self.lang, self.segs, self.source = caption[0], caption[1], "existing YouTube captions"
                    self.step("Speech: used YouTube's own captions", "ok", time.time() - t0,
                              f"{len(self.segs)} lines, language {self.lang}")
                else:
                    self.segs, self.lang, self.source = media.transcribe(self.video, self.duration, notes)
                    used_cpu = "CPU" in self.source and media.gpu_available()
                    self.step(f"Speech: transcribed with {self.source}", "fallback" if used_cpu else "ok",
                              time.time() - t0, f"{len(self.segs)} lines, language {self.lang}"
                              + ("; GPU failed so the CPU engine was used" if used_cpu else ""))
                self.save("transcript.json", {"segs": self.segs, "lang": self.lang,
                                              "source": self.source, "notes": notes})
            except Exception as e:
                f = e.failure if isinstance(e, media.StageError) else health.classify(e)
                if not isinstance(e, media.StageError):
                    log.exception("transcription crashed")
                self.transcript_error, self.segs = f, []
                self.step("Speech transcription", "failed", time.time() - t0, f"{f.kind}: {f.message[:120]}")
            finally:
                self.notes += notes
                self.transcribed.set()

        def do_visuals():
            t0 = time.time()
            try:
                shots, self.n_changes = media.plan_shots(
                    self.video, self.duration, media.auto_frame_limit(self.duration), self.dir, self.notes)
                media.stills(self.video, shots, self.dir)  # warm the cache for the default view
                if self.n_changes is None:
                    self.step("Visuals: change detection failed", "fallback", time.time() - t0,
                              "used evenly spaced frames instead")
                else:
                    self.step("Visuals: tracked picture changes", "ok", time.time() - t0,
                              f"{self.n_changes} change{'s' if self.n_changes != 1 else ''} found")
            except Exception as e:
                log.exception("visual pre-processing crashed")
                self.step("Visuals", "failed", time.time() - t0, str(e)[:120])
            finally:
                self.visualized.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            for f in [pool.submit(do_transcript), pool.submit(do_visuals)]:
                f.result()
        self.save("meta.json", {"info": self.info, "duration": self.duration, "video": self.video.name,
                                "created": time.time(), "notes": self.notes, "n_changes": self.n_changes,
                                "log": self.log})
        (self.dir / ".last_used").touch()
        self.stage, self.finished = "done", time.time()


# ---------------------------------------------------------------- registry

_jobs: dict[str, Job] = {}
_reg_lock = threading.Lock()
_runner = ThreadPoolExecutor(max_workers=3, thread_name_prefix="job")


def last_used(d: Path) -> float:
    """When this cached video was last used (analyze, look_closer, follow-up, audio reuse)."""
    marker = d / ".last_used"
    try:
        return marker.stat().st_mtime if marker.exists() else d.stat().st_mtime
    except OSError:
        return 0.0


def touch(key: str) -> None:
    """Mark a cached video as used now: the 24 h retention clock restarts from here."""
    d = CACHE_DIR / key
    if d.is_dir():
        (d / ".last_used").touch()


def get_job(url: str, want_captions: bool = True, before_new=None) -> Job:
    """before_new(): called only when real work (a new download) is about to start; it may raise
    to refuse (e.g. rate limit). Cached and in-progress videos never trigger it."""
    key = video_key(url)
    with _reg_lock:
        job = _jobs.get(key)
        if job:
            fresh = time.time() - last_used(job.dir) < CFG["cache_hours"] * 3600 and job.dir.is_dir() \
                if job.done else True
            if job.error is None and fresh:
                touch(key)
                return job  # running or done: share it
            if job.error is not None:
                wait = COOLDOWN.get(job.error.failure.kind, 0)
                if not job.error.failure.retryable and job.error.failure.kind not in ("auth", "network"):
                    wait = 120  # unavailable/too long/bad url: don't hammer, but allow a later retry
                if time.time() - (job.finished or job.started) < wait:
                    return job  # still cooling down: report the same failure
        job = Job(url, key)
        if job.load_from_disk():
            _jobs[key] = job
            touch(key)
            return job
        if before_new:
            try:
                before_new()
            except Exception:
                if not any(job.dir.iterdir()):
                    shutil.rmtree(job.dir, ignore_errors=True)
                raise
        _jobs[key] = job
    prune_cache(keep=key)
    _runner.submit(job.run, want_captions)
    return job


def prune_cache(keep: str = "") -> list[str]:
    """Delete analysis data not used for cache_hours (24 h after its LAST use), then oldest-first
    above cache_max_gb. Returns the removed keys."""
    removed: list[str] = []
    try:
        if not CACHE_DIR.exists():
            return removed
        now, entries = time.time(), []
        active = {k for k, j in _jobs.items() if not j.done}
        for d in CACHE_DIR.iterdir():
            if not d.is_dir() or d.name in active or d.name == keep:
                continue
            mtime = last_used(d)
            if now - mtime > CFG["cache_hours"] * 3600:
                shutil.rmtree(d, ignore_errors=True)
                _jobs.pop(d.name, None)
                removed.append(d.name)
                continue
            size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            entries.append((mtime, size, d))
        total = sum(s for _, s, _ in entries)
        for _, size, d in sorted(entries):
            if total <= CFG["cache_max_gb"] * 1e9:
                break
            shutil.rmtree(d, ignore_errors=True)
            _jobs.pop(d.name, None)
            removed.append(d.name)
            total -= size
    except Exception as e:
        log.warning("cache prune failed: %s", e)
    return removed


def cache_summary() -> dict:
    if not CACHE_DIR.exists():
        return {"videos": 0, "size_mb": 0}
    dirs = [d for d in CACHE_DIR.iterdir() if d.is_dir()]
    size = sum(f.stat().st_size for d in dirs for f in d.rglob("*") if f.is_file())
    return {"videos": len(dirs), "size_mb": round(size / 1e6, 1),
            "in_progress": [k for k, j in _jobs.items() if not j.done]}


def clear_cache() -> int:
    with _reg_lock:
        busy = {k for k, j in _jobs.items() if not j.done}
        n = 0
        if CACHE_DIR.exists():
            for d in CACHE_DIR.iterdir():
                if d.is_dir() and d.name not in busy:
                    shutil.rmtree(d, ignore_errors=True)
                    _jobs.pop(d.name, None)
                    n += 1
        return n
