# Reel Analyzer

**Let Claude watch, and download, videos from any link: Instagram Reels, YouTube, Facebook, X,
TikTok, Vimeo, news sites, web pages, short links and raw HLS/DASH streams. Speech *and* visuals,
in sync.**

[![CI](https://github.com/brijeshkamani11/reel-analyzer/actions/workflows/ci.yml/badge.svg)](https://github.com/brijeshkamani11/reel-analyzer/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)
![MCP server](https://img.shields.io/badge/MCP-server-8A2BE2.svg)
![Platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20macOS%20%7C%20Linux%20%7C%20Docker-lightgrey.svg)

An [MCP](https://modelcontextprotocol.io) server that gives Claude eyes and ears for short videos.
Share a Reel or a YouTube link with Claude (even from the phone app's **Share** button). The server
downloads the video, transcribes the speech on your GPU and picks a frame at every visual change.
Claude gets a **time-synced timeline**, each frame next to the words spoken while it was on screen,
so it can explain the hook, read on-screen text, summarize, translate or critique the edit.

```text
━━ Frame 3/12 · on screen 0:04.1–0:07.9 · hard cut to a new shot · image at 0:04.6
🗣 [0:04.2–0:06.0] First, toast the cumin seeds in a dry pan
🗣 [0:06.0–0:07.8] until they smell nutty, about thirty seconds
[frame image]
━━ Frame 4/12 · on screen 0:07.9–0:09.4 · picture changed (zoom/new element) · image at 0:08.3
🗣 (no speech during this shot — visuals/music only)
[frame image]
```
<sub>Illustrative example of what Claude receives.</sub>

## How it works

```mermaid
flowchart LR
    A["You share a link<br/>(Claude app, claude.ai,<br/>Claude Code/Desktop)"] --> B[Claude]
    B -- "analyze_video / look_closer" --> C["Reel Analyzer<br/>(MCP server on your PC<br/>or in Docker)"]
    C --> D["yt-dlp<br/>download ~720p"]
    D --> E["whisper.cpp on GPU<br/>(CPU fallback)<br/>timestamped speech"]
    D --> F["ffmpeg<br/>frame at each<br/>visual change"]
    E --> G["Time-synced timeline<br/>+ process log"]
    F --> G
    G --> B
```

**Features**
- **Any public video link:**
  - 1,800+ sites via yt-dlp, plus any web page with a `<video>`, embedded player, `og:video`,
    or `.m3u8`/`.mpd`/`.mp4` link inside its scripts
  - short and redirect links (followed safely)
  - direct files, and HLS/DASH streams made of chunks
  - site captions are used when available
- **Download whole videos** at the quality, container and mode you choose (or extract the audio):
  - separate video and audio streams are merged and **checked for sync**, then repaired
    automatically if they drift
  - remote users get an expiring download link
- Accurate multilingual speech (large-v3-turbo; Hindi tested) on NVIDIA, AMD, Intel or Apple GPUs,
  with automatic CPU fallback
- Frames chosen at hard cuts **and** gradual transitions or pans, never blurred mid-transition
- `look_closer` zooms into any moment; results are cached for 24 h, so follow-ups are instant
- Long videos never hit the chat timeout: partial results first, then "call again"
- Every result has a process log; every failure says **what happened, why, what was tried and
  how to fix it**; `diagnose` live-checks every dependency
- Runs locally (Claude Code / Claude Desktop), behind a tunnel (claude.ai and the Claude phone app)
  or in Docker on a server

> **Responsible use:** only analyze videos you have the right to use. Downloading from Instagram
> with your account breaks Instagram's terms; keep it to personal, low-volume use. This project is
> not affiliated with or endorsed by Instagram/Meta, YouTube/Google or Anthropic.

---

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/), [ffmpeg](https://ffmpeg.org), Python 3.10+ to run
the installer (uv provides 3.12 for the server). [Node.js](https://nodejs.org) is recommended
(YouTube uses a JavaScript challenge).

```bash
git clone https://github.com/brijeshkamani11/reel-analyzer.git
cd reel-analyzer
python install.py
```

The installer:
- checks the prerequisites and prints the exact install command for anything missing,
- installs the Python packages,
- detects your GPU and sets up the speech engine for it:
  - **NVIDIA on Windows:** downloads whisper.cpp's official CUDA build
  - **AMD/Intel (Vulkan), NVIDIA on Linux (CUDA), Apple Silicon (Metal):** builds whisper.cpp
  - **no GPU:** CPU engine
- downloads the model, picks your discrete GPU and runs a self-test,
- writes the config and **prints ready-to-paste setup for each Claude client** below.

Options: `--cpu` (CPU only), `--yes` (don't ask before downloads),
`--cookies <file>` (add Instagram sign-in).

If the GPU build can't be done (missing compiler/SDK), it says what to install and uses the CPU
engine, so everything still works.

---

## Connect it to Claude

### A) Claude Code (same computer)
```bash
claude mcp add reel-analyzer -- uv --directory /path/to/reel-analyzer run python server.py --stdio
```
On Windows add `-e UV_PROJECT_ENVIRONMENT="%USERPROFILE%\.reel-analyzer\venv"` after `reel-analyzer`
(`install.py` prints the exact command for you).

### B) Claude Desktop (same computer)
Add to `claude_desktop_config.json` (Settings → Developer → Edit Config), then restart Desktop:
```json
{
  "mcpServers": {
    "reel-analyzer": {
      "command": "uv",
      "args": ["--directory", "/path/to/reel-analyzer", "run", "python", "server.py", "--stdio"]
    }
  }
}
```
On Windows, also add `"env": {"UV_PROJECT_ENVIRONMENT": "C:\\Users\\<you>\\.reel-analyzer\\venv"}`
(again, `install.py` prints it).

### C) claude.ai and the Claude phone app (from anywhere)
These connect from Anthropic's servers, so the server needs a **public HTTPS address**:

1. Run the server and keep it running:
   `.\start.ps1` (Windows) or `./start.sh` (macOS/Linux). Both restart it if it crashes.
2. Give it a public address. Pick one:
   - **Tailscale Funnel (easiest, free):** install Tailscale, sign in, then
     `tailscale funnel --bg 8765` → `https://<machine>.<tailnet>.ts.net`
   - **Cloudflare Tunnel:** `cloudflared tunnel --url http://127.0.0.1:8765`, or a named tunnel on
     your own domain
   - **A server with a domain:** Docker (D) behind Caddy/nginx with HTTPS
3. claude.ai → **Settings → Connectors → Add custom connector** → URL:
   `https://<public-host>/<token>/mcp`. Get the token with `python server.py --print-token`.
   The URL is a secret, so don't share it.
4. On the phone: in Instagram open a reel → **Share → Claude** → "analyze this reel".

Clients that can send headers can use `https://<public-host>/mcp` with
`Authorization: Bearer <token>` instead of putting the token in the URL.

Set `public_url` in `config.json` (or `REEL_PUBLIC_URL`) so `diagnose` checks the address from outside.

### D) Docker / hosted server (CPU)
```bash
git clone https://github.com/brijeshkamani11/reel-analyzer.git && cd reel-analyzer
docker compose up -d --build
docker compose exec reel-analyzer python server.py --print-token
```
- It listens on `127.0.0.1:8765` of the host. Put an HTTPS reverse proxy or tunnel in front (see C).
- Data (config, cookies, cache, logs) lives in `./data`.
- Health check: `GET /healthz`.
- For Instagram: put `instagram_cookies.txt` in `./data` and set `REEL_COOKIES_FILE` in
  `docker-compose.yml`.
- The image is CPU-only (faster-whisper `small`; set `REEL_WHISPER_MODEL=medium` for better accuracy
  at roughly 3× the time). For GPU speed, run natively with `install.py`.
- ⚠️ **Instagram often blocks cloud and datacenter IP addresses**, even with valid cookies. YouTube
  works better, but may ask for a bot check. A home PC is the most reliable host for Instagram.

---

## Instagram sign-in (cookies)

Instagram refuses anonymous downloads, so the server needs a signed-in session:

1. In Chrome/Edge/Firefox, install a "Get cookies.txt LOCALLY"-type extension. Use a local-only
   one; some cookie extensions upload your data.
2. Open instagram.com while signed in → export → save the file.
3. Run `python install.py --cookies <that file>`. It copies the file into the data folder and
   updates the config. Restart the server.

`status`/`diagnose` show when the session expires and warn 3 days before. Use a secondary account
if you analyze many reels. Alternative: `"cookies_browser": "firefox"` reads Firefox's cookies
directly. Chrome/Edge direct reading usually fails on Windows because of cookie encryption.

---

## Tools Claude gets

| Tool | What it does |
|---|---|
| `analyze_video(url, frames=0, prefer_captions=True)` | Time-synced timeline: a frame per visual change and the speech heard during it. `frames=0` = automatic (16 for reels, 20 up to 10 min, 24 longer; max 32) |
| `look_closer(url, start, end, frames=8)` | Up to 16 sharper (1024 px) frames plus the exact speech for any time range: "what flashes at 0:39?", small on-screen text |
| `deliver(file_id or url, via)` | Sends an already-downloaded file again (Drive link, new server link, direct link) without re-downloading; a Drive link is uploaded once and reused |
| `my_files()` | Lists downloads (file_id, links, time left before cleanup) and analyzed videos on the server |
| `preferences(action, ...)` | Remembers lasting choices on the server: default quality, container, audio format, summary language, analysis focus, size to confirm before downloading |
| `find_videos(url)` | Lists every video at a link (page, playlist, short link, stream) with all qualities, codecs, audio tracks, subtitles and delivery type; flags DRM and live streams |
| `download_video(url, quality, container, mode, audio_format, subtitles, start, end, item, format_id)` | Saves the full video (or a clip, or audio only) and verifies A/V sync. Returns the file path and an expiring link |
| `status(check_url="")` | Quick health summary: engines, cookie expiry, yt-dlp age, cache, last ok/error of each stage, recent errors with fixes |
| `diagnose()` | Live check of every dependency (~5 s): server crashes, ffmpeg, Node, disk, yt-dlp, cookies, **live Instagram test**, **live YouTube test**, **GPU self-test**, CPU fallback, **public address**. Each ✅/⚠️/❌ with why it matters and the fix |
| `maintenance(action)` | `update_ytdlp` (then auto-restart), `clear_cache`, `restart_server`. Claude is told to ask first |

## Downloading videos

Ask Claude things like *"download this in 720p"*, *"save just the audio as mp3"*, *"get 1:20–1:45 as a clip"*
or *"what qualities are available?"*.

| Option | Values |
|---|---|
| `quality` | `best` · `2160p` · `1440p` · `1080p` · `720p` · `480p` · `360p` · `240p` · `worst` (picks the best version at or below that height) |
| `container` | `mp4` (default, plays everywhere) · `mkv` · `webm` · `auto` |
| `mode` | `video+audio` (default) · `video_only` · `audio_only` |
| `audio_format` | `mp3` · `m4a` · `opus` · `wav` · `flac` · `best` (audio_only) |
| `subtitles` | `true` embeds available subtitles |
| `start` / `end` | Save only a clip (`"1:20"`, `"95.5"`), cut exactly at those times |
| `item` | Which video on a page or playlist (`0` = all, up to 50) |
| `format_id` | An exact format from `find_videos` (expert use, e.g. `"137+140"`) |

**How links are handled:**
- **Short and redirect links:** followed hop by hop (HTTP 3xx and HTML meta-refresh). Every hop
  must be a public internet address, so a link can't reach your home or cloud network. This
  protects a public server.
- **Web pages:** yt-dlp's site readers first, then its generic page reader. If both fail, the page
  itself is scanned for `<video>`/`<source>`, `og:video`/`twitter:player`, iframes, JSON-LD and
  `.m3u8`/`.mpd`/`.mp4` links in scripts. Each one found is tried. Sites with bot protection are
  retried with browser impersonation.
- **HLS/DASH streams:** chunks download in parallel and are joined into one file.
- **Audio/video sync:** after merging, `ffprobe` compares the start time and length of the audio and
  video tracks. If they're off by more than 0.1 s, it re-timestamps them losslessly; if that's not
  enough, it resamples the audio to the video clock. The result is reported.
- **Where files go:** `~/Downloads/Reel Analyzer` (Docker: `/data/downloads`). Remote users (claude.ai or
  phone) get a `/dl/<random-id>/<file>` link that opens in the phone browser and expires after 24 h.

**Getting the file to your phone fast** (`delivery` option, fastest first):

| Delivery | How | Speed | Catch |
|---|---|---|---|
| `direct` | The site's own file link (its CDN); nothing passes through your PC. **Tested before it's offered** | 🚀🚀 | Only for single-file videos. YouTube refuses outside its player (detected → falls back). Links expire; some only work on the server's Wi-Fi |
| Tailscale on the phone | The same server link travels directly phone ↔ PC instead of via the public relay. Install Tailscale on the phone with the same account (detected automatically) | 🚀 (local speed at home) | One-time app install |
| `cloud` | Upload to your Google Drive / OneDrive / Dropbox with [rclone](https://rclone.org), then a share link | 🚀 from anywhere | One-time: install rclone, `rclone config`, set `cloud_remote` (e.g. `"gdrive:Reel Analyzer"`) |
| `server` / `auto` | `/dl/...` link through your tunnel (`auto` also adds a tested direct link when one exists) | OK | Limited by your home upload speed |

**Automatic cleanup (retention).** A cleanup job runs every 30 minutes:

| Data | Deleted when |
|---|---|
| Analysis data (video copy, frames, transcript) | **24 h after its last use**. Follow-up questions, `look_closer` and audio reuse restart the clock |
| Downloads made for remote users (phone, claude.ai) | Kept **until you start downloading** through the link (max 7 days), then **24 h after the download** |
| Cloud copies (Drive, etc.) | 24 h after upload |
| Download links | When their file is deleted |
| Downloads for local users (Claude Code or Desktop on the same computer) | **Never**: they're your own saved files |

Change these with `cache_hours`, `download_keep_hours_after_fetch`, `download_unfetched_max_days`,
`cloud_keep_hours` and `cleanup_interval_minutes`.

**Setting up `cloud` with Google Drive:**
1. Install rclone (`winget install Rclone.Rclone` / `brew install rclone`).
2. Run `rclone --config ~/.reel-analyzer/rclone.conf config create gdrive drive scope drive.file`.
   Your browser opens: sign in and allow. `drive.file` means rclone only sees files it uploads.
3. Set `"cloud_remote": "gdrive:Reel Analyzer"` in `config.json`, then restart. Check with `diagnose`.

Keep the rclone config in the data folder as shown. On Windows, programs started from packaged apps
(like the Claude desktop app) get a private copy of `AppData`, which a server started by Task Scheduler
can't see. Drive share links are "anyone with the link" and don't expire, so delete old files from the
Drive folder now and then. rclone's shared Google sign-in app is being retired during 2026; `diagnose`
warns about it and links to creating your own client ID.

**Refused on purpose:**
- **DRM-encrypted videos** (streaming services, some Vimeo videos), detected even when the site
  doesn't flag it.
- **Live streams that are still running** (use the replay later).
- **Files over `download_max_gb`.**
- **Videos that need a login you haven't provided.**

Only download videos you have the right to save.

## Make Claude use it well: skill, prompts, preferences

**Claude skill (recommended).** [`skills/reel-analyzer/SKILL.md`](skills/reel-analyzer/SKILL.md) is a playbook
Claude loads whenever you share a video link or mention watching or downloading one. It covers:
- which tool fits the request,
- when to just act and when to ask, with one short question,
- how your words map to options ("for WhatsApp" → 480p, "song only" → mp3),
- how to report progress without spamming,
- a troubleshooting playbook, and what to do when the connector is offline.

Install it in claude.ai under **Settings → Capabilities → Skills → Upload skill**. Upload
`reel-analyzer.skill` from the [latest release](https://github.com/brijeshkamani11/reel-analyzer/releases/latest),
or a zip of the `skills/reel-analyzer` folder. In Claude Code, copy the folder into `~/.claude/skills/`.

**Prompts (shortcuts).** The connector offers ready-made prompts in Claude's connector menu:
*Analyze a video*, *Download a video*, *Extract audio*, *Fix the video connector*.

**Preferences.** Say "always download 720p mp4" or "summarize videos in Hindi" and Claude saves it with
the `preferences` tool, on your server, so it applies in every chat. Empty download options use these defaults.

**Shared engine and reuse.** Analysis and downloads use one engine: one page reader (redirects, page scan,
impersonation, DRM/live checks), one caption fetcher and one file fetcher (retries, without-cookies
retry, fallback formats). Nothing is fetched twice:
- analyzing a link you already downloaded reuses that file,
- asking for the audio of a video you analyzed extracts it from the analysis copy in about a second,
- repeating a download with the same options returns the existing file.

## Keeping you informed

Every result starts with a process log:
```
✓ Read the Instagram page (with your Instagram cookies) (1.0s) — 'Video by …', 0:49
✓ Downloaded the video (2.2s) — 3.8 MB
✓ Visuals: tracked picture changes (1.8s) — 17 changes found
↺ Speech: transcribed with faster-whisper CPU small (27.4s) — GPU failed so the CPU engine was used
```
(✓ ok · ↺ fallback used · ✗ failed), followed by **⚠ Warnings / fallbacks** that Claude mentions.
While work is still running: "⏳ Still working — nothing has failed", the steps so far, and when
to ask again. Every failure lists **what happened · why · steps so far · what was tried
automatically · temporary or not · how to fix**.

## Failures, retries and self-healing

- **Time budget:** a call waits at most `tool_time_budget_seconds` (100). The rest continues in the
  background, and the next call picks it up from the cache.
- **Download:** one quick retry for network blips. If sign-in is rejected, one try without cookies
  (public posts). Then up to two fallback video formats.
- **Error types with fixes:**
  - `auth` (re-export cookies)
  - `rate_limited` (wait; cooldown applied)
  - `bot_check`
  - `unavailable` (private, deleted or wrong link)
  - `extractor_broken` (→ `maintenance(update_ytdlp)`)
  - `network`, `too_long`, `bad_url`
- **Speech:** if the GPU engine fails or times out, the CPU engine takes over. If YouTube captions
  fail, speech recognition is used.
- **Visuals:** if change detection fails, frames are evenly spaced instead, with a warning.
- **Crash recovery:** `start.ps1`/`start.sh` restart the server with backoff. Exit code 3 =
  planned restart.
- **Rate limit (HTTP only):** at most `rate_limit_per_hour` new videos per hour (60). Cached results
  and follow-ups don't count.

---

## Settings

Settings come from (later wins): defaults → `~/.reel-analyzer/config.json` → environment variables
`REEL_<NAME>` (e.g. `REEL_PORT=9000`). Set `REEL_ANALYZER_HOME` to move the data folder.

| Setting | Default | Meaning |
|---|---|---|
| `host` / `port` | `127.0.0.1` / `8765` | HTTP bind address (`0.0.0.0` in Docker) |
| `token` | generated | Secret for `/<token>/mcp` or `Authorization: Bearer` |
| `public_url` | — | Your public HTTPS address; `diagnose` probes it |
| `engine` | `auto` | `auto` = GPU if installed else CPU · `gpu` = try GPU then CPU · `cpu` |
| `whispercpp_exe` / `gpu_model` | auto | Paths to whisper.cpp's `whisper-cli` and the ggml model |
| `gpu_device` | `0` (installer picks) | GPU index; the installer prefers the discrete GPU |
| `gpu_beam_size` | `3` | `1` was faster but skipped speech in tests |
| `gpu_no_fallback` | `true` | No temperature retries: same accuracy, ~4× faster in tests |
| `whisper_model` | `small` | CPU engine model: tiny · base · small · medium · large-v3-turbo |
| `cpu_threads` | half your cores | CPU engine threads |
| `max_duration_seconds` | `3600` | Refuse longer videos |
| `max_frames` | `32` | Frame cap (default count is automatic) |
| `change_threshold` / `cut_threshold` | `14` / `20` | Visual change sensitivity (lower = more frames) |
| `fill_gap_seconds` | `12` | Extra frame if the picture doesn't change for this long |
| `tool_time_budget_seconds` | `100` | Max wait per call before returning a partial result |
| `cache_hours` / `cache_max_gb` | `24` / `3` | Cache lifetime and size |
| `rate_limit_per_hour` | `60` | New videos per hour over HTTP (0 = unlimited) |
| `cookies_file` / `cookies_browser` | — | Instagram sign-in |
| `download_dir` | `~/Downloads/Reel Analyzer` | Where downloaded files are saved |
| `download_max_gb` | `4` | Refuse single files larger than this |
| `download_link_hours` | `24` | Lifetime of `/dl/...` download links |
| `cloud_remote` | — | rclone destination for `delivery="cloud"`, e.g. `gdrive:Reel Analyzer` |
| `allow_private_networks` | `false` | Keep `false` on any server reachable from the internet |

## Where it runs (honest status)

| Setup | Status |
|---|---|
| Windows 11 + AMD RX 6500M (Vulkan), claude.ai and phone via Tailscale | ✅ Maintainer's daily setup: 49 s Hindi reel analyzed in ~18 s |
| Windows, Linux, macOS: offline tests + stdio + HTTP auth | ✅ GitHub Actions on every push |
| Docker (CPU) | ✅ Builds and passes a health check in CI and locally |
| Claude Code / Claude Desktop via `--stdio` | ✅ Protocol tested (tools list over stdio) |
| NVIDIA on Windows (official CUDA build), Linux CUDA/Vulkan builds, Apple Metal | ⚠️ Installer paths written but **not yet tested on real hardware**. Please open an issue with the output |
| Instagram from cloud or datacenter servers | ⚠️ Often blocked by Instagram; home connections work best |
| Downloads tested live | ✅ Generic page `<video>`, http→https redirect, HLS stream (5 qualities, clip), YouTube (8 qualities, separate streams merged in sync, MP3), Vimeo embed found by page scan (DRM correctly refused) |
| Facebook, X, TikTok and other sites | ⚠️ Handled through yt-dlp's site readers but not individually tested here; many need cookies for anything not fully public |

If you run it on hardware marked ⚠️, please
[report how it went](https://github.com/brijeshkamani11/reel-analyzer/issues/new?template=hardware_report.yml);
that's how those rows turn green.

## Troubleshooting / FAQ

Start by asking Claude to **run `diagnose`**. It checks every part live and says what to fix.

| Symptom | Likely cause → fix |
|---|---|
| Instagram: `auth` / "login required" | Session missing or expired → re-export cookies (`python install.py --cookies <file>`), then restart |
| Instagram: `rate_limited` | Too many requests → wait 10–15 min (the server cools down by itself) |
| YouTube: `bot_check` | YouTube is suspicious of this connection → wait 10–30 min; on servers, use a home connection or YouTube cookies |
| `extractor_broken` | The site changed → ask Claude to run `maintenance(update_ytdlp)` |
| "GPU failed, CPU engine used" | Driver or device issue → `diagnose` GPU line; re-run `python install.py`; check `gpu_device` |
| Very slow speech on CPU | Expected for long or non-English audio → install the GPU engine, or set `whisper_model` to `base` |
| claude.ai says the connector is unreachable | The PC is off or asleep, or the tunnel is down → `diagnose` "Public access" line |
| Windows: "DLL load failed … filename too long" | Deep folder path → keep the venv at the short path (`start.ps1` and `install.py` do this) |
| "Still working — call again" | Long video → it continues in the background; call again in the suggested time |
| `drm` | The publisher encrypts the video → it can't be downloaded; use their app's offline feature |
| `no_video_found` | The page has no fetchable video (often a login wall) → open it in a browser; if it plays, right-click the video → *Copy video address* and share that |
| `forbidden` (403) | The site blocks automated requests, or it's region or login restricted → try later, or from a home connection |
| `blocked` | The link points to a private or local address → only public internet links are allowed |

**Does Claude hear music or sound effects?** No. Only speech is transcribed. Visuals are covered by frames.<br>
**Does my data leave my machine?** Video processing is local. Claude receives the transcript and frames.
Cookies and the token never leave the server.<br>
**Can several people use one server?** Yes, through the HTTP endpoint and the shared token, with an hourly
limit on new videos. Per-user accounts aren't built in.

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Report security
problems privately: [SECURITY.md](SECURITY.md). Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## Development

```bash
uv sync           # includes pytest
uv run pytest -q  # offline tests: no network or GPU needed
```
Code layout:
- `server.py`: MCP tools and HTTP/stdio entry point
- `jobs.py`: background jobs and cache
- `media.py`: download, speech, frames
- `health.py`: error types and health record
- `doctor.py`: `diagnose`
- `config.py`: settings
- `install.py`: setup
- `start.ps1` / `start.sh`: supervisors

### Rebuilding whisper.cpp manually (Windows + AMD/Intel example)
```powershell
$env:VULKAN_SDK = "C:\VulkanSDK\<version>"; $env:PATH = "$env:VULKAN_SDK\Bin;C:\Program Files\CMake\bin;" + $env:PATH
cd $env:USERPROFILE\.reel-analyzer\whisper.cpp
cmake -S . -B build -DGGML_VULKAN=ON -DWHISPER_SDL2=OFF -DBUILD_SHARED_LIBS=OFF
cmake --build build --config Release -j 12 --target whisper-cli
```

## License

MIT. See [LICENSE](LICENSE).
