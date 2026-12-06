"""User preferences that persist across chats (stored on the server, not in Claude's memory)."""

from __future__ import annotations

import json
import threading

from config import HOME

PATH = HOME / "preferences.json"
DEFAULTS = {
    "default_quality": "",         # e.g. "720p"; empty = best
    "default_container": "",       # mp4 | mkv | webm; empty = mp4
    "default_audio_format": "",    # mp3 | m4a | opus | wav | flac; empty = mp3
    "summary_language": "",        # language Claude should answer in about videos, e.g. "Hindi"
    "analysis_focus": "",          # what the user usually wants from an analysis, e.g. "hook + script"
    "confirm_download_over_mb": 500,  # Claude asks before downloads estimated bigger than this
    "default_delivery": "",        # auto | direct | cloud | server; empty = auto
    "notes": "",                   # anything else the user wants remembered
}
_lock = threading.Lock()


def load() -> dict:
    try:
        return {**DEFAULTS, **json.loads(PATH.read_text(encoding="utf-8"))}
    except Exception:
        return dict(DEFAULTS)


def update(changes: dict) -> dict:
    with _lock:
        cur = load()
        for k, v in changes.items():
            if k in DEFAULTS and v is not None:
                cur[k] = type(DEFAULTS[k])(v) if isinstance(DEFAULTS[k], int) else str(v).strip()
        PATH.write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
        return cur


def reset() -> dict:
    with _lock:
        PATH.unlink(missing_ok=True)
        return dict(DEFAULTS)


def summary() -> str:
    """One line for tool results, so Claude applies the user's saved choices."""
    p = {k: v for k, v in load().items() if v not in ("", None) and not (k == "confirm_download_over_mb" and v == 500)}
    return ("User's saved preferences (apply them unless they ask otherwise): "
            + "; ".join(f"{k}={v}" for k, v in p.items())) if p else ""
