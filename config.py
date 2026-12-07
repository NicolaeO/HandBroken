"""Load / save user configuration (config.json next to the app)."""

import json

import paths

_DEFAULTS: dict = {
    "encoder":           "auto",         # auto | amd | nvidia | intel | cpu | vaapi
    "ffmpeg_path":       "ffmpeg",       # bare name → bin/ next to the app, then PATH
    "ffprobe_path":      "ffprobe",
    "mkvpropedit_path":  "mkvpropedit",  # optional — part of MKVToolNix
    # What to do with 10-bit/HDR sources when the chosen GPU encoder can't encode
    # 10-bit (detected per machine — e.g. av1_amf with QVBR on RDNA3, Nov 2026):
    # "cpu" → libsvtav1 for those files; "gpu" → try the GPU anyway.
    "fallback_10bit":    "cpu",
    # Per-encoder quality overrides, e.g. {"amd": {"transparent": 42, "efficient": 33}}.
    # Missing values fall back to encoders.PROFILES.
    "quality":           {},
    "keep_larger":       False,
}

_TOOL_KEYS = ("ffmpeg_path", "ffprobe_path", "mkvpropedit_path")


def load_raw() -> dict:
    """Merged config exactly as stored (tool names unresolved)."""
    data = {}
    if paths.CONFIG_PATH.exists():
        with open(paths.CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
    # migrate the pre-0.3 AMD-only key
    if "amd_10bit" in data and "fallback_10bit" not in data:
        data["fallback_10bit"] = "cpu" if data["amd_10bit"] == "cpu" else "gpu"
    data.pop("amd_10bit", None)
    merged = {**_DEFAULTS, **data}
    merged["quality"] = {**_DEFAULTS["quality"], **(data.get("quality") or {})}
    return merged


def load() -> dict:
    """Merged config with tool paths resolved (bundled bin/ → PATH)."""
    conf = load_raw()
    for k in _TOOL_KEYS:
        conf[k] = paths.find_tool(conf[k])
    return conf


def save(updates: dict) -> dict:
    """Merge `updates` into config.json (only known keys) and return the new raw config."""
    conf = load_raw()
    for k, v in updates.items():
        if k not in _DEFAULTS:
            continue
        if k == "quality":
            q = dict(conf.get("quality") or {})
            for enc_name, levels in (v or {}).items():
                q[enc_name] = {**q.get(enc_name, {}), **levels}
            conf["quality"] = q
        else:
            conf[k] = v
    with open(paths.CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(conf, f, indent=2)
    return conf
