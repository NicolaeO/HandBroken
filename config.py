"""Load / save user configuration (config.json next to the app)."""

import json

import paths

_DEFAULTS: dict = {
    "encoder":           "amd",          # amd | nvidia | cpu | vaapi
    "ffmpeg_path":       "ffmpeg",       # bare name → bin/ next to the app, then PATH
    "ffprobe_path":      "ffprobe",
    "mkvpropedit_path":  "mkvpropedit",  # optional — part of MKVToolNix
    # av1_amf can't encode 10-bit with QVBR/preanalysis (RDNA3, drivers up to at
    # least Nov 2026). "cpu" sends 10-bit/HDR sources to libsvtav1 instead;
    # "amd" tries the GPU anyway (will fail on affected drivers).
    "amd_10bit":         "cpu",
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
