"""
Encoder profiles: AMD AMF, NVIDIA NVENC, Intel Quick Sync, CPU (SVT-AV1) and
Linux VAAPI — all producing AV1.

Quality scale per encoder — they differ:
  AMD    av1_amf    QVBR 1-51   HIGHER = better   (40 transparent / 33 efficient)
  NVIDIA av1_nvenc  CQ   1-63   lower  = better   (26 / 33)
  Intel  av1_qsv    ICQ  1-51   lower  = better   (24 / 30)   — calibrate with Compare
  CPU    libsvtav1  CRF  0-63   lower  = better   (30 / 38)
  VAAPI  av1_vaapi  QP   0-255  lower  = better   (110 / 140) — experimental, Linux only

"auto" picks the first working encoder in PRIORITY. What each encoder can do on
this machine (8-bit / 10-bit) is detected with a real test encode and cached in
state/encoders.json, keyed by the ffmpeg binary, so it's only re-tested when
ffmpeg changes or the user asks.
"""

import json
import os
import subprocess

import paths

# ── profiles ──────────────────────────────────────────────────────────────────

PROFILES: dict[str, dict] = {
    "amd": {
        "name":                 "AMD AMF AV1 (av1_amf)",
        "short":                "AMD",
        "codec":                "av1_amf",
        "quality_transparent":  40,    # QVBR — higher = better
        "quality_efficient":    33,
        "quality_label":        "QVBR",
        "range":                (1, 51),
        "higher_is_better":     True,
        "requirements":         "Radeon RX 7000 (RDNA3) or newer · Adrenalin 23.x+ · ffmpeg full build (gyan.dev)",
        "preview_qualities":    [30, 35, 40, 45, 50],
    },
    "nvidia": {
        "name":                 "NVIDIA NVENC AV1 (av1_nvenc)",
        "short":                "NVIDIA",
        "codec":                "av1_nvenc",
        "quality_transparent":  26,    # CQ — lower = better
        "quality_efficient":    33,
        "quality_label":        "CQ",
        "range":                (1, 63),   # 0 means "automatic" in NVENC — not offered
        "higher_is_better":     False,
        "requirements":         "GeForce RTX 40-series (Ada) or newer — RTX 30 and older can't encode AV1 · driver 522.25+",
        "preview_qualities":    [20, 24, 26, 30, 34],
    },
    "intel": {
        "name":                 "Intel Quick Sync AV1 (av1_qsv)",
        "short":                "Intel",
        "codec":                "av1_qsv",
        "quality_transparent":  24,    # ICQ — lower = better
        "quality_efficient":    30,
        "quality_label":        "ICQ",
        "range":                (1, 51),
        "higher_is_better":     False,
        "requirements":         "Arc A/B-series GPU or Core Ultra (Meteor Lake+) graphics — 11th–14th gen iGPUs can't encode AV1 · "
                                "Windows: Intel graphics driver 31.0.101.4xxx+ · Linux: intel-media-driver + libvpl",
        "preview_qualities":    [18, 21, 24, 27, 30],
    },
    "cpu": {
        "name":                 "CPU Software AV1 (libsvtav1)",
        "short":                "CPU",
        "codec":                "libsvtav1",
        "quality_transparent":  30,    # CRF — lower = better
        "quality_efficient":    38,
        "quality_label":        "CRF",
        "range":                (0, 63),
        "higher_is_better":     False,
        "requirements":         "ffmpeg built with libsvtav1 (gyan.dev full build and most Linux builds include it)",
        "preview_qualities":    [24, 28, 30, 34, 38],
    },
    "vaapi": {
        # Linux hardware encode (AMD RDNA3+ via Mesa, Intel Arc via intel-media-driver).
        # EXPERIMENTAL: untested defaults; CQP base_q_idx scale 0-255.
        "name":                 "VAAPI AV1 (av1_vaapi, Linux)",
        "short":                "VAAPI",
        "codec":                "av1_vaapi",
        "quality_transparent":  110,   # QP — lower = better
        "quality_efficient":    140,
        "quality_label":        "QP",
        "range":                (0, 255),
        "higher_is_better":     False,
        "requirements":         "Linux · Mesa 23.1+ (AMD RDNA3) or intel-media-driver (Arc) · /dev/dri/renderD128",
        "preview_qualities":    [80, 100, 120, 140, 160],
        "linux_only":           True,
    },
}

# "auto" tries these in order: discrete GPUs first, then Intel (often an iGPU), CPU last
PRIORITY = ["nvidia", "amd", "intel", "vaapi", "cpu"]

QUALITY_RANGE = {k: p["range"] for k, p in PROFILES.items()}

VAAPI_DEVICE = "/dev/dri/renderD128"
_CAPS_FILE = paths.STATE_DIR / "encoders.json"
_caps_mem: dict | None = None


def platform_encoders() -> list[str]:
    """Encoders that make sense on this OS (VAAPI is Linux-only)."""
    return [e for e in PRIORITY if not (PROFILES[e].get("linux_only") and os.name == "nt")]


def get_profile(encoder: str, conf: dict | None = None) -> dict:
    """PROFILES[encoder] with quality overrides from config.json applied."""
    if encoder not in PROFILES:
        raise ValueError(f"Unknown encoder: {encoder!r}. Choose: auto, {', '.join(PROFILES)}")
    prof = dict(PROFILES[encoder])
    over = ((conf or {}).get("quality") or {}).get(encoder) or {}
    if "transparent" in over:
        prof["quality_transparent"] = int(over["transparent"])
    if "efficient" in over:
        prof["quality_efficient"] = int(over["efficient"])
    return prof


def input_flags(encoder: str) -> list[str]:
    """Global flags that must come before -i (hardware device setup)."""
    if encoder == "vaapi":
        return ["-vaapi_device", VAAPI_DEVICE]
    return []


def filter_suffix(encoder: str, bitdepth: int) -> list[str]:
    """Filters appended after crop/setparams (e.g. upload frames to the GPU)."""
    if encoder == "vaapi":
        return [f"format={'p010' if bitdepth == 10 else 'nv12'}", "hwupload"]
    return []


# ── command builder ───────────────────────────────────────────────────────────

def build_video_flags(encoder: str, vs: dict) -> list[str]:
    """
    Return the video encoder portion of the ffmpeg command for the given encoder.

    vs must contain: quality, bitdepth, maxrate_kbps
    """
    quality     = vs["quality"]
    bitdepth    = vs["bitdepth"]
    maxrate     = vs.get("maxrate_kbps", 0)
    use_maxrate = True

    if encoder == "amd":
        cmd = [
            "-c:v", "av1_amf",
            "-usage", "high_quality",
            "-quality", "quality",          # AMD quality/balanced/speed preset
            "-rc", "qvbr",
            "-qvbr_quality_level", str(quality),
            "-bitdepth", str(bitdepth),
            "-preanalysis", "1",            # improves quality (works with AV1 AMF)
            "-aq_mode", "caq",              # context-adaptive quantization for dark scenes
        ]

    elif encoder == "nvidia":
        cmd = [
            "-c:v", "av1_nvenc",
            "-preset", "p7",                # slowest / best NVENC preset
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", str(quality),
            "-b:v", "0",                    # unconstrained VBR — quality drives bitrate
            "-multipass", "qres",           # 2-pass within each frame (quarter-res first pass)
            "-rc-lookahead", "32",          # better bit distribution across scenes
            "-spatial-aq", "1",             # protects flat / dark areas from blocking
        ]
        if bitdepth == 10:
            # av1_nvenc has no main10 profile (AV1 Main covers 10-bit) — feed it P010
            cmd += ["-pix_fmt", "p010le"]

    elif encoder == "intel":
        cmd = [
            "-c:v", "av1_qsv",
            "-preset", "slower",
            "-global_quality", str(quality),   # alone (no bitrate) → ICQ constant quality
        ]
        if bitdepth == 10:
            cmd += ["-pix_fmt", "p010le"]
        # A maxrate without a target bitrate makes QSV leave ICQ mode — skip the cap;
        # the size guard still discards encodes larger than the source.
        use_maxrate = False

    elif encoder == "cpu":
        cmd = [
            "-c:v", "libsvtav1",
            "-crf", str(quality),
            "-preset", "6",                 # 0=best/slowest … 13=worst/fastest; 6 is balanced
        ]
        if bitdepth == 10:
            cmd += ["-pix_fmt", "yuv420p10le"]

    elif encoder == "vaapi":
        cmd = [
            "-c:v", "av1_vaapi",
            "-rc_mode", "CQP",
            "-global_quality", str(quality),
        ]
        use_maxrate = False                 # CQP ignores / rejects rate caps

    else:
        raise ValueError(f"Unknown encoder: {encoder!r}. Choose: {', '.join(PROFILES)}")

    # Cap at source bitrate so we never produce a larger file than the original
    if maxrate > 0 and use_maxrate:
        cmd += ["-maxrate", f"{maxrate}k", "-bufsize", f"{maxrate * 2}k"]

    return cmd


# ── availability / capability detection ──────────────────────────────────────

def check_encoder(encoder: str, ffmpeg_path: str = "ffmpeg", bitdepth: int = 8,
                  attempts: int = 3) -> bool:
    """
    True if `encoder` works on this machine at the given bit depth.

    Uses the exact flags real encodes use, so an option the driver rejects shows
    up here rather than mid-batch. Retried because av1_amf fails to initialise in
    roughly 1 of 10 sessions on RDNA3 even when it works.
    """
    if encoder not in PROFILES:
        return False
    if PROFILES[encoder].get("linux_only") and os.name == "nt":
        return False

    prof = PROFILES[encoder]
    vs = {"quality": prof["quality_transparent"], "bitdepth": bitdepth, "maxrate_kbps": 0}
    # Must be reasonably sized: av1_amf refuses to init below ~320x240.
    src = "nullsrc=s=640x360:r=24" + (",format=p010le" if bitdepth == 10 and encoder != "vaapi" else "")
    filters = filter_suffix(encoder, bitdepth)
    cmd = [
        ffmpeg_path, "-hide_banner", "-loglevel", "error", "-nostdin",
        *input_flags(encoder),
        "-f", "lavfi", "-i", src, "-frames:v", "12",
        *(["-vf", ",".join(filters)] if filters else []),
        *build_video_flags(encoder, vs),
        "-f", "null", "-",
    ]
    for _ in range(attempts):
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=12,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
            if r.returncode == 0:
                return True
            err = (r.stderr or b"").decode("utf-8", "replace")
            if "Unknown encoder" in err or "Encoder not found" in err:
                return False            # not compiled into this ffmpeg — no point retrying
        except Exception:
            pass
    return False


def _ffmpeg_key(ffmpeg_path: str) -> str:
    try:
        st = os.stat(ffmpeg_path)
        return f"{os.path.abspath(ffmpeg_path)}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        return ffmpeg_path


def capabilities(ffmpeg_path: str = "ffmpeg", force: bool = False) -> dict[str, dict]:
    """
    {encoder: {"ok": bool, "10bit": bool}} for every encoder on this OS.
    Cached in memory and in state/encoders.json (per ffmpeg binary).
    """
    global _caps_mem
    key = _ffmpeg_key(ffmpeg_path)
    if not force:
        if _caps_mem and _caps_mem.get("key") == key:
            return _caps_mem["caps"]
        try:
            disk = json.loads(_CAPS_FILE.read_text(encoding="utf-8"))
            if disk.get("key") == key and set(disk["caps"]) >= set(platform_encoders()):
                _caps_mem = disk
                return disk["caps"]
        except Exception:
            pass

    names = platform_encoders()

    def _probe(name: str) -> dict:
        ok = check_encoder(name, ffmpeg_path, 8)
        return {"ok": ok, "10bit": ok and check_encoder(name, ffmpeg_path, 10)}

    # Sequential on purpose: all checks take ~3 s in a row, but running av1_amf
    # alongside other encoder sessions makes it hang at init (26 s with timeouts).
    caps = {name: _probe(name) for name in names}

    _caps_mem = {"key": key, "caps": caps}
    try:
        paths.STATE_DIR.mkdir(exist_ok=True)
        _CAPS_FILE.write_text(json.dumps(_caps_mem, indent=2), encoding="utf-8")
    except OSError:
        pass
    return caps


def resolve(encoder: str, ffmpeg_path: str = "ffmpeg") -> str:
    """Turn "auto" into the best encoder that works here; other names pass through."""
    if encoder != "auto":
        return encoder
    caps = capabilities(ffmpeg_path)
    for name in PRIORITY:
        if caps.get(name, {}).get("ok"):
            return name
    return "cpu"
