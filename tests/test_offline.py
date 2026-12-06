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


def test_validate_url_rejects_other_sites():
    with pytest.raises(media.StageError) as e:
        media.validate_url("https://example.com/video.mp4")
    assert e.value.failure.kind == "bad_url"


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

    assert asyncio.run(go()) == ["analyze_video", "diagnose", "look_closer", "maintenance", "status"]
