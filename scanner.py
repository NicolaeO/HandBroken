"""
VideoScanner — probes a folder recursively and produces a JSON scan report.

Each record contains codec, bitrate, resolution, HDR flag, audio/subtitle tracks,
and a recommended action (transcode / skip).
"""

import json
import logging
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

import ffrun

logger = logging.getLogger(__name__)

FFPROBE = "ffprobe"
FFMPEG  = "ffmpeg"


VIDEO_EXTENSIONS = {
    '.mkv', '.mp4', '.avi', '.m4v', '.mov', '.webm', '.flv', '.ts', '.vob', '.ogv', '.ogg', '.rrc', '.gifv',
    '.mng', '.qt', '.wmv', '.yuv', '.rm', '.asf', '.amv', '.m4p', '.mpg', '.mp2', '.mpeg', '.mpe', '.mpv',
    '.svi', '.3gp', '.3g2', '.mxf', '.roq', '.nsv', '.f4v', '.f4p', '.f4a', '.f4b', '.mod', '.m2ts'
}


# Thresholds for re-encoding already-x265 files.
# Calibrated to x265 expectations (not x264 — those numbers are far too high).
_SIZE_LIMIT_GB      = {"4k": 10.0, "1080p": 6.0, "720p": 3.0, "sd": 1.5}
_BITRATE_LIMIT_KBPS = {"4k": 12_000, "1080p": 3_500, "720p": 2_000, "sd": 1_200}


# ── helpers ──────────────────────────────────────────────────────────────────

def _resolution_tier(width: int, height: int) -> str:
    if height >= 2160 or width >= 3840:
        return "4k"
    if height >= 1080 or width >= 1920:
        return "1080p"
    if height >= 720 or width >= 1280:
        return "720p"
    return "sd"


def _is_hdr(stream: dict) -> bool:
    transfer = stream.get("color_transfer", "")
    primaries = stream.get("color_primaries", "")
    return transfer in ("smpte2084", "arib-std-b67") or primaries == "bt2020"


def _bit_depth(pix_fmt: str) -> int:
    return 10 if any(x in pix_fmt for x in ("10le", "10be", "p010", "yuv420p10")) else 8


def _fps(r_frame_rate: str) -> float:
    try:
        num, den = r_frame_rate.split("/")
        return round(int(num) / int(den), 3) if int(den) else 0
    except Exception:
        return 0


def _parse_video(s: dict) -> dict:
    width = s.get("width", 0)
    height = s.get("height", 0)
    pix_fmt = s.get("pix_fmt", "")
    return {
        "codec": s.get("codec_name", "unknown"),
        "profile": s.get("profile", ""),
        "width": width,
        "height": height,
        "resolution_tier": _resolution_tier(width, height),
        "fps": _fps(s.get("r_frame_rate", "0/1")),
        "bit_depth": _bit_depth(pix_fmt),
        "pix_fmt": pix_fmt,
        "hdr": _is_hdr(s),
        "color_transfer": s.get("color_transfer", ""),
        "color_primaries": s.get("color_primaries", ""),
        "color_space": s.get("color_space", ""),
        "color_range": s.get("color_range", ""),
        "bitrate_kbps": int(s.get("bit_rate", 0)) // 1000,
    }


def _parse_audio(s: dict, idx: int) -> dict:
    return {
        "stream_index": idx,
        "codec": s.get("codec_name", "unknown"),
        "profile": s.get("profile", ""),
        "channels": s.get("channels", 2),
        "channel_layout": s.get("channel_layout", ""),
        "sample_rate": s.get("sample_rate", ""),
        "bitrate_kbps": int(s.get("bit_rate", 0)) // 1000,
        "lang": s.get("tags", {}).get("language", "und"),
        "title": s.get("tags", {}).get("title", ""),
    }


def _parse_subtitle(s: dict, idx: int) -> dict:
    return {
        "stream_index": idx,
        "codec": s.get("codec_name", "unknown"),
        "lang": s.get("tags", {}).get("language", "und"),
        "title": s.get("tags", {}).get("title", ""),
    }


def _estimate_saving(size_gb: float, codec: str, action: str) -> float:
    if action == "skip":
        return 0.0
    # HEVC/AV1 re-encode: ~25% savings; x264/other → AV1: ~45% savings
    factor = 0.25 if codec in ("hevc", "h265", "av1") else 0.45
    return round(size_gb * factor, 2)


# ── main class ────────────────────────────────────────────────────────────────

class VideoScanner:
    """Scan a folder and produce a list of per-file metadata dicts."""

    def __init__(self, ffprobe_path: str = FFPROBE, ffmpeg_path: str = FFMPEG):
        self.ffprobe_path = ffprobe_path
        self.ffmpeg_path  = ffmpeg_path
        self.results: list[dict] = []

    # ── public ──────────────────────────────────────────────────────────────

    def scan_folder(self, folder: str | Path, on_file=None) -> list[dict]:
        """Scan one folder (recursively) or one file. See scan_paths()."""
        return self.scan_paths([folder], on_file)

    @staticmethod
    def find_videos(paths: list[str | Path]) -> list[Path]:
        """
        Video files under any mix of files and folders (folders recursively),
        de-duplicated, in a stable order. Skips our temp files and .originals.
        """
        def wanted(f: Path) -> bool:
            return (f.suffix.lower() in VIDEO_EXTENSIONS
                    and not f.name.startswith("_TEMP_")
                    and ".originals" not in f.parts)

        found: dict[str, Path] = {}
        missing = []
        for p in map(Path, paths):
            if p.is_dir():
                for f in sorted(p.rglob("*")):
                    if f.is_file() and wanted(f):
                        found.setdefault(os.path.normcase(str(f.resolve())), f)
            elif p.is_file():
                if wanted(p):
                    found.setdefault(os.path.normcase(str(p.resolve())), p)
            else:
                missing.append(p)
        if missing and len(missing) == len(paths):
            raise FileNotFoundError(f"Not found: {', '.join(map(str, missing))}")
        for p in missing:
            logger.warning(f"Skipping missing path: {p}")
        return list(found.values())

    def scan_paths(self, paths: list[str | Path], on_file=None) -> list[dict]:
        """
        Scan any mix of video files and folders.
        on_file(i, total, path) is called before each file is probed (for progress UIs).
        """
        video_files = self.find_videos(paths)
        where = str(paths[0]) if len(paths) == 1 else f"{len(paths)} dropped items"
        logger.info(f"Found {len(video_files)} video file(s) in {where}")
        self.results = []

        for i, path in enumerate(video_files, 1):
            logger.info(f"  [{i}/{len(video_files)}] {path.name}")
            if on_file:
                on_file(i, len(video_files), path)
            info = self.scan_file(path)
            if info:
                self.results.append(info)

        self._log_summary()
        return self.results

    def save_json(self, output_path: str | Path) -> None:
        output_path = Path(output_path)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(self.results, f, indent=2, ensure_ascii=False)
        logger.info(f"Saved scan results → {output_path}")

    @staticmethod
    def load_json(path: str | Path) -> list[dict]:
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def scan_file(self, path: Path) -> dict | None:
        """Probe a single file and return its scan record (None if unreadable)."""
        probe = self._probe(path)
        if not probe:
            return None

        streams = probe.get("streams", [])
        fmt = probe.get("format", {})

        video_streams = [s for s in streams if s.get("codec_type") == "video"]
        audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
        subtitle_streams = [s for s in streams if s.get("codec_type") == "subtitle"]

        if not video_streams:
            logger.warning(f"    No video stream — skipping")
            return None

        video = _parse_video(video_streams[0])

        # Derive video bitrate from container total when stream-level is missing
        if video["bitrate_kbps"] == 0:
            total_kbps = int(fmt.get("bit_rate", 0)) // 1000
            audio_kbps = sum(int(a.get("bit_rate", 0)) // 1000 for a in audio_streams)
            video["bitrate_kbps"] = max(0, total_kbps - audio_kbps)

        size_gb = path.stat().st_size / (1024 ** 3)
        duration_min = float(fmt.get("duration", 0)) / 60
        action = self._decide_action(video, size_gb)
        saving = _estimate_saving(size_gb, video["codec"], action)

        tier = video["resolution_tier"]
        reason = self._action_reason(video, size_gb, action)

        # Detect black bars — only for files we'll transcode (saves time on skips)
        crop = None
        if action == "transcode":
            duration_sec = float(fmt.get("duration", 0))
            crop = self._detect_crop(path, duration_sec, video["width"], video["height"])

        logger.info(f"    {video['codec'].upper()} {video['width']}x{video['height']} "
                    f"{video['bitrate_kbps']} kbps  {size_gb:.2f} GB  → {action.upper()} ({reason})"
                    + (f"  crop={crop}" if crop else ""))

        return {
            "path": str(path),
            "size_gb": round(size_gb, 3),
            "duration_min": round(duration_min, 1),
            "action": action,
            "action_reason": reason,
            "estimated_saving_gb": saving,
            "video": video,
            "crop": crop,                  # "W:H:X:Y" or None
            "audio_tracks": [_parse_audio(s, i) for i, s in enumerate(audio_streams)],
            "subtitle_tracks": [_parse_subtitle(s, i) for i, s in enumerate(subtitle_streams)],
        }

    # ── private ─────────────────────────────────────────────────────────────

    def _detect_crop(self, path: Path, duration_sec: float,
                     src_w: int, src_h: int) -> str | None:
        """
        Run cropdetect on a 2-minute sample starting at 25% into the file.
        Returns 'W:H:X:Y' if black bars are found, None otherwise.
        """
        if duration_sec < 10:
            return None

        start   = int(duration_sec * 0.25)
        sample  = min(120, int(duration_sec * 0.5))

        cmd = [
            self.ffmpeg_path,
            "-ss", str(start), "-i", str(path),
            "-t", str(sample),
            # limit < 1 is a fraction of the pixel range, so it scales with bit depth.
            # (An absolute limit=24 only works for 8-bit: 10-bit black is 64, so
            # letterboxing on 10-bit/HDR sources was never detected.) 0.094 ≈ 24/255.
            "-vf", "cropdetect=limit=0.094:round=2:skip=2:reset=0",
            "-f", "null", "-",
        ]
        try:
            r = ffrun.run_simple(cmd, timeout=180)
            # cropdetect writes to stderr; extract all crop=W:H:X:Y values
            crops = re.findall(r"crop=(\d+:\d+:\d+:\d+)", r.stderr)
            if not crops:
                return None
            # Take the most common stable crop value
            best, _ = Counter(crops).most_common(1)[0]
            w, h, x, y = (int(v) for v in best.split(":"))
            # Only report if it actually removes something
            if w == src_w and h == src_h:
                return None
            return best
        except Exception as e:
            logger.debug(f"    cropdetect failed: {e}")
            return None

    def _decide_action(self, video: dict, size_gb: float) -> str:
        codec = video["codec"]
        tier = video["resolution_tier"]
        bitrate = video["bitrate_kbps"]

        if codec in ("hevc", "h265", "av1"):
            over_size    = size_gb > _SIZE_LIMIT_GB[tier]
            over_bitrate = bitrate > 0 and bitrate > _BITRATE_LIMIT_KBPS[tier]
            return "transcode" if (over_size or over_bitrate) else "skip"

        return "transcode"

    def _action_reason(self, video: dict, size_gb: float, action: str) -> str:
        codec = video["codec"]
        tier = video["resolution_tier"]
        bitrate = video["bitrate_kbps"]

        if action == "skip":
            return f"already {codec}, within limits"
        if codec not in ("hevc", "h265", "av1"):
            return f"{codec} → av1"
        if size_gb > _SIZE_LIMIT_GB[tier]:
            return f"{codec} but {size_gb:.1f} GB > {_SIZE_LIMIT_GB[tier]} GB limit"
        if bitrate > 0 and bitrate > _BITRATE_LIMIT_KBPS[tier]:
            return f"{codec} but {bitrate} kbps > {_BITRATE_LIMIT_KBPS[tier]} kbps limit"
        return f"{codec} → av1 re-encode"

    def _probe(self, path: Path) -> dict | None:
        cmd = [
            self.ffprobe_path, "-v", "quiet",
            "-print_format", "json",
            "-show_format", "-show_streams",
            str(path),
        ]
        try:
            r = ffrun.run_simple(cmd, timeout=60)
            if r.returncode != 0:
                logger.error(f"    ffprobe error: {r.stderr.strip()}")
                return None
            return json.loads(r.stdout)
        except subprocess.TimeoutExpired:
            logger.error(f"    ffprobe timeout for {path.name}")
            return None
        except Exception as e:
            logger.error(f"    ffprobe exception: {e}")
            return None

    def _log_summary(self) -> None:
        to_transcode = [r for r in self.results if r["action"] == "transcode"]
        total_saving = sum(r["estimated_saving_gb"] for r in to_transcode)
        total_size = sum(r["size_gb"] for r in self.results)
        logger.info("─" * 60)
        logger.info(f"Total files : {len(self.results)}  ({total_size:.1f} GB)")
        logger.info(f"To transcode: {len(to_transcode)}")
        logger.info(f"To skip     : {len(self.results) - len(to_transcode)}")
        logger.info(f"Est. savings: ~{total_saving:.1f} GB")
        logger.info("─" * 60)

