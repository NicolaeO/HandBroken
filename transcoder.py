"""
Transcoder — runs ffmpeg on a single file using settings from SettingsOptimizer.

Success flow:
  1. Encode source → _TEMP_<stem>.mkv in the same folder
  2. Move original → <same_folder>/.originals/<original_filename>
  3. Rename temp → <stem>.mkv

Size guard: if output is > 110% of input size (edge case: already well-optimised
SD content), the temp file is deleted and the original is left untouched.
"""

import logging
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import encoders
import ffrun

logger = logging.getLogger(__name__)

FFMPEG       = "ffmpeg"
MKVPROPEDIT  = "mkvpropedit"

# If output exceeds input by this factor, abort replacement (keep original)
_MAX_SIZE_RATIO = 1.10

# Sanity check: if temp file exceeds this size after _SANITY_CHECK_AFTER seconds,
# abort — encoder is likely running near-lossless due to bad QP settings.
# Set relative to source size: abort if temp > source * this factor mid-encode.
_SANITY_CHECK_AFTER_SEC = 120    # start checking after 2 minutes
_SANITY_MAX_RATIO       = 2.0    # abort if temp is already 2x the source size


def output_path(src: Path) -> Path:
    """Final location of the encoded file for a given source."""
    return src.parent / (src.stem + ".mkv")


def already_encoded(src: Path) -> bool:
    """
    True if a previous run already encoded this file:
      - original parked in .originals/, or
      - source is gone but its .mkv output sits in its place (originals already cleaned).
    """
    if (src.parent / ".originals" / src.name).exists():
        return True
    out = output_path(src)
    return out != src and not src.exists() and out.exists()


def setparams_filter(vs: dict) -> str:
    """
    setparams marks decoded frames with explicit colour info before encoding.
    This writes colour data into the AV1 bitstream (sequence header OBU),
    not just the container — hardware decoders (AMD, Intel) read the bitstream,
    not the container tags, so without this they default to unspecified and
    render colours wrong (blue/dark tint).

    Range is only set when the source explicitly declares it (or HDR, which is
    always limited). Forcing "tv" on an untagged source triggers a range
    conversion that crushes blacks and makes the output darker.
    """
    f = (
        f"setparams=colorspace={vs['colorspace']}"
        f":color_primaries={vs['color_primaries']}"
        f":color_trc={vs['color_trc']}"
    )
    if vs.get("color_range"):
        f += f":range={'limited' if vs['color_range'] == 'tv' else vs['color_range']}"
    return f


def color_flags(vs: dict) -> list[str]:
    """Container/encoder colour tags — without these players may render colours wrong."""
    flags = [
        "-color_primaries", vs["color_primaries"],
        "-color_trc",       vs["color_trc"],
        "-colorspace",      vs["colorspace"],
    ]
    if vs.get("color_range"):
        flags += ["-color_range", vs["color_range"]]
    return flags


@dataclass
class TranscodeResult:
    """
    status: done | skipped | kept_original | failed | cancelled
      done           encoded and replaced the original
      skipped        already encoded by a previous run
      kept_original  encode was larger than the source → discarded (not an error)
    """
    status: str
    message: str = ""
    in_bytes: int = 0
    out_bytes: int = 0
    elapsed_sec: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status in ("done", "skipped", "kept_original")


class Transcoder:
    def __init__(self, ffmpeg_path: str = FFMPEG, mkvpropedit_path: str = MKVPROPEDIT):
        self.ffmpeg_path       = ffmpeg_path
        self.mkvpropedit_path  = mkvpropedit_path

    # ── public ────────────────────────────────────────────────────────────────

    def transcode(self, settings: dict, keep_larger: bool = False,
                  on_progress: Callable[[dict], None] | None = None,
                  cancel: threading.Event | None = None) -> TranscodeResult:
        """
        Encode one file.

        keep_larger : skip the size guard and always replace the original
        on_progress : callback with ffmpeg progress dicts (see ffrun.run)
        cancel      : set to stop the encode; temp file is removed, original untouched
        """
        src = Path(settings["path"])

        # Resume: original already parked in .originals → this file was done in a previous run
        if already_encoded(src):
            logger.info("  Already encoded (original in .originals/) — skipping")
            return TranscodeResult("skipped", "already encoded in a previous run")

        if not src.exists():
            logger.error(f"  Source not found: {src}")
            return TranscodeResult("failed", "source file not found")

        temp_out  = src.parent / f"_TEMP_{src.stem}.mkv"
        orig_dir  = src.parent / ".originals"
        orig_out  = orig_dir / src.name
        final     = output_path(src)

        # Name clash: e.g. Movie.avi when Movie.mkv already exists next to it —
        # encoding would end with nowhere to put the result. Check before wasting an encode.
        if final != src and final.exists():
            msg = f"{final.name} already exists in this folder — rename one of the files"
            logger.error(f"  Output name clash: {msg}")
            return TranscodeResult("failed", f"name clash: {msg}")

        # Guard: if a previous failed run left a temp file, remove it
        if temp_out.exists():
            logger.warning(f"  Removing stale temp file: {temp_out.name}")
            temp_out.unlink()

        cmd = self._build_command(src, temp_out, settings)
        self._log_plan(settings, src)
        logger.debug("  " + subprocess.list2cmdline(cmd))

        in_bytes = src.stat().st_size
        start = time.time()

        def _watchdog() -> str | None:
            # Encoder running near-lossless (bad quality settings) → temp balloons
            if time.time() - start < _SANITY_CHECK_AFTER_SEC:
                return None
            try:
                temp_bytes = temp_out.stat().st_size
            except FileNotFoundError:
                return None
            if temp_bytes > in_bytes * _SANITY_MAX_RATIO:
                return (f"temp is {temp_bytes / 1024**3:.1f} GB vs source "
                        f"{in_bytes / 1024**3:.1f} GB — quality setting likely too high")
            return None

        try:
            res = ffrun.run_retry(cmd, duration=settings.get("duration_sec") or None,
                            on_progress=on_progress, cancel=cancel, watchdog=_watchdog,
                                  stall_timeout=180)
        except Exception as e:
            logger.error(f"  ffmpeg exception: {e}")
            self._cleanup(temp_out)
            return TranscodeResult("failed", f"ffmpeg could not start: {e}", in_bytes)

        elapsed = time.time() - start
        logger.info(f"  Encode time: {int(elapsed // 60)}m {int(elapsed % 60)}s")

        if res.cancelled:
            logger.warning("  Cancelled — original untouched")
            self._cleanup(temp_out)
            return TranscodeResult("cancelled", "cancelled by user", in_bytes, 0, elapsed)

        if res.aborted_reason:
            logger.error(f"  SANITY CHECK FAILED: {res.aborted_reason}")
            self._cleanup(temp_out)
            return TranscodeResult("failed", res.aborted_reason, in_bytes, 0, elapsed)

        if res.output and res.output != str(temp_out):
            # a retry wrote to a different temp name; earlier attempt files may be locked
            self._cleanup(temp_out)
            temp_out = Path(res.output)

        if not res.ok:
            err = res.error_text()
            logger.error(f"  ffmpeg failed (exit {res.returncode}):\n    " + err.replace("\n", "\n    "))
            self._cleanup(temp_out)
            return TranscodeResult("failed", err.splitlines()[-1] if err else f"ffmpeg exit {res.returncode}",
                                   in_bytes, 0, elapsed)

        # Size guard
        out_bytes = temp_out.stat().st_size
        ratio = out_bytes / in_bytes if in_bytes else 1

        if ratio > _MAX_SIZE_RATIO:
            if keep_larger:
                logger.warning(
                    f"  Output is {ratio:.0%} of input size — larger than source, "
                    f"keeping anyway (--keep-larger)"
                )
            else:
                logger.warning(
                    f"  Output is {ratio:.0%} of input size — output larger than source, "
                    f"keeping original and discarding encode"
                )
                self._cleanup(temp_out)
                return TranscodeResult("kept_original",
                                       f"encode was {ratio:.0%} of the source — original kept",
                                       in_bytes, out_bytes, elapsed)

        # Replace original
        try:
            orig_dir.mkdir(exist_ok=True)
            src.rename(orig_out)
            temp_out.rename(final)
            in_gb = in_bytes / 1024 ** 3
            out_gb = out_bytes / 1024 ** 3
            logger.info(f"  {in_gb:.2f} GB → {out_gb:.2f} GB ({ratio:.0%})  saved {in_gb - out_gb:.2f} GB")
            logger.info(f"  Original → .originals/{src.name}")
        except Exception as e:
            logger.error(f"  Error replacing file: {e}")
            self._cleanup(temp_out)
            return TranscodeResult("failed", f"could not replace file: {e}", in_bytes, out_bytes, elapsed)

        try:
            self._clean_metadata(final)
        except Exception as e:
            logger.error(f"  Error cleaning metadata: {e}")

        return TranscodeResult("done", f"{ratio:.0%} of original", in_bytes, out_bytes, elapsed)

    # ── command builder ───────────────────────────────────────────────────────

    def _build_command(self, src: Path, out: Path, settings: dict) -> list[str]:
        vs = settings["video"]
        audio_tracks = settings["audio"]
        subtitle_tracks = settings["subtitles"]

        encoder = vs["encoder_profile"]
        cmd = [self.ffmpeg_path, *encoders.input_flags(encoder), "-i", str(src)]

        # ── stream mapping ───────────────────────────────────────────────────
        cmd += ["-map", "0:v:0"]                    # first video stream only
        for t in audio_tracks:
            cmd += ["-map", f"0:a:{t['stream_index']}"]
        for t in subtitle_tracks:                    # map only non-dropped subtitle streams
            if t["codec"] != "drop":
                cmd += ["-map", f"0:s:{t['stream_index']}"]
        cmd += ["-map", "0:t?"]                     # attachments (e.g. MKV fonts)

        # ── video filter chain ────────────────────────────────────────────────
        filters = []

        # Crop black bars if detected during scan (W:H:X:Y)
        if settings.get("crop"):
            filters.append(f"crop={settings['crop']}")

        filters.append(setparams_filter(vs))
        filters += encoders.filter_suffix(encoder, vs["bitdepth"])
        cmd += ["-vf", ",".join(filters)]

        # ── video encoder flags (encoder-specific, from encoders.py) ─────────
        cmd += encoders.build_video_flags(vs["encoder_profile"], vs)
        cmd += color_flags(vs)

        # ── audio ────────────────────────────────────────────────────────────
        cmd += ["-c:a", "copy"]   # default: copy everything
        for out_idx, t in enumerate(audio_tracks):
            if t["action"] == "encode":
                cmd += [
                    f"-c:a:{out_idx}", t["codec"],
                    f"-b:a:{out_idx}", t["bitrate"],
                ]

        # ── subtitles ────────────────────────────────────────────────────────
        # Only non-dropped streams were mapped above, so enumerate those only.
        kept_subs = [t for t in subtitle_tracks if t["codec"] != "drop"]
        cmd += ["-c:s", "copy"]   # default: copy everything
        for out_idx, t in enumerate(kept_subs):
            if t["codec"] not in ("copy", "drop"):
                cmd += [f"-c:s:{out_idx}", t["codec"]]

        # ── output ───────────────────────────────────────────────────────────
        cmd += [
            "-max_muxing_queue_size", "9999",
            "-y",
            str(out),
        ]

        return cmd

    # ── helpers ───────────────────────────────────────────────────────────────

    def _log_plan(self, settings: dict, src: Path) -> None:
        vs = settings["video"]
        logger.info(f"  File   : {src.name}  ({settings['size_gb']:.2f} GB)")
        maxrate_str = f"  maxrate={vs['maxrate_kbps']}k" if vs.get("maxrate_kbps", 0) > 0 else ""
        logger.info(f"  Video  : {vs['codec']} {vs['bitdepth']}bit  {vs['quality_label']}{maxrate_str}")
        if vs.get("encoder_note"):
            logger.info(f"  Note   : {vs['encoder_note']}")
        if settings.get("crop"):
            logger.info(f"  Crop   : {settings['crop']} (black bars removed)")
        for t in settings["audio"]:
            logger.info(f"  Audio [{t['lang']}]: {t['reason']}")
        for t in settings["subtitles"]:
            if t["codec"] != "copy":
                logger.info(f"  Sub   [{t['lang']}]: {t['reason']}")


    def _cleanup(self, path: Path) -> None:
        if path.exists():
            try:
                path.unlink()
                logger.info(f"  Removed temp: {path.name}")
            except Exception as e:
                logger.error(f"  Could not remove temp {path.name}: {e}")

    
    def _clean_metadata(self, file_path: Path) -> bool:
        """Strip title and global tags from the finished MKV using mkvpropedit.

        Returns True on success, False if mkvpropedit is unavailable or fails.
        Non-fatal — the encode is already complete before this runs.
        """
        if not shutil.which(self.mkvpropedit_path):
            logger.warning(
                f"  mkvpropedit not found ('{self.mkvpropedit_path}') — skipping metadata cleanup. "
                f"Install MKVToolNix: https://mkvtoolnix.download/"
            )
            return False

        cmd = [
            self.mkvpropedit_path, str(file_path),
            "--edit", "info",
            "--set", "title=",
            "--tags", "all:",
        ]
        logger.info(f"  Cleaning metadata: {file_path.name}")
        result = ffrun.run_simple(cmd)

        if result.returncode == 0:
            logger.info("  Metadata cleaned OK")
            return True

        logger.error(f"  mkvpropedit failed (exit {result.returncode}): {result.stderr.strip()[-300:]}")
        return False
