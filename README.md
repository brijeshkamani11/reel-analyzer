# Reel Analyzer: let Claude "watch" Instagram Reels and YouTube videos

Share a reel from Instagram to the Claude app → Claude calls this connector (a remote MCP server
running on your own PC) → it downloads the video, transcribes the speech on your GPU
(whisper.cpp + Vulkan, CPU fallback) and picks a frame at every visual change → Claude gets a
time-synced timeline (each frame next to the speech heard during it) and explains the video.
Follow-ups can zoom into any moment, and every step reports what happened and how to fix failures.

**Features:** Instagram Reels and YouTube videos/Shorts · accurate Hindi and other languages
(large-v3-turbo) · scene and transition-aware frames · 24 h cache · background jobs that never hit
the chat timeout · error types with fixes · live `diagnose` of every dependency · self-restarting
server.

**Built and tested on:** Windows 11, AMD Ryzen 5 5600H + Radeon RX 6500M (4 GB), Python 3.12,
mcp 2.3, yt-dlp 2026.12. Paths and the GPU device number in `config.json` will differ on other machines.

> Only download videos you have the right to use. Downloading from Instagram with your account
> is against Instagram's terms; keep it to personal, low-volume use.

```
Phone (Claude app) ──> Anthropic ──> https://<your-pc>.ts.net/<secret>/mcp ──> this server on your PC
                                        (Tailscale Funnel)                       yt-dlp + ffmpeg + whisper
```

## What's where

| Item | Location |
|---|---|
| Server code | `server.py` (MCP tools), `jobs.py` (background jobs + cache), `media.py` (download, transcription, frames), `health.py` (error classification + health record), `config.py`, `start.ps1` (supervisor) |
| Video cache (24 h, max 3 GB) | `%USERPROFILE%\.reel-analyzer\cache\` |
| Health record | `%USERPROFILE%\.reel-analyzer\health.json` |
| Python environment | `%USERPROFILE%\.reel-analyzer\venv` |
| Whisper model (~480 MB) | `%USERPROFILE%\.reel-analyzer\models` |
| Settings + secret token | `%USERPROFILE%\.reel-analyzer\config.json` |

The token in `config.json` is the only thing protecting the server. Don't share the full URL.
To revoke access, delete the `token` line and restart the server; a new one is generated.

## 1. Run the server

```powershell
.\start.ps1
```

It listens on `http://127.0.0.1:8765/<token>/mcp`, local only. The tunnel makes it public.

## 2. Instagram sign-in (cookies)

Instagram refuses anonymous downloads, so the server needs your Instagram session.

**Option A: Firefox (easiest).** Sign in to instagram.com in Firefox once, then set in `config.json`:
`"cookies_browser": "firefox"`.

**Option B: cookies.txt file.** In Chrome/Edge, install a "Get cookies.txt LOCALLY"-type
extension, open instagram.com while signed in, export, save as
`%USERPROFILE%\.reel-analyzer\instagram_cookies.txt`, then set:
`"cookies_file": "C:\\Users\\<you>\\.reel-analyzer\\instagram_cookies.txt"`.
Re-export if Instagram starts failing again (sessions expire after some weeks).

Reading cookies straight from Chrome/Edge (`"cookies_browser": "chrome"`) usually fails on Windows
because of Chrome's cookie encryption, so use A or B.

Tip: use a secondary Instagram account if you'll analyze lots of reels.

Restart the server after changing `config.json`.

## 3. Public HTTPS address (Tailscale Funnel)

```powershell
winget install Tailscale.Tailscale
```
1. Open Tailscale from the Start menu and sign in (free personal plan).
2. In a terminal run:
   ```powershell
   tailscale funnel --bg 8765
   ```
   The first time it prints a link to enable HTTPS + Funnel for your tailnet. Open it, approve,
   and run the command again. It prints your address, e.g. `https://victus.tail1234.ts.net`.
3. Get the secret path:
   ```powershell
   .\start.ps1 -ShowUrl
   ```
   Your connector URL = Tailscale address + that path, e.g.
   `https://victus.tail1234.ts.net/AbC...xyz/mcp`

`--bg` keeps Funnel running across restarts until you run `tailscale funnel --https=443 off`.

## 4. Add it to Claude (once)

1. On a computer, open claude.ai → **Settings → Connectors → Add custom connector**.
2. Name: `Reel Analyzer`; URL: your connector URL from step 3. No OAuth needed.
3. On your phone, in a chat, check the connector is switched on in the tools menu.

## 5. Use it

Instagram → reel → **Share** → **Claude** → add a line like
"analyze this reel: hook, what's shown, what's said, why it works" → send.

Long YouTube videos without captions take longer (about 1–3 min for 10 min). Reels and
Shorts take ~15–40 s. Claude may time out on very long videos.

## Tools Claude gets

| Tool | What it does |
|---|---|
| `analyze_video(url, frames=0, prefer_captions=True)` | Time-synced timeline: a frame per visual change, plus the speech heard during it |
| `look_closer(url, start, end, frames=8)` | Up to 16 frames at 1024 px plus the exact speech for any time range. For follow-ups ("what flashes at 0:39?") and small on-screen text |
| `status(check_url="")` | Quick summary: engines, cookie expiry, yt-dlp age, cache, last ok/error per stage, recent errors with fixes, optional live check of a link |
| `diagnose()` | Full live check (~5 s) of everything it depends on: server crashes, ffmpeg/ffprobe, Node, disk, yt-dlp, Instagram cookies, **live Instagram test**, **live YouTube test**, **GPU self-test** (confirms RX 6500M via Vulkan), CPU fallback model, **public access via Tailscale Funnel**. Each is ✅/⚠️/❌ with why it matters and the fix |
| `maintenance(action)` | `update_ytdlp` (then auto-restart), `clear_cache`, `restart_server`. Claude is told to ask you first |

Follow-up questions in the same chat use the result already in the conversation. `look_closer` and
repeat calls reuse the cached video, so they take well under a second.

## Keeping you informed

Every result has a **"What happened (process log)"** section, e.g.

```
✓ Read the Instagram page (with your Instagram cookies) (1.0s) — 'Video by …', 0:49
✓ Downloaded the video (2.2s) — 3.8 MB
✓ Visuals: tracked picture changes (1.8s) — 17 changes found
↺ Speech: transcribed with faster-whisper CPU small (27.4s) — GPU failed so the CPU engine was used
```

(✓ ok, ↺ fallback used, ✗ failed). It's followed by **⚠ Warnings / fallbacks** that Claude is told
to mention. Work still running → "⏳ Still working — nothing has failed", the steps so far and when to
ask again. Every failure states: **what happened · why · steps so far · what was tried
automatically · temporary or not · how to fix**.

## Failures, retries and self-healing

- **Time budget:** a call waits at most `tool_time_budget_seconds` (100). Work continues in the
  background. Claude gets what's ready (e.g. frames with "speech pending") and is told to call
  again; the next call picks up from the cache. Long videos never hit Claude's tool timeout.
- **Download:** one quick retry for network blips. If an auth error occurs, it tries once without
  cookies (public posts). If a format fails, it tries 2 fallback formats.
- **Error types**, each with a plain-language fix: `auth` (re-export cookies), `rate_limited`
  (wait 10 min), `bot_check`, `unavailable` (private/deleted/wrong link), `extractor_broken`
  (→ `maintenance(update_ytdlp)`), `network`, `too_long`, `bad_url`. Rate limits and bot checks get a
  cooldown, so retries don't make the block worse.
- **Transcription:** GPU fails or exceeds its timeout (2× video length) → automatically uses the CPU
  engine and says so. YouTube captions fail → Whisper.
- **Visuals:** change detection fails → evenly spaced frames, with a warning.
- **Proactive warnings** on every result: cookies expiring within 3 days, yt-dlp older than 45 days.
- **Crash recovery:** `start.ps1` restarts the server if it exits unexpectedly, with backoff
  (5 s … 5 min). Exit code 3 = planned restart.

## Start automatically at login

**Already set up:** a Task Scheduler task named **Reel Analyzer** runs `start.ps1` hidden at
login (restarts up to 3 times if it crashes). Output goes to
`%USERPROFILE%\.reel-analyzer\server.log`. Tailscale Funnel (`--bg`) also survives reboots.

| Action | Command |
|---|---|
| Restart after changing `config.json` | `Stop-ScheduledTask 'Reel Analyzer'; Start-ScheduledTask 'Reel Analyzer'` |
| Check it's listening | `Get-NetTCPConnection -LocalPort 8765 -State Listen` |
| See the log | `Get-Content $env:USERPROFILE\.reel-analyzer\server.log -Tail 30` |
| Remove auto-start | `Unregister-ScheduledTask 'Reel Analyzer' -Confirm:$false` |

If you move this folder, re-create the task (its path points at this `start.ps1`).

Laptop power settings: plugged in → Sleep **Never**; lid close → **Do nothing**.

## Settings (`config.json`)

| Key | Default | Meaning |
|---|---|---|
| `engine` | `gpu` | `gpu` = whisper.cpp on the RX 6500M (falls back to CPU automatically if it fails); `cpu` = faster-whisper only |
| `gpu_device` | `1` | Vulkan device: `0` = integrated Radeon, `1` = RX 6500M |
| `gpu_beam_size` | `3` | `1` was faster but skipped whole sentences of Hindi |
| `gpu_no_fallback` | `true` | Skips temperature retries: same accuracy, ~4x faster |
| `whisper_model` | `small` | CPU fallback model |
| `max_frames` | `32` | Hard cap. Default is automatic: 16 (≤90 s), 20 (≤10 min), 24 (longer) |
| `change_threshold` | `14` | New frame when the picture drifts this much from the last frame (0–255). Lower = more frames |
| `cut_threshold` | `20` | A jump this big between samples is labelled a hard cut |
| `fill_gap_seconds` | `12` | An unchanged picture longer than this still gets an extra frame |
| `sample_fps` | `4` | Thumbnails per second used to track picture changes |
| `cpu_threads` | `6` | Your Ryzen 5 5600H has 6 cores |
| `default_frames` / `max_frames` | `8` / `16` | Stills sent to Claude |
| `max_duration_seconds` | `1800` | Refuse longer videos |
| `port` | `8765` | Must match the `tailscale funnel` port |

## Measured on this laptop

| Test | Time |
|---|---|
| 49 s Hindi Instagram reel, GPU large-v3-turbo, end to end via the public URL | **22 s** |
| Same reel, CPU faster-whisper small (partly garbled) | 85 s |
| 3:33 YouTube video, using YouTube's captions | 16 s |

## How visuals are chosen and synced

1. The video is sampled as 32×32 grayscale thumbnails, 4 per second.
2. A frame is kept whenever the picture has drifted `change_threshold` from the last kept frame.
   This catches hard cuts and the gradual transitions, pans and pop-ins of animated or
   motion-graphics reels, which frame-to-frame cut detection misses. Each still is taken at the
   steadiest moment just after the change, so it isn't blurred mid-transition.
3. Busy videos raise the threshold until the frames fit the limit, so only the biggest changes remain.
4. The result is one timeline. Each block gives a frame's on-screen time span, every line of speech
   spoken during it (each line once), then the frame. Shots with no speech are marked
   "visuals/music only".

## GPU engine (whisper.cpp + Vulkan)

Built from source because whisper.cpp ships Windows GPU builds for NVIDIA only:

- Source: `%USERPROFILE%\.reel-analyzer\whisper.cpp` (v1.9.6), binary in `build\bin\Release\whisper-cli.exe`
- Model: `%USERPROFILE%\.reel-analyzer\models\ggml-large-v3-turbo-q5_0.bin` (547 MB)
- Needs: VS 2019 Build Tools, CMake, Vulkan SDK (`C:\VulkanSDK\1.4.363.0`)

Rebuild (e.g. after updating whisper.cpp):

```powershell
$env:VULKAN_SDK = "C:\VulkanSDK\1.4.363.0"; $env:PATH = "C:\VulkanSDK\1.4.363.0\Bin;C:\Program Files\CMake\bin;" + $env:PATH
cd $env:USERPROFILE\.reel-analyzer\whisper.cpp
cmake -S . -B build -G "Visual Studio 16 2019" -A x64 -DGGML_VULKAN=ON -DWHISPER_SDL2=OFF -DBUILD_SHARED_LIBS=OFF
cmake --build build --config Release -j 12 --target whisper-cli
```

## License

MIT. See [LICENSE](LICENSE).
