"""Edit/convert a video that is already on the server (no new download): clip, compress, resize,
audio, mute, frame (screenshot), gif. Runs ffmpeg with live progress."""

from __future__ import annotations

import subprocess
from pathlib import Path

from config import FFMPEG, parse_time

ACTIONS = ("clip", "compress", "resize", "audio", "mute", "frame", "gif")
AUDIO = {"mp3": ("mp3", ["-c:a", "libmp3lame", "-q:a", "2"]), "m4a": ("m4a", ["-c:a", "aac", "-b:a", "192k"]),
         "opus": ("opus", ["-c:a", "libopus", "-b:a", "128k"]), "wav": ("wav", ["-c:a", "pcm_s16le"]),
         "flac": ("flac", ["-c:a", "flac"])}
H264 = ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]


def _safe(title: str) -> str:
    bad = '<>:"/\\|?*\n\r\t'
    return "".join("_" if c in bad else c for c in title)[:80].strip() or "video"


def plan(src: Path, title: str, action: str, p: dict, duration: float, outdir: Path) -> tuple[list[str], Path, str]:
    """Build the ffmpeg arguments. Returns (args, output path, human description)."""
    action = action.lower()
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    a = parse_time(p["start"]) if p.get("start") not in (None, "") else None
    b = parse_time(p["end"]) if p.get("end") not in (None, "") else None
    seek = (["-ss", f"{a:.3f}"] if a is not None else []) + (["-to", f"{b:.3f}"] if b is not None else [])
    span = (b if b is not None else duration) - (a or 0)
    tag = f"{p['start'] or 0}-{p['end'] or 'end'}".replace(":", ".") if seek else ""
    stem = _safe(title)
    if action == "clip":
        if not seek:
            raise ValueError("clip needs start and/or end, e.g. start='1:00', end='1:30'")
        out = outdir / f"{stem} [clip {tag}].mp4"
        return [*seek, "-i", str(src), *H264, "-crf", "20", "-c:a", "aac", "-b:a", "160k", str(out)], out, \
            f"clip {p.get('start') or '0'}–{p.get('end') or 'end'} (exact cut)"
    if action == "compress":
        target = float(p.get("target_mb") or 0)
        if target > 0:
            # MB = 1,000,000 bytes (what apps like WhatsApp mean); 12% headroom for container + rate-control
            # overshoot; _factor < 1 on a retry when the first result still came out too big
            total_kbps = target * 8000 / max(span, 1) * 0.88 * float(p.get("_factor") or 1.0)
            a_kbps = 96 if total_kbps > 600 else 64 if total_kbps > 250 else 32  # spend bits on audio last
            v_kbps = int(total_kbps - a_kbps)
            if v_kbps < 50:
                lowest = (50 + 32) * span / 8000 / 0.88
                raise ValueError(
                    f"A {int(span // 60)}:{int(span % 60):02d} video can't fit in {target:g} MB even at the lowest "
                    f"watchable quality (it would be about {lowest:.0f} MB). Clip a part (start/end), choose audio "
                    "only, or allow a bigger size, e.g. a Drive link for the full video.")
            h = 720 if v_kbps >= 1500 else 480 if v_kbps >= 600 else 360 if v_kbps >= 250 else 240
            out = outdir / f"{stem} [{target:g}MB].mp4"
            return [*seek, "-i", str(src), "-vf", f"scale=-2:'min({h},ih)'", *H264, "-b:v", f"{v_kbps}k",
                    "-maxrate", f"{int(v_kbps * 1.2)}k", "-bufsize", f"{v_kbps * 2}k", "-c:a", "aac",
                    "-b:a", f"{a_kbps}k", "-ac", "1" if a_kbps <= 32 else "2",
                    str(out)], out, f"compressed to fit {target:g} MB ({h}p, {v_kbps} kbit/s video)"
        h = int(p.get("height") or 480)
        out = outdir / f"{stem} [small {h}p].mp4"
        return [*seek, "-i", str(src), "-vf", f"scale=-2:'min({h},ih)'", *H264, "-crf", "28", "-c:a", "aac",
                "-b:a", "96k", str(out)], out, f"compressed ({h}p, smaller file)"
    if action == "resize":
        h = int(p.get("height") or 720)
        out = outdir / f"{stem} [{h}p].mp4"
        return [*seek, "-i", str(src), "-vf", f"scale=-2:{h}", *H264, "-crf", "21", "-c:a", "aac", "-b:a", "160k",
                str(out)], out, f"resized to {h}p"
    if action == "audio":
        fmt = (p.get("audio_format") or "mp3").lower()
        if fmt not in AUDIO:
            raise ValueError(f"audio_format must be one of {', '.join(AUDIO)}")
        ext, codec = AUDIO[fmt]
        out = outdir / f"{stem}{' [' + tag + ']' if tag else ''}.{ext}"
        return [*seek, "-i", str(src), "-vn", *codec, str(out)], out, f"audio as {fmt}"
    if action == "mute":
        out = outdir / f"{stem} [no sound].mp4"
        return [*seek, "-i", str(src), "-an", "-c:v", "copy", str(out)], out, "video without sound"
    if action == "frame":
        at = parse_time(p.get("at") or p.get("start") or 0)
        out = outdir / f"{stem} [frame {str(p.get('at') or p.get('start') or 0).replace(':', '.')}].jpg"
        return ["-ss", f"{at:.3f}", "-i", str(src), "-frames:v", "1", "-q:v", "2", str(out)], out, \
            f"screenshot at {p.get('at') or p.get('start') or 0}"
    # gif
    if span > 30:
        raise ValueError("GIFs are limited to 30 seconds; give start/end (e.g. start='0:10', end='0:16')")
    w, fps = int(p.get("width") or 480), int(p.get("fps") or 12)
    out = outdir / f"{stem} [gif {tag or 'full'}].gif"
    vf = f"fps={fps},scale={w}:-1:flags=lanczos,split[s0][s1];[s0]palettegen=max_colors=128[p];[s1][p]paletteuse=dither=bayer"
    return [*seek, "-i", str(src), "-vf", vf, "-loop", "0", str(out)], out, f"GIF ({w}px, {fps} fps)"


def run(args: list[str], out: Path, total_seconds: float, on_progress=None, timeout: float = 7200) -> Path:
    """ffmpeg with machine-readable progress (-progress pipe:1)."""
    out.unlink(missing_ok=True)
    proc = subprocess.Popen([FFMPEG, "-nostdin", "-v", "error", "-y", "-progress", "pipe:1", "-nostats", *args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            text=True, errors="replace")
    for line in proc.stdout:
        if line.startswith("out_time_us=") and on_progress and total_seconds > 0:
            try:
                done = int(line.split("=", 1)[1]) / 1e6
                on_progress(f"{min(99, int(done * 100 / total_seconds))}% ({int(done)} of {int(total_seconds)} s)")
            except ValueError:
                pass
    err = proc.stderr.read()
    if proc.wait(timeout=timeout) or not out.exists():
        out.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed: {err[-300:]}")
    return out
