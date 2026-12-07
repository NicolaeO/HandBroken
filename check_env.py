"""
check_env.py — verify all dependencies before running.

  python check_env.py

Checks:
  1. Python 3.10+
  2. ffmpeg in PATH (or configured path)
  3. ffprobe in PATH (or configured path)
  4. Selected encoder is functional (driver / hardware test encode)
"""

import shutil
import sys
from pathlib import Path

# Allow running from any directory
sys.path.insert(0, str(Path(__file__).parent))
import config as cfg
import encoders


def _ok(msg: str) -> bool:
    print(f"  [OK]   {msg}")
    return True


def _fail(msg: str) -> bool:
    print(f"  [FAIL] {msg}")
    return False


def check_python() -> bool:
    v = sys.version_info
    if v >= (3, 10):
        return _ok(f"Python {v.major}.{v.minor}.{v.micro}")
    return _fail(f"Python {v.major}.{v.minor} found — requires 3.10+")


def check_tool(label: str, path: str) -> bool:
    found = shutil.which(path)
    if found:
        return _ok(f"{label} found  →  {found}")
    return _fail(
        f"{label} not found in PATH (configured path: '{path}')\n"
        f"         Download: https://ffmpeg.org/download.html  (gyan.dev full build recommended)"
    )


def check_encoders(conf: dict) -> bool:
    """Test every encoder for this OS (real flags, 8- and 10-bit) and report."""
    print("  Testing encoders (a short test encode each, ~3 s) …")
    caps = encoders.capabilities(conf["ffmpeg_path"], force=True)
    for name in encoders.platform_encoders():
        c = caps.get(name, {})
        prof = encoders.PROFILES[name]
        if c.get("ok"):
            depth = "8-bit + 10-bit" if c.get("10bit") else "8-bit only (10-bit sources → CPU)"
            print(f"  [OK]   {prof['name']:<34} {depth}")
        else:
            print(f"  [ -- ] {prof['name']:<34} not available")
            print(f"         needs: {prof['requirements']}")

    chosen = conf["encoder"]
    if chosen == "auto":
        picked = encoders.resolve("auto", conf["ffmpeg_path"])
        return _ok(f"encoder \"auto\" will use: {encoders.PROFILES[picked]['name']}")
    if chosen not in encoders.PROFILES:
        known = ", ".join(["auto", *encoders.PROFILES])
        return _fail(f"Unknown encoder '{chosen}' in config.json — valid options: {known}")
    if caps.get(chosen, {}).get("ok"):
        return _ok(f"configured encoder '{chosen}' is working")
    return _fail(f"configured encoder '{chosen}' is NOT available — set \"encoder\": \"auto\" "
                 f"in config.json or pick one marked OK above")


def main() -> None:
    # Windows consoles default to cp1252 — avoid crashing on non-ASCII output
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print("Checking environment…\n")
    conf = cfg.load()
    print(f"  Encoder : {conf['encoder']}")
    print(f"  ffmpeg  : {conf['ffmpeg_path']}")
    print(f"  ffprobe : {conf['ffprobe_path']}")
    print()

    results = [
        check_python(),
        check_tool("ffmpeg",  conf["ffmpeg_path"]),
        check_tool("ffprobe", conf["ffprobe_path"]),
        check_encoders(conf),
    ]

    print()
    failed = results.count(False)
    if failed == 0:
        print("All checks passed — ready to encode.")
        sys.exit(0)
    else:
        print(f"{failed} check(s) failed. Fix the issues above and re-run.")
        sys.exit(1)


if __name__ == "__main__":
    main()
