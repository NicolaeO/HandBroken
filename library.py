"""
library.py — non-interactive maintenance operations shared by the CLI and the UI:
finding / cleaning / reverting .originals folders, listing scan results.
"""

import json
import logging
import random
import re
import string
from datetime import datetime
from pathlib import Path

import paths

logger = logging.getLogger(__name__)


# ── scans ─────────────────────────────────────────────────────────────────────

# Folder names that are too generic to use alone (would collide across series/movies)
_GENERIC_NAMES = {
    "season", "specials", "extras", "bonus", "featurettes",
    "movies", "films", "video", "videos", "media",
    "downloads", "converted", "encode", "encoded",
}
_GENERIC_PATTERNS = [
    re.compile(r"^season\s*\d+$", re.IGNORECASE),
    re.compile(r"^s\d{1,2}$", re.IGNORECASE),
    re.compile(r"^disc\s*\d+$", re.IGNORECASE),
    re.compile(r"^part\s*\d+$", re.IGNORECASE),
    re.compile(r"^vol(ume)?\s*\d+$", re.IGNORECASE),
]


def scan_json_name(folder: Path) -> Path:
    """Build a results filename from the scanned folder name + timestamp."""
    raw = folder.resolve().name
    # Sanitize to filesystem-safe characters
    safe = re.sub(r"[^\w\-]", "_", raw).strip("_") or "scan"

    is_generic = (
        raw.lower() in _GENERIC_NAMES
        or any(p.match(raw) for p in _GENERIC_PATTERNS)
    )
    if is_generic:
        rand = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
        safe = f"{safe}_{rand}"

    return paths.RESULTS_DIR / f"{safe}.json"


def scan_json_name_for(items: list[Path]) -> Path:
    """Results filename for a scan of one or more files/folders (e.g. a drag and drop)."""
    if len(items) == 1:
        p = items[0]
        return scan_json_name(p if p.is_dir() else p.with_suffix(""))
    first = scan_json_name(items[0] if items[0].is_dir() else items[0].with_suffix("")).stem
    return paths.RESULTS_DIR / f"{first}_and_{len(items) - 1}_more_{datetime.now():%m%d-%H%M%S}.json"



def list_scans() -> list[dict]:
    """Scan JSON files in results/, newest first."""
    paths.RESULTS_DIR.mkdir(exist_ok=True)
    out = []
    for f in sorted(paths.RESULTS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        st = f.stat()
        out.append({"name": f.name, "path": str(f), "mtime": st.st_mtime, "size_kb": round(st.st_size / 1024, 1)})
    return out


def load_scan(path: str | Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def scan_path(name: str) -> Path:
    """Resolve a scan name to a file inside results/ (no path traversal)."""
    p = (paths.RESULTS_DIR / Path(name).name).resolve()
    if p.parent != paths.RESULTS_DIR.resolve() or not p.is_file():
        raise FileNotFoundError(name)
    return p


# ── .originals ────────────────────────────────────────────────────────────────

def find_orig_folders(records: list[dict]) -> list[Path]:
    """All .originals folders that exist next to the scanned files."""
    folders = {Path(r["path"]).parent for r in records}
    return sorted(f / ".originals" for f in folders if (f / ".originals").is_dir())


def originals_report(records: list[dict]) -> list[dict]:
    """
    Per .originals folder: each original with its encoded counterpart, for review.
    """
    report = []
    for d in find_orig_folders(records):
        items = []
        for f in sorted(x for x in d.iterdir() if x.is_file()):
            enc = d.parent / (f.stem + ".mkv")
            items.append({
                "original":       str(f),
                "name":           f.name,
                "orig_bytes":     f.stat().st_size,
                "encoded":        str(enc) if enc.exists() else None,
                "encoded_bytes":  enc.stat().st_size if enc.exists() else None,
            })
        report.append({"folder": str(d), "items": items})
    return report


def clean_originals(orig_dirs: list[Path]) -> dict:
    """Permanently delete every file in the given .originals folders."""
    deleted, errors, freed = 0, [], 0
    for d in orig_dirs:
        d = Path(d)
        if d.name != ".originals" or not d.is_dir():
            errors.append(f"not an .originals folder: {d}")
            continue
        for f in sorted(x for x in d.iterdir() if x.is_file()):
            try:
                size = f.stat().st_size
                f.unlink()
                freed += size
                deleted += 1
                logger.info(f"  Deleted: {f.name}")
            except Exception as e:
                errors.append(f"{f.name}: {e}")
                logger.error(f"  Failed to delete {f.name}: {e}")
        _rmdir_if_empty(d)
    logger.info(f"Deleted {deleted} file(s), {len(errors)} error(s)  (freed ~{freed / 1024**3:.2f} GB)")
    return {"deleted": deleted, "errors": errors, "freed_bytes": freed}


def revert_pairs(orig_dirs: list[Path]) -> list[tuple[Path, Path]]:
    """(original, transcoded) pairs for the given .originals folders."""
    pairs = []
    for d in orig_dirs:
        for f in sorted(x for x in Path(d).iterdir() if x.is_file()):
            pairs.append((f, f.parent.parent / (f.stem + ".mkv")))
    return pairs


def revert_originals(orig_dirs: list[Path]) -> dict:
    """Restore originals and delete their encoded versions."""
    reverted, errors = 0, []
    for orig_file, transcoded in revert_pairs(orig_dirs):
        dest = orig_file.parent.parent / orig_file.name
        # Safety: don't overwrite something unexpected
        if dest.exists() and dest != transcoded:
            msg = f"{orig_file.name}: {dest.name} already exists and is not the transcoded file"
            errors.append(msg)
            logger.error(f"  Skipped {msg}")
            continue
        try:
            if transcoded.exists():
                transcoded.unlink()
                logger.info(f"  Deleted transcoded: {transcoded.name}")
            orig_file.rename(dest)
            logger.info(f"  Restored: {dest.name}")
            reverted += 1
        except Exception as e:
            errors.append(f"{orig_file.name}: {e}")
            logger.error(f"  Error reverting {orig_file.name}: {e}")
    for d in orig_dirs:
        _rmdir_if_empty(Path(d))
    logger.info(f"Reverted {reverted} file(s), {len(errors)} error(s)")
    return {"reverted": reverted, "errors": errors}


def _rmdir_if_empty(d: Path) -> None:
    try:
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
            logger.info(f"  Removed empty folder: {d}")
    except Exception:
        pass
