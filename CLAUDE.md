# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project does

Batch AV1 transcoder ("HandBroken") for a large media library. Scans folders recursively, decides which files need transcoding, and re-encodes them to AV1 using ffmpeg. Supports AMD AMF (`av1_amf`), NVIDIA NVENC (`av1_nvenc`), Intel Quick Sync (`av1_qsv`), CPU (`libsvtav1`) and Linux VAAPI encoders; `"encoder": "auto"` (default) picks the best working one. Originals are moved to `.originals/` and kept until verified.

## How to run

```bash
# Verify environment
python check_env.py          # or: make check

# Scan a folder (writes results/<name>.json)
python run.py scan "K:/Media/TV Series/Ozark"

# Pick a scan file and encode (or pass --scan results/<name>.json)
python run.py encode

# One-step scan + encode
python run.py run "K:/Media/TV Series/Ozark"

# Quality calibration clips
python run.py preview "K:/Media/Movie.mkv"

# Dry-run
python run.py run "K:/Media/TV Series" --dry-run
```

Logs go to `{action}_{folder}_{YYYY-MM-DD_HH-MM-SS}.log` and stdout simultaneously.

## Web UI / portable app

`python app.py` starts the local UI (stdlib `http.server`, vanilla JS in `web/`, no build step) in a native pywebview window (`--browser` for a tab; falls back to the browser if pywebview/GUI is missing or the page doesn't load in 30 s). `app.py <cli-command>` falls through to `run.py`. One instance per data folder (`state/instance.json`). PyInstaller packaging: `build.py` + `handbroken.spec` → Windows `handbroken.exe` (windowed) + `handbroken-cli.exe` (console); Linux one binary. CI (`.github/workflows/build.yml`) builds on every push; `v*` tags publish a GitHub Release.

Drag and drop: only a native window can see dropped files' disk paths. `desktop.py` registers a pywebview DOM `drop` handler (re-attached on every page load); WebView2/GTK/Qt resolve `pywebviewFullPath` for files and folders, then it calls `Drop.receive(paths)` in `web/app.js` → `POST /api/scan {paths}` → `ScanTask` → `VideoScanner.scan_paths()` (any mix of files/folders, de-duplicated). js_api objects must keep non-API attributes underscore-prefixed (pywebview crawls public attributes; a `window` attribute recursed through `window.native` and hung the page).

```
app.py            entry: app window / browser / server-only, or CLI dispatch
desktop.py        pywebview window, drop handler, native pickers, close confirmation, load watchdog
server.py         JSON API + static/media files (Range support); localhost-only by default,
                  Host-header check, POST needs X-HandBroken: 1, token when bound to LAN
preview_engine.py Compare view: probe (cached), thumbnails, clip encode → near-lossless H.264
                  display proxies for BOTH sides (browsers can't play MKV/HEVC/10-bit), PNG stills,
                  multi-sample size estimate
jobs.py           EncodeQueue (persisted to state/queue.json, worker thread) + ScanTask
library.py        scan JSON listing/naming, .originals report/clean/revert (non-interactive)
ffrun.py          ffmpeg runner: -progress parsing, cancel, stall detection on frozen out_time,
                  run_retry() for av1_amf init crashes/hangs (retries write to <stem>_rN files)
paths.py          APP_DIR (next to exe / source) for config, results, logs, cache, state, bin/
```

Testing the server locally needs the Bash sandbox disabled (socket bind), and avoid ports in Windows'
excluded ranges (`netsh interface ipv4 show excludedportrange protocol=tcp`, e.g. 8702–8801 here).

## Architecture

```
scanner.py    VideoScanner      ffprobe each file → metadata + crop detection → results/<name>.json
optimizer.py  SettingsOptimizer per-file metadata dict → ffmpeg settings dict
transcoder.py Transcoder        ffmpeg settings dict → runs encode → safe file replacement
encoders.py   PROFILES + build_video_flags()  encoder-specific ffmpeg flags
config.py     load()/save()     merges config.json defaults; resolves tool paths (bin/ → PATH)
preview.py    run_preview()     encodes short clips at every quality level for visual comparison
run.py                          CLI entry point (scan / encode / run / preview / clean / revert)
```

### scanner.py — VideoScanner

- Recursively finds video files, skips files prefixed with `_TEMP_`.
- Uses `ffprobe -print_format json -show_format -show_streams` to extract codec, bitrate, resolution, bit depth, HDR flags, audio/subtitle tracks.
- **Skip decision** — HEVC or AV1 files already within size/bitrate limits for their tier:

| Tier  | Size limit | Bitrate limit |
|-------|-----------|---------------|
| 4K    | 10 GB     | 12 Mbps       |
| 1080p | 6 GB      | 3,500 kbps    |
| 720p  | 3 GB      | 2,000 kbps    |
| SD    | 1.5 GB    | 1,200 kbps    |

- Crop detection: `cropdetect` filter on a 2-minute sample starting at 25% in; most common `crop=W:H:X:Y` value wins. Returns `None` if no actual crop needed.

### optimizer.py — SettingsOptimizer

- Reads encoder from `config.json` via `config.load()`; `enc.get_profile()` applies per-encoder quality overrides from config
- 10-bit/HDR → CPU encoder when the chosen GPU encoder failed the 10-bit capability test and `fallback_10bit == "cpu"` (e.g. av1_amf can't do 10-bit with QVBR/preanalysis)
- `get_settings(record, overrides)` — UI per-file overrides: `encoder`, `quality`, `crop: false`
- Uses `quality_transparent` for normal sources (H.264, MPEG-2, etc.) and `quality_efficient` for HEVC/AV1 re-encodes
- `color_range` only set when source explicitly declares it or HDR — avoids full→limited range crush
- maxrate capped at source video bitrate to prevent output growing larger than source

**Audio:** passthrough lossy (AC3, EAC3, AAC, MP3, Opus, Vorbis, DTS core); convert lossless (TrueHD, DTS-MA, FLAC, PCM) → EAC3 (`640k` ≥6ch / `192k` stereo).

**Subtitles:** copy all; `mov_text` → `srt` for MKV compatibility.

### transcoder.py — Transcoder

0. Skips files already encoded by a previous run (`already_encoded()`: original in `.originals/`) and output-name clashes (`Movie.avi` next to an existing `Movie.mkv`).
1. Encodes to `_TEMP_<stem>.mkv` in source folder.
2. Video filter chain: optional `crop=W:H:X:Y`, then `setparams=colorspace=...:color_primaries=...:color_trc=...` (writes color metadata into AV1 bitstream OBU — required for hardware decoders).
3. **Size guard**: if output > 110% of input size → discard temp, keep original (bypass with `--keep-larger`).
4. On success: original moves to `.originals/<original_filename>`, temp renamed to `<stem>.mkv`.

### encoders.py

`PROFILES` dict contains per-encoder quality labels, defaults, and `preview_qualities` list.
`build_video_flags(encoder, vs)` returns the ffmpeg video encoder argument list including maxrate if set.

Key encoder notes:
- **AMD `av1_amf` QVBR**: scale is INVERTED vs CRF — **higher = better quality** (e.g., QVBR 40 transparent, QVBR 33 efficient)
- **NVIDIA `av1_nvenc` CQ**: lower = better (CQ 26 transparent, CQ 33 efficient)
- **CPU `libsvtav1` CRF**: lower = better (CRF 30 transparent, CRF 38 efficient)
- **Linux `av1_vaapi` CQP**: lower = better, 0–255 (experimental defaults 110/140, untested); needs `input_flags()` (`-vaapi_device`) and `filter_suffix()` (`format=nv12|p010,hwupload`)
- `av1_nvenc` 10-bit: `-pix_fmt p010le` (there is no `main10` profile for AV1); p7 + qres multipass + lookahead 32 + spatial AQ
- **Intel `av1_qsv` ICQ** (`-global_quality` alone): lower = better (ICQ 24 transparent, 30 efficient, uncalibrated); no maxrate (it would drop QSV out of ICQ)
- `capabilities()` test-encodes each encoder at 8 and 10-bit with the real flags (sequential: parallel runs hang av1_amf), cached in `state/encoders.json` keyed by ffmpeg path/size/mtime; `resolve("auto")` walks `PRIORITY` (nvidia, amd, intel, vaapi, cpu)
- NVIDIA/Intel paths are untested on real hardware (dev machine is AMD-only); flags are verified to parse

## Configuration

`config.json` — encoder choice and ffmpeg paths:
```json
{"encoder": "amd", "ffmpeg_path": "ffmpeg", "ffprobe_path": "ffprobe",
 "fallback_10bit": "cpu", "quality": {"amd": {"transparent": 40, "efficient": 33}}, "keep_larger": false}
```

Quality defaults and preview ranges live in `encoders.py` → `PROFILES`.

## Dependencies

- **ffmpeg / ffprobe** in PATH — gyan.dev full build includes AMF and libsvtav1
- Python 3.10+ (uses `str | None` union type syntax)
- No pip packages required
