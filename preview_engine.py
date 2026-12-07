"""
preview_engine.py — interactive before/after preview for the UI.

For a source file it can:
  • probe it (same record the scanner produces, cached)
  • extract a strip of timeline thumbnails
  • encode a short clip at any timestamp with the current / overridden settings
    and produce two browser-playable "display proxies" (source + AV1) so they can
    be compared side by side in any browser
  • grab lossless still frames from both for pixel-peeping
  • estimate the final output size by encoding several short samples

Display proxies: browsers can't play MKV / HEVC / MPEG-2 / 10-bit H.264, so BOTH
sides are re-encoded to near-lossless 8-bit H.264 MP4 (CRF 8). That second step is
visually transparent, so the AV1 artifacts are preserved exactly — and since both
sides go through the identical step, the comparison is fair. HDR sources are
tone-mapped (same chain on both sides) when ffmpeg has zscale.
"""

import hashlib
import json
import logging
import math
import shutil
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import config as cfg
import encoders as enc
import ffrun
import paths
from optimizer import SettingsOptimizer
from scanner import VideoScanner
from transcoder import color_flags, setparams_filter

logger = logging.getLogger(__name__)

PREVIEW_CACHE = paths.CACHE_DIR / "preview"
THUMB_COUNT = 48
THUMB_WIDTH = 240
MAX_CLIPS_PER_FILE = 12
PROXY_CRF = "8"

# Typical bitrates (kbps) for audio streams that don't declare one (common in MKV)
_AUDIO_GUESS = {"truehd": 0, "flac": 0, "dts": 1509, "eac3": 640, "ac3": 448,
                "aac": 160, "opus": 128, "mp3": 192, "vorbis": 160}


class PreviewEngine:
    def __init__(self) -> None:
        self._records: dict[str, dict] = {}
        self._lock = threading.Lock()          # one clip encode at a time
        self._est_gen = 0                       # newer estimate requests cancel older ones
        self._zscale: bool | None = None

    # ── helpers ───────────────────────────────────────────────────────────────

    @property
    def conf(self) -> dict:
        return cfg.load()

    @staticmethod
    def file_key(path: str) -> str:
        st = Path(path).stat()
        raw = f"{Path(path).resolve()}|{st.st_size}|{int(st.st_mtime)}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def _dir(self, path: str) -> Path:
        d = PREVIEW_CACHE / self.file_key(path)
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def media_url(p: Path) -> str:
        rel = p.resolve().relative_to(paths.CACHE_DIR.resolve())
        return "/media/" + rel.as_posix() + f"?v={int(p.stat().st_mtime)}"

    def has_zscale(self) -> bool:
        if self._zscale is None:
            r = ffrun.run_simple([self.conf["ffmpeg_path"], "-hide_banner", "-filters"], timeout=20)
            self._zscale = " zscale " in r.stdout
        return self._zscale

    def _display_chain(self, record: dict) -> list[str]:
        """Filters that turn decoded frames into a browser-friendly 8-bit SDR picture."""
        if record["video"].get("hdr") and self.has_zscale():
            return ["zscale=t=linear:npl=100", "format=gbrpf32le", "zscale=p=bt709",
                    "tonemap=tonemap=hable:desat=0", "zscale=t=bt709:m=bt709:r=tv",
                    "format=yuv420p"]
        return ["format=yuv420p"]

    def _proxy_color_flags(self, record: dict, vs: dict) -> list[str]:
        if record["video"].get("hdr"):
            return ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
        return color_flags({**vs, "color_range": vs.get("color_range") or "tv"})

    # ── probe ─────────────────────────────────────────────────────────────────

    def record(self, path: str, scan_record: dict | None = None) -> dict:
        """Scanner record for a file (from a scan if given, else probed + cached on disk)."""
        key = self.file_key(path)
        if key in self._records:
            return self._records[key]
        cache = self._dir(path) / "probe.json"
        if scan_record:
            rec = scan_record
        elif cache.exists():
            rec = json.loads(cache.read_text(encoding="utf-8"))
        else:
            conf = self.conf
            scanner = VideoScanner(ffprobe_path=conf["ffprobe_path"], ffmpeg_path=conf["ffmpeg_path"])
            rec = scanner.scan_file(Path(path))
            if rec is None:
                raise ValueError(f"Could not read video stream from {path}")
            if rec["crop"] is None and rec["action"] == "skip":
                # scanner only crop-detects files it would transcode; preview wants it anyway
                v = rec["video"]
                rec["crop"] = scanner._detect_crop(Path(path), rec["duration_min"] * 60, v["width"], v["height"])
        rec = dict(rec)
        rec["action"] = "transcode"   # preview anything, even files the scan would skip
        cache.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        self._records[key] = rec
        return rec

    def settings(self, path: str, overrides: dict | None = None, check: bool = True) -> dict:
        s = SettingsOptimizer(conf=self.conf).get_settings(self.record(path), overrides)
        name = s["video"]["encoder_profile"]
        if check and not enc.capabilities(self.conf["ffmpeg_path"]).get(name, {}).get("ok", True):
            prof = enc.PROFILES[name]
            raise ValueError(f"{prof['name']} isn't available on this machine. Needs: {prof['requirements']}. "
                             f"If you've just installed it, use Settings → Check encoders again.")
        return s

    # ── open: probe + thumbnails ──────────────────────────────────────────────

    def open(self, path: str, scan_record: dict | None = None) -> dict:
        rec = self.record(path, scan_record)
        thumbs = self.thumbnails(path)
        return {"record": rec, "settings": self.settings(path, check=False), "thumbs": thumbs,
                "duration": rec["duration_min"] * 60, "file_key": self.file_key(path)}

    def thumbnails(self, path: str, count: int = THUMB_COUNT) -> list[dict]:
        rec = self.record(path)
        duration = rec["duration_min"] * 60
        tdir = self._dir(path) / "thumbs"
        tdir.mkdir(exist_ok=True)
        ffmpeg = self.conf["ffmpeg_path"]
        chain = ",".join(self._display_chain(rec)[:-1] + [f"scale={THUMB_WIDTH}:-2", "format=yuvj420p"])

        times = [duration * (i + 0.5) / count for i in range(count)] if duration > 0 else [0]

        def _one(i_t):
            i, t = i_t
            out = tdir / f"{i:03d}.jpg"
            # Fast path decodes keyframes only; near the end of a file there may be
            # no keyframe after t, so retry with a normal (slower) decode.
            for fast in (True, False):
                if out.exists():
                    break
                ffrun.run_simple([ffmpeg, "-hide_banner", "-loglevel", "error",
                                  *(["-skip_frame", "nokey"] if fast else []),
                                  "-ss", f"{t:.2f}", "-i", path,
                                  "-frames:v", "1", "-vf", chain, "-q:v", "5", "-y", str(out)],
                                 timeout=60)
            return {"t": t, "url": self.media_url(out)} if out.exists() else None

        with ThreadPoolExecutor(max_workers=8) as pool:
            res = list(pool.map(_one, enumerate(times)))
        return [r for r in res if r]

    # ── clip: encode + proxies ────────────────────────────────────────────────

    def clip(self, path: str, start: float, duration: float, overrides: dict | None = None) -> dict:
        rec = self.record(path)
        total = rec["duration_min"] * 60
        duration = max(1.0, min(float(duration), 30.0))
        start = max(0.0, min(float(start), max(0.0, total - duration)))
        settings = self.settings(path, overrides)
        vs = settings["video"]

        sig = json.dumps({"s": round(start, 2), "d": duration, "vs": vs, "crop": settings["crop"]},
                         sort_keys=True)
        clip_id = self.file_key(path) + "-" + hashlib.sha1(sig.encode()).hexdigest()[:12]
        cdir = self._dir(path) / "clips" / clip_id.split("-")[1]
        meta_f = cdir / "meta.json"
        if meta_f.exists():
            meta = json.loads(meta_f.read_text(encoding="utf-8"))
            meta.update(self._clip_urls(cdir))
            return meta

        with self._lock:
            cdir.mkdir(parents=True, exist_ok=True)
            meta = self._make_clip(path, rec, settings, start, duration, cdir)
            meta["clip_id"] = clip_id
            meta_f.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            self._prune(cdir.parent)
        meta.update(self._clip_urls(cdir))
        return meta

    def _clip_urls(self, cdir: Path) -> dict:
        return {"src_url": self.media_url(cdir / "src.mp4"), "av1_url": self.media_url(cdir / "av1.mp4")}

    def _out_dims(self, rec: dict, settings: dict) -> tuple[int, int]:
        if settings.get("crop"):
            w, h, _, _ = (int(x) for x in settings["crop"].split(":"))
            return w, h
        return rec["video"]["width"], rec["video"]["height"]

    def _encode_av1(self, path: str, settings: dict, start: float, duration: float, out: Path,
                    cancel: threading.Event | None = None) -> ffrun.FFResult:
        vs = settings["video"]
        encoder = vs["encoder_profile"]
        filters = ([f"crop={settings['crop']}"] if settings.get("crop") else []) + [setparams_filter(vs)]
        filters += enc.filter_suffix(encoder, vs["bitdepth"])
        cmd = [self.conf["ffmpeg_path"], *enc.input_flags(encoder),
               "-ss", f"{start:.3f}", "-i", path, "-t", f"{duration:.3f}",
               "-map", "0:v:0", "-an", "-sn", "-dn",
               "-vf", ",".join(filters),
               *enc.build_video_flags(encoder, vs), *color_flags(vs),
               "-y", str(out)]
        # GPU encoders emit their first frame in well under a second; a wedged
        # av1_amf session should be retried fast. CPU (SVT-AV1) needs lookahead.
        stall = 45 if encoder == "cpu" else 10
        return ffrun.run_retry(cmd, duration=duration, cancel=cancel, stall_timeout=stall)

    def _make_clip(self, path: str, rec: dict, settings: dict, start: float, duration: float,
                   cdir: Path) -> dict:
        ffmpeg = self.conf["ffmpeg_path"]
        vs = settings["video"]
        w, h = self._out_dims(rec, settings)
        display = self._display_chain(rec)
        proxy_flags = ["-c:v", "libx264", "-preset", "veryfast", "-crf", PROXY_CRF,
                       "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                       *self._proxy_color_flags(rec, vs)]

        t0 = time.time()
        res = self._encode_av1(path, settings, start, duration, cdir / "av1.mkv")
        encode_sec = time.time() - t0
        if not res.ok:
            raise RuntimeError("AV1 encode failed: " + (res.error_text(3) or f"exit {res.returncode}"))
        av1 = Path(res.output)

        # Source proxy — same crop as the encode so both sides line up
        src_filters = ([f"crop={settings['crop']}"] if settings.get("crop") else []) + display
        r1 = ffrun.run([ffmpeg, "-ss", f"{start:.3f}", "-i", path, "-t", f"{duration:.3f}",
                        "-map", "0:v:0", "-an", "-sn", "-vf", ",".join(src_filters),
                        *proxy_flags, "-y", str(cdir / "src.mp4")], duration=duration)
        # AV1 proxy — crop to the expected size (AMD RDNA3 pads 1080 → 1082)
        r2 = ffrun.run([ffmpeg, "-i", str(av1), "-map", "0:v:0", "-an",
                        "-vf", ",".join([f"crop={w}:{h}:0:0"] + display),
                        *proxy_flags, "-y", str(cdir / "av1.mp4")], duration=duration)
        if not (r1.ok and r2.ok):
            raise RuntimeError("Proxy encode failed: " + (r1.error_text(2) or r2.error_text(2)))

        av1_bytes = av1.stat().st_size
        src_kbps = self._source_kbps(path, start, duration)
        frames = duration * (rec["video"].get("fps") or 24)
        return {
            "start": start, "duration": duration, "width": w, "height": h,
            "av1_kbps": round(av1_bytes * 8 / duration / 1000),
            "src_kbps": src_kbps,
            "encode_sec": round(encode_sec, 2),
            "encode_fps": round(frames / encode_sec, 1) if encode_sec > 0 else None,
            "encoder": vs["encoder_profile"], "quality": vs["quality"],
            "quality_label": vs["quality_label"], "crop": settings.get("crop"),
            "av1_file": av1.name, "attempts": res.attempts,
        }

    def _source_kbps(self, path: str, start: float, duration: float) -> int | None:
        """Actual source video bitrate in this segment (sum of packet sizes)."""
        r = ffrun.run_simple([self.conf["ffprobe_path"], "-v", "error", "-select_streams", "v:0",
                              "-read_intervals", f"{start:.2f}%+{duration:.2f}",
                              "-show_entries", "packet=size", "-of", "csv=p=0", path], timeout=60)
        try:
            total = sum(int(x) for x in r.stdout.split() if x.strip().isdigit())
        except ValueError:
            return None
        return round(total * 8 / duration / 1000) if total else None

    def _prune(self, clips_dir: Path) -> None:
        dirs = sorted((d for d in clips_dir.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime)
        for d in dirs[:-MAX_CLIPS_PER_FILE]:
            shutil.rmtree(d, ignore_errors=True)

    # ── stills ────────────────────────────────────────────────────────────────

    def still(self, path: str, clip_id: str, t: float) -> dict:
        """Lossless PNG of the same frame from source and AV1 (t = seconds into the clip)."""
        cdir = self._dir(path) / "clips" / clip_id.split("-")[-1]
        meta = json.loads((cdir / "meta.json").read_text(encoding="utf-8"))
        rec = self.record(path)
        t = max(0.0, min(float(t), meta["duration"] - 0.05))
        ffmpeg = self.conf["ffmpeg_path"]
        display = ",".join(self._display_chain(rec)[:-1] + ["format=rgb24"])
        w, h = meta["width"], meta["height"]
        tag = f"{t:.3f}".replace(".", "_")
        src_png, av1_png = cdir / f"still_src_{tag}.png", cdir / f"still_av1_{tag}.png"
        crop = f"crop={meta['crop']}," if meta.get("crop") else ""
        if not src_png.exists():
            # Seek the original to clip start + t (accurate seek: decode from keyframe)
            ffrun.run_simple([ffmpeg, "-hide_banner", "-loglevel", "error",
                              "-ss", f"{meta['start'] + t:.3f}", "-i", path, "-frames:v", "1",
                              "-vf", crop + display, "-y", str(src_png)], timeout=120)
        if not av1_png.exists():
            ffrun.run_simple([ffmpeg, "-hide_banner", "-loglevel", "error",
                              "-ss", f"{t:.3f}", "-i", str(cdir / meta.get("av1_file", "av1.mkv")), "-frames:v", "1",
                              "-vf", f"crop={w}:{h}:0:0," + display, "-y", str(av1_png)], timeout=120)
        if not (src_png.exists() and av1_png.exists()):
            raise RuntimeError("Could not extract still frames")
        return {"src_url": self.media_url(src_png), "av1_url": self.media_url(av1_png), "t": t}

    # ── size estimate ─────────────────────────────────────────────────────────

    def estimate(self, path: str, overrides: dict | None = None,
                 samples: int = 6, seconds: float = 4.0,
                 on_progress=None) -> dict | None:
        """
        Encode `samples` short clips spread across the file and extrapolate.
        Returns None if superseded by a newer estimate request.
        """
        self._est_gen += 1
        gen = self._est_gen
        rec = self.record(path)
        settings = self.settings(path, overrides)
        total = rec["duration_min"] * 60
        if total <= 0:
            raise ValueError("Unknown duration — cannot estimate")
        seconds = min(seconds, total / (samples + 1))
        tmp = self._dir(path) / "estimate"
        tmp.mkdir(exist_ok=True)

        rates = []          # AV1 video kbps per sample
        t0 = time.time()
        for i in range(samples):
            if gen != self._est_gen:
                return None
            start = total * (i + 0.5) / samples - seconds / 2
            out = tmp / f"s{i}_{gen}.mkv"
            res = self._encode_av1(path, settings, max(0.0, start), seconds, out)
            if not res.ok:
                raise RuntimeError("Sample encode failed: " + res.error_text(3))
            produced = Path(res.output)
            rates.append(produced.stat().st_size * 8 / seconds / 1000)
            for f in tmp.glob(f"s{i}_{gen}*.mkv"):
                try:
                    f.unlink()
                except OSError:
                    pass   # an abandoned (wedged) encoder may still hold it
            if on_progress:
                on_progress((i + 1) / samples)

        mean = statistics.fmean(rates)
        spread = statistics.pstdev(rates) / math.sqrt(len(rates)) * 2 if len(rates) > 1 else mean * 0.25
        audio_kbps = self._audio_kbps(rec, settings)
        to_bytes = lambda kbps: (kbps + audio_kbps) * 1000 / 8 * total
        src_bytes = int(rec["size_gb"] * 1024 ** 3)
        est = to_bytes(mean)
        return {
            "est_bytes":   int(est),
            "low_bytes":   int(to_bytes(max(min(rates), mean - spread))),
            "high_bytes":  int(to_bytes(min(max(rates), mean + spread))),
            "src_bytes":   src_bytes,
            "ratio":       round(est / src_bytes, 3) if src_bytes else None,
            "video_kbps":  round(mean),
            "audio_kbps":  round(audio_kbps),
            "sample_kbps": [round(r) for r in rates],
            "samples":     samples, "seconds": seconds,
            "elapsed_sec": round(time.time() - t0, 1),
            "quality_label": settings["video"]["quality_label"],
        }

    @staticmethod
    def _audio_kbps(rec: dict, settings: dict) -> float:
        total = 0.0
        tracks = {t["stream_index"]: t for t in rec["audio_tracks"]}
        for a in settings["audio"]:
            if a["action"] == "encode":
                total += int(a["bitrate"].rstrip("k"))
            else:
                t = tracks.get(a["stream_index"], {})
                kbps = t.get("bitrate_kbps") or _AUDIO_GUESS.get(t.get("codec", ""), 192)
                if not t.get("bitrate_kbps") and t.get("codec") in ("ac3", "eac3") and t.get("channels", 2) <= 2:
                    kbps = 192
                total += kbps
        return total

    def cancel_estimates(self) -> None:
        self._est_gen += 1
