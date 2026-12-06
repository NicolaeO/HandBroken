"""
Encoder profiles for AMD AMF AV1, NVIDIA NVENC AV1, CPU (libsvtav1) and
Linux VAAPI AV1.

Quality scale per encoder — they differ:
  AMD    av1_amf    QVBR 1-51   HIGHER = better quality   (Q40 transparent / Q33 efficient)
  NVIDIA av1_nvenc  CQ   0-51   LOWER  = better quality   (CQ26 transparent / CQ33 efficient)
  CPU    libsvtav1  CRF  0-63   LOWER  = better quality   (CRF30 transparent / CRF38 efficient)
  VAAPI  av1_vaapi  QP   0-255  LOWER  = better quality   (EXPERIMENTAL — calibrate with preview)
"""

import subprocess

# ── profiles ──────────────────────────────────────────────────────────────────

PROFILES: dict[str, dict] = {
    "amd": {
        "name":                 "AMD AMF AV1 (av1_amf)",
        "codec":                "av1_amf",
        "quality_transparent":  40,    # QVBR — higher = better
        "quality_efficient":    33,
        "quality_label":        "QVBR",
        "requirements":         "AMD Adrenalin drivers 23.x+ · ffmpeg full build (gyan.dev)",
        # Preview levels — cover efficient → transparent + headroom above
        "preview_qualities":    [30, 35, 40, 45, 50],
    },
    "nvidia": {
        "name":                 "NVIDIA NVENC AV1 (av1_nvenc)",
        "codec":                "av1_nvenc",
        "quality_transparent":  26,    # CQ — lower = better
        "quality_efficient":    33,
        "quality_label":        "CQ",
        "requirements":         "NVIDIA drivers 522+ · RTX 3000+ GPU for AV1 encoding",
        "preview_qualities":    [20, 24, 26, 30, 33],
    },
    "cpu": {
        "name":                 "CPU Software AV1 (libsvtav1)",
        "codec":                "libsvtav1",
        "quality_transparent":  30,    # CRF — lower = better
        "quality_efficient":    38,
        "quality_label":        "CRF",
        "requirements":         "ffmpeg full build with libsvtav1 (gyan.dev includes it)",
        "preview_qualities":    [24, 28, 30, 34, 38],
    },
    "vaapi": {
        # Linux hardware encode (AMD RDNA3+/Intel Arc via Mesa / intel-media-driver).
        # EXPERIMENTAL: untested defaults; CQP base_q_idx scale 0-255.
        "name":                 "VAAPI AV1 (av1_vaapi, Linux)",
        "codec":                "av1_vaapi",
        "quality_transparent":  110,   # QP — lower = better
        "quality_efficient":    140,
        "quality_label":        "QP",
        "requirements":         "Linux · Mesa 23.1+ (AMD RDNA3) or intel-media-driver (Arc) · /dev/dri/renderD128",
        "preview_qualities":    [80, 100, 120, 140, 160],
        "higher_is_better":     False,
    },
}

# Direction of each quality scale (for UI sliders / labels)
for _name, _p in PROFILES.items():
    _p.setdefault("higher_is_better", _name == "amd")

QUALITY_RANGE = {"amd": (1, 51), "nvidia": (0, 51), "cpu": (0, 63), "vaapi": (0, 255)}

VAAPI_DEVICE = "/dev/dri/renderD128"


def get_profile(encoder: str, conf: dict | None = None) -> dict:
    """PROFILES[encoder] with quality overrides from config.json applied."""
    if encoder not in PROFILES:
        raise ValueError(f"Unknown encoder: {encoder!r}. Choose: {', '.join(PROFILES)}")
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
            "-preset", "p7",               # highest quality NVENC preset
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", str(quality),
            "-b:v", "0",                   # unconstrained VBR — quality drives bitrate
            "-multipass", "qres",
        ]
        if bitdepth == 10:
            # av1_nvenc has no main10 profile (AV1 Main covers 10-bit) — feed it P010
            cmd += ["-pix_fmt", "p010le"]

    elif encoder == "cpu":
        cmd = [
            "-c:v", "libsvtav1",
            "-crf", str(quality),
            "-preset", "6",                # 0=best/slowest … 13=worst/fastest; 6 is balanced
        ]
        if bitdepth == 10:
            cmd += ["-pix_fmt", "yuv420p10le"]

    elif encoder == "vaapi":
        cmd = [
            "-c:v", "av1_vaapi",
            "-rc_mode", "CQP",
            "-global_quality", str(quality),
        ]

    else:
        raise ValueError(f"Unknown encoder: {encoder!r}. Choose: {', '.join(PROFILES)}")

    # Cap at source bitrate so we never produce a larger file than the original
    if maxrate > 0:
        cmd += ["-maxrate", f"{maxrate}k", "-bufsize", f"{maxrate * 2}k"]

    return cmd


# ── availability check ────────────────────────────────────────────────────────

def check_encoder(encoder: str, ffmpeg_path: str = "ffmpeg") -> bool:
    """Return True if the encoder is functional on this machine."""
    if encoder not in PROFILES:
        return False

    codec = PROFILES[encoder]["codec"]

    # Minimal test encode — 1 second of synthetic video.
    # Must be reasonably sized: av1_amf refuses to init below ~320x240
    # (128x128 / 256x256 fail with "encoder->Init() failed with error 4").
    base = [
        ffmpeg_path, "-hide_banner", "-loglevel", "error",
        *input_flags(encoder),
        "-f", "lavfi", "-i", "nullsrc=s=640x360:r=1",
        "-t", "1",
    ]
    suffix = filter_suffix(encoder, 8)
    if suffix:
        base += ["-vf", ",".join(suffix)]
    base += ["-c:v", codec]

    extra: list[str] = []
    if encoder == "amd":
        extra = ["-rc", "qvbr", "-qvbr_quality_level", "30"]
    elif encoder == "nvidia":
        extra = ["-rc", "vbr", "-cq", "30", "-b:v", "0"]
    elif encoder == "cpu":
        extra = ["-crf", "35"]
    elif encoder == "vaapi":
        extra = ["-rc_mode", "CQP", "-global_quality", "120"]

    cmd = base + extra + ["-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False
