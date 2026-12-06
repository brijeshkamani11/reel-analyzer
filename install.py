#!/usr/bin/env python3
"""One-command setup for Reel Analyzer (Windows, macOS, Linux). Standard library only.

    python install.py              # detect everything, set up the best engine, print connect steps
    python install.py --cpu        # skip the GPU engine (CPU transcription only)
    python install.py --yes        # don't ask before big downloads
    python install.py --cookies ~/Downloads/instagram_cookies.txt   # add Instagram sign-in

What it does:
  1. checks Python, uv, ffmpeg, Node.js (prints the exact install command for anything missing)
  2. installs the Python dependencies (uv sync)
  3. detects your GPU: NVIDIA → CUDA, AMD/Intel → Vulkan, Apple Silicon → Metal, none → CPU
  4. gets whisper.cpp for that GPU (official download on Windows+NVIDIA, otherwise builds it),
     downloads the large-v3-turbo model, picks the discrete GPU and runs a self-test
  5. writes config.json and prints how to connect Claude Code, Claude Desktop, claude.ai/phone
Anything that can't be done automatically falls back to the CPU engine and tells you why.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OS = platform.system()  # Windows | Darwin | Linux
WIN, MAC = OS == "Windows", OS == "Darwin"
EXE = ".exe" if WIN else ""
HOME = Path(os.environ.get("REEL_ANALYZER_HOME", Path.home() / ".reel-analyzer")).expanduser()
WHISPER_TAG = "v1.9.6"
MODEL = "ggml-large-v3-turbo-q5_0.bin"
MODEL_URL = f"https://huggingface.co/ggerganov/whisper.cpp/resolve/main/{MODEL}"
ASK = True
# On Windows the virtual env lives at a short path (long paths break some native DLLs); start.ps1
# and the Claude Code/Desktop configs printed below use the same one.
VENV_ENV = {"UV_PROJECT_ENVIRONMENT": str(HOME / "venv")} if WIN else {}


def say(msg=""):
    print(msg, flush=True)


def step(n, title):
    say(f"\n[{n}] {title}")


def ok(msg):
    say(f"    ✓ {msg}")


def warn(msg):
    say(f"    ! {msg}")


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", **kw)


def confirm(question: str) -> bool:
    if not ASK:
        return True
    try:
        return input(f"    ? {question} [Y/n] ").strip().lower() in ("", "y", "yes")
    except EOFError:
        return True


def hint(tool: str) -> str:
    table = {
        "ffmpeg": {"Windows": "winget install Gyan.FFmpeg", "Darwin": "brew install ffmpeg",
                   "Linux": "sudo apt install ffmpeg   (or your distro's package manager)"},
        "node": {"Windows": "winget install OpenJS.NodeJS.LTS", "Darwin": "brew install node",
                 "Linux": "sudo apt install nodejs"},
        "uv": {"Windows": "winget install astral-sh.uv", "Darwin": "brew install uv",
               "Linux": "curl -LsSf https://astral.sh/uv/install.sh | sh"},
        "cmake": {"Windows": "winget install Kitware.CMake", "Darwin": "brew install cmake",
                  "Linux": "sudo apt install cmake build-essential"},
        "git": {"Windows": "winget install Git.Git", "Darwin": "xcode-select --install",
                "Linux": "sudo apt install git"},
        "vulkan": {"Windows": "winget install KhronosGroup.VulkanSDK",
                   "Linux": "sudo apt install libvulkan-dev glslc   (Ubuntu 24.04+; or the LunarG Vulkan SDK)",
                   "Darwin": "(not needed on macOS: Metal is used)"},
        "msvc": {"Windows": "winget install Microsoft.VisualStudio.2022.BuildTools --override "
                            "\"--add Microsoft.VisualStudio.Workload.VCTools --includeRecommended --passive\""},
    }
    return table.get(tool, {}).get(OS, "")


def which_uv() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    if WIN:  # winget installs may not be on PATH until a new terminal
        hits = glob.glob(str(Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Packages/astral-sh.uv*/uv.exe"))
        if hits:
            return hits[0]
    return None


def download(url: str, dest: Path, label: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done, last = 0, 0.0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if time.time() - last > 2:
                pct = f"{done * 100 // total}%" if total else f"{done >> 20} MB"
                say(f"      {label}: {pct}")
                last = time.time()
    tmp.replace(dest)


# ---------------------------------------------------------------- GPU detection

def detect_gpu() -> tuple[str, list[str]]:
    """Returns (kind, names): kind in nvidia | vulkan | metal | none."""
    names: list[str] = []
    if shutil.which("nvidia-smi"):
        r = run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
        if r.returncode == 0 and r.stdout.strip():
            return "nvidia", r.stdout.strip().splitlines()
    if MAC:
        return ("metal", ["Apple Silicon GPU"]) if platform.machine() == "arm64" else ("none", ["Intel Mac"])
    if WIN:
        r = run(["powershell", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_VideoController).Name"])
        names = [n.strip() for n in r.stdout.splitlines() if n.strip()]
    elif shutil.which("lspci"):
        r = run(["lspci"])
        names = [l.split(": ", 1)[-1] for l in r.stdout.splitlines() if re.search(r"VGA|3D|Display", l)]
    gpus = [n for n in names if re.search(r"AMD|Radeon|Intel.*(Arc|Iris|UHD|Graphics)|NVIDIA", n, re.I)
            and not re.search(r"Basic Display|Microsoft Remote|VMware|VirtualBox", n, re.I)]
    return ("vulkan", gpus) if gpus else ("none", names)


# ---------------------------------------------------------------- whisper.cpp

def existing_whisper() -> Path | None:
    root = HOME / "whisper.cpp"
    for cand in (root / "build/bin/Release" / f"whisper-cli{EXE}", root / "build/bin" / f"whisper-cli{EXE}",
                 root / "bin" / f"whisper-cli{EXE}", root / f"whisper-cli{EXE}"):
        if cand.is_file():
            return cand
    found = shutil.which("whisper-cli")
    return Path(found) if found else None


def get_windows_cuda_build() -> Path | None:
    """Official prebuilt CUDA binaries (Windows + NVIDIA only)."""
    api = "https://api.github.com/repos/ggml-org/whisper.cpp/releases?per_page=10"
    with urllib.request.urlopen(urllib.request.Request(api, headers={"User-Agent": "reel-analyzer-installer"}),
                                timeout=30) as r:
        releases = json.load(r)
    for rel in releases:
        for a in rel.get("assets", []):
            if re.search(r"(win-cuda-12|cublas-12).*x64\.zip$", a["name"]):
                if not confirm(f"Download {a['name']} ({a['size'] >> 20} MB) from github.com/ggml-org/whisper.cpp?"):
                    return None
                dest = HOME / "downloads" / a["name"]
                download(a["browser_download_url"], dest, a["name"])
                out = HOME / "whisper.cpp" / "bin"
                with zipfile.ZipFile(dest) as z:
                    z.extractall(out)
                for p in out.rglob(f"whisper-cli{EXE}"):  # flatten: dlls live next to the exe
                    if p.parent != out:
                        for f in p.parent.iterdir():
                            shutil.move(str(f), out / f.name)
                    break
                dest.unlink(missing_ok=True)
                exe = out / f"whisper-cli{EXE}"
                return exe if exe.exists() else None
    warn("No Windows CUDA build found in recent whisper.cpp releases.")
    return None


def build_from_source(kind: str) -> Path | None:
    """Clone + build whisper.cpp with the right GPU backend. Returns the CLI path or None."""
    missing = [t for t in ("git", "cmake") if not shutil.which(t)]
    if WIN and not shutil.which("cmake") and Path(r"C:\Program Files\CMake\bin\cmake.exe").exists():
        os.environ["PATH"] = r"C:\Program Files\CMake\bin;" + os.environ["PATH"]
        missing = [t for t in missing if t != "cmake"]
    flags = ["-DWHISPER_SDL2=OFF", "-DBUILD_SHARED_LIBS=OFF"]
    if kind == "vulkan":
        flags.append("-DGGML_VULKAN=ON")
        if WIN and not os.environ.get("VULKAN_SDK"):
            sdks = sorted(glob.glob(r"C:\VulkanSDK\*"))
            if sdks:
                os.environ["VULKAN_SDK"] = sdks[-1]
                os.environ["PATH"] = str(Path(sdks[-1]) / "Bin") + os.pathsep + os.environ["PATH"]
        if not (os.environ.get("VULKAN_SDK") or shutil.which("glslc")):
            missing.append("vulkan")
    elif kind == "nvidia":
        flags.append("-DGGML_CUDA=ON")
        if not shutil.which("nvcc"):
            warn("CUDA toolkit (nvcc) not found: install it from developer.nvidia.com/cuda-downloads")
            return None
    if WIN:
        vswhere = Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft Visual Studio/Installer/vswhere.exe"
        has_msvc = vswhere.exists() and run([str(vswhere), "-products", "*", "-requires",
                                             "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                                             "-property", "installationPath"]).stdout.strip()
        if not has_msvc:
            missing.append("msvc")
    if missing:
        warn("Can't build whisper.cpp yet; missing: " + ", ".join(missing))
        for m in missing:
            if hint(m):
                say(f"      install {m}: {hint(m)}")
        say("      Then run python install.py again. (Using the CPU engine for now.)")
        return None
    src = HOME / "whisper.cpp"
    if not (src / "CMakeLists.txt").exists():
        say(f"    cloning whisper.cpp {WHISPER_TAG} ...")
        r = run(["git", "clone", "--depth", "1", "--branch", WHISPER_TAG,
                 "https://github.com/ggml-org/whisper.cpp.git", str(src)])
        if r.returncode:
            warn(f"git clone failed: {r.stderr[-300:]}")
            return None
    say(f"    building whisper.cpp with {kind} (5-15 minutes) ...")
    build = src / "build"
    r = run(["cmake", "-S", str(src), "-B", str(build), *flags])
    if r.returncode:
        warn("cmake configure failed:\n" + r.stdout[-800:] + r.stderr[-800:])
        return None
    r = run(["cmake", "--build", str(build), "--config", "Release", "-j", str(os.cpu_count() or 4),
             "--target", "whisper-cli"])
    if r.returncode:
        warn("build failed:\n" + r.stdout[-1200:] + r.stderr[-800:])
        return None
    return existing_whisper()


def silent_wav() -> Path:
    wav = HOME / "selftest_1s.wav"
    if not wav.exists():
        import wave
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
            w.writeframes(b"\0\0" * 16000)
    return wav


def pick_device(exe: Path, model: Path) -> tuple[int, str]:
    """Run once to list GPUs; prefer a discrete one (Vulkan 'uma: 0'). Returns (index, description)."""
    r = run([str(exe), "-m", str(model), "-f", str(silent_wav()), "-nt"], timeout=300)
    vk = re.findall(r"ggml_vulkan: (\d+) = ([^|]+)\|\s*uma: (\d)", r.stderr)
    if vk:
        discrete = [(int(i), n.strip()) for i, n, uma in vk if uma == "0"]
        i, n = (discrete or [(int(vk[0][0]), vk[0][1].strip())])[0]
        return i, f"{n} (Vulkan)"
    backend = re.search(r"using (\w+?)\d* backend", r.stderr)
    return 0, backend.group(1) if backend else "GPU"


def self_test(exe: Path, model: Path, device: int) -> tuple[bool, str]:
    t = time.time()
    r = run([str(exe), "-m", str(model), "-f", str(silent_wav()), "-dev", str(device), "-nt"], timeout=300)
    backend = re.search(r"using (Vulkan|CUDA|Metal|SYCL)\d* backend", r.stderr)
    if r.returncode or not backend:
        return False, (r.stderr or r.stdout)[-400:]
    return True, f"{backend.group(1)} self-test passed in {time.time() - t:.1f}s"


# ---------------------------------------------------------------- main

def main() -> None:
    global ASK
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cpu", action="store_true", help="CPU transcription only (no GPU engine)")
    ap.add_argument("--yes", "-y", action="store_true", help="don't ask before downloads")
    ap.add_argument("--cookies", help="path to an Instagram cookies.txt export to install")
    ap.add_argument("--skip-sync", action="store_true", help="don't run uv sync")
    args = ap.parse_args()
    ASK = not args.yes
    HOME.mkdir(parents=True, exist_ok=True)
    settings: dict = {}
    say(f"Reel Analyzer setup — {OS} {platform.machine()}, Python {platform.python_version()}")
    say(f"Data folder: {HOME}")

    step(1, "Prerequisites")
    if sys.version_info < (3, 10):
        warn("Python 3.10+ needed to run this installer (the server itself uses 3.12 via uv).")
    uv = which_uv()
    ok(f"uv: {uv}") if uv else warn(f"uv not found — install: {hint('uv')}")
    ffmpeg = shutil.which("ffmpeg")
    ok(f"ffmpeg: {ffmpeg}") if ffmpeg else warn(f"ffmpeg not found (required) — install: {hint('ffmpeg')}")
    node = shutil.which("node")
    ok(f"Node.js: {node}") if node else warn(f"Node.js not found (recommended for YouTube) — install: {hint('node')}")

    step(2, "Python dependencies")
    if args.skip_sync:
        ok("skipped (--skip-sync)")
    elif uv:
        env = dict(os.environ)
        if VENV_ENV:
            env.update(VENV_ENV)
            say(f"    (Windows: virtual env at the short path {VENV_ENV['UV_PROJECT_ENVIRONMENT']})")
        r = subprocess.run([uv, "sync"], cwd=ROOT, env=env)
        ok("installed") if r.returncode == 0 else warn("uv sync failed (see output above)")
    else:
        warn("skipped: install uv first, then run this again")

    step(3, "GPU")
    kind, names = ("none", []) if args.cpu else detect_gpu()
    say(f"    found: {', '.join(names) if names else 'no GPU'} → {'CPU only' if kind == 'none' else kind}")

    engine = "cpu"
    if kind != "none":
        step(4, f"GPU speech engine (whisper.cpp + {kind})")
        exe = existing_whisper()
        if exe:
            ok(f"already installed: {exe}")
        elif kind == "nvidia" and WIN:
            exe = get_windows_cuda_build()
        else:
            exe = build_from_source(kind)
        model = HOME / "models" / MODEL
        if exe and not model.exists():
            if confirm(f"Download the speech model {MODEL} (~550 MB) from huggingface.co?"):
                download(MODEL_URL, model, MODEL)
        if exe and model.exists():
            dev, desc = pick_device(exe, model)
            passed, detail = self_test(exe, model, dev)
            if passed:
                ok(f"using device {dev}: {desc} — {detail}")
                engine = "gpu"
                settings.update(whispercpp_exe=str(exe), gpu_model=str(model), gpu_device=dev)
            else:
                warn(f"GPU self-test failed, using CPU instead:\n      {detail}")
        elif exe:
            warn("no model downloaded; using CPU")
    settings["engine"] = engine
    if engine == "cpu":
        say("    CPU engine (faster-whisper) will be used; its model downloads on first use (~480 MB).")

    if args.cookies:
        step(5, "Instagram sign-in")
        src = Path(args.cookies).expanduser()
        if src.exists() and "sessionid" in src.read_text(encoding="utf-8", errors="replace"):
            dest = HOME / "instagram_cookies.txt"
            shutil.copyfile(src, dest)
            settings["cookies_file"] = str(dest)
            ok(f"copied to {dest}")
        else:
            warn("that file doesn't contain an Instagram 'sessionid' cookie; export it again while signed in")

    # write config (config.py creates the token and fills defaults on first import)
    sys.path.insert(0, str(ROOT))
    import config  # noqa: E402  (stdlib-only module)
    config.save_settings(**settings)
    token = config.CFG["token"]

    run_cmd = f'uv --directory "{ROOT}" run python server.py'
    entry = {"command": "uv", "args": ["--directory", str(ROOT), "run", "python", "server.py", "--stdio"]}
    if VENV_ENV:
        entry["env"] = VENV_ENV
    desktop = {"mcpServers": {"reel-analyzer": entry}}
    code_env = "".join(f' -e {k}="{v}"' for k, v in VENV_ENV.items())
    say("\n" + "=" * 72)
    say(f"Done. Engine: {engine.upper()}   Config: {config.CONFIG_PATH}")
    say("=" * 72)
    say("\nConnect it to Claude (pick one or more):\n")
    say("A) Claude Code (this computer):")
    say(f"     claude mcp add reel-analyzer{code_env} -- uv --directory \"{ROOT}\" run python server.py --stdio\n")
    say("B) Claude Desktop (this computer): add to claude_desktop_config.json, then restart Desktop:")
    say("     " + json.dumps(desktop, indent=2).replace("\n", "\n     ") + "\n")
    starter = r".\start.ps1" if WIN else "./start.sh"  # (no backslash inside f-strings: Python 3.10/3.11)
    say("C) claude.ai / Claude phone app (needs a public HTTPS address):")
    say(f"     1. start the server:   {starter}")
    say(f"     2. expose port {config.CFG['port']}:  tailscale funnel --bg {config.CFG['port']}   (or Cloudflare Tunnel / a reverse proxy)")
    say("     3. claude.ai → Settings → Connectors → Add custom connector →")
    say(f"        https://<your-public-host>/{token}/mcp")
    say("     (keep that URL secret; clients that support headers can use /mcp with 'Authorization: Bearer <token>')\n")
    say("D) Docker / hosted server: see README → 'Docker / hosted server'.\n")
    if "cookies_file" not in config.CFG or not config.CFG.get("cookies_file"):
        say("Instagram: add your sign-in for Reels with  python install.py --cookies <path to cookies.txt>")
    say(f"Health check any time: ask Claude to run diagnose, or {run_cmd} --help")


if __name__ == "__main__":
    main()
