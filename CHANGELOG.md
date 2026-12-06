# Changelog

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
