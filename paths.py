"""
paths.py — where things live, for both "run from source" and the packaged
single-file executable (PyInstaller).

  RES_DIR   read-only bundled resources (web/ UI files)
  APP_DIR   folder containing run.py / the executable — portable data lives here:
              config.json, results/, logs/, cache/, bin/ (optional bundled ffmpeg)
            Falls back to ~/.handbroken if APP_DIR isn't writable.
"""

import os
import shutil
import sys
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)

if FROZEN:
    RES_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    _APP = Path(sys.executable).resolve().parent
else:
    RES_DIR = Path(__file__).resolve().parent
    _APP = RES_DIR


def _writable(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / ".write_test"
        probe.write_text("ok")
        probe.unlink()
        return True
    except OSError:
        return False


APP_DIR = _APP if _writable(_APP) else Path.home() / ".handbroken"
APP_DIR.mkdir(parents=True, exist_ok=True)

WEB_DIR     = RES_DIR / "web"
CONFIG_PATH = APP_DIR / "config.json"
RESULTS_DIR = APP_DIR / "results"
LOGS_DIR    = APP_DIR / "logs"
CACHE_DIR   = APP_DIR / "cache"
STATE_DIR   = APP_DIR / "state"
PREVIEW_DIR = APP_DIR / ".preview"
BIN_DIR     = APP_DIR / "bin"


def find_tool(configured: str) -> str:
    """
    Resolve an external tool (ffmpeg / ffprobe / mkvpropedit).

    An explicit path in config.json wins. A bare name ("ffmpeg") prefers a copy
    in bin/ next to the app (portable install), then falls back to PATH.
    """
    if os.path.sep in configured or "/" in configured:
        return configured
    exe = configured + (".exe" if os.name == "nt" and not configured.endswith(".exe") else "")
    bundled = BIN_DIR / exe
    if bundled.is_file():
        return str(bundled)
    return shutil.which(configured) or configured
