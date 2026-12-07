# HandBroken

Batch video transcoder that converts your media library to AV1 using ffmpeg. Supports AMD, NVIDIA and Intel GPUs, and CPU encoding. Born from the frustration that HandBrake couldn't quite cut it.

## Features

- **AMD / NVIDIA / Intel / CPU**: picks the best working encoder automatically (or choose one). Each one is test-encoded on your machine, including whether it can do 10-bit
- **AV1 output** — better compression than H.264/H.265 at the same quality
- **Auto-crop** — detects and removes black bars (letterboxing) during scan
- **Smart audio** — passthrough lossy tracks (AC3, EAC3, AAC, DTS), convert lossless (TrueHD, DTS-MA, FLAC, PCM) → EAC3
- **Subtitle passthrough** — all tracks kept; `mov_text` converted to SRT for MKV compatibility
- **Color accuracy** — writes color metadata into the AV1 bitstream so hardware decoders render correctly
- **Size guard** — never replaces the original with a larger file
- **Safe** — originals moved to `.originals/`, fully revertable
- **Resume-aware** — re-run `encode` on the same scan after an interruption; files whose original is already in `.originals/` are skipped

## The app

Download the portable build from [Releases](https://github.com/NicolaeO/HandBroken/releases): a single executable
for Windows or Linux with no Python needed. Or run it from source with `pip install -r requirements.txt` and
`python app.py` (or `make app`). HandBroken opens in its own window.

**Drag and drop** video files or folders onto the window to scan them. You can drop one file, many files,
a folder, several folders, or a mix. Folders are scanned with everything inside them, and everything dropped
together becomes one scan. **Scan files…** and **Scan folders…** open the system pickers instead.

- **Library**: browse folders, scan them, and see which files will be encoded and why. Name clashes and already-encoded files are flagged.
- **Compare**: click anywhere on the timeline and a few seconds get encoded with the current settings (~1–2 s on a GPU). Compare source and AV1 with a wipe divider, side by side, or as lossless still frames at 2×/4× zoom. Change the quality, encoder or crop and the clip re-encodes. **Estimate** encodes 6 samples across the file and shows the expected output size against the source, with a warning when it could end up larger. Add the file to the queue with those settings, or make them the default.
- **Queue**: live progress (%, fps, time left). It can be paused, cancelled, reordered and retried. The queue is saved to disk, so closing the app loses nothing.
- **Review**: compare original and encoded sizes per folder, then delete the originals or restore them.
- **Settings**: encoder (with availability check), default quality per encoder, and 10-bit handling on AMD.

```bash
python app.py                    # app window
python app.py --browser          # in your web browser instead (no drag and drop there)
python app.py --host 0.0.0.0     # reachable from your LAN; prints a link with an access token
python app.py --port 9000 --no-browser   # server only
```

The window needs [pywebview](https://pywebview.flowrl.com/). On Windows it uses WebView2, which is built into
Windows 10/11. On Linux it needs GTK WebKit (`sudo apt install python3-gi gir1.2-webkit2-4.1`). Without these,
the app opens in your browser instead. A browser tab can't see where dropped files are on disk, so use the
folder browser there.

Only one copy runs per data folder; starting it again just tells you it's already open. The UI only listens on
127.0.0.1 unless you pass `--host`. On a LAN address it requires the printed access token.

### Portable build

```bash
pip install -r requirements-build.txt
python build.py --zip            # Windows: dist/handbroken.exe + handbroken-cli.exe; Linux: dist/handbroken; + a zip
```

PyInstaller can't cross-compile, so build on each OS. GitHub Actions (`.github/workflows/build.yml`) builds
both on every push and keeps the zips as workflow artifacts. Pushing a version tag
(`git tag v0.4.0 && git push origin v0.4.0`) also publishes a GitHub Release with both zips. ffmpeg isn't bundled: the app uses `ffmpeg`/`ffprobe` from a `bin/`
folder next to the executable if present, otherwise from PATH. Settings, scans, logs and the preview cache
live next to the executable, so the whole folder is portable.

On Windows, `handbroken.exe` is the app (no console window) and `handbroken-cli.exe` runs the CLI:
`handbroken-cli scan <folder>`, `handbroken-cli encode --scan results/x.json`, and so on. On Linux one
`handbroken` binary does both.

## Requirements

| Dependency | Notes |
|---|---|
| Python 3.10+ | |
| ffmpeg + ffprobe | [gyan.dev full build](https://www.gyan.dev/ffmpeg/builds/) recommended — includes AMF and libsvtav1 |
| **AMD encoder** | Adrenalin drivers 23.x+ · any RDNA GPU |
| **NVIDIA encoder** | GeForce RTX 40-series (Ada) or newer. RTX 30 and older can't encode AV1. Driver 522.25+ |
| **Intel encoder** | Arc A/B-series or Core Ultra (Meteor Lake+) graphics. 11th–14th gen iGPUs can't encode AV1. Windows: Intel driver 31.0.101.4xxx+. Linux: intel-media-driver + libvpl |
| **CPU encoder** | ffmpeg full build with `libsvtav1` (no extra drivers needed) |
| **Linux GPU (VAAPI)** | *Experimental.* Mesa 23.1+ (AMD RDNA3) or intel-media-driver (Arc), `/dev/dri/renderD128`. Calibrate quality with Compare. |

### Known AMD AV1 (RDNA3) issues

- **10-bit/HDR doesn't work with QVBR.** `av1_amf` fails to start whenever preanalysis is on, which QVBR and the `high_quality` usage both need. By default, 10-bit sources go to the CPU encoder instead (Settings → *10-bit and HDR sources on AMD*).
- **Random init failures.** About 1 in 10 `av1_amf` sessions crashes or hangs at startup on current drivers. HandBroken detects this (the encoded timestamp stops moving) and retries automatically. A wedged process is abandoned if it ignores kill.
- **1080p encodes come out 1920×1082.** This is a hardware alignment quirk. The Compare view crops it for display.

## Quick start

```bash
# 1. Clone
git clone https://github.com/NicolaeO/HandBroken
cd handbroken

# 2. Configure your encoder (edit config.json)
#    "encoder": "auto" (default) | "amd" | "nvidia" | "intel" | "cpu"

# 3. Verify everything is set up correctly
make check          # Linux / macOS / Git Bash on Windows
python check_env.py # Windows without make

# 4. Scan your library
make scan FOLDER="K:/Media/Folder"

# 5. Review the scan, then encode
make encode
```

## Configuration

Edit `config.json` before running:

```json
{
  "encoder":      "auto",    // "auto" | "amd" | "nvidia" | "intel" | "cpu" | "vaapi" (Linux)
  "fallback_10bit": "cpu",   // 10-bit/HDR files on a GPU that can't do 10-bit: "cpu" | "gpu"
  "ffmpeg_path":  "ffmpeg",  // full path if not in PATH
  "ffprobe_path": "ffprobe"
}
```

### Encoder quality defaults

| Encoder | Mode | Transparent | Efficient (HEVC/AV1 re-encode) |
|---|---|---|---|
| AMD `av1_amf` | QVBR (higher = better) | 40 | 33 |
| NVIDIA `av1_nvenc` | CQ (lower = better) | 26 | 33 |
| Intel `av1_qsv` | ICQ (lower = better) | 24 | 30 |
| CPU `libsvtav1` | CRF (lower = better) | 30 | 38 |

Change these in the app (Settings → Default quality) or in `config.json` under `"quality"`. The NVIDIA and Intel defaults haven't been checked against real encodes yet. Use Compare to calibrate them on your own content.

## Commands

```bash
# Scan a folder recursively — writes results/<folder>.json
python run.py scan "K:/Media/TV Series/Ozark/Season 1"

# Pick a scan file and encode
python run.py encode

# One step: scan + encode
python run.py run "K:/Media/TV Series/Ozark"

# Verify your encodes look good, then permanently delete originals
python run.py clean

# Something went wrong — restore originals and delete encodes
python run.py revert
```

### Flags

| Flag | Commands | Description |
|---|---|---|
| `--dry-run` | encode, run, clean, revert | Show what would happen, do nothing |
| `--clean` | encode, run | Delete `.originals/` automatically after encoding |
| `--keep-larger` | encode, run | Keep encoded file even if it's larger than the source |
| `--scan <file>` | encode, clean, revert | Use this scan JSON instead of picking from a list |

### Makefile shortcuts (Git Bash / Linux / macOS)

```bash
make check
make scan   FOLDER="K:/Media/TV Series/Ozark"
make encode
make run    FOLDER="K:/Media/TV Series/Ozark" KEEP_LARGER=1
make clean
make revert
```

## Quality calibration (preview)

Before encoding your library, run a preview to find the quality level that looks right to you:

```bash
# Auto-picks a start point 30% into the file
python run.py preview "K:/Media/Movie.mkv"

# Or specify a start time and clip length
python run.py preview "K:/Media/Movie.mkv" --start 120 --duration 15

# Makefile shortcut
make preview FILE="K:/Media/Movie.mkv"
make preview FILE="K:/Media/Movie.mkv" START=120 DURATION=15
```

This encodes a short clip at every quality level in the encoder's `preview_qualities` range, plus a stream-copied reference (no re-encode). Clips use the same bit depth, HDR/colour handling and black-bar crop the full encode would use for that file. Output goes to `.preview/<filename>/`:

```
.preview/Movie/
  00_source.mkv          ← original, untouched
  01_amd_qvbr30.mkv
  02_amd_qvbr35.mkv
  03_amd_qvbr40.mkv      ← transparent default
  04_amd_qvbr45.mkv
  05_amd_qvbr50.mkv
```

> **Note:** `.preview` is a hidden folder (the leading dot hides it by default).
> - **Windows** — Explorer → View → Show → Hidden items
> - **macOS** — Finder → Cmd+Shift+. to toggle hidden files
> - **Linux** — `ls -a` or your file manager's "show hidden" option

Open the clips side-by-side in MPV or another player. Once you've picked your preferred level, update `encoders.py`:

```python
"quality_transparent": 40,   # for normal sources (H.264, MPEG-2, etc.)
"quality_efficient":    33,   # for oversized HEVC/AV1 sources
```

## How it works

```
scan     VideoScanner     ffprobe each file → metadata + crop detection → results/<name>.json
optimize SettingsOptimizer metadata dict → ffmpeg settings dict (encoder, audio, subs)
encode   Transcoder        ffmpeg settings → encode → safe file replacement
```

### Scan decisions

- **Skip** — HEVC or AV1 files already within size/bitrate limits for their tier
- **Transcode** — everything else

| Tier | Size limit | Bitrate limit |
|---|---|---|
| 4K (≥2160p) | 10 GB | 12 Mbps |
| 1080p | 6 GB | 3,500 kbps |
| 720p | 3 GB | 2,000 kbps |
| SD | 1.5 GB | 1,200 kbps |

### File handling

1. Skips the file if it was already encoded by a previous run, or if `<stem>.mkv` already exists next to a non-MKV source (e.g. `Movie.avi` + `Movie.mkv`) — rename one and re-run
2. Encodes to `_TEMP_<stem>.mkv` in the same folder
3. If output > 110% of input size → discard temp, keep original (unless `--keep-larger`)
4. On success → original moves to `.originals/<original_filename>`, temp renamed to `<stem>.mkv`

### Audio

| Source codec | Action |
|---|---|
| AC3, EAC3, AAC, MP3, Opus, Vorbis, DTS (core) | Passthrough |
| TrueHD, DTS-MA, DTS-HD HRA, FLAC, PCM | Convert → EAC3 (640k ≥6ch / 192k stereo) |

## Player recommendation

[MPV](https://mpv.io) or [MPV.net](https://github.com/mpvnet-player/mpv.net) — handles AV1 color metadata correctly. PotPlayer can be configured to use software decode for AV1 (Preferences → Filter/Decoder → Video Decoder → AV1 → Software) to avoid hardware decoder color issues.

## Project structure

| File | Role |
|---|---|
| `scanner.py` | `VideoScanner` — ffprobe wrapper, crop detection, transcode decision |
| `optimizer.py` | `SettingsOptimizer` — produces ffmpeg settings dict |
| `transcoder.py` | `Transcoder` — builds and runs ffmpeg command, manages file replacement |
| `encoders.py` | Encoder profiles (AMD / NVIDIA / Intel / CPU / VAAPI), ffmpeg flag builder, capability detection |
| `config.py` | Config loader |
| `config.json` | User config — encoder choice and paths |
| `app.py` | Entry point: app window by default (`--browser` for a tab), or the CLI when given a command |
| `desktop.py` | Native window (pywebview), drag and drop with full paths, file/folder pickers |
| `server.py` | Local HTTP server and JSON API (standard library only) |
| `web/` | The UI: `index.html`, `app.js`, `style.css` (no build step, works offline) |
| `preview_engine.py` | Compare view: thumbnails, clip encodes, display proxies, stills, size estimate |
| `jobs.py` | Persistent encode queue and background scans |
| `library.py` | Scan files, `.originals` clean/revert (shared by CLI and UI) |
| `ffrun.py` | ffmpeg runner: progress parsing, cancel, hang detection, retries |
| `paths.py` | Portable paths (source or packaged executable), bundled `bin/` tools |
| `build.py`, `handbroken.spec` | PyInstaller packaging |
| `run.py` | CLI entry point |
| `check_env.py` | Dependency and encoder availability checker |
| `one_off.py` | Utility scripts (e.g. strip `_ORIG_` prefix from legacy files) |
