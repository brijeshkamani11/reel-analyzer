"""Getting the finished video to the user as fast as possible.

Options, fastest first:
  direct  — the site's own file URL (served by its CDN), when the video is ONE file with audio+video.
            Nothing goes through this PC. Caveats: such URLs expire (hours) and some (YouTube) only work
            from the same internet connection as the server.
  tailnet — the server's /dl link opened from a phone that runs Tailscale on the same account: the
            same URL then travels directly (peer-to-peer; on home Wi-Fi at local speed), not via the
            public Funnel relay. No server change needed.
  cloud   — upload to the user's own cloud drive with rclone (Google Drive, OneDrive, Dropbox, ...)
            and return a share link: fast from anywhere. Optional; needs a one-time `rclone config`.
  server  — the /dl link over the public tunnel (always available; limited by home upload speed).
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from config import CFG, IS_WINDOWS, fmt_ts

QUALITY_H = {"2160p": 2160, "4k": 2160, "1440p": 1440, "1080p": 1080, "720p": 720, "480p": 480,
             "360p": 360, "240p": 240, "144p": 144}


# ---------------------------------------------------------------- direct (site CDN) link

def direct_link(info: dict, quality: str = "best") -> dict | None:
    """Best single-file (audio+video together, plain https) format at or below the quality.
    Returns {url, height, ext, size, expires_in, ip_locked} or None (e.g. only separate streams / HLS)."""
    h = QUALITY_H.get((quality or "best").lower())
    cands = []
    for f in info.get("formats") or ([info] if info.get("url") else []):
        if not f.get("url") or (f.get("protocol") or "https").split("+")[0] not in ("https", "http"):
            continue
        vc, ac = f.get("vcodec"), f.get("acodec")
        unknown_single_file = vc is None and ac is None and (f.get("ext") or "") in ("mp4", "webm", "mov", "m4v", "mkv")
        if not unknown_single_file and ((vc or "none") == "none" or (ac or "none") == "none"):
            continue  # separate video/audio streams need merging → can't be a single direct link
        if f.get("has_drm"):
            continue
        height = f.get("height") or 0
        if h and height and height > h:
            continue
        cands.append(f)
    if not cands:
        return None
    best = max(cands, key=lambda f: ((f.get("height") or 0), (f.get("tbr") or 0)))
    q = parse_qs(urlparse(best["url"]).query)
    expires_in = None
    for key in ("expire", "expires", "Expires", "oe"):
        if key in q:
            try:
                v = q[key][0]
                ts = int(v, 16) if key == "oe" else int(v)  # Instagram/Facebook "oe" is hex epoch
                expires_in = max(0, int(ts - time.time()))
            except ValueError:
                pass
            break
    return {
        "url": best["url"],
        "height": best.get("height"),
        "ext": best.get("ext"),
        "size": best.get("filesize") or best.get("filesize_approx"),
        "expires_in": expires_in,
        "ip_locked": "ip" in q or "ipbits" in q,
        "headers_needed": bool(best.get("http_headers", {}).get("Cookie")),
    }


def verify_direct(d: dict) -> tuple[bool, str]:
    """Open the link the way a phone browser would (no cookies, browser user agent, first 64 KB).
    Many sites (e.g. YouTube) refuse their file links outside their own player: never hand those out."""
    import urllib.error
    import urllib.request

    import urlsafe

    try:
        urlsafe.check_public(d["url"])
        req = urllib.request.Request(d["url"], headers={"User-Agent": urlsafe.UA, "Range": "bytes=0-65535"})
        with urllib.request.urlopen(req, timeout=15) as r:
            head = r.read(65536)
            ctype = r.headers.get("Content-Type", "")
            looks_video = ctype.startswith(("video/", "application/octet-stream", "binary/")) or \
                b"ftyp" in head[:64] or head[:4] == b"\x1aE\xdf\xa3"
            return (True, "checked: opens") if looks_video else (False, f"returned {ctype or 'non-video data'}")
    except urllib.error.HTTPError as e:
        return False, f"the site refuses it outside its player (HTTP {e.code})"
    except Exception as e:
        return False, f"couldn't be opened ({type(e).__name__})"


def height_of(video_desc: str | None) -> int:
    """'h264 640x360' → 360 (0 if unknown)."""
    try:
        return int((video_desc or "").rsplit("x", 1)[1])
    except (IndexError, ValueError):
        return 0


def describe_direct(d: dict) -> list[str]:
    size = f"{d['size'] / 1e6:.0f} MB" if d.get("size") else "size unknown"
    lines = [f"⚡ Direct link (straight from the site's servers, fastest; {d.get('height') or '?'}p {d.get('ext')}, {size}):",
             f"   {d['url']}"]
    notes = []
    if d.get("expires_in") is not None:
        notes.append(f"works for about {fmt_ts(d['expires_in'])} (h:mm:ss)")
    if d.get("ip_locked"):
        notes.append("locked to the server's internet connection: works on the same home Wi-Fi, "
                     "NOT on mobile data (use the server link there)")
    if d.get("headers_needed"):
        notes.append("the site may require a signed-in browser; if it doesn't open, use the server link")
    if notes:
        lines.append("   Note: " + "; ".join(notes) + ".")
    return lines


# ---------------------------------------------------------------- tailnet (Tailscale on the phone)

def _tailscale_exe() -> str | None:
    for c in (shutil.which("tailscale"), r"C:\Program Files\Tailscale\tailscale.exe",
              "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        if c and Path(c).exists():
            return c
    return None


def tailnet_status() -> dict:
    """Is this server on a tailnet, and are other (e.g. phone) devices online in it?"""
    exe = _tailscale_exe()
    if not exe:
        return {"on_tailnet": False}
    try:
        st = json.loads(subprocess.run([exe, "status", "--json"], capture_output=True, stdin=subprocess.DEVNULL,
                                       text=True, timeout=10).stdout or "{}")
    except Exception:
        return {"on_tailnet": False}
    self_ = st.get("Self") or {}
    peers = list((st.get("Peer") or {}).values())
    phones = [p for p in peers if (p.get("OS") or "").lower() in ("ios", "android")]
    online = [p for p in phones if p.get("Online")]
    return {"on_tailnet": bool(self_.get("Online")), "host": (self_.get("DNSName") or "").rstrip("."),
            "phones": [p.get("HostName") for p in phones], "phones_online": [p.get("HostName") for p in online],
            # no direct address in use → traffic goes through a DERP relay (slow)
            "relayed": [f"{p.get('Relay') or '?'} relay" for p in online if not p.get("CurAddr")]}


def tailnet_note() -> str:
    t = tailnet_status()
    if not t.get("on_tailnet"):
        return ""
    if t["phones_online"]:
        names = ", ".join(t["phones_online"])
        if t.get("relayed"):
            return (f"🐢 Your phone ({names}) is on Tailscale but connected through a relay server "
                    f"({', '.join(t['relayed'])}), not directly (usual on mobile data), so the server link is slow. "
                    "For big files, a Drive link (deliver via='cloud') is faster; on the same Wi-Fi as this PC the "
                    "link becomes fast.")
        return (f"🚀 Your phone ({names}) connects directly to this PC over Tailscale: the download link "
                "goes peer-to-peer (fast; at home it runs at local network speed).")
    if t["phones"]:
        return ("🚀 Tip: open the Tailscale app on your phone before tapping the link; it then downloads "
                "directly from this PC instead of through the public relay.")
    return ("🚀 Tip for faster downloads: install the Tailscale app on your phone and sign in with the same "
            "account as this PC; the same link then downloads directly instead of through the public relay.")


# ---------------------------------------------------------------- cloud (rclone)

def rclone_exe() -> str | None:
    found = shutil.which("rclone")
    if found:
        return found
    if IS_WINDOWS:
        hits = glob.glob(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Packages",
                                      "Rclone.Rclone*", "*", "rclone.exe"))
        return hits[0] if hits else None
    return None


def rclone_config() -> list[str]:
    """Explicit --config for rclone. Kept in the data folder because on Windows, apps started from a
    packaged (MSIX) app get a private redirected AppData; a config saved there is invisible to the
    server when Task Scheduler starts it."""
    from config import HOME
    p = Path(CFG.get("rclone_config") or HOME / "rclone.conf")
    return ["--config", str(p)] if p.is_file() else []


def cloud_ready() -> tuple[bool, str]:
    remote = (CFG.get("cloud_remote") or "").strip()
    if not remote:
        return False, ("Cloud delivery isn't set up. One-time setup: install rclone, run `rclone config` to add "
                       "your Google Drive/OneDrive/Dropbox (signs in with your account), then set cloud_remote "
                       "in config.json, e.g. \"gdrive:Reel Analyzer\".")
    if not rclone_exe():
        return False, "cloud_remote is set but rclone isn't installed (winget install Rclone.Rclone / brew install rclone)."
    return True, remote


def cloud_cleanup() -> list[str]:
    """Delete files older than cloud_keep_hours from the cloud folder (only that folder)."""
    ok, remote = cloud_ready()
    if not ok:
        return []
    hours = float(CFG.get("cloud_keep_hours", 24))
    exe = [rclone_exe(), *rclone_config()]
    listing = subprocess.run([*exe, "lsf", remote, "--files-only", "--min-age", f"{hours}h"],
                             capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=300)
    old = [l for l in listing.stdout.splitlines() if l.strip()]
    if not old:
        return []
    r = subprocess.run([*exe, "delete", remote, "--min-age", f"{hours}h"],
                       capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=600)
    if r.returncode:
        raise RuntimeError(r.stderr[-300:])
    return old


def cloud_upload(path: Path, on_progress=None) -> str:
    """Copy the file to the user's cloud folder and return a share link.
    on_progress(text) receives rclone's live status ('45% of 168 MiB, 620 KiB/s, ETA 2m10s')."""
    ok, remote = cloud_ready()
    if not ok:
        raise RuntimeError(remote)
    exe = [rclone_exe(), *rclone_config()]
    dest = remote.rstrip("/")

    def errors(stderr: str) -> str:  # keep real errors, drop rclone's informational NOTICE lines
        lines = [l for l in stderr.splitlines() if "NOTICE" not in l and l.strip()]
        return " | ".join(lines)[-400:] or stderr[-400:]

    import hashlib
    import re as _re

    from config import log
    # unique name in the cloud folder (never collides with / replaces an older upload)
    remote_name = f"{path.stem} [{hashlib.sha1(str(path).encode()).hexdigest()[:6]}]{path.suffix}"
    # --local-encoding None: rclone otherwise reads full-width characters common in video titles (｜ ： ？) as
    # escapes for | : ? and can't find the file ("directory not found")
    proc = subprocess.Popen([*exe, "copyto", "--local-encoding", "None", str(path), f"{dest}/{remote_name}",
                             "--stats", "2s", "--stats-one-line", "-v"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            text=True, encoding="utf-8", errors="replace")
    tail: list[str] = []
    retries: list[str] = []
    for line in proc.stderr:  # stream progress while uploading
        tail = (tail + [line])[-40:]
        if "ERROR" in line or _re.search(r"Attempt \d+/\d+ failed", line):
            retries.append(line.strip()[-200:])  # rclone retries silently; keep the reason visible
            log.warning("rclone: %s", line.strip())
        m = _re.search(r"([\d.]+ \w?i?B) / ([\d.]+ \w?i?B), (\d+)%, ([\d.]+ \w?i?B/s), ETA (\S+)", line)
        if m and on_progress:
            again = f" (retry after a problem: {retries[-1][-80:]})" if retries else ""
            on_progress(f"{m.group(3)}% of {m.group(2)}, {m.group(4)}, about {m.group(5)} left{again}")
    if proc.wait(timeout=7200):
        raise RuntimeError(f"rclone upload failed: {errors(''.join(tail))}")
    if retries:
        import health
        health.record("cloud_upload", True, f"rclone had to retry: {retries[0][-200:]}",
                      "Usually a temporary Drive/network hiccup; if it repeats, run diagnose.")
    path = path.with_name(remote_name)  # the link below refers to the uploaded name
    hours = int(CFG.get("download_link_hours", 24))
    r = subprocess.run([*exe, "link", f"{dest}/{path.name}", "--expire", f"{hours}h"],
                       capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    if r.returncode:  # some backends (Google Drive) don't support --expire
        r = subprocess.run([*exe, "link", f"{dest}/{path.name}"],
                           capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    if r.returncode or not r.stdout.strip():
        raise RuntimeError(f"Uploaded, but couldn't create a share link: {errors(r.stderr)}")
    return r.stdout.strip().splitlines()[-1]
