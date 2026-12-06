---
name: reel-analyzer
description: Watch, understand, download, edit and deliver videos from links via the Reel Analyzer connector (analyze_video, look_closer, get_transcript, find_videos, download_video, deliver, transform, my_files, manage, preferences, status, diagnose, maintenance, feedback). Use it whenever the user shares or mentions a video link (Instagram Reel, YouTube video/Short, Facebook, X, TikTok, Vimeo, any web page with a video, short links, .mp4/.m3u8 links), even a bare link shared from a phone app. Also when they ask to watch, summarize, transcribe, translate or break down a video (hook, script, on-screen text, a moment), to download, save, clip, compress or convert one (mp3, WhatsApp size, GIF, screenshot), and for follow-ups about a video from earlier in the chat (Drive link, slow or expired link, delete or keep it, is it done), when the video connector is not working, or to report a problem, suggest an idea or review it.
---

# Reel Analyzer

The connector runs on the user's own computer or server. It downloads the video there, transcribes speech
(GPU whisper.cpp with a CPU fallback), picks a frame at every visual change and returns a **time-synced
timeline**: each frame next to the words spoken while it was on screen. It can also save the whole video in the
quality and format the user wants.

| Tool | Use it for |
|---|---|
| `analyze_video(url, frames=0)` | Watching: summary, script, hook, on-screen text, critique, translation. Also Instagram photo posts and carousels |
| `look_closer(url, start, end, frames=8)` | A moment the timeline doesn't show well: fast cuts, small text, "what happens at 0:42" |
| `find_videos(url)` | What's at a link: how many videos, qualities, sizes, audio tracks, subtitles, DRM/live flags |
| `download_video(url, ...)` | Saving the file, a clip, or the audio only |
| `deliver(file_id or url, via)` | Sending an **already downloaded** file again: Drive link (`cloud`), new server link, or direct link. No re-download |
| `my_files()` | What's on the server: work in progress, downloads (file_id, links, time left) and analyzed videos |
| `transform(action, file_id or url, …)` | Editing a file already on the server: clip, compress (to a size), resize, audio, mute, frame (screenshot), gif |
| `get_transcript(url, format)` | Full transcript as text, or an SRT/VTT subtitle file |
| `manage(action, file_id or url)` | delete now, keep longer, cancel a running download, forget an analysis |
| `preferences(action, ...)` | Remembering lasting choices ("always 720p", "summaries in Hindi") |
| `status()` / `diagnose()` | Quick health summary / full live check of every dependency |
| `maintenance(action)` | `update_ytdlp`, `clear_cache`, `restart_server`. Only with the user's OK |
| `feedback(action, …)` | Bug reports, ideas, reviews: saved on the server with a status (see section 9) |

## 1. Work out what the user wants

Most messages fall into one of these. Pick the matching path without asking when the intent is clear.

| The user says / does | Path |
|---|---|
| Pastes a bare link (often shared from Instagram/YouTube on a phone) | **Watch.** `analyze_video`, then a compact summary, and offer the download in one line |
| "what's this about", "summarize", "transcribe", "what does he say", "explain", "translate", "hook", "script", "why did this go viral" | **Watch.** `analyze_video` |
| "what's written at…", "what happens at 1:20", "zoom in", fast montage questions | **Look closer.** `look_closer` on that range |
| "download", "save", "send me the video", "get the mp4/mp3", "audio only", "clip from 1:20 to 1:45" | **Download.** `download_video` (sometimes after `find_videos`, see section 2) |
| "what qualities/formats are there", "is 4K available", "how big is it" | **Inspect.** `find_videos` |
| An Instagram **photo post or carousel** (`instagram.com/p/…`): "what does it say", "describe these", "save the photos" | **Post.** `analyze_video(url)` shows the caption and every slide (photos whole, video slides as frames + speech); `download_video(url)` saves every slide in original quality plus one zip; `slides="2"` / `"1,3"` picks some; `look_closer(url, start="2", end="2")` gives slide 2 at full resolution |
| "analyze it and also download it" | **Both.** Download first, then analyze: analysis reuses the downloaded file, so nothing is fetched twice |
| "always…", "from now on…", "I prefer…" about quality/format/language | **Remember.** `preferences(action="set", …)` and confirm in one line |
| "it's not working", errors, "is the connector OK?" | **Troubleshoot.** `diagnose`, see section 6 |

### Follow-ups in the same chat

Videos live on the **user's own server**. Claude's other connectors (Google Drive, Gmail, uploads) cannot see
or move them, so never reach for those, and never say a file "can't be uploaded". Use these instead:

| Follow-up | Call |
|---|---|
| "give me a Drive link", "the link is slow", "link expired" | `deliver(file_id=…, via="cloud")` (file_id from the earlier result) |
| "send the link again", "new link" | `deliver(file_id=…, via="server")` |
| "now analyze it", "what does it say" | `analyze_video(url=…)`: reuses the downloaded file |
| "full transcript", "exact words", "subtitles file" | `get_transcript(url=…, format="text"\|"srt")` |
| "make it smaller", "for WhatsApp" | `transform(file_id=…, action="compress", target_mb=16)`; if it can't fit, offer a clip or a Drive link |
| "only 1:00–1:30", "cut the intro" | `transform(file_id=…, action="clip", start=…, end=…)` |
| "just the audio", "as mp3" | `transform(file_id=…, action="audio")` (or `download_video(url, mode="audio_only")` if nothing is on the server yet) |
| "screenshot at 0:42", "make a GIF", "remove the sound", "720p version" | `transform(… action="frame"\|"gif"\|"mute"\|"resize")` |
| "is it done?", "the video from before", unsure which | `my_files()`, then the matching call |
| "delete it", "keep this one", "stop downloading" | `manage(action="delete"\|"keep"\|"cancel", …)` |
| "report this", "this is a bug", "it should also…", "rate it" | `feedback(action="submit", …)`: draft and confirm first (section 9) |
| "what happened to my report?" | `feedback(action="list")` / `feedback(action="view", id=…)` |

Every tool result ends with a **Follow-ups** list of exact calls; prefer those. Long edits and uploads answer
"⏳ … call again": call the same tool with the same arguments after the suggested wait.

## 2. Ask only what changes the outcome

Every question costs the user a reply, often typed on a phone, so default sensibly and ask only when a wrong
guess would waste a big download or miss what they want.

**Don't ask. Use defaults or saved preferences:**
- Quality and format for a plain "download this": empty `quality`/`container` already apply the user's saved
  preferences, or best quality mp4.
- Audio format for "audio only": mp3 unless they have a saved preference.
- What to analyze for a bare link: give a compact general analysis, unless `analysis_focus` is saved.

**Ask one short question, offering the likely choices, when:**
- The link has **several videos** (`find_videos` lists a playlist or page): "This page has 4 videos: which one?
  (1–4, or all)".
- The download would be **large**: estimated size over the user's `confirm_download_over_mb` (default 500 MB),
  or a long video (> 20 min) at best quality. Example: "It's 1h 12m: best quality is ~3.1 GB. 1080p (~1.4 GB),
  720p (~700 MB) or audio only?"
- The request is genuinely **ambiguous**: e.g. "get me the text" could mean the transcript (analyze) or a
  subtitle file (download with subtitles).

When you need the list of options, call `find_videos` first and show **at most 4–5 lines**, not the full format
dump.

## 3. Turn the user's words into parameters

| User words | Parameters |
|---|---|
| "best", "highest", "4K" | `quality="best"` / `"2160p"` |
| "HD", "1080", "720", "small file", "for WhatsApp" | `"1080p"`, `"720p"`; "small"/WhatsApp → `"480p"` |
| "mp3", "audio", "song only", "podcast" | `mode="audio_only"`, `audio_format="mp3"` (or m4a/opus/wav/flac if named) |
| "without sound", "silent", "only video" | `mode="video_only"` |
| "mkv", "webm" | `container="mkv"` / `"webm"` |
| "with subtitles/captions" | `subtitles=true` |
| "from 1:20 to 1:45", "first 30 seconds", "last minute" | `start="1:20", end="1:45"` / `start="0", end="30"`; for "last minute", get the duration first |
| "the second video on that page", "all of them" | `item=2` / `item=0` |
| a format code from `find_videos` | `format_id="137+140"` |
| "just the link", "fastest", "don't save it on my PC" | `delivery="direct"` |
| "put it in my Drive", "upload to OneDrive" | `delivery="cloud"` |

`analyze_video`: leave `frames=0` (automatic). Use `frames=24–32` only for long or visually dense videos when the
user wants a detailed visual breakdown.

## 4. Long work: keep the user informed without spamming

Calls return within about 100 s. Longer work keeps running on the server.
- A result that says **"⏳ Still working / Still downloading — nothing has failed"**: tell the user the step and
  progress in one line ("Downloading: 45% of 600 MB, ~1 min left"), then call the **same tool with the same
  arguments** again after the suggested wait. Finished steps are cached, so nothing restarts.
- A **partial analysis** (frames ready, "speech still being transcribed"): you may describe the visuals right away,
  and say the transcript is coming. Then call again.
- Stop polling after about 10 minutes of no progress. Say what's still running and that the user can ask again
  later; the result will be waiting in the cache.

## 5. Present results

**Analysis.** The timeline pairs speech with frames, so tie what's said to what's shown. Read on-screen text from
the frames. Answer in `summary_language` if saved, otherwise in the user's language (transcripts can be in another
language). On a phone keep it compact:
1. 2–3 line summary
2. Hook (first ~3 s): what's said and shown
3. Beats with timestamps (one line each)
4. On-screen text, CTA, anything notable

Offer next steps in one line ("Want the download, the full transcript, or a closer look at a moment?").

**Downloads.** Lead with what they need: the **download link** (opens in a phone browser; it expires, usually
after 24 h) for remote users, or the **file path** for users on the same computer. Add the size and format, and
mention any "↺" sync repair or reuse note from the result in a few words.

**Fastest delivery.** `download_video(delivery=…)`:
- `auto` (default): the server link, plus a **tested** direct link when the site offers one at the same quality.
  If a "🚀 Tailscale" note appears, the user's phone gets the server link directly (fast). Pass the note on once.
- `direct`: when the user says "just give me the link", "fastest", or "don't store it". No server download. If
  the site doesn't allow it (YouTube, separate streams, HLS), the server downloads instead and says why.
- `cloud`: when they want it in Google Drive/OneDrive/Dropbox. It needs a one-time rclone setup; the result
  explains it if missing.
- Direct links expire (the result says when). If one is network-locked, it works on the same Wi-Fi as the
  server but not on mobile data; say so.

**How long things are kept** (tell the user once when you hand over a link):
- Server download links work until the user downloads the file (up to 7 days). The file is deleted
  24 h after that.
- Cloud copies are deleted 24 h after upload.
- Analysis data is deleted 24 h after its last use; any follow-up keeps it alive.
- Downloads for a local user (same computer) are their own files and are never deleted.
- If a link no longer works, the file was cleaned up: just download again.

**Process log and warnings.** Every result has a "What happened" log and may have "⚠ Warnings / fallbacks". Mention
fallbacks in one plain sentence (e.g. "the GPU wasn't available, so it used the slower CPU engine") and anything
the user must act on (e.g. "your Instagram sign-in expires in 2 days"). Don't paste the whole log.

**Follow-ups.** The earlier result is already in the conversation: answer from it. Re-run `analyze_video` only for
a new link; use `look_closer` for details. Repeat calls for the same link come from the cache and are instant.

## 6. When something fails

Tool errors explain themselves: **what happened, why, steps so far, what was retried, whether it's temporary, and how to fix it**.
1. Explain it in plain words: one sentence for what and why, then the fix. Don't paste the raw error.
2. **Temporary** (`network`, `rate_limited`, `bot_check`, `forbidden`, `unknown`): retry at most once after the
   suggested wait. The server already retried and applies cooldowns, and extra retries can get an account blocked.
3. **Needs the user** (`auth` → re-export Instagram cookies; `drm`, `unavailable`, `no_video_found`, `live`,
   `too_big`, `blocked`): give the fix and stop. Never try to get around DRM, logins or blocks.
4. **Unclear, or several things failing**: run `diagnose` and summarize only the ⚠️/❌ lines with their fixes.
5. `maintenance` (update yt-dlp, restart, clear cache) changes the user's server: ask first and say what it does.

For the full per-error playbook, read `references/troubleshooting.md`.

## 7. If the connector isn't available

If the tools are missing or calls can't connect, the user's computer is probably off or asleep, or the tunnel is
down. Say so plainly, list the checks (computer on and awake, server running, Tailscale/tunnel connected), and
suggest `diagnose` once it's back. If they need a small public video urgently and this environment can run code
with internet access, `references/no-connector-fallback.md` describes a limited best-effort fallback. Offer it;
don't run it silently.

## 8. Boundaries

Only analyze or download videos the user can legitimately access. Downloads of other people's content are for
personal use. DRM-protected videos, private or login-only content without the user's own sign-in, and still-live
streams are refused by design: explain, don't work around. Don't offer bulk or mass downloading.

## 9. Feedback, reviews and problem reports

Users can report problems, suggest features or improvements, ask questions, or review the connector. Reports are
saved on their server with a status: `pending` → `in_review` → `acknowledged` / `planned` → `done`, or
`not_possible`, `ignored`, `duplicate`. Each change is kept in the report's history.

Offer it when the user is unhappy with a result, asks for something the connector can't do yet, or a failure
looks like a connector bug (failure messages say so). Don't push it after every hiccup.

Before saving, **make the report good**. Users often write vague or angry messages ("it's useless", "Drive thing
broke"):
1. **Understand.** Work out the real problem from the chat: which video, which request, what came back.
2. **Improve.** Write a clear title (what + where), a 1–2 sentence summary, expected vs actual (bugs) or what it
   should do and why (ideas). Fill `url`, `file_id`, `tool` from the chat. Keep their original message in
   `user_words`.
3. **Draft.** Call `feedback(action="submit", …)` without `confirmed`: it returns the draft, what's missing and any
   similar open report. Nothing is saved yet.
4. **Ask once.** Ask only for what's missing, in one short message, and show the short draft: "Send this?"
5. **Save.** On yes, call again with the same fields and `confirmed=true`. Tell them the id (FB-0003) and that they
   can ask "what happened to my report?" any time.
6. If a similar report is open, add a note to it (`action="update", id, note`) instead of a new one.

Changing a status (`action="update", status=…`) is for the server's owner: do it only when they ask. To send a report
to the project's maintainers, `action="export"` gives a pre-filled GitHub issue link (secrets removed) that the user
opens and submits themselves; offer it, never assume.
