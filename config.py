"""Settings, paths and small helpers shared by all modules."""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
from pathlib import Path

log = logging.getLogger("reel-analyzer")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

HOME = Path(os.environ.get("REEL_ANALYZER_HOME", Path.home() / ".reel-analyzer"))
CONFIG_PATH = HOME / "config.json"
CACHE_DIR = HOME / "cache"
STATE_PATH = HOME / "health.json"

DEFAULT_CONFIG = {
    "port": 8765,
    # "gpu" = whisper.cpp + Vulkan (AMD/NVIDIA/Intel GPUs), falls back to "cpu" if it fails.
    "engine": "gpu",
    "whispercpp_exe": str(Path.home() / ".reel-analyzer/whisper.cpp/build/bin/Release/whisper-cli.exe"),
    "gpu_model": str(Path.home() / ".reel-analyzer/models/ggml-large-v3-turbo-q5_0.bin"),
    "gpu_device": 1,  # 0 = integrated Radeon, 1 = RX 6500M on this laptop
    "gpu_beam_size": 3,  # 3 = accurate Hindi; 1 skips speech
    "gpu_no_fallback": True,  # -nf: 49 s Hindi reel in ~14 s instead of 30-55 s
    "gpu_timeout_factor": 2.0,  # kill whisper.cpp after duration x this (min 120 s), then use CPU
    # CPU engine (fallback): faster-whisper
    "whisper_model": "small",
    "cpu_threads": 6,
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


def load_config() -> dict:
    HOME.mkdir(parents=True, exist_ok=True)
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")))
    for obsolete in ("default_frames", "scene_threshold", "max_gap_seconds", "duplicate_threshold"):
        cfg.pop(obsolete, None)
    if not cfg.get("token"):
        cfg["token"] = secrets.token_urlsafe(32)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


CFG = load_config()
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe") or (FFMPEG and str(Path(FFMPEG).with_name("ffprobe.exe")))
NODE = shutil.which("node")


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
