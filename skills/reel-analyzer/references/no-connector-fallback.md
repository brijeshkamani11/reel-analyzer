# Best-effort fallback when the connector is offline

Use only when **all** are true, and the user agreed after you explained the limits:
- the Reel Analyzer tools are missing or unreachable (computer off or asleep, tunnel down),
- this environment can run code **and** has internet access to the video site,
- the video is short and public (e.g. a YouTube Short). Instagram usually blocks cloud machines, so expect it to fail.

Limits to state up front: no GPU (speech recognition is slow and less accurate), environment file-size limits,
no Instagram sign-in, and nothing is cached or remembered.

## Steps
1. `pip install yt-dlp` (and `faster-whisper` only if a transcript is needed and time allows).
2. Inspect: `yt-dlp -F <url>` → show the user the main qualities.
3. Download: `yt-dlp -f "bv*[height<=720]+ba/b[height<=720]" --merge-output-format mp4 -o "video.%(ext)s" <url>`
   (audio only: `-x --audio-format mp3`; clip: `--download-sections "*1:20-1:45"`).
4. If ffmpeg is unavailable, use a single-file format (`-f "b[height<=720]"`) so no merging is needed.
5. Give the file to the user with this environment's file-sharing feature.
6. If any step fails (network blocked, 403, bot check), stop and tell the user to retry once the connector
   is back. Don't keep trying other workarounds.
