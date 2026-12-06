# Reel Analyzer: let Claude "watch" Instagram Reels and YouTube videos

An [MCP](https://modelcontextprotocol.io) server that gives Claude eyes and ears for short videos.
You share an Instagram Reel or a YouTube video/Short link → it downloads the video, transcribes the
speech (GPU whisper.cpp, CPU fallback) and picks a frame at every visual change. Claude then gets a
**time-synced timeline**: each frame next to the speech heard while it was on screen.

```
━━ Frame 4/16 · on screen 0:06.8–0:10.8 · picture changed · image at 0:07.6
🗣 [0:07.2–0:09.5] 17 साल का एक ओडिनरी लड़का
🗣 [0:09.5–0:11.0] जिसे ट्रेडिंग में इंट्रेस्ट तो है
[frame image: "RAJU · 17 SAAL" title card]
```

**Features**
- Instagram Reels/posts and YouTube videos/Shorts; YouTube captions are used when available
- Accurate multilingual speech (large-v3-turbo; Hindi tested) on NVIDIA, AMD, Intel or Apple GPUs,
  with automatic CPU fallback
- Frames chosen at hard cuts **and** gradual transitions or pans, never blurred mid-transition
- `look_closer` zooms into any moment; results are cached for 24 h, so follow-ups are instant
- Long videos never hit the chat timeout: partial results first, then "call again"
- Every result has a process log; every failure says **what happened, why, what was tried and
  how to fix it**; `diagnose` live-checks every dependency
- Runs locally (Claude Code / Claude Desktop), behind a tunnel (claude.ai and the Claude phone app)
  or in Docker on a server

> Only download videos you have the right to use. Downloading from Instagram with your account
> breaks Instagram's terms; keep it to personal, low-volume use.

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
| `status(check_url="")` | Quick health summary: engines, cookie expiry, yt-dlp age, cache, last ok/error of each stage, recent errors with fixes |
| `diagnose()` | Live check of every dependency (~5 s): server crashes, ffmpeg, Node, disk, yt-dlp, cookies, **live Instagram test**, **live YouTube test**, **GPU self-test**, CPU fallback, **public address**. Each ✅/⚠️/❌ with why it matters and the fix |
| `maintenance(action)` | `update_ytdlp` (then auto-restart), `clear_cache`, `restart_server`. Claude is told to ask first |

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

## Where it runs (honest status)

| Setup | Status |
|---|---|
| Windows 11 + AMD RX 6500M (Vulkan), claude.ai and phone via Tailscale | ✅ Used daily by the author: Hindi reel in ~18 s |
| Windows, Linux, macOS: offline tests + stdio + HTTP auth | ✅ GitHub Actions on every push |
| Docker (CPU) | ✅ Builds and passes a health check in CI and locally |
| Claude Code / Claude Desktop via `--stdio` | ✅ Protocol tested (tools list over stdio) |
| NVIDIA on Windows (official CUDA build), Linux CUDA/Vulkan builds, Apple Metal | ⚠️ Installer paths written but **not yet tested on real hardware**. Please open an issue with the output |
| Instagram from cloud or datacenter servers | ⚠️ Often blocked by Instagram; home connections work best |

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
