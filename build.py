"""
build.py — build the portable HandBroken package for the current OS.

  python build.py                 → dist/handbroken(.exe)
  python build.py --zip           → also dist/handbroken-<os>.zip with a README

PyInstaller cannot cross-compile: run this on Windows for the .exe and on Linux
for the Linux binary (or let .github/workflows/build.yml do both).

ffmpeg is NOT bundled (licensing + size). Users either have it in PATH, or drop
ffmpeg/ffprobe into a `bin/` folder next to the executable — it's found there first.
"""

import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).parent
DIST = ROOT / "dist"

README = """HandBroken — portable AV1 transcoder
====================================

Run it:
  Windows : double-click handbroken.exe
  Linux   : ./handbroken

Your browser opens the app at http://127.0.0.1:8080 (next free port if busy).
Close the console window (or press Ctrl+C) to quit.

ffmpeg is required. Either:
  • have ffmpeg + ffprobe in your PATH, or
  • put them in a folder called "bin" next to this program:
        bin/ffmpeg(.exe)
        bin/ffprobe(.exe)
    Windows builds: https://www.gyan.dev/ffmpeg/builds/  (full build — has AMF + SVT-AV1)
    Linux builds:   https://johnvansickle.com/ffmpeg/  or your distro's ffmpeg

Settings, scan results, logs and the preview cache are stored next to the
program (config.json, results/, logs/, cache/), so the whole folder is portable.

Command line (same as run.py):
  handbroken scan "D:/Media/Show"
  handbroken encode --scan results/Show.json
  handbroken --host 0.0.0.0     # open the UI to your LAN (prints an access link)
"""


def main() -> None:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        sys.exit("PyInstaller is not installed:  pip install pyinstaller")

    subprocess.check_call([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                           str(ROOT / "handbroken.spec")], cwd=ROOT)
    exe = DIST / ("handbroken.exe" if sys.platform == "win32" else "handbroken")
    print(f"\nBuilt {exe}  ({exe.stat().st_size / 1024**2:.1f} MB)")

    if "--zip" in sys.argv:
        osname = {"win32": "windows", "linux": "linux", "darwin": "macos"}.get(sys.platform, sys.platform)
        zpath = DIST / f"handbroken-{osname}-{platform.machine().lower()}.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            info = zipfile.ZipInfo(f"handbroken/{exe.name}")
            info.external_attr = 0o755 << 16          # keep +x on Linux
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, exe.read_bytes())
            z.writestr("handbroken/README.txt", README)
            z.writestr("handbroken/bin/PUT_FFMPEG_HERE.txt",
                       "Optional: put ffmpeg and ffprobe here if they're not in your PATH.\n")
        print(f"Packaged {zpath}")


if __name__ == "__main__":
    main()
