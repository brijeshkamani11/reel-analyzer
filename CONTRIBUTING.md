# Contributing

Thanks for helping! Issues, hardware reports and pull requests are all welcome.

## Most useful right now
- **Hardware reports.** Did `python install.py` work on NVIDIA (Windows/Linux), Linux Vulkan or
  Apple Silicon? Use the *Hardware report* issue template, whether it worked or not.
- **Site breakages.** Instagram/YouTube change often. If `diagnose` shows `extractor_broken` even
  after `maintenance(update_ytdlp)`, open a bug with the process log.
- **Languages.** How well does transcription work for your language? Share examples (no copyrighted
  transcripts, just a description and the settings).

## Development setup
```bash
git clone https://github.com/brijeshkamani11/reel-analyzer.git
cd reel-analyzer
uv sync                 # installs runtime + dev dependencies (pytest)
uv run pytest -q        # offline tests: no network, no GPU needed
uv run python server.py --stdio   # or plain `server.py` for HTTP on 127.0.0.1:8765
```

## Code map
| File | Responsibility |
|---|---|
| `server.py` | MCP tools, HTTP/stdio entry point, auth gate, rate limit |
| `jobs.py` | Background job per video, 24 h cache, process log |
| `media.py` | Download (with retries/fallbacks), transcription (GPU/CPU), visual change detection |
| `urlsafe.py` | Redirect / short-link resolution; blocks private and local addresses (SSRF guard) |
| `discover.py` | Finds videos at any link (yt-dlp + own page scan + impersonation); format summaries; DRM detection |
| `delivery.py` | Fast delivery: tested direct (CDN) links, Tailscale detection, rclone cloud upload |
| `prefs.py` | Saved user preferences |
| `downloads.py` | `download_video`: options → yt-dlp, A/V sync check and repair, expiring links |
| `health.py` | Error classification (kind/why/fix), health record, proactive warnings |
| `doctor.py` | `diagnose`: live checks of every dependency |
| `config.py` | Defaults → config.json → `REEL_*` env vars |
| `install.py` | Cross-platform setup (standard library only) |

## Pull requests
- Keep changes focused; describe *why* in the PR.
- Add or update a test in `tests/` when behavior changes; CI runs them on Windows, macOS and Linux.
- Every new failure path should produce a `health.Failure` with a plain-language `why` and `fix`,
  and show up in the process log. Users should always know what happened.
- Never commit secrets, cookies, `config.json` or downloaded media (`.gitignore` covers these).
- Don't add features whose main purpose is mass downloading or bypassing platform protections.
