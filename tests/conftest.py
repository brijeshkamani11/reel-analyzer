import os
import sys
import tempfile
from pathlib import Path

# Isolate every test run: its own data dir (config.json, cache, health) and CPU engine.
_DATA = Path(tempfile.mkdtemp(prefix="reel-test-"))
os.environ["REEL_ANALYZER_HOME"] = str(_DATA)
os.environ["REEL_ENGINE"] = "cpu"
os.environ["REEL_TOKEN"] = "test-token-0123456789"
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
