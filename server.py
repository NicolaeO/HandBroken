"""
server.py — local web UI backend (standard library only).

Security model — this server can delete files, so:
  • binds to 127.0.0.1 by default
  • Host header must match (blocks DNS-rebinding attacks from web pages)
  • every POST needs the X-HandBroken header (custom header → browsers won't
    send it cross-site without a CORS preflight, which we never approve)
  • when bound to a LAN address, an access token is required (passed once as
    ?token=…, then kept in a SameSite=Strict cookie)
"""

import collections
import json
import logging
import mimetypes
import os
import re
import secrets
import string
import threading
import time
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import config as cfg
import encoders as enc
import jobs
import library
import paths
from preview_engine import PreviewEngine
from scanner import VIDEO_EXTENSIONS

logger = logging.getLogger(__name__)

VERSION = "0.4.0"


# ── in-memory log for the UI ─────────────────────────────────────────────────

class RingLogHandler(logging.Handler):
    def __init__(self, size: int = 2000) -> None:
        super().__init__()
        self.lines: collections.deque = collections.deque(maxlen=size)
        self.counter = 0
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.counter += 1
        self.lines.append((self.counter, record.levelname, self.format(record)))

    def since(self, n: int) -> list:
        return [{"n": c, "level": lvl, "text": t} for c, lvl, t in self.lines if c > n]


# ── application state ─────────────────────────────────────────────────────────

class App:
    def __init__(self) -> None:
        self.queue = jobs.EncodeQueue()
        self.scan = jobs.ScanTask()
        self.preview = PreviewEngine()
        self.estimate_state: dict = {}
        self.ring = RingLogHandler()
        logging.getLogger().addHandler(self.ring)

    def detect_encoders(self, force: bool = False) -> dict:
        """{encoder: {ok, 10bit}} plus which encoder "auto" picks (cached per ffmpeg build)."""
        ffmpeg = cfg.load()["ffmpeg_path"]
        caps = enc.capabilities(ffmpeg, force=force)
        return {"caps": caps, "auto": enc.resolve("auto", ffmpeg)}


# ── helpers ───────────────────────────────────────────────────────────────────

class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _fs_roots() -> list[dict]:
    if os.name == "nt":
        return [{"name": f"{d}:\\", "path": f"{d}:\\"} for d in string.ascii_uppercase
                if os.path.exists(f"{d}:\\")]
    roots = [{"name": "/", "path": "/"}, {"name": "~ (home)", "path": str(Path.home())}]
    for m in ("/mnt", "/media", f"/media/{os.environ.get('USER', '')}", "/run/media"):
        if os.path.isdir(m):
            roots.append({"name": m, "path": m})
    return roots


def _list_dir(path: str) -> dict:
    if not path:
        return {"path": "", "parent": None, "dirs": _fs_roots(), "files": []}
    p = Path(path)
    if not p.is_dir():
        raise ApiError(404, f"Not a folder: {path}")
    dirs, files = [], []
    try:
        for e in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            if e.name.startswith(".") or e.name.startswith("$"):
                continue
            try:
                if e.is_dir():
                    dirs.append({"name": e.name, "path": str(e)})
                elif e.suffix.lower() in VIDEO_EXTENSIONS and not e.name.startswith("_TEMP_"):
                    files.append({"name": e.name, "path": str(e), "size": e.stat().st_size})
            except OSError:
                continue
    except PermissionError:
        raise ApiError(403, f"Permission denied: {path}")
    parent = str(p.parent) if p.parent != p else ""
    return {"path": str(p), "parent": parent, "dirs": dirs, "files": files}


def _profiles_info(conf: dict) -> dict:
    out = {}
    for name in enc.platform_encoders():
        p = enc.get_profile(name, conf)
        lo, hi = p["range"]
        out[name] = {
            "name": p["name"], "short": p["short"], "label": p["quality_label"], "min": lo, "max": hi,
            "higher_is_better": p["higher_is_better"],
            "transparent": p["quality_transparent"], "efficient": p["quality_efficient"],
            "default_transparent": enc.PROFILES[name]["quality_transparent"],
            "default_efficient": enc.PROFILES[name]["quality_efficient"],
            "requirements": p["requirements"],
        }
    return out


# ── request handler ───────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    app: App = None            # set by serve()
    allowed_hosts: set = set()
    token: str | None = None
    server_version = f"HandBroken/{VERSION}"

    def log_message(self, fmt, *args):   # silence default stderr access log
        pass

    # ── plumbing ──

    def _send_json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 5_000_000:
            raise ApiError(413, "Request too large")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise ApiError(400, "Invalid JSON")

    def _cookie_token(self) -> str | None:
        m = re.search(r"(?:^|;\s*)hb_token=([A-Za-z0-9_\-]+)", self.headers.get("Cookie", ""))
        return m.group(1) if m else None

    def _check_access(self, url) -> bool:
        host = (self.headers.get("Host") or "").lower()
        if self.allowed_hosts and host not in self.allowed_hosts:
            self.send_error(HTTPStatus.FORBIDDEN, "Host not allowed")
            return False
        if self.token:
            q = parse_qs(url.query).get("token", [None])[0]
            if q == self.token and url.path == "/":
                return True
            if self._cookie_token() != self.token:
                self.send_error(HTTPStatus.UNAUTHORIZED, "Open the URL with ?token=… printed at startup")
                return False
        return True

    # ── verbs ──

    def do_GET(self):
        url = urlparse(self.path)
        if not self._check_access(url):
            return
        try:
            if url.path.startswith("/api/"):
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                self._send_json(self._api_get(url.path, q))
            elif url.path.startswith("/media/"):
                self._serve_file(paths.CACHE_DIR, unquote(url.path[len("/media/"):]))
            else:
                rel = "index.html" if url.path in ("/", "") else unquote(url.path.lstrip("/"))
                self._serve_file(paths.WEB_DIR, rel, set_token_cookie=(url.path == "/"))
        except ApiError as e:
            self._send_json({"error": str(e)}, e.status)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass
        except Exception as e:
            logger.error(f"GET {url.path}: {e}\n{traceback.format_exc()}")
            self._send_json({"error": str(e)}, 500)

    def do_POST(self):
        url = urlparse(self.path)
        if not self._check_access(url):
            return
        if self.headers.get("X-HandBroken") != "1":
            self.send_error(HTTPStatus.FORBIDDEN, "Missing X-HandBroken header")
            return
        try:
            self._send_json(self._api_post(url.path, self._read_json()))
        except ApiError as e:
            self._send_json({"error": str(e)}, e.status)
        except (FileNotFoundError, ValueError, RuntimeError) as e:
            logger.warning(f"POST {url.path}: {e}")
            self._send_json({"error": str(e)}, 400)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass
        except Exception as e:
            logger.error(f"POST {url.path}: {e}\n{traceback.format_exc()}")
            self._send_json({"error": str(e)}, 500)

    # ── static / media files with Range support (needed for <video> seeking) ──

    def _serve_file(self, root: Path, rel: str, set_token_cookie: bool = False) -> None:
        root = root.resolve()
        f = (root / rel).resolve()
        if root not in f.parents or not f.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        size = f.stat().st_size
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        if f.suffix == ".js":
            ctype = "text/javascript"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        status = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-cache" if root == paths.WEB_DIR.resolve() else "max-age=3600")
        if set_token_cookie and self.token:
            self.send_header("Set-Cookie", f"hb_token={self.token}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        with open(f, "rb") as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    # ── API ──

    def _api_get(self, path: str, q: dict):
        app = self.app
        if path == "/api/state":
            scan = dict(app.scan.state) if app.scan.state else None
            return {"version": VERSION, "queue": app.queue.snapshot(), "scan": scan,
                    "estimate": app.estimate_state, "log_counter": app.ring.counter}
        if path == "/api/config":
            raw = cfg.load_raw()
            resolved = cfg.load()
            return {"config": raw, "profiles": _profiles_info(raw),
                    "tools": {k: resolved[k] for k in ("ffmpeg_path", "ffprobe_path", "mkvpropedit_path")},
                    "app_dir": str(paths.APP_DIR), "os": os.name}
        if path == "/api/encoders":
            return app.detect_encoders(force=q.get("force") == "1")
        if path == "/api/fs":
            return _list_dir(q.get("path", ""))
        if path == "/api/scans":
            return library.list_scans()
        if path == "/api/scan":
            try:
                p = library.scan_path(q.get("name", ""))
            except FileNotFoundError:
                raise ApiError(404, "Scan not found")
            return {"name": p.name, "records": jobs.annotate(library.load_scan(p))}
        if path == "/api/review":
            records = library.load_scan(library.scan_path(q.get("name", ""))) if q.get("name") else []
            return library.originals_report(records)
        if path == "/api/log":
            return app.ring.since(int(q.get("after", 0)))
        raise ApiError(404, f"Unknown endpoint {path}")

    def _api_post(self, path: str, body: dict):
        app = self.app
        q = app.queue

        # config
        if path == "/api/config":
            return {"config": cfg.save(body), "profiles": _profiles_info(cfg.load_raw())}

        # scanning
        if path == "/api/scan":
            items = body.get("paths") or [body.get("folder") or ""]
            if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
                raise ApiError(400, "paths must be a list of strings")
            app.scan.start(items)
            return {"ok": True}

        # queue
        if path == "/api/queue/add":
            if body.get("scan"):
                records = library.load_scan(library.scan_path(body["scan"]))
                wanted = set(body.get("paths") or [])
                records = [r for r in records if r["path"] in wanted] if wanted else \
                          [r for r in records if r["action"] == "transcode"]
            elif body.get("path"):
                records = [app.preview.record(body["path"])]
            else:
                raise ApiError(400, "Need scan or path")
            ids = q.add(records, body.get("overrides"))
            if body.get("start"):
                q.start()
            return {"ids": ids}
        if path == "/api/queue/remove":
            q.remove(body["id"]); return {"ok": True}
        if path == "/api/queue/move":
            q.move(body["id"], int(body.get("delta", 0))); return {"ok": True}
        if path == "/api/queue/retry":
            q.retry(body["id"]); return {"ok": True}
        if path == "/api/queue/clear":
            q.clear_finished(); return {"ok": True}
        if path == "/api/queue/start":
            q.start(); return {"ok": True}
        if path == "/api/queue/pause":
            q.pause(); return {"ok": True}
        if path == "/api/queue/cancel":
            q.cancel_current(); return {"ok": True}

        # preview
        if path == "/api/preview/open":
            scan_rec = None
            if body.get("scan"):
                scan_rec = next((r for r in library.load_scan(library.scan_path(body["scan"]))
                                 if r["path"] == body["path"]), None)
            res = app.preview.open(body["path"], scan_rec)
            res["profiles"] = _profiles_info(cfg.load_raw())
            return res
        if path == "/api/preview/settings":
            return app.preview.settings(body["path"], body.get("overrides"))
        if path == "/api/preview/clip":
            return app.preview.clip(body["path"], body.get("start", 0), body.get("duration", 5),
                                    body.get("overrides"))
        if path == "/api/preview/still":
            return app.preview.still(body["path"], body["clip_id"], body.get("t", 0))
        if path == "/api/preview/estimate":
            return self._estimate(body)

        # review
        if path in ("/api/review/clean", "/api/review/revert"):
            folders = [Path(f) for f in body.get("folders", [])]
            for f in folders:
                if f.name != ".originals":
                    raise ApiError(400, f"Not an .originals folder: {f}")
            fn = library.clean_originals if path.endswith("clean") else library.revert_originals
            return fn(folders)

        raise ApiError(404, f"Unknown endpoint {path}")

    def _estimate(self, body: dict):
        app = self.app
        st = {"path": body["path"], "status": "running", "progress": 0.0, "started": time.time()}
        app.estimate_state = st

        def _p(frac):
            st["progress"] = frac

        res = app.preview.estimate(body["path"], body.get("overrides"),
                                   samples=int(body.get("samples", 6)), on_progress=_p)
        if res is None:
            return {"superseded": True}
        st.update(status="done", progress=1.0)
        return res


# ── entry ─────────────────────────────────────────────────────────────────────

def _register_instance(url: str) -> None:
    """Record this instance so a second launch finds it (see app._running_instance)."""
    import atexit
    f = paths.STATE_DIR / "instance.json"
    try:
        paths.STATE_DIR.mkdir(exist_ok=True)
        f.write_text(json.dumps({"pid": os.getpid(), "url": url}), encoding="utf-8")
    except OSError:
        return

    def _cleanup() -> None:
        try:
            if json.loads(f.read_text(encoding="utf-8")).get("pid") == os.getpid():
                f.unlink()
        except Exception:
            pass
    atexit.register(_cleanup)


def start_server(host: str = "127.0.0.1", port: int = 8080) -> tuple[ThreadingHTTPServer, str, "App"]:
    """Create the app and bind the HTTP server (not yet serving). Returns (httpd, url, app)."""
    app = App()
    Handler.app = app
    loopback = host in ("127.0.0.1", "localhost", "::1")
    Handler.token = None if loopback else secrets.token_urlsafe(16)

    # Try the requested port, the next few, then let the OS pick one.
    # (Windows reserves whole port ranges for Hyper-V/WSL/Docker → WinError 10013.)
    httpd, last_err = None, None
    for p in [*range(port, port + 10), 0]:
        try:
            httpd = ThreadingHTTPServer((host, p), Handler)
            port = httpd.server_address[1]
            break
        except OSError as e:
            last_err = e
    if httpd is None:
        raise SystemExit(f"Could not start the server on {host}:{port}: {last_err}")
    httpd.daemon_threads = True

    if loopback:
        Handler.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        url = f"http://127.0.0.1:{port}/"
        _register_instance(url)
    else:
        Handler.allowed_hosts = set()   # any hostname, but token required
        url = f"http://{'<this-machine-ip>' if host == '0.0.0.0' else host}:{port}/?token={Handler.token}"
    logger.info(f"UI server listening on {host}:{port}")
    return httpd, url, app


def stop_app(app: "App", wait: float = 15.0) -> None:
    """Stop encoding cleanly: cancel the running file (its temp output is removed, original kept)."""
    app.queue.pause()
    app.queue.cancel_current()
    t = app.queue._thread
    if t and t.is_alive():
        t.join(wait)


def serve(host: str = "127.0.0.1", port: int = 8080, open_browser: bool = True) -> None:
    """Browser / headless mode: serve until Ctrl+C."""
    httpd, url, app = start_server(host, port)
    print(f"\n  HandBroken {VERSION} running at  {url}\n  (Ctrl+C to quit)\n", flush=True)
    if open_browser and not Handler.token:
        import webbrowser
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n  Shutting down…")
        stop_app(app)
    finally:
        httpd.server_close()
