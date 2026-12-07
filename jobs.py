"""
jobs.py — background work for the UI: the encode queue and folder scans.

The queue is persisted to state/queue.json after every change, so closing the
app (or a crash / reboot) loses nothing: on restart, an item that was running
goes back to "pending", and files that finished in between are recognised by
already_encoded() and skipped.
"""

import json
import logging
import threading
import time
import uuid
from pathlib import Path

import config as cfg
import encoders as enc
import library
import paths
from optimizer import SettingsOptimizer
from scanner import VideoScanner
from transcoder import Transcoder, already_encoded, output_path

logger = logging.getLogger(__name__)

QUEUE_FILE = paths.STATE_DIR / "queue.json"
FINISHED = ("done", "skipped", "kept_original", "failed", "cancelled")


class EncodeQueue:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.items: list[dict] = []
        self.running = False          # worker is processing items
        self.pause_requested = False  # stop after the current item
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self.current_id: str | None = None
        self._load()

    # ── persistence ───────────────────────────────────────────────────────────

    def _load(self) -> None:
        if not QUEUE_FILE.exists():
            return
        try:
            data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
            self.items = data.get("items", [])
            for it in self.items:
                if it["status"] == "running":
                    it["status"] = "pending"
                    it["progress"] = None
        except Exception as e:
            logger.error(f"Could not load queue state: {e}")

    def _save(self) -> None:
        paths.STATE_DIR.mkdir(exist_ok=True)
        tmp = QUEUE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"items": self.items}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(QUEUE_FILE)

    # ── editing ───────────────────────────────────────────────────────────────

    def add(self, records: list[dict], overrides: dict | None = None) -> list[str]:
        """Add scan records; a file already pending/running gets its overrides updated instead."""
        ids = []
        with self._lock:
            active = {it["path"]: it for it in self.items if it["status"] in ("pending", "running")}
            for rec in records:
                if rec["path"] in active:
                    it = active[rec["path"]]
                    if overrides is not None and it["status"] == "pending":
                        it["overrides"] = overrides
                    ids.append(it["id"])
                    continue
                it = {
                    "id":        uuid.uuid4().hex[:10],
                    "path":      rec["path"],
                    "name":      Path(rec["path"]).name,
                    "record":    rec,
                    "overrides": overrides or {},
                    "status":    "pending",
                    "progress":  None,
                    "result":    None,
                    "added":     time.time(),
                }
                self.items.append(it)
                ids.append(it["id"])
            self._save()
        return ids

    def remove(self, item_id: str) -> None:
        with self._lock:
            self.items = [it for it in self.items if not (it["id"] == item_id and it["status"] != "running")]
            self._save()

    def move(self, item_id: str, delta: int) -> None:
        with self._lock:
            idx = next((i for i, it in enumerate(self.items) if it["id"] == item_id), None)
            if idx is None:
                return
            new = max(0, min(len(self.items) - 1, idx + delta))
            self.items.insert(new, self.items.pop(idx))
            self._save()

    def clear_finished(self) -> None:
        with self._lock:
            self.items = [it for it in self.items if it["status"] not in FINISHED]
            self._save()

    def retry(self, item_id: str) -> None:
        with self._lock:
            for it in self.items:
                if it["id"] == item_id and it["status"] in ("failed", "cancelled"):
                    it.update(status="pending", progress=None, result=None)
            self._save()

    # ── control ───────────────────────────────────────────────────────────────

    def start(self) -> None:
        with self._lock:
            self.pause_requested = False
            if self.running:
                return
            self.running = True
            self._thread = threading.Thread(target=self._worker, name="encode-queue", daemon=True)
            self._thread.start()

    def pause(self) -> None:
        """Finish the current file, then stop."""
        self.pause_requested = True

    def cancel_current(self) -> None:
        self._cancel.set()

    # ── worker ────────────────────────────────────────────────────────────────

    def _next(self) -> dict | None:
        with self._lock:
            return next((it for it in self.items if it["status"] == "pending"), None)

    def _worker(self) -> None:
        logger.info("Queue started")
        try:
            while not self.pause_requested:
                it = self._next()
                if it is None:
                    break
                self._run_item(it)
        finally:
            with self._lock:
                self.running = False
                self.current_id = None
                self._save()
            logger.info("Queue paused" if self.pause_requested else "Queue finished")

    def _run_item(self, it: dict) -> None:
        conf = cfg.load()
        self._cancel.clear()
        with self._lock:
            it["status"] = "running"
            it["started"] = time.time()
            it["progress"] = {"percent": 0}
            self.current_id = it["id"]
            self._save()

        logger.info("")
        logger.info(f"[queue] {it['name']}")
        logger.info("-" * 60)

        def _progress(p: dict) -> None:
            it["progress"] = p

        try:
            settings = SettingsOptimizer(conf=conf).get_settings(it["record"], it.get("overrides"))
            it["quality_label"] = settings["video"]["quality_label"]
            it["encoder"] = settings["video"]["encoder_profile"]
            if not enc.capabilities(conf["ffmpeg_path"]).get(it["encoder"], {}).get("ok", True):
                raise RuntimeError(f"{enc.PROFILES[it['encoder']]['name']} isn't available on this machine "
                                   f"— pick another encoder in Settings")
            tc = Transcoder(ffmpeg_path=conf["ffmpeg_path"], mkvpropedit_path=conf["mkvpropedit_path"])
            res = tc.transcode(settings, keep_larger=bool(conf.get("keep_larger")),
                               on_progress=_progress, cancel=self._cancel)
            result = {"status": res.status, "message": res.message, "in_bytes": res.in_bytes,
                      "out_bytes": res.out_bytes, "elapsed_sec": round(res.elapsed_sec, 1)}
        except Exception as e:
            logger.exception(f"Unexpected error encoding {it['name']}")
            result = {"status": "failed", "message": str(e)}

        with self._lock:
            # cancelled items go back to the top as "cancelled" so the user decides
            it["status"] = result["status"]
            it["result"] = result
            it["finished"] = time.time()
            if it["progress"]:
                it["progress"]["percent"] = 100 if result["status"] == "done" else it["progress"].get("percent")
            self._save()

    # ── snapshot for the API ──────────────────────────────────────────────────

    def snapshot(self) -> dict:
        with self._lock:
            items = []
            for it in self.items:
                rec = it["record"]
                v = rec["video"]
                items.append({
                    "id": it["id"], "path": it["path"], "name": it["name"],
                    "status": it["status"], "progress": it["progress"], "result": it["result"],
                    "overrides": it.get("overrides") or {},
                    "quality_label": it.get("quality_label"),
                    "encoder": it.get("encoder"),
                    "size_gb": rec["size_gb"], "duration_min": rec.get("duration_min"),
                    "video": f"{v['codec'].upper()} {v['width']}×{v['height']}"
                             + (" HDR" if v.get("hdr") else (" 10-bit" if v.get("bit_depth") == 10 else "")),
                })
            done = [i for i in items if i["status"] == "done" and i["result"]]
            saved = sum(i["result"]["in_bytes"] - i["result"]["out_bytes"] for i in done)
            return {"items": items, "running": self.running, "pause_requested": self.pause_requested,
                    "current_id": self.current_id, "saved_bytes": saved}


class ScanTask:
    """Background folder scan with progress, writing results/<folder>.json."""

    def __init__(self) -> None:
        self.state: dict | None = None
        self._thread: threading.Thread | None = None

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, items: str | list[str]) -> None:
        """Scan one folder, or any mix of files and folders (e.g. a drag and drop)."""
        if self.busy:
            raise RuntimeError("A scan is already running. Wait for it to finish, then drop again.")
        if isinstance(items, str):
            items = [items]
        found = [Path(p) for p in dict.fromkeys(items) if p and Path(p).exists()]
        if not found:
            raise FileNotFoundError("Not found: " + ", ".join(items) if items else "Nothing to scan")
        label = found[0].name or str(found[0])
        if len(found) > 1:
            label += f" and {len(found) - 1} more"
        self.state = {"folder": label, "paths": [str(p) for p in found], "status": "running",
                      "done": 0, "total": 0, "current": "", "result": None, "error": None,
                      "started": time.time()}
        self._thread = threading.Thread(target=self._run, args=(found,), daemon=True)
        self._thread.start()

    def _run(self, items: list[Path]) -> None:
        st = self.state
        try:
            conf = cfg.load()
            scanner = VideoScanner(ffprobe_path=conf["ffprobe_path"], ffmpeg_path=conf["ffmpeg_path"])

            def _on_file(i: int, n: int, path: Path) -> None:
                st.update(done=i - 1, total=n, current=path.name)

            scanner.scan_paths(items, on_file=_on_file)
            if not scanner.results:
                st.update(status="failed", error="No video files found there.")
                return
            paths.RESULTS_DIR.mkdir(exist_ok=True)
            out = library.scan_json_name_for(items)
            scanner.save_json(out)
            st.update(status="done", done=st["total"], total=len(scanner.results), current="", result=out.name)
        except Exception as e:
            logger.exception("Scan failed")
            st.update(status="failed", error=str(e))


def annotate(records: list[dict]) -> list[dict]:
    """Add live file-system state to scan records for the library view."""
    out = []
    for r in records:
        src = Path(r["path"])
        r = dict(r)
        r["encoded"] = already_encoded(src)
        r["missing"] = not src.exists() and not r["encoded"]
        dst = output_path(src)
        r["clash"] = (not r["encoded"]) and dst != src and dst.exists()
        out.append(r)
    return out
