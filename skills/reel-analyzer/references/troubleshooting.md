# Troubleshooting playbook

Each tool error has a **problem type**. Use this table to decide what to say and whether to retry.
"Retry" means calling the same tool once more after the wait. The server already retried internally.

| Type | Say to the user (plain words) | Retry? | Fix to offer |
|---|---|---|---|
| `network` | The computer running the connector couldn't reach the site just now. | Once, after ~30 s | Check the computer's internet |
| `rate_limited` | The site is limiting requests for a while. | Once, after the cooldown in the message (often 10 min) | Wait; analyze fewer videos in a burst |
| `bot_check` | YouTube wants a human check from that connection. | Once, after 10–30 min | Wait; on servers use a home connection or YouTube cookies |
| `forbidden` | The site refused the request (403). | Once, later | Open the link in a browser. If it needs a login/region/age check it can't be fetched |
| `auth` | Instagram needs a fresh sign-in on the connector. | No | Re-export Instagram cookies (`python install.py --cookies <file>`), then `maintenance(restart_server)` with their OK |
| `unavailable` | The video is private, deleted, restricted, or the link is incomplete. | No | Copy the link again from the app's Share → Copy link |
| `no_video_found` | No downloadable video at that page (often a login wall). | No | If it plays in the browser: right-click the video → *Copy video address*, share that |
| `drm` | The publisher encrypts it (like streaming services), so it can't be saved. | No | Use the publisher's own app/offline feature |
| `live` | It's still live, so there's no complete file yet. | Later | Share the replay link after the stream ends |
| `too_big` | It's bigger than the connector's size limit. | No | Lower quality, audio only, a clip, or raise `download_max_gb` |
| `too_long` | Longer than the connector's length limit. | No | A clip (`start`/`end`) or raise `max_duration_seconds` |
| `blocked` | The link points to a private/local network address, which is blocked for safety. | No | Use a public link |
| `bad_url` | That isn't a web link. | No | Share an http(s) link |
| `extractor_broken` | The site changed and the downloader needs an update. | After the update | Ask: "Update the downloader now?" → `maintenance(update_ytdlp)` (restarts the server, ~10 s) |
| `unknown` | Something unexpected happened. | Once | If it repeats: `diagnose`, then report it with the process log |

## Reading `diagnose`

Summarize only ⚠️ and ❌ lines, each with its "fix". Common ones:
- **Instagram sign-in ❌ / ⚠️ not set up**: only matters for Instagram links.
- **GPU transcription ⚠️/❌**: works anyway on the CPU, just slower and less accurate for non-English speech.
  Fix: re-run `python install.py`, update the graphics driver.
- **Public access ❌**: claude.ai and the phone can't reach the server: computer asleep or the tunnel down.
- **yt-dlp ⚠️ old**: offer `maintenance(update_ytdlp)`.
- **Disk ⚠️/❌**: offer `maintenance(clear_cache)`; old downloads in the download folder can be deleted by the user.

## Warnings inside successful results

- "↺ … GPU failed so the CPU engine was used": mention once; the result is still valid.
- "↺ Audio/video were out of sync … fixed": the file is fine; mention it briefly.
- "⚠ Audio/video offset … could not be fully fixed": tell the user. Suggest another quality or container
  (`mkv`), which often avoids the problem.
- "Reused …": nothing was downloaded again. Fine to mention ("instant: reused your earlier download").
- "Instagram session cookie expires in N days": remind the user to re-export soon.
