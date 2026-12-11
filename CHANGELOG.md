# Changelog

## Unreleased

- **Instagram photo posts and carousels** (`instagram.com/p/…`), which yt-dlp can't read: `analyze_video` returns the
  caption and every slide (photos whole, video slides as frames with their speech), `download_video` saves every
  slide in original quality plus one zip (`slides=` to pick, `delivery='direct'` for Instagram's own links),
  `look_closer` gives slides at full resolution, `get_transcript` gives caption + speech, `find_videos` lists slides
- Analyzed posts are reused by downloads and follow-ups (one Instagram request per post); music-only video slides no
  longer show invented speech ("Thank you.")
- Tool hints: every tool now declares all four MCP hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`,
  `openWorldHint`) to match what it does, as M8ven's check suggested. `get_transcript` is no longer marked
  read-only (it saves srt/vtt/long transcripts as files), and `maintenance` is marked destructive (`clear_cache`,
  `restart_server`)
- Fix: `get_transcript` no longer replaces a same-named file when it saves an srt, vtt or long transcript (another
  video with the same title, or the user's own file in the download folder); it saves `name (2).srt` instead
- 63 offline tests

## v0.3.3 — 2026-12-06 · Feedback, reviews and problem reports

- **Feedback, reviews and problem reports**: new `feedback` tool (submit, list, view, update, export) and a
  *Send feedback or report a problem* prompt. Claude first understands and improves the report (clear title, summary,
  expected vs actual, the link and tool involved, the user's own words kept), shows a draft and saves it only after
  the user confirms. Saved on the server with statuses pending, in_review, acknowledged, planned, done, not_possible,
  ignored and duplicate, with a history of every change
- Reports get automatic context (version, OS, engine, recent errors) with secrets and home paths removed; similar
  open reports are flagged before saving; `export` gives a pre-filled GitHub issue link the user submits themselves
- Failure messages suggest a report when the problem looks like the connector's; `status` shows open reports
- Fix: Drive uploads failed ("directory not found") for titles with full-width characters such as `｜`, common
  on YouTube; rclone log lines are now decoded correctly
- 59 offline tests

## v0.3.2 — 2026-12-06 · Follow-ups that work

- **Follow-ups that work**: new `deliver(file_id|url, via)` sends an already-downloaded file as a Drive / server /
  direct link without re-downloading (Drive link uploaded once, then reused); new `my_files()` lists what's on
  the server. Every result ends with exact follow-up calls, and the server instructions tell Claude that files
  live on the user's server (Claude's own Drive/other connectors can't reach them)
- Tailscale note now tells direct vs relayed connections (relays are slow; suggests a Drive link)
- **Request-to-tool map** in the server instructions, covering every common follow-up
- New `transform` (clip, compress to a size, resize, audio, mute, frame/screenshot, gif) on files already on the
  server; compress never exceeds the target and explains when a size is impossible
- New `get_transcript` (text, plain, srt, vtt) and `manage` (delete, keep longer, cancel, forget)
- Uploads and edits run as background tasks with live progress ("call again" pattern); Drive uploads get
  unique names, and rclone retries are logged
- `my_files` shows work in progress; README rewritten around "what you can ask"
- Tested live: a 10.5 min video compressed to 14.4 MB for a 16 MB target, then sent to Drive in 17 s
- 57 offline tests

## v0.3.1 — 2026-12-06 · Faster delivery, Google Drive, automatic cleanup

- `download_video(delivery=…)`:
  - `direct`: the site's own file link, nothing stored on the server. Every direct link is **tested
    before it's offered**; YouTube links that refuse outside its player are detected and fall back
  - `cloud`: upload to Google Drive/OneDrive/Dropbox with rclone, then a share link
  - `server`
  - `auto` (default): server link, plus a tested direct link at the same quality when available
- Direct links show their expiry (including Instagram/Facebook hex `oe=` timestamps) and whether they're
  locked to the server's network
- Tailscale detection: if the user's phone is on the same tailnet, results say the link goes directly
  (no public relay)
- `find_videos` says whether a usable direct link exists; `preferences` gains `default_delivery`
- Skill: delivery guidance and phrase mapping ("just the link" → direct, "put it in my Drive" → cloud)
- Google Drive delivery tested end to end; rclone config kept in the data folder (Windows packaged-app
  AppData redirection); `diagnose` checks cloud reachability and the retiring shared Google client ID
- **Automatic cleanup** every 30 min:
  - analysis data: 24 h after its *last use* (follow-ups restart the clock)
  - remote downloads: kept until downloaded via their link (max 7 days), then 24 h after
  - cloud copies: 24 h after upload
  - dead links: removed
  - local users' downloads: never deleted
- 51 offline tests

## v0.3.0 — 2026-12-06 · Any link, full downloads, Claude skill

- **Any public video link** for `analyze_video` and the new tools: 1,800+ sites, generic web pages
  (`<video>`, embedded players, `og:video`, JSON-LD, `.m3u8`/`.mpd`/`.mp4` inside scripts), short and
  redirect links (HTTP 3xx and meta-refresh), direct files, HLS/DASH streams; browser impersonation
  retry for bot-protected sites
- **`find_videos`**: every video at a link with qualities, codecs, audio tracks, subtitles and
  delivery type; DRM and live flags
- **`download_video`**:
  - choices: quality, container (mp4/mkv/webm), mode (video+audio / video_only / audio_only),
    audio format (mp3/m4a/opus/wav/flac), embedded subtitles, exact clips (`start`/`end`),
    playlist item, exact `format_id`
  - HLS/DASH chunks downloaded in parallel and joined
  - **A/V sync verified with ffprobe and repaired automatically** (lossless re-timestamp, then
    audio resample)
  - expiring `/dl/...` links for remote users
- **Safety:** every link and redirect hop must resolve to a public address (blocks LAN, loopback and
  cloud-metadata), file size limit, rate limit counts new downloads
- **DRM detection** even when the site doesn't flag it (found on a Vimeo stream during testing):
  refused with a clear explanation, never decrypted
- New failure types with why/fix: `blocked`, `no_video_found`, `forbidden`, `drm`, `live`, `too_big`
- Tests: 40 offline tests, including a generated out-of-sync video that gets repaired, redirect
  following on a local server, and page scanning

**Skill, prompts, preferences, shared engine**
- **One download engine** for analysis and downloads. `media.fetch_info` is the page reader (all sites:
  redirects, page scan, impersonation, single-video pick, DRM/live/length checks), `media.get_caption` the
  caption fetcher, and `media.fetch_files` the file fetcher (network retry, without-cookies retry, fallback
  formats). yt-dlp is now called only from these, and a test enforces it.
- **Reuse:**
  - analyze reuses an existing full download,
  - audio-only downloads extract from the analysis copy (~1 s),
  - identical downloads are served from a persistent index
- **`preferences` tool:** defaults for quality, container and audio format, plus summary language,
  analysis focus and the size to confirm, kept on the server across chats
- **MCP prompts:** *Analyze a video*, *Download a video*, *Extract audio*, *Fix the video connector*
- **Claude skill** (`skills/reel-analyzer`): when to use each tool, what to ask, wording-to-option mapping,
  progress etiquette, troubleshooting playbook, offline fallback
- Live stream refusal moved into the shared reader (applies to analysis too)
- Fix: helper programs (ffmpeg, ffprobe, whisper.cpp, uv) no longer inherit stdin (could hang stdio mode)
- A/V sync repair: lossless audio shift first, every attempt time-bounded
- 45 offline tests; CI green on Windows, macOS, Linux and Docker

## v0.2.0 — 2026-12-06 · First public release

**Watching videos**
- `analyze_video`: time-synced timeline with a frame at every visual change (hard cuts *and*
  gradual transitions/pans/new elements), each placed next to the speech heard during it
- `look_closer`: sharper frames plus exact speech for any time range
- Instagram Reels/posts and YouTube videos/Shorts; YouTube captions used when available
- Speech: whisper.cpp large-v3-turbo on GPU (CUDA / Vulkan / Metal), faster-whisper CPU fallback;
  tuned settings (beam 3, no temperature fallback) made a 49 s Hindi reel ~4× faster without losing accuracy

**Reliability and transparency**
- Background jobs with a 24 h cache; calls never exceed the time budget (partial results, then "call again")
- Process log on every result; every failure explains what happened, why, what was tried and how to fix it
- Error types (auth, rate_limited, bot_check, unavailable, extractor_broken, network, …) with
  automatic retries, cooldowns and fallbacks
- `status` and `diagnose` (live check of every dependency), `maintenance` (update yt-dlp, clear cache, restart)
- Self-restarting supervisors (`start.ps1`, `start.sh`)

**Runs anywhere**
- `install.py`: one-command setup with GPU detection and ready-to-paste config for each Claude client
- stdio mode for Claude Code / Claude Desktop; HTTP with Bearer auth, `/healthz` and an hourly rate limit
- Docker image (CPU) + docker-compose; settings via `REEL_*` environment variables
- 28 offline tests; CI on Windows, macOS, Linux and Docker

**Known limits**
- GPU installer paths for NVIDIA, Linux and Apple Silicon aren't yet verified on real hardware
- Instagram often blocks cloud/datacenter IPs; a home connection works best
- Only speech is transcribed (no music/sound-effect description)
