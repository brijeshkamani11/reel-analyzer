"""Offline tests: no network, no GPU. Run with: uv run pytest -q"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import pytest

import config
import health
import jobs
import media
import server

ROOT = Path(__file__).resolve().parent.parent
TOKEN = os.environ["REEL_TOKEN"]


# ---------------------------------------------------------------- pure helpers

@pytest.mark.parametrize("url,key", [
    ("https://www.instagram.com/reel/Dgef5drN8s7/?utm_source=ig_web_copy_link", "ig_Dgef5drN8s7"),
    ("https://www.instagram.com/reels/Dgef5drN8s7/", "ig_Dgef5drN8s7"),
    ("https://instagram.com/p/ABC_-12/", "ig_ABC_-12"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10", "yt_dQw4w9WgXcQ"),
    ("https://youtu.be/dQw4w9WgXcQ?si=x", "yt_dQw4w9WgXcQ"),
    ("https://youtube.com/shorts/tPEE9ZwTmy0", "yt_tPEE9ZwTmy0"),
])
def test_video_key_normalizes_link_forms(url, key):
    assert jobs.video_key(url) == key


@pytest.mark.parametrize("url,kind", [
    ("http://127.0.0.1:8765/x", "blocked"),
    ("http://192.168.1.1/video.mp4", "blocked"),
    ("http://169.254.169.254/latest/meta-data/", "blocked"),  # cloud metadata endpoint
    ("http://[::1]/x", "blocked"),
    ("file:///etc/passwd", "bad_url"),
    ("ftp://example.com/v.mp4", "bad_url"),
])
def test_validate_url_blocks_private_and_non_web_links(url, kind):
    with pytest.raises(media.StageError) as e:
        media.validate_url(url)
    assert e.value.failure.kind == kind and e.value.failure.why


def test_validate_url_accepts_known_sites_without_lookup():
    assert media.validate_url(" https://www.instagram.com/reel/abc/ ") == "https://www.instagram.com/reel/abc/"


@pytest.mark.parametrize("value,secs", [(12, 12.0), ("12.5", 12.5), ("0:12", 12.0), ("1:02:03", 3723.0)])
def test_parse_time(value, secs):
    assert config.parse_time(value) == secs


def test_parse_vtt_merges_cue_lines_and_keeps_repeated_chorus():
    vtt = """WEBVTT
Kind: captions

00:00:01.000 --> 00:00:03.000
Never gonna give you up

00:00:03.000 --> 00:00:05.000
You know the rules
and so do I

00:00:05.000 --> 00:00:07.000
and so do I
Never gonna let you down

00:01:00.000 --> 00:01:02.000
Never gonna give you up
"""
    segs = media.parse_vtt(vtt)
    texts = [s[2] for s in segs]
    assert texts[1] == "You know the rules and so do I"  # one cue = one line
    assert texts[2] == "Never gonna let you down"  # rolling repeat dropped
    assert texts.count("Never gonna give you up") == 2  # chorus kept
    assert segs[-1][0] == 60.0


@pytest.mark.parametrize("message,kind,retryable", [
    ("ERROR: [Instagram] x: Requested content is not available, rate-limit reached or login required", "rate_limited", True),
    ("Sign in to confirm you're not a bot", "bot_check", True),
    ("[Instagram] abc: login required. Use --cookies", "auth", False),
    ("[youtube] x: This video is unavailable", "unavailable", False),
    ("HTTP Error 400: Bad Request", "unavailable", False),
    ("Unable to extract shared data; please report this issue", "extractor_broken", True),
    ("Read timed out.", "network", True),
    ("something strange", "unknown", True),
])
def test_classify_failures_have_kind_why_and_fix(message, kind, retryable):
    f = health.classify(message)
    assert f.kind == kind
    assert f.retryable is retryable
    assert f.fix and f.why


def test_keyframes_detect_cuts_and_gradual_changes():
    fps = 4.0
    a = np.full((8, 1024), 20, np.int16)       # 2 s dark
    b = np.full((8, 1024), 200, np.int16)      # hard cut to bright
    ramp = np.stack([np.full(1024, 200 - 10 * i, np.int16) for i in range(12)])  # slow fade
    thumbs = np.concatenate([a, b, ramp])
    kf = media.keyframes(thumbs, fps, change=14)
    kinds = [k["kind"] for k in kf]
    assert kinds[0] == "start" and "cut" in kinds and "change" in kinds
    assert all(kf[i]["start"] < kf[i + 1]["start"] for i in range(len(kf) - 1))


def test_reduce_points_respects_limit_and_keeps_first():
    pts = [{"start": i * 0.5, "t": i * 0.5, "kind": "cut" if i % 3 else "fill"} for i in range(40)]
    out = media.reduce_points(pts, 10)
    assert len(out) == 10 and out[0]["start"] == 0.0


def test_timeline_places_each_line_once_with_its_frame(tmp_path):
    jpg = tmp_path / "f.jpg"
    jpg.write_bytes(b"\xff\xd8\xff\xd9")
    shots = [{"start": 0.0, "t": 0.1, "kind": "start", "jpg": str(jpg)},
             {"start": 5.0, "t": 5.5, "kind": "cut", "jpg": str(jpg)},
             {"start": 9.0, "t": 9.2, "kind": "change", "jpg": str(jpg)}]
    segs = [(0.0, 2.0, "one"), (4.9, 6.0, "two"), (6.0, 8.0, "three")]
    out = server.build_timeline(shots, segs, 12.0)
    texts = [x for x in out if isinstance(x, str)]
    # a line belongs to the shot on screen when it STARTS ("two" starts 0.1 s before the cut)
    assert "one" in texts[0] and "two" in texts[0] and "three" in texts[1]
    assert "no speech" in texts[2]
    assert sum(t.count("🗣 [") for t in texts) == 3


def test_env_overrides_are_typed_and_not_saved(tmp_path):
    env = dict(os.environ, REEL_ANALYZER_HOME=str(tmp_path), REEL_PORT="9123", REEL_GPU_NO_FALLBACK="false",
               REEL_TOKEN="secret-from-env")
    code = "import config, json; print(json.dumps([config.CFG['port'], config.CFG['gpu_no_fallback'], config.CFG['token']]))"
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == [9123, False, "secret-from-env"]
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved.get("token") != "secret-from-env"  # env secrets are never written to disk


# ---------------------------------------------------------------- the real server process

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def http_server(tmp_path_factory):
    port = _free_port()
    env = dict(os.environ, REEL_PORT=str(port), REEL_ANALYZER_HOME=str(tmp_path_factory.mktemp("srv")))
    p = subprocess.Popen([sys.executable, "server.py"], cwd=ROOT, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1)
            break
        except Exception:
            if p.poll() is not None:
                pytest.fail("server exited: " + p.stderr.read().decode(errors="replace")[-2000:])
            time.sleep(0.5)
    yield base
    p.terminate()
    p.wait(timeout=20)


def _post(url, body, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "content-type": "application/json", "accept": "application/json, text/event-stream", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}}


def test_healthz_reports_ok(http_server):
    data = json.load(urllib.request.urlopen(http_server + "/healthz", timeout=5))
    assert data["ok"] is True


def test_mcp_requires_token(http_server):
    assert _post(http_server + "/mcp", INIT)[0] == 401
    assert _post(http_server + "/mcp", INIT, {"authorization": "Bearer wrong"})[0] == 401
    assert _post(http_server + "/not-the-token/mcp", INIT)[0] == 404


def test_mcp_accepts_bearer_header_and_secret_path(http_server):
    status, body = _post(http_server + "/mcp", INIT, {"authorization": f"Bearer {TOKEN}"})
    assert status == 200 and "reel-analyzer" in body
    status, body = _post(http_server + f"/{TOKEN}/mcp", INIT)
    assert status == 200 and "reel-analyzer" in body


def test_stdio_mode_lists_all_tools():
    import asyncio

    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["server.py", "--stdio"],
                                       cwd=str(ROOT), env=dict(os.environ))
        async with Client(params, read_timeout_seconds=60) as c:
            return sorted(t.name for t in (await c.list_tools()).tools)

    assert asyncio.run(go()) == ["analyze_video", "deliver", "diagnose", "download_video", "feedback",
                                 "find_videos", "get_transcript", "look_closer", "maintenance", "manage", "my_files",
                                 "preferences", "status", "transform"]


def _downloaded(tmp_path, monkeypatch, url="https://www.youtube.com/watch?v=EDITtest001", seconds=6):
    import downloads

    monkeypatch.setattr(downloads, "INDEX", tmp_path / "index.json")
    monkeypatch.setitem(config.CFG, "download_dir", str(tmp_path / "dl"))
    v = _make_av(tmp_path / "source.mp4", seconds)
    downloads.remember(url, downloads.normalize({}), [{"path": str(v), "sync": downloads.sync_report(v)}],
                       "Test clip", remote=True)
    return url, downloads.file_id(v)


def test_transform_followups_work_on_the_existing_file(tmp_path, monkeypatch):
    import asyncio

    import downloads

    url, fid = _downloaded(tmp_path, monkeypatch)
    clip = asyncio.run(server.transform("clip", file_id=fid, start="0:01", end="0:03"))[0]
    assert "✅ clip" in clip and "file_id" in clip
    made = [f for f in downloads.list_files() if "[clip" in f["path"].name][0]
    assert abs(downloads.sync_report(made["path"])["duration"] - 2) < 0.3  # exact 2 s cut

    small = asyncio.run(server.transform("compress", url=url, target_mb=0.2))[0]
    out = [f for f in downloads.list_files() if "MB]" in f["path"].name][0]
    assert "compressed" in small and out["path"].stat().st_size <= 0.2e6  # never over the requested size

    with pytest.raises(Exception, match="can't fit"):  # impossible target: honest answer, not an oversized file
        asyncio.run(server.transform("compress", file_id=fid, target_mb=0.01))

    shot = asyncio.run(server.transform("frame", file_id=fid, at="0:02"))
    assert len(shot) == 2 and shot[1].__class__.__name__ == "Image"  # Claude sees the screenshot

    for action, ext in (("gif", ".gif"), ("audio", ".mp3"), ("mute", ".mp4")):
        res = asyncio.run(server.transform(action, file_id=fid, start="0", end="0:02"))[0]
        assert "✅" in res, res
        assert any(f["path"].suffix == ext for f in downloads.list_files())

    with pytest.raises(Exception, match="isn't on the server"):
        asyncio.run(server.transform("clip", url="https://www.youtube.com/watch?v=NOPEnope001", start="1"))
    with pytest.raises(Exception, match="action must be"):
        asyncio.run(server.transform("explode", file_id=fid))


def test_get_transcript_text_and_srt_from_cached_analysis(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setitem(config.CFG, "download_dir", str(tmp_path / "dl"))
    url = "https://www.youtube.com/watch?v=TRANScript1"
    d = config.CACHE_DIR / jobs.video_key(url)
    d.mkdir(parents=True, exist_ok=True)
    _make_av(d / "video.mp4", 2)
    (d / "meta.json").write_text(json.dumps({"info": {"title": "Talk"}, "duration": 2, "video": "video.mp4",
                                             "created": time.time()}))
    (d / "transcript.json").write_text(json.dumps({"segs": [[0.0, 1.2, "Hello there"], [1.2, 2.0, "General Kenobi"]],
                                                   "lang": "en", "source": "test"}))
    jobs._jobs.pop(d.name, None)
    text = asyncio.run(server.get_transcript(url))
    assert "[0:00] Hello there" in text and "General Kenobi" in text
    srt = asyncio.run(server.get_transcript(url, format="srt"))
    assert "00:00:00,000 --> 00:00:01,200" in srt and ".srt" not in srt or "file_id" in srt


def test_manage_keep_delete_and_forget(tmp_path, monkeypatch):
    import asyncio

    import downloads

    url, fid = _downloaded(tmp_path, monkeypatch, "https://www.youtube.com/watch?v=MANAGEtest1")
    kept = asyncio.run(server.manage("keep", file_id=fid, days=3))
    assert "Kept 1 file" in kept
    f = downloads.find_file(fid)
    assert f and downloads.list_files()[0]["id"] == fid
    # kept files survive cleanup even if long downloaded
    downloads.set_file_field(f["path"], fetched=time.time() - 48 * 3600)
    assert downloads.cleanup_downloads() == []
    gone = asyncio.run(server.manage("delete", file_id=fid))
    assert "file on the PC" in gone and downloads.find_file(fid) is None
    assert "Nothing is downloading" in asyncio.run(server.manage("cancel", url=url))
    d = config.CACHE_DIR / jobs.video_key(url)
    d.mkdir(parents=True, exist_ok=True)
    assert "Deleted the cached analysis" in asyncio.run(server.manage("forget", url=url)) and not d.exists()


def test_intent_map_covers_common_followups():
    assert server.INTENT_MAP in server.mcp.instructions
    text = server.INTENT_MAP
    for phrase, tool in (("Google Drive link", "deliver"), ("WhatsApp", "transform"), ("screenshot", "transform"),
                         ("subtitles", "get_transcript"), ("stop the download", "manage"), ("is it done", "my_files"),
                         ("report a bug", "feedback"), ("what happened to my report", "feedback")):
        line = next(l for l in text.splitlines() if phrase in l)
        assert tool in line, (phrase, line)


def test_followup_deliver_reuses_existing_file_and_cloud_link(tmp_path, monkeypatch):
    """'download it' → later 'give me a Drive link': same file, uploaded once, link reused."""
    import asyncio

    import delivery
    import downloads

    monkeypatch.setattr(downloads, "INDEX", tmp_path / "index.json")
    monkeypatch.setitem(config.CFG, "cloud_remote", "gdrive:Test")
    monkeypatch.setattr(delivery, "cloud_ready", lambda: (True, "gdrive:Test"))
    uploads = []

    def fake_upload(p, on_progress=None):
        uploads.append(p)
        return "https://drive.google.com/open?id=FAKE123"

    monkeypatch.setattr(delivery, "cloud_upload", fake_upload)
    url = "https://www.youtube.com/watch?v=FOLLOWup001"
    f = tmp_path / "video.mp4"
    f.write_bytes(b"x" * 1000)
    downloads.remember(url, downloads.normalize({}), [{"path": str(f), "sync": {}}], "SRK video", remote=True)
    fid = downloads.file_id(f)

    out1 = asyncio.run(server.deliver(url=url, via="cloud"))  # by link
    out2 = asyncio.run(server.deliver(file_id=fid, via="cloud"))  # by file_id, later in the chat
    assert "FAKE123" in out1 and "FAKE123" in out2 and "same link" in out2
    assert len(uploads) == 1  # uploaded once, never downloaded again

    with pytest.raises(Exception) as e:
        asyncio.run(server.deliver(url="https://www.youtube.com/watch?v=NOTthere01", via="cloud"))
    assert "download_video" in str(e.value) and "my_files" in str(e.value)

    listing = asyncio.run(server.my_files())
    assert fid in listing and "SRK video" in listing and "cannot" in listing.lower()

    lines = server.download_followups(url, fid, remote=True)
    assert any(f"deliver(file_id='{fid}', via='cloud')" in l for l in lines)
    assert any("CANNOT" in l for l in lines)


def test_instructions_tell_claude_files_live_on_the_server():
    text = server.mcp.instructions
    assert "deliver" in text and "CANNOT" not in text.upper().replace("CANNOT", "") and "other connectors" in text


def test_prompts_are_offered():
    names = sorted(p.name for p in server.mcp._prompt_manager.list_prompts())
    assert names == ["analyze_a_video", "download_a_video", "extract_audio", "fix_the_connector",
                     "send_feedback"]
    text = server.analyze_a_video("https://youtu.be/x", focus="the hook")
    assert "analyze" in text.lower() and "the hook" in text


def test_preferences_persist_and_fill_download_defaults():
    import asyncio

    import prefs

    asyncio.run(server.preferences("set", default_quality="720p", summary_language="Hindi"))
    assert prefs.load()["default_quality"] == "720p"
    assert "summary_language=Hindi" in prefs.summary()
    with pytest.raises(Exception):
        asyncio.run(server.preferences("set", default_quality="999p"))
    asyncio.run(server.preferences("reset"))
    assert prefs.load()["default_quality"] == ""


def _make_av(path: Path, seconds: int = 3) -> Path:
    subprocess.run([config.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size=160x120:rate=25:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:v", "libx264", "-preset",
                    "ultrafast", "-c:a", "aac", "-shortest", str(path)], check=True, capture_output=True)
    return path


def test_analyze_and_download_share_files(tmp_path, monkeypatch):
    """download → analyze reuses the file; analyze → audio-only download extracts from the analyzed copy;
    the same download twice is reused from the index (no network involved)."""
    import downloads

    monkeypatch.setitem(config.CFG, "download_dir", str(tmp_path / "dl"))
    url = "https://www.youtube.com/watch?v=REUSEtest01"
    # 1) a previous full video+audio download exists → analyze_video can reuse it
    vid = _make_av(tmp_path / "full.mp4")
    opts = downloads.normalize({})
    downloads.remember(url, opts, [{"path": str(vid), "sync": downloads.sync_report(vid)}], "Test video")
    assert downloads.full_av_copy(url) == vid
    # 2) the same download again → reused instantly from the index
    j = downloads.get_job(url, opts)
    assert j.done.is_set() and j.files[0]["path"] == str(vid) and "reused" in j.log[0]
    # 3) an analyzed copy exists → audio-only comes from it without downloading
    cache = config.CACHE_DIR / jobs.video_key(url)
    cache.mkdir(parents=True, exist_ok=True)
    _make_av(cache / "video.mp4")
    (cache / "meta.json").write_text(json.dumps({"info": {"title": "Test video"}, "duration": 3,
                                                 "video": "video.mp4", "created": time.time()}))
    a = downloads.get_job(url, downloads.normalize({"mode": "audio_only", "audio_format": "mp3", "start": "1"}))
    a.done.wait(60)
    assert a.error is None, a.log
    f = Path(a.files[0]["path"])
    assert f.suffix == ".mp3" and f.stat().st_size > 1000
    assert any("Reused the copy from your earlier analysis" in l for l in a.log)


def test_child_processes_never_read_stdin():
    """In --stdio mode stdin is the MCP channel: ffmpeg/ffprobe/whisper.cpp must not inherit it."""
    import re

    for py in ROOT.glob("*.py"):
        src = py.read_text(encoding="utf-8")
        assert not re.search(r'\[FFMPEG, (?!"-nostdin")', src), f"{py.name}: ffmpeg call without -nostdin"
        assert not re.search(r"capture_output=True(?!, stdin=subprocess.DEVNULL)", src) or py.name == "install.py", \
            f"{py.name}: subprocess call that inherits stdin"


def test_direct_link_picks_single_file_formats_only():
    import delivery

    exp = int(time.time()) + 3600
    info = {"formats": [
        {"url": "https://cdn.x/v720.mp4?expire=%d&ip=1.2.3.4" % exp, "protocol": "https", "vcodec": "avc1",
         "acodec": "mp4a", "height": 720, "ext": "mp4", "tbr": 1500},
        {"url": "https://cdn.x/v1080.mp4", "protocol": "https", "vcodec": "avc1", "acodec": "none", "height": 1080},
        {"url": "https://cdn.x/a.m4a", "protocol": "https", "vcodec": "none", "acodec": "mp4a"},
        {"url": "https://cdn.x/master.m3u8", "protocol": "m3u8_native", "vcodec": "avc1", "acodec": "mp4a", "height": 1080},
        {"url": "https://cdn.x/v360.mp4", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "height": 360},
    ]}
    d = delivery.direct_link(info, "best")
    assert d["height"] == 720 and d["ip_locked"] and 3500 < d["expires_in"] <= 3600  # not the video-only 1080p / HLS
    assert delivery.direct_link(info, "480p")["height"] == 360
    assert delivery.direct_link({"formats": info["formats"][1:4]}, "best") is None  # only separate streams / HLS
    fb = {"formats": [{"url": "https://scontent.cdninstagram.com/v.mp4?oe=%X" % exp, "protocol": "https",
                       "vcodec": "avc1", "acodec": "mp4a", "height": 1280}]}
    assert 3500 < delivery.direct_link(fb)["expires_in"] <= 3600  # Instagram/Facebook hex expiry
    assert delivery.height_of("h264 720x1280") == 1280 and delivery.height_of(None) == 0
    plain = {"formats": [{"url": "https://site.example/clip.mp4", "protocol": "https", "ext": "mp4"}]}
    assert delivery.direct_link(plain)["url"].endswith("clip.mp4")  # generic file: codecs unknown, still one file


def test_direct_links_are_verified_before_offering(monkeypatch):
    import http.server
    import threading

    import delivery

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/ok.mp4":
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                self.wfile.write(b"\0\0\0\x18ftypmp42" + b"\0" * 100)
            else:
                self.send_response(403)
                self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setitem(config.CFG, "allow_private_networks", True)
    try:
        assert delivery.verify_direct({"url": base + "/ok.mp4"})[0] is True
        ok, why = delivery.verify_direct({"url": base + "/yt-like.mp4"})
        assert ok is False and "403" in why
    finally:
        srv.shutdown()


def test_cloud_delivery_explains_missing_setup(monkeypatch):
    import delivery

    monkeypatch.setitem(config.CFG, "cloud_remote", "")
    ok, msg = delivery.cloud_ready()
    assert not ok and "rclone config" in msg
    with pytest.raises(RuntimeError):
        delivery.cloud_upload(Path("x.mp4"))


def _age(path: Path, hours: float) -> None:
    t = time.time() - hours * 3600
    os.utime(path, (t, t))


def test_analysis_data_expires_24h_after_last_use():
    import os as _os  # noqa: F401  (os is used by _age)

    old = config.CACHE_DIR / "u_old_unused"
    recent = config.CACHE_DIR / "u_recent"
    followed_up = config.CACHE_DIR / "u_followed_up"
    for d in (old, recent, followed_up):
        d.mkdir(parents=True, exist_ok=True)
        (d / "video.mp4").write_bytes(b"x")
        (d / ".last_used").touch()
    _age(old / ".last_used", 25)
    _age(recent / ".last_used", 23)
    _age(followed_up / ".last_used", 30)
    jobs.touch("u_followed_up")  # a follow-up question just now restarts the 24 h clock
    removed = jobs.prune_cache()
    assert "u_old_unused" in removed and not old.exists()
    assert recent.exists() and followed_up.exists()


def test_download_retention_rules(tmp_path, monkeypatch):
    import downloads

    monkeypatch.setattr(downloads, "INDEX", tmp_path / "index.json")
    now = time.time()

    def mk(name):
        p = tmp_path / name
        p.write_bytes(b"x")
        return p

    fetched_old = mk("fetched_25h_ago.mp4")
    fetched_new = mk("fetched_1h_ago.mp4")
    waiting = mk("not_downloaded_yet.mp4")
    forgotten = mk("never_downloaded_8_days.mp4")
    local = mk("local_users_own_file.mp4")
    idx = {
        "a": [{"opts": {}, "title": "a", "created": now - 26 * 3600, "remote": True,
               "files": [{"path": str(fetched_old), "sync": {}, "fetched": now - 25 * 3600}]}],
        "b": [{"opts": {}, "title": "b", "created": now - 2 * 3600, "remote": True,
               "files": [{"path": str(fetched_new), "sync": {}, "fetched": now - 3600}]}],
        "c": [{"opts": {}, "title": "c", "created": now - 3 * 86400, "remote": True,
               "files": [{"path": str(waiting), "sync": {}, "fetched": None}]}],
        "d": [{"opts": {}, "title": "d", "created": now - 8 * 86400, "remote": True,
               "files": [{"path": str(forgotten), "sync": {}, "fetched": None}]}],
        "e": [{"opts": {}, "title": "e", "created": now - 30 * 86400, "remote": False,
               "files": [{"path": str(local), "sync": {}, "fetched": now - 29 * 86400}]}],
    }
    downloads.INDEX.write_text(json.dumps(idx), encoding="utf-8")
    removed = downloads.cleanup_downloads(now)
    assert sorted(removed) == ["fetched_25h_ago.mp4", "never_downloaded_8_days.mp4"]
    assert fetched_new.exists() and waiting.exists() and local.exists()
    assert set(json.loads(downloads.INDEX.read_text())) == {"b", "c", "e"}  # deleted entries forgotten


def test_first_download_starts_the_clock(tmp_path, monkeypatch):
    import downloads

    monkeypatch.setattr(downloads, "INDEX", tmp_path / "index.json")
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x")
    downloads.remember("https://www.youtube.com/watch?v=CLOCKtest01", {"q": 1},
                       [{"path": str(f), "sync": {}}], "t", remote=True)
    downloads.mark_fetched(f)
    e = json.loads(downloads.INDEX.read_text())["yt_CLOCKtest01"][0]
    assert e["remote"] is True and abs(e["files"][0]["fetched"] - time.time()) < 5


def test_ytdlp_is_only_called_from_the_shared_engine():
    """analyze_video and download_video must share one page reader and one file fetcher."""
    calls = {}
    for py in ROOT.glob("*.py"):
        n = py.read_text(encoding="utf-8").count("YoutubeDL(")
        if n:
            calls[py.name] = n
    assert set(calls) == {"discover.py", "media.py"}, calls


# ---------------------------------------------------------------- any-link video discovery + download

PAGE = """<html><head>
<meta property="og:video" content="https://cdn.example.com/og.mp4">
<script type="application/ld+json">{"@type":"VideoObject","contentUrl":"https://cdn.example.com/ld.mp4"}</script>
</head><body>
<video src="/media/clip.webm"><source src="https://cdn.example.com/stream/master.m3u8" type="application/x-mpegURL"></video>
<iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ"></iframe>
<script>var cfg={"hls":"https:\\/\\/cdn.example.com\\/live\\/index.m3u8?token=1","x":1}</script>
</body></html>"""


def test_scan_html_finds_every_kind_of_video_reference():
    import discover

    urls = [u for u, _ in discover.scan_html(PAGE, "https://site.example.org/page")]
    assert urls[0].endswith(".m3u8") or urls[0].endswith(".m3u8?token=1")  # streams ranked first
    for expected in ("https://cdn.example.com/og.mp4", "https://cdn.example.com/ld.mp4",
                     "https://site.example.org/media/clip.webm", "https://cdn.example.com/stream/master.m3u8",
                     "https://www.youtube.com/embed/dQw4w9WgXcQ", "https://cdn.example.com/live/index.m3u8?token=1"):
        assert expected in urls


def test_resolve_follows_http_and_meta_refresh_redirects(monkeypatch):
    import http.server
    import threading

    import urlsafe

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/short":
                self.send_response(301)
                self.send_header("Location", "/hop")
                self.end_headers()
            elif self.path == "/hop":
                body = b'<html><meta http-equiv="refresh" content="0; url=/final"></html>'
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                self.wfile.write(b"\0" * 10)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with pytest.raises(urlsafe.UnsafeURL):  # by default local addresses are refused
            urlsafe.resolve(base + "/short")
        monkeypatch.setitem(config.CFG, "allow_private_networks", True)
        final, chain = urlsafe.resolve(base + "/short")
        assert final == base + "/final" and len(chain) == 3
    finally:
        srv.shutdown()


def test_download_options_map_to_ytdlp(tmp_path):
    import downloads

    o = downloads.normalize({"quality": "720p", "container": "mp4"})
    y = downloads.ydl_options(o, tmp_path)
    assert y["format"].startswith("bv*[height<=720]+ba") and y["merge_output_format"] == "mp4"
    a = downloads.normalize({"mode": "audio_only"})
    ya = downloads.ydl_options(a, tmp_path)
    assert ya["format"] == "ba/b" and ya["postprocessors"][0]["preferredcodec"] == "mp3"
    c = downloads.normalize({"start": "0:10", "end": "0:20", "subtitles": True})
    yc = downloads.ydl_options(c, tmp_path)
    assert "download_ranges" in yc and yc["writesubtitles"]
    with pytest.raises(ValueError):
        downloads.normalize({"quality": "999p"})


def test_out_of_sync_video_is_detected_and_repaired(tmp_path):
    import downloads

    bad = tmp_path / "bad.mkv"
    # 4 s test video; the same 4 s of audio starts 1.5 s late → clearly out of sync
    subprocess.run([config.FFMPEG, "-v", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=4",
                    "-itsoffset", "1.5", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                    "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    str(bad)], check=True, capture_output=True)
    rep = downloads.sync_report(bad)
    assert rep["has_video"] and rep["has_audio"] and not rep["ok"] and rep["offset"] > 1.0
    log: list[str] = []
    fixed = downloads.fix_sync(bad, log)
    assert fixed["ok"], log
    assert any("fixed" in l for l in log)


def test_drm_detected_even_when_not_flagged():
    import discover

    assert discover.is_drm({"has_drm": True})
    vimeo_like = {"formats": [{"url": "https://cdn.example/v2/playlist/drm/cbcs,derivedv2,abc/x.m3u8"}]}
    assert discover.is_drm(vimeo_like)
    assert not discover.is_drm({"formats": [{"url": "https://cdn.example/hls/720p/index.m3u8"}]})
    assert health.classify("Unable to open key file skd://drm").kind == "drm"


def test_download_links_expire(tmp_path, monkeypatch):
    import downloads

    f = tmp_path / "v.mp4"
    f.write_bytes(b"x")
    lid = downloads.make_link(f)
    assert downloads.resolve_link(lid) == f
    assert downloads.resolve_link("not-a-real-id") is None
    f.unlink()  # file cleaned up → its link stops working
    assert downloads.resolve_link(lid) is None
    f.write_bytes(b"x")
    monkeypatch.setitem(config.CFG, "download_unfetched_max_days", -1)  # past the maximum lifetime
    monkeypatch.setitem(config.CFG, "download_keep_hours_after_fetch", 0)
    assert downloads.resolve_link(downloads.make_link(f)) is None


def test_feedback_draft_confirm_status_flow(tmp_path, monkeypatch):
    """Report -> draft with questions -> confirmed save -> status changes with history -> export link."""
    import asyncio
    import urllib.parse

    import feedback as fb

    monkeypatch.setattr(fb, "PATH", tmp_path / "feedback.json")
    monkeypatch.setitem(config.CFG, "token", "SECRETtoken123456")
    fbk = server.feedback
    draft = asyncio.run(fbk("submit", kind="bug", title="Drive link not given", summary="it broke"))
    assert "DRAFT" in draft and "nothing is saved" in draft and "expected" in draft and not fb.list_items()
    with pytest.raises(Exception, match="kind must be"):
        asyncio.run(fbk("submit", kind="rant", title="x", summary="y"))

    args = dict(kind="bug", title="Drive link request used Claude's Drive connector instead of deliver",
                summary="After a YouTube download, asking for a Drive link made Claude say it can't upload the file.",
                user_words="i said give me drive link and it failed, token SECRETtoken123456",
                expected="A Drive link from deliver(via='cloud')", actual="Claude said the file is on the PC",
                url="https://www.youtube.com/watch?v=dYPP2ScvTII", tool="deliver")
    saved = asyncio.run(fbk("submit", confirmed=True, **args))
    assert "Saved as FB-0001" in saved and "pending" in saved
    item = fb.get("1")
    assert item and "SECRETtoken" not in json.dumps(item) and item["context"]["version"] != "?"
    assert item["context"]["site"] == "www.youtube.com"

    again = asyncio.run(fbk("submit", kind="bug", title="Drive link request used Claude's Drive connector",
                            summary="Asking for a Drive link made Claude say it can't upload the file."))
    assert "Similar open reports" in again and "FB-0001" in again  # duplicate hint before saving

    for st, expect in (("review", "in_review"), ("acknowledged", "acknowledged"), ("fixed", "done")):
        assert expect in asyncio.run(fbk("update", id="FB-0001", status=st, note=f"moved to {st}"))
    assert [h["status"] for h in fb.get("FB-0001")["history"]] == ["pending", "in_review", "acknowledged", "done"]
    with pytest.raises(Exception, match="status must be"):
        asyncio.run(fbk("update", id="FB-0001", status="maybe"))

    asyncio.run(fbk("submit", confirmed=True, kind="review", title="Great for reels", summary="Works really well for my reels", rating=5))
    listing = asyncio.run(fbk("list", status="open"))
    assert "FB-0002" in listing and "FB-0001" not in listing.split("\n", 1)[1]
    assert "★★★★★" in asyncio.run(fbk("view", id="FB-0002"))

    link = asyncio.run(fbk("export", id="FB-0001")).splitlines()[-1]
    q = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
    assert link.startswith(fb.REPO + "/issues/new?") and "SECRETtoken" not in link and "[bug]" in q["title"][0]
    assert "feedback(action='list')" in asyncio.run(server.status())


def test_cloud_upload_handles_fullwidth_title_characters(tmp_path, monkeypatch):
    """Titles like '4K Ultra HD ｜ SAMSUNG' broke rclone ('directory not found') without --local-encoding None."""
    import delivery

    monkeypatch.setattr(delivery, "cloud_ready", lambda: (True, "gdrive:Test"))
    calls = []

    class FakeProc:
        stderr = iter(["1 MiB / 1 MiB, 100%, 1 MiB/s, ETA 0s\n"])

        def wait(self, timeout=None):
            return 0

    class Done:
        returncode, stdout, stderr = 0, "https://drive.google.com/open?id=X\n", ""

    monkeypatch.setattr(delivery.subprocess, "Popen", lambda args, **kw: calls.append((args, kw)) or FakeProc())
    monkeypatch.setattr(delivery.subprocess, "run", lambda args, **kw: Done())
    f = tmp_path / "4K Ultra HD \uff5c SAMSUNG Demo\u05c3 LED TV.mp4"
    f.write_bytes(b"x")
    assert delivery.cloud_upload(f).endswith("id=X")
    args, kw = calls[0]
    assert args[args.index("--local-encoding") + 1] == "None" and kw["encoding"] == "utf-8"


def test_instagram_photo_posts_and_carousels(tmp_path, monkeypatch):
    """Photo posts / carousels (yt-dlp can't read them): analyze shows every slide, download saves all + zip."""
    import asyncio
    import shutil
    import zipfile

    import downloads
    import igpost

    assert igpost.shortcode("https://www.instagram.com/natgeo/p/DeuOR-CjKE9/?img_index=2") == "DeuOR-CjKE9"
    assert igpost.shortcode("https://www.instagram.com/reel/Dgef5drN8s7/") is None  # reels stay on the video path
    assert igpost.parse_slides("2-3,1", 4) == [1, 2, 3] and igpost.parse_slides("", 3) == [1, 2, 3]
    assert igpost.is_filler("Thank you.") and igpost.is_filler("[Music]") and not igpost.is_filler("Thank you all for coming")
    with pytest.raises(igpost.PostError):
        igpost._download("https://evil.example.com/a.jpg", tmp_path / "x.jpg")  # only Instagram's CDN

    monkeypatch.setattr(downloads, "INDEX", tmp_path / "index.json")
    monkeypatch.setitem(config.CFG, "download_dir", str(tmp_path / "dl"))
    vid = _make_av(tmp_path / "v.mp4", 2)
    jpg = tmp_path / "p.jpg"
    subprocess.run([config.FFMPEG, "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=320x400",
                    "-frames:v", "1", str(jpg)], check=True, stdin=subprocess.DEVNULL)
    slide = {"image_url": "", "alt": "", "tagged": [], "total": 2}
    post = {"shortcode": "TESTpost01", "url": "https://www.instagram.com/p/TESTpost01/", "media_type": 8,
            "type": "carousel", "user": "tester", "full_name": "Test", "caption": "Hello world\nsecond line",
            "taken_at": 0, "likes": 1, "comments": 2, "location": "",
            "slides": [{**slide, "n": 1, "kind": "photo", "url": "https://a.cdninstagram.com/1.jpg", "width": 320,
                        "height": 400, "duration": 0, "alt": "a red square"},
                       {**slide, "n": 2, "kind": "video", "url": "https://a.cdninstagram.com/2.mp4", "width": 320,
                        "height": 240, "duration": 2}]}
    fetched = []
    monkeypatch.setattr(igpost, "fetch", lambda url: fetched.append(url) or json.loads(json.dumps(post)))
    monkeypatch.setattr(igpost, "_download", lambda u, dest: shutil.copy(jpg if u.endswith(".jpg") else vid, dest) and dest)
    monkeypatch.setattr(media, "transcribe", lambda p, d, n: ([(0.0, 2.0, "Thank you.")], "en", "test"))
    d = config.CACHE_DIR / "ig_TESTpost01"
    shutil.rmtree(d, ignore_errors=True)
    igpost._kinds.clear()
    igpost._recent.clear()
    url = "https://www.instagram.com/p/TESTpost01/"
    try:
        res = asyncio.run(server.analyze_video(url))
        text = "\n".join(x for x in res if isinstance(x, str))
        assert "carousel of 2 slides (1 photo, 1 video)" in text and "Hello world" in text and "a red square" in text
        assert sum(not isinstance(x, str) for x in res) == 1 + 3  # the photo + 3 frames of the 2 s video slide
        assert "Thank you" not in text and "no speech" in text  # music hallucination dropped
        assert "download_video" in res[-1] and "look_closer" in res[-1]

        out = asyncio.run(server.download_video(url))
        assert "[2 slides].zip" in out and "slide 1 of 2].jpg" in out and "slide 2 of 2].mp4" in out
        z = next((tmp_path / "dl").glob("*.zip"))
        assert len(zipfile.ZipFile(z).namelist()) == 2
        assert "reused" in asyncio.run(server.download_video(url))
        one = asyncio.run(server.download_video(url, slides="2"))
        assert "slide 2 of 2].mp4" in one and ".zip" not in one
        with pytest.raises(Exception, match="slides must be"):
            asyncio.run(server.download_video(url, slides="5"))
        jpg_id = next(f["id"] for f in downloads.list_files() if f["path"].suffix == ".jpg")
        with pytest.raises(Exception, match="photo/zip"):
            asyncio.run(server.transform("compress", file_id=jpg_id, target_mb=1))
        assert "Hello world" in asyncio.run(server.get_transcript(url))
        lc = asyncio.run(server.look_closer(url, start="1", end="1"))
        assert sum(not isinstance(x, str) for x in lc) == 1
        assert "Instagram post by @tester" in asyncio.run(server.my_files())
        assert len(fetched) == 1  # analyzed once; downloads and follow-ups reuse the saved slides
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_transcript_files_never_replace_another_file(tmp_path, monkeypatch):
    """get_transcript names files after the title: a same-named file of the user's or of another video is kept."""
    import downloads

    monkeypatch.setattr(downloads, "INDEX", tmp_path / "index.json")
    a, b = "https://www.youtube.com/watch?v=SAMEtitle01", "https://www.youtube.com/watch?v=SAMEtitle02"
    target = tmp_path / "Talk.srt"
    assert downloads.free_path(target, downloads.video_key(a)) == target  # nothing there yet

    target.write_text("the user's own subtitles", encoding="utf-8")  # not in the index: someone else's file
    first = downloads.free_path(target, downloads.video_key(a))
    assert first == tmp_path / "Talk (2).srt"
    first.write_text("video A", encoding="utf-8")
    downloads.remember(a, {"transcript": "srt"}, [{"path": str(first), "sync": {}}], "Talk (srt transcript)")

    assert downloads.free_path(target, downloads.video_key(a)) == first  # same video again: rewrites its own file
    assert downloads.free_path(target, downloads.video_key(b)) == tmp_path / "Talk (3).srt"  # other video, same title
    assert target.read_text(encoding="utf-8") == "the user's own subtitles"
