# Reel Analyzer

**Let Claude watch, download, edit and deliver videos from any link: Instagram Reels, YouTube,
Facebook, X, TikTok, Vimeo, news sites, web pages, short links and raw HLS/DASH streams. Speech
*and* visuals, in sync, and every follow-up handled in the same chat.**

[![CI](https://github.com/brijeshkamani11/reel-analyzer/actions/workflows/ci.yml/badge.svg)](https://github.com/brijeshkamani11/reel-analyzer/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)
![MCP server](https://img.shields.io/badge/MCP-server-8A2BE2.svg)
![Platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20macOS%20%7C%20Linux%20%7C%20Docker-lightgrey.svg)
[![M8ven Verified](https://m8ven.ai/badge/mcp/brijeshkamani11-reel-analyzer-vc3hkc?variant=verified&v=99e2087d34e15e118c62a069ab5a21f1)](https://m8ven.ai/mcp/brijeshkamani11-reel-analyzer-vc3hkc?s=readme)

An [MCP](https://modelcontextprotocol.io) server that you run on your own computer (or a server). Share a
video link with Claude, even from the phone app's **Share** button:
- The server downloads the video, transcribes the speech on your GPU and picks a frame at every visual
  change. Claude gets a **time-synced timeline**: each frame next to the words spoken while it was on screen.
- Then just keep talking: *"give me a Drive link"*, *"make it small enough for WhatsApp"*, *"only
  1:00–1:30"*, *"screenshot at 0:42"*, *"full transcript as subtitles"*, *"delete it"*. Each request
  maps to a tool that works on the file already on your server.

```text
━━ Frame 3/12 · on screen 0:04.1–0:07.9 · hard cut to a new shot · image at 0:04.6
🗣 [0:04.2–0:06.0] First, toast the cumin seeds in a dry pan
🗣 [0:06.0–0:07.8] until they smell nutty, about thirty seconds
[frame image]
━━ Frame 4/12 · on screen 0:07.9–0:09.4 · picture changed (zoom/new element) · image at 0:08.3
🗣 (no speech during this shot — visuals/music only)
[frame image]
```
<sub>Illustrative example of what Claude receives from `analyze_video`.</sub>

> **Responsible use:** only analyze or download videos you have the right to use. Downloading from Instagram
> with your account breaks Instagram's terms; keep it to personal, low-volume use. Not affiliated with or
> endorsed by Instagram/Meta, YouTube/Google or Anthropic.

## What you can ask

| You say (first message or any follow-up) | Tool Claude uses |
|---|---|
| *(a bare link)* · "what's this about" · summarize · translate · "what's the hook/script" | `analyze_video` |
| An Instagram photo post or carousel · "what does this post say" · "save these photos" | `analyze_video`, `download_video` |
| "what happens at 1:20" · "read the text on screen" · fast cuts | `look_closer` |
| "full transcript" · "exact words" · "subtitles file (.srt)" | `get_transcript` |
| "what qualities are there" · "is 4K available" · "how big is it" | `find_videos` |
| "download this" · "in 720p" · "only the audio as mp3" · "save 1:20–1:45" | `download_video` |
| "give me a Drive link" · "the link is slow" · "link expired" · "send it again" · "direct link" | `deliver` |
| "make it smaller / for WhatsApp" · "cut 1:00–1:30" · "convert to mp3" · "screenshot at 0:42" · "make a GIF" · "remove the sound" · "720p version" | `transform` |
| "is it done?" · "what's on the server?" · "the video from before" | `my_files` |
| "delete it now" · "keep it longer" · "stop the download" · "forget that video" | `manage` |
| "always 720p" · "summaries in Hindi" · "prefer Drive links" | `preferences` |
| "it's not working" · errors · "is everything OK?" | `status`, `diagnose`, `maintenance` |
| "report this bug" · "it should also…" · "here's my review" · "what happened to my report?" | `feedback` |

Follow-ups reuse what's already on the server: nothing is downloaded twice, a Drive link is uploaded once and
reused, and analysis stays cached while you keep asking.

## How Claude knows what to do

Claude only knows what the connector tells it, so the connector tells it in three layers:
1. **Server instructions**, sent whenever Claude connects. They contain the request-to-tool map above, plus
   one rule: *files live on your server, so Claude's own Google Drive/Gmail connectors can't reach them; use
   `deliver` instead*. Without that rule, Claude would try its own Drive connector and give up.
2. **Every result ends with "Follow-ups"**: the exact next calls with this video's `file_id` (Drive link,
   compress, clip, transcript, delete…). Claude doesn't have to remember IDs or guess tool names.
3. **The Claude skill** (`skills/reel-analyzer`, optional but recommended): when to act and when to ask, how
   your words map to options ("for WhatsApp" → compress to 16 MB, "song only" → mp3), progress etiquette,
   a troubleshooting playbook and how long files are kept. Plus 5 **prompts** in the connector menu:
   *Analyze a video*, *Download a video*, *Extract audio*, *Fix the video connector*, *Send feedback or report a problem*.

## How it works

```mermaid
flowchart LR
    A["You (Claude app, claude.ai,<br/>Claude Code/Desktop)"] --> B[Claude]
    B -- "MCP tools" --> C["Reel Analyzer server<br/>(your PC or Docker)"]
    C --> D["Shared engine:<br/>page reader → yt-dlp<br/>(redirects, page scan, DRM check)"]
    D --> E["whisper.cpp GPU / CPU<br/>speech"]
    D --> F["ffmpeg: frames, sync check,<br/>edits (clip, compress, GIF…)"]
    E --> G["Timeline / files on the server"]
    F --> G
    G -- "deliver" --> H["Link: direct · Tailscale · Google Drive · server"]
    G --> B
```

---

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/), [ffmpeg](https://ffmpeg.org), Python 3.10+ to run the
installer (uv provides 3.12 for the server). [Node.js](https://nodejs.org) is recommended, because YouTube
uses a JavaScript challenge.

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
- writes the config and prints ready-to-paste setup for each Claude client below.

Options: `--cpu`, `--yes` (don't ask before downloads), `--cookies <file>` (Instagram sign-in). If the GPU
build isn't possible, it says what to install and uses the CPU engine, so everything still works.

## Connect it to Claude

### A) Claude Code (same computer)
```bash
claude mcp add reel-analyzer -- uv --directory /path/to/reel-analyzer run python server.py --stdio
```
On Windows add `-e UV_PROJECT_ENVIRONMENT="%USERPROFILE%\.reel-analyzer\venv"` after `reel-analyzer`
(`install.py` prints the exact command).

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
On Windows also add `"env": {"UV_PROJECT_ENVIRONMENT": "C:\\Users\\<you>\\.reel-analyzer\\venv"}`.

### C) claude.ai and the Claude phone app (from anywhere)
These connect from Anthropic's servers, so the server needs a **public HTTPS address**:
1. Run the server and keep it running: `.\start.ps1` (Windows) or `./start.sh` (macOS/Linux). Both restart it
   if it crashes. On Windows you can add a Task Scheduler task that runs `start.ps1` at login.
2. Give it a public address:
   - **Tailscale Funnel** (easiest, free): `tailscale funnel --bg 8765` → `https://<machine>.<tailnet>.ts.net`
   - **Cloudflare Tunnel**: `cloudflared tunnel --url http://127.0.0.1:8765`
   - **A server with a domain**: Docker (D) behind Caddy/nginx with HTTPS
3. claude.ai → **Settings → Connectors → Add custom connector** → `https://<public-host>/<token>/mcp`
   (`python server.py --print-token`). The URL is a secret.
4. Install the skill: claude.ai → **Settings → Capabilities → Skills → Upload skill** →
   `reel-analyzer.skill` from the [latest release](https://github.com/brijeshkamani11/reel-analyzer/releases/latest).
5. On the phone: open a reel → **Share → Claude** → "analyze this".

Clients that can send headers can use `https://<public-host>/mcp` with `Authorization: Bearer <token>`.
Set `public_url` so `diagnose` checks the address from outside.

### D) Docker / hosted server (CPU)
```bash
docker compose up -d --build
docker compose exec reel-analyzer python server.py --print-token
```
- It listens on `127.0.0.1:8765` of the host; put an HTTPS proxy or tunnel in front.
- Data lives in `./data`; health check at `GET /healthz`.
- Instagram: put `instagram_cookies.txt` in `./data` and set `REEL_COOKIES_FILE`.
- CPU-only (faster-whisper `small`; `REEL_WHISPER_MODEL=medium` is more accurate, about 3× slower).
- ⚠️ **Instagram often blocks cloud/datacenter IPs.** A home PC is the most reliable host for Instagram.

## Instagram sign-in (cookies)
1. Install a local-only "Get cookies.txt LOCALLY"-type extension in your browser.
2. Open instagram.com while signed in → export.
3. `python install.py --cookies <file>`, then restart.

`status`/`diagnose` show when the session expires and warn 3 days before. Use a secondary account for heavy use.

---

## Tools reference

| Tool | What it does |
|---|---|
| `analyze_video(url, frames=0)` | Time-synced timeline: a frame per visual change, plus the speech heard during it. Frames are automatic (16 reels / 20 ≤10 min / 24 longer; max 32) |
| `look_closer(url, start, end, frames=8)` | Up to 16 sharper (1024 px) frames plus the exact speech for any range |
| `get_transcript(url, format)` | Full transcript: `text` (timestamped), `plain`, or `srt`/`vtt` subtitle files with a link |
| `find_videos(url)` | Every video at a link with qualities, codecs, audio tracks, subtitles, delivery type; flags DRM/live; says if a direct link works |
| `download_video(url, quality, container, mode, audio_format, subtitles, start, end, item, format_id, delivery)` | Saves the video, a clip or the audio; merges separate streams and **verifies A/V sync** |
| `deliver(file_id or url, via)` | Sends a file already on the server: `cloud` (Drive share link, uploaded once and reused) · `server` (new link) · `direct` (site link) |
| `transform(action, file_id or url, …)` | Edits a file already on the server: `clip` · `compress` (to a size, e.g. 16 MB) · `resize` · `audio` · `mute` · `frame` (screenshot) · `gif` |
| `my_files()` | What's on the server: work in progress, downloads (with file_id, links, time left) and analyzed videos |
| `manage(action, file_id or url)` | `delete` (PC + cloud copy) · `keep` (longer than auto-cleanup) · `cancel` (running download) · `forget` (cached analysis) |
| `preferences(action, …)` | Saved defaults: quality, container, audio format, delivery, summary language, analysis focus, size to confirm |
| `status()` / `diagnose()` | Quick summary / live check of every dependency (Instagram, YouTube, GPU, CPU fallback, cookies, disk, public address, cloud) with fixes |
| `maintenance(action)` | `update_ytdlp` (then auto-restart) · `clear_cache` · `restart_server`; Claude asks first |
| `feedback(action, …)` | `submit` (bug · feature · improvement · review · question; draft first, saved only when confirmed) · `list` · `view` · `update` (status, owner only) · `export` (pre-filled GitHub issue) |

Long work (big downloads, transcription, uploads, edits) never hits Claude's tool timeout. Each call waits up
to 100 s, then returns "⏳ still working: 45%…". The work continues in the background, and calling again
with the same arguments collects the result.

## Downloading, editing and delivering

**Links from anywhere:**
- **Short and redirect links** are followed hop by hop. Every hop must be a public address, so a link can't
  reach your home or cloud network.
- **Web pages:** yt-dlp's 1,800+ site readers first, then its generic reader. Failing that, a page scan for
  `<video>`, `og:video`, iframes, JSON-LD and `.m3u8`/`.mpd`/`.mp4` links in scripts. Bot-protected sites are
  retried with browser impersonation.
- **HLS/DASH streams:** chunks download in parallel and are joined into one file.
- **A/V sync:** separate streams are merged, then `ffprobe` checks the sync. If it drifts, it's repaired:
  first a lossless shift of the audio by the measured offset, then a re-timestamp, then an audio resample.
  Every attempt has a time limit.

**Download options:** `quality` (best/2160p…240p/worst), `container` (mp4/mkv/webm/auto), `mode`
(video+audio/video_only/audio_only), `audio_format` (mp3/m4a/opus/wav/flac), `subtitles`, `start`/`end`
(exact clip), `item` (video on a page; 0 = all), `format_id`.

**Edits on files already on the server** (`transform`, no new download):
- `compress` to a target size: if the first pass comes out too big, it's re-encoded smaller, so the result is never over the limit.
- `clip` cuts exactly at the given times.
- `frame` screenshots are also shown to Claude.
- `gif` is up to 30 s.
- If you only analyzed a video, edits work from the analysis copy (about 720p), and the result says so.

**Getting the file to your phone, fastest first** (`delivery` / `deliver(via=…)`):

| Way | How | Catch |
|---|---|---|
| `direct` | The site's own file link (its servers); nothing passes through your PC. **Tested before it's offered** | Only single-file videos. YouTube refuses outside its player (detected, falls back). Links expire |
| Tailscale on the phone | The server link goes peer-to-peer phone ↔ PC. Results say whether your phone connects **directly** (fast) or through a **relay** (🐢 slow, typical on mobile data) | One-time Tailscale app install |
| `cloud` | Upload to your Google Drive / OneDrive / Dropbox with [rclone](https://rclone.org), then a share link that opens without sign-in | One-time setup (below). Limited by home upload speed; runs in the background with progress |
| `server` | `/dl/<random-id>/<file>` link through your tunnel | Limited by home upload speed |

**Google Drive setup:**
1. Install rclone (`winget install Rclone.Rclone` / `brew install rclone`).
2. Run `rclone --config ~/.reel-analyzer/rclone.conf config create gdrive drive scope drive.file`. Your
   browser opens: sign in and allow. `drive.file` means rclone only sees files it uploads.
3. Set `"cloud_remote": "gdrive:Reel Analyzer"` in `config.json` and restart; check with `diagnose`.

Keep the rclone config in the data folder, as shown. On Windows, programs started from packaged apps (like
the Claude desktop app) get a private copy of `AppData`, which a server started by Task Scheduler can't see.
rclone's shared Google sign-in app is being retired during 2026; `diagnose` warns and links to creating
your own client ID.

**Refused on purpose:**
- DRM-encrypted videos (detected even when the site doesn't flag it),
- still-live streams,
- files over `download_max_gb`,
- content behind a login you haven't provided.

### Instagram photo posts and carousels

yt-dlp only reads Instagram *videos*, so photo posts and carousels used to fail with "No video formats found".
The connector now reads `instagram.com/p/…` posts the way Instagram's own web app does (with your Instagram
sign-in):

- **Analyze:** the caption, likes, location, and every slide in order. Photos are shown whole so Claude can read
  the text in them, and video slides become frames placed next to the speech heard while each is on screen.
  Instagram's own alt text is included as a hint.
- **Download:** every slide in original quality, plus one zip when there are several (one tap on a phone).
  `slides="2"` or `"1,3"` picks some, and `delivery="direct"` returns Instagram's own file links without a server
  copy. A post that was already analyzed is copied from the analysis, not downloaded again.
- **Look closer:** `start`/`end` are slide numbers for posts: `look_closer(url, start="2", end="2")` returns slide 2
  at full resolution.
- Reels and single-video posts keep using the video path.
## Automatic cleanup

A cleanup job runs every 30 minutes:

| Data | Deleted when |
|---|---|
| Analysis data (copy, frames, transcript) | **24 h after its last use**. Every follow-up restarts the clock |
| Files for remote users (phone, claude.ai) | Kept **until you start downloading** through the link (max 7 days), then **24 h after** |
| Cloud copies (Drive) | 24 h after upload |
| Links | When their file is deleted |
| Files for local users (Claude Code/Desktop on the same PC) | **Never**: they're your own saved files |
| Anything you `manage(action='keep')` | After the number of days you chose |

## Feedback, reviews and problem reports

Tell Claude what went wrong, what you wish it could do, or what you think of it. Claude turns it into a proper
report before anything is saved:

1. It works out what you mean from the chat (which video, which request, what came back), even from a short or
   frustrated message.
2. It writes a clear title and summary, expected vs actual for bugs, and attaches the link and tool involved.
   Your own words are kept alongside.
3. It shows you the short draft, asks only for what's missing, and saves it after you say yes.

Reports are stored on your server (`~/.reel-analyzer/feedback.json`) with automatic context (version, OS, engine,
recent errors). Secrets (your token, private download links) and your home folder path are removed. Each report
has a status, and every change is kept in its history:

| Status | Meaning |
|---|---|
| `pending` | Received, not looked at yet |
| `in_review` | Being looked at |
| `acknowledged` | Confirmed as real/valid, not scheduled yet |
| `planned` | Will be done |
| `done` | Fixed or built |
| `not_possible` | Can't be done (site limits, the law, the hardware) |
| `ignored` | Won't be acted on |
| `duplicate` | Same as another report |

Ask "what happened to my report?" to see its status. As the server's owner, say "mark FB-0003 as done" to update
one. To send a report to this project, ask Claude to export it: you get a pre-filled GitHub issue link to review
and submit yourself. Nothing is sent anywhere automatically.

## Keeping you informed

Every result starts with a **process log**:
```
✓ Read the Instagram page (with your Instagram cookies) (1.0s) — 'Video by …', 0:49
✓ Downloaded the video (2.2s) — 3.8 MB
✓ Visuals: tracked picture changes (1.8s) — 17 changes found
↺ Speech: transcribed with faster-whisper CPU small (27.4s) — GPU failed so the CPU engine was used
```
(✓ ok · ↺ fallback used · ✗ failed), then **⚠ warnings** to mention and **Follow-ups** to offer. Every failure
says **what happened · why · steps so far · what was tried automatically · temporary or not · how to fix**.

**Failure types** (each with a plain-language why and fix):
- **Retried after a wait:** `network`, `rate_limited`, `bot_check`, `forbidden`, `extractor_broken` (fixed by `maintenance(update_ytdlp)`)
- **Need you or can't be fixed:** `auth`, `unavailable`, `no_video_found`, `drm`, `live`, `too_big`, `too_long`, `blocked`, `bad_url`

**Automatic fallbacks:**
- page read without cookies, then other formats;
- GPU speech → CPU;
- site captions → speech recognition;
- change detection → evenly spaced frames;
- failed or stuck sync repairs → the next method.

**Self-healing:**
- `start.ps1`/`start.sh` restart a crashed server with backoff.
- Rate limits and bot checks get a cooldown.
- An hourly limit applies to new videos over HTTP (cached results don't count).

## Settings

Settings come from (later wins): defaults → `~/.reel-analyzer/config.json` → `REEL_<NAME>` environment
variables. `REEL_ANALYZER_HOME` moves the data folder.

| Setting | Default | Meaning |
|---|---|---|
| `host` / `port` | `127.0.0.1` / `8765` | HTTP bind (`0.0.0.0` in Docker) |
| `token` | generated | Secret for `/<token>/mcp` or `Authorization: Bearer` |
| `public_url` | — | Your public address; `diagnose` probes it |
| `engine` | `auto` | `auto` (GPU if installed) · `gpu` · `cpu` |
| `whispercpp_exe` / `gpu_model` / `gpu_device` | auto / auto / installer picks | GPU speech engine |
| `gpu_beam_size` / `gpu_no_fallback` | `3` / `true` | Tuned in testing for accuracy and speed |
| `whisper_model` / `cpu_threads` | `small` / half your cores | CPU engine |
| `max_duration_seconds` / `max_frames` | `3600` / `32` | Limits |
| `change_threshold` / `cut_threshold` / `fill_gap_seconds` | `14` / `20` / `12` | Frame selection |
| `tool_time_budget_seconds` | `100` | Max wait per call before "still working" |
| `cache_hours` / `cache_max_gb` | `24` / `3` | Analysis data: hours after last use / size cap |
| `download_dir` / `download_max_gb` | `~/Downloads/Reel Analyzer` / `4` | Downloads |
| `download_keep_hours_after_fetch` / `download_unfetched_max_days` | `24` / `7` | Retention for remote downloads |
| `cloud_remote` / `cloud_keep_hours` / `rclone_config` | — / `24` / `<data>/rclone.conf` | Cloud delivery |
| `cleanup_interval_minutes` | `30` | Cleanup frequency |
| `rate_limit_per_hour` | `60` | New videos per hour over HTTP (0 = unlimited) |
| `cookies_file` / `cookies_browser` | — | Instagram sign-in |
| `allow_private_networks` | `false` | Keep `false` on any server reachable from the internet |

## Where it runs (honest status)

| Setup | Status |
|---|---|
| Windows 11 + AMD RX 6500M (Vulkan), claude.ai and phone via Tailscale, Google Drive | ✅ Maintainer's daily setup: 49 s Hindi reel analyzed in ~18 s |
| Windows, Linux, macOS (offline tests, stdio, HTTP auth) and Docker | ✅ GitHub Actions on every push |
| Live-tested sources | ✅ Instagram, YouTube (8 qualities, merged in sync), generic `<video>` pages, redirects, HLS, Vimeo (DRM correctly refused) |
| Live-tested follow-ups | ✅ Drive link for an earlier download (no re-download), compress to a size, screenshot, transcript files |
| NVIDIA (Windows/Linux), Linux Vulkan, Apple Metal | ⚠️ Installer written but **not yet tested on real hardware**; please [report](https://github.com/brijeshkamani11/reel-analyzer/issues/new?template=hardware_report.yml) |
| Facebook, X, TikTok | ⚠️ Through yt-dlp, not individually tested; many need cookies |
| Instagram from cloud servers | ⚠️ Often blocked; home connections work best |

## Troubleshooting / FAQ

Ask Claude to **run `diagnose`** first.

| Symptom | Fix |
|---|---|
| Claude says it "can't upload to Drive" | Install the skill and/or start a new chat so Claude gets the updated instructions. The right call is `deliver(via='cloud')` |
| Phone download is slow (🐢 relay) | Use a Drive link (`deliver(via='cloud')`), or download on the same Wi-Fi as the PC |
| Instagram `auth` / "login required" | Re-export cookies → `python install.py --cookies <file>`, restart |
| `rate_limited` / `bot_check` | Wait 10–30 min (the server cools down by itself) |
| `extractor_broken` | `maintenance(update_ytdlp)` |
| "GPU failed, CPU engine used" | `diagnose` GPU line; re-run `python install.py`; check `gpu_device` |
| Connector unreachable from claude.ai | PC asleep/off or the tunnel down → `diagnose` "Public access" |
| `drm` / `no_video_found` / `forbidden` / `blocked` | Protected video / login wall / site blocks bots / private address. The result says what to do |
| Windows "DLL load failed … filename too long" | Keep the venv at the short path (`start.ps1` and `install.py` do this) |

**Does Claude hear music?** No, only speech is transcribed; frames cover the visuals.<br>
**Does my data leave my machine?** Videos are processed locally. Claude gets transcripts and frames.
Drive uploads happen only when you ask.<br>
**Several users on one server?** Yes, with the shared token and an hourly limit; no per-user accounts.

## Development

```bash
uv sync                          # includes pytest
uv run pytest -q --timeout=300   # offline tests: no network or GPU needed
```

| File | Responsibility |
|---|---|
| `server.py` | MCP tools, instructions + request-to-tool map, follow-ups, HTTP/stdio, auth, cleanup loop |
| `jobs.py` | Analysis jobs, cache, last-use tracking |
| `media.py` | Shared engine: page reader, captions, file fetcher, speech (GPU/CPU), frame selection |
| `discover.py` / `urlsafe.py` | Finding videos at any link; redirect resolution with the private-address guard |
| `downloads.py` | Downloads, A/V sync repair, file index, links, retention |
| `delivery.py` | Direct links (tested), Tailscale path detection, rclone cloud upload/cleanup |
| `edits.py` / `tasks.py` | ffmpeg edits with progress; background tasks for edits and uploads |
| `health.py` / `doctor.py` | Error types (why/fix), health record; `diagnose` |
| `prefs.py` / `config.py` | Preferences; settings |
| `install.py`, `start.ps1`, `start.sh` | Setup and supervisors |

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and [CHANGELOG.md](CHANGELOG.md).

## License

MIT. See [LICENSE](LICENSE).
