"""Settings, paths and small helpers shared by all modules.

Settings come from (later wins): built-in defaults → <data dir>/config.json → environment
variables named REEL_<SETTING> (e.g. REEL_PORT=8080, REEL_HOST=0.0.0.0, REEL_TOKEN=...).
The data dir is ~/.reel-analyzer, or REEL_ANALYZER_HOME.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import secrets
import shutil
from pathlib import Path

log = logging.getLogger("reel-analyzer")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

IS_WINDOWS = os.name == "nt"
IS_MAC = platform.system() == "Darwin"
EXE = ".exe" if IS_WINDOWS else ""

HOME = Path(os.environ.get("REEL_ANALYZER_HOME", Path.home() / ".reel-analyzer")).expanduser()
CONFIG_PATH = HOME / "config.json"
CACHE_DIR = HOME / "cache"
STATE_PATH = HOME / "health.json"

DEFAULT_CONFIG = {
    "host": "127.0.0.1",  # 0.0.0.0 inside Docker / on a server behind HTTPS
    "port": 8765,
    "public_url": "",  # e.g. https://reels.example.com (Cloudflare Tunnel / VPS); diagnose() probes it
    "rate_limit_per_hour": 60,  # max NEW videos (analyze/download) per hour over HTTP (0 = unlimited)
    "allow_private_networks": False,  # never fetch links that resolve to LAN/loopback/cloud-metadata IPs
    "download_dir": "",  # empty = ~/Downloads/Reel Analyzer (or <data dir>/downloads in Docker)
    "download_max_gb": 4.0,  # refuse single files larger than this
    "download_link_hours": 24,  # (legacy) links now live as long as their file is kept
    # Retention (cleanup runs every cleanup_interval_minutes):
    #   analysis data → deleted cache_hours after its LAST use (follow-ups restart the clock)
    #   remote downloads → kept until downloaded via their link (max download_unfetched_max_days),
    #                      then deleted download_keep_hours_after_fetch later
    #   cloud copies → deleted cloud_keep_hours after upload; local (stdio) downloads are never deleted
    "download_keep_hours_after_fetch": 24,
    "download_unfetched_max_days": 7,
    "cloud_keep_hours": 24,
    "cleanup_interval_minutes": 30,
    "cloud_remote": "",  # rclone remote for delivery="cloud", e.g. "gdrive:Reel Analyzer" (after `rclone config`)
    "rclone_config": "",  # empty = <data dir>/rclone.conf when it exists, else rclone's default location
    "reuse_downloads": True,  # analyze_video reuses a full download of the same link instead of re-downloading
    "reuse_analysis_copy": True,  # audio_only downloads come from the analyzed copy when available (instant)
    # "auto" = GPU (whisper.cpp) if installed, else CPU; "gpu" = try GPU, fall back to CPU; "cpu" = CPU only
    "engine": "auto",
    "whispercpp_exe": "",  # empty = auto-detect (see find_whispercpp)
    "gpu_model": "",  # empty = <data dir>/models/ggml-large-v3-turbo-q5_0.bin
    "gpu_device": 0,  # which GPU whisper.cpp uses; install.py picks the discrete one
    "gpu_beam_size": 3,  # 3 = accurate (Hindi tested); 1 is faster but skipped speech in tests
    "gpu_no_fallback": True,  # -nf: no temperature retries; same accuracy, ~4x faster in tests
    "gpu_timeout_factor": 2.0,  # kill whisper.cpp after duration x this (min 120 s), then use CPU
    # CPU engine (also the fallback): faster-whisper
    "whisper_model": "small",  # tiny | base | small | medium | large-v3-turbo (slow on CPU)
    "cpu_threads": max(1, (os.cpu_count() or 2) // 2),
    "max_duration_seconds": 3600,  # refuse videos longer than this
    "max_frames": 32,  # hard cap; the default is automatic (16 reels, 20 <=10 min, 24 longer)
    "frame_long_side_px": 768,
    "sample_fps": 4,  # thumbnails per second used to track picture changes
    "change_threshold": 14,  # new frame when the picture drifts this much (0-255)
    "cut_threshold": 20,  # a jump this big between samples is labelled a hard cut
    "fill_gap_seconds": 12,  # unchanged picture longer than this still gets an extra frame
    # A tool call waits at most this long; unfinished work keeps running in the background and
    # the next call for the same link picks it up (stays under Claude's tool-call timeout).
    "tool_time_budget_seconds": 100,
    "cache_hours": 24,
    "cache_max_gb": 3.0,
    # Instagram usually needs a signed-in session. Point this at a Netscape cookies.txt
    # export (recommended), or set cookies_browser to "firefox".
    "cookies_file": "",
    "cookies_browser": "",
}


def _coerce(value: str, like):
    if isinstance(like, bool):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(like, int):
        return int(value)
    if isinstance(like, float):
        return float(value)
    return value


def env_overrides() -> dict:
    out = {}
    for key, default in list(DEFAULT_CONFIG.items()) + [("token", "")]:
        v = os.environ.get(f"REEL_{key.upper()}")
        if v is not None and v.strip() != "":  # empty (e.g. REEL_TOKEN= in compose) means "not set"
            out[key] = _coerce(v, default)
    return out


def load_config() -> dict:
    HOME.mkdir(parents=True, exist_ok=True)
    file_cfg: dict = {}
    if CONFIG_PATH.exists():
        file_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    for obsolete in ("default_frames", "scene_threshold", "max_gap_seconds", "duplicate_threshold"):
        file_cfg.pop(obsolete, None)
    env = env_overrides()
    if not file_cfg.get("token") and not env.get("token"):
        file_cfg["token"] = secrets.token_urlsafe(32)  # first run: create the secret
    # Save file values + any new defaults, but never env-only values (they may be secrets).
    CONFIG_PATH.write_text(json.dumps({**DEFAULT_CONFIG, **file_cfg}, indent=2), encoding="utf-8")
    return {**DEFAULT_CONFIG, **file_cfg, **env}


def save_settings(**changes) -> None:
    """Persist settings to config.json (used by install.py)."""
    current = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")) if CONFIG_PATH.exists() else {}
    current.update(changes)
    CONFIG_PATH.write_text(json.dumps(current, indent=2), encoding="utf-8")
    CFG.update(changes)


CFG = load_config()
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe") or (FFMPEG and str(Path(FFMPEG).with_name("ffprobe" + EXE)))
NODE = shutil.which("node")


def find_whispercpp() -> str:
    """whisper.cpp CLI: configured path, else the usual build/download locations, else PATH."""
    if CFG.get("whispercpp_exe"):
        return CFG["whispercpp_exe"]
    root = HOME / "whisper.cpp"
    for cand in (root / "build/bin/Release" / f"whisper-cli{EXE}", root / "build/bin" / f"whisper-cli{EXE}",
                 root / "bin" / f"whisper-cli{EXE}", root / f"whisper-cli{EXE}"):
        if cand.is_file():
            return str(cand)
    return shutil.which("whisper-cli") or ""


def gpu_model_path() -> str:
    return CFG.get("gpu_model") or str(HOME / "models" / "ggml-large-v3-turbo-q5_0.bin")


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_ts_precise(sec: float) -> str:
    m, s = divmod(max(sec, 0.0), 60)
    return f"{int(m)}:{s:04.1f}"


def parse_time(value) -> float:
    """Accept 12, 12.5, "12.5", "0:12", "1:02:03"."""
    if isinstance(value, (int, float)):
        return float(value)
    parts = [float(p) for p in str(value).strip().split(":")]
    return sum(v * 60**i for i, v in enumerate(reversed(parts)))
