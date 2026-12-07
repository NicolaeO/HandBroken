"""
desktop.py — run the UI in its own native window (pywebview).

Windows uses WebView2 (built into Windows 10/11); Linux uses GTK WebKit2 or Qt
WebEngine if one is installed. A normal browser tab can't learn the full path
of a dropped file, but a native window can — that is what makes drag and drop
of files and folders possible.

If pywebview or a GUI backend isn't available, app.py falls back to opening the
UI in the default browser.
"""

import json
import logging
import os
import threading

import paths

logger = logging.getLogger(__name__)

LOAD_TIMEOUT = 30   # seconds for the page to appear before falling back to the browser

VIDEO_PATTERN = ("Video files (*.mkv;*.mp4;*.m4v;*.avi;*.mov;*.wmv;*.ts;*.m2ts;*.mts;*.webm;*.flv;*.mpg;*.mpeg;*.vob)",
                 "All files (*.*)")


def available() -> bool:
    try:
        import webview  # noqa: F401
        return True
    except Exception:
        return False


class _Api:
    """Functions the page can call as window.pywebview.api.<name>()."""

    def __init__(self) -> None:
        self._window = None  # underscore: pywebview must not expose or crawl it

    def pick(self, kind: str) -> list[str]:
        """Native file / folder picker. kind: "files" | "folder"."""
        import webview
        if kind == "folder":
            res = self._window.create_file_dialog(webview.FileDialog.FOLDER, allow_multiple=True)
        else:
            res = self._window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True,
                                                 file_types=VIDEO_PATTERN)
        return list(res or [])


def run(httpd, url: str, app, version: str) -> None:
    """Serve in a background thread and show the window; returns when it's closed."""
    import webview
    from webview.dom import DOMEventHandler

    import server

    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.3},
                     name="http", daemon=True).start()

    api = _Api()
    window = webview.create_window(
        f"HandBroken {version}", url, js_api=api,
        width=1440, height=920, min_size=(1000, 640),
        background_color="#2b2b2b", text_select=True,
    )
    api._window = window

    def on_drop(e: dict) -> None:
        files = (e.get("dataTransfer") or {}).get("files") or []
        found = [f.get("pywebviewFullPath") for f in files]
        dropped = [p for p in found if p]
        unresolved = [f.get("name") for f, p in zip(files, found) if not p]
        logger.info(f"Dropped {len(files)} item(s): {dropped}" + (f", no path for {unresolved}" if unresolved else ""))
        window.evaluate_js(f"window.Drop && Drop.receive({json.dumps(dropped)}, {json.dumps(unresolved)})")

    def on_loaded() -> None:
        # Page (re)loaded: its JS listeners are gone and pywebview starts a fresh
        # element table, so attach ours again (no double handlers).
        window.dom.document.events.drop += DOMEventHandler(on_drop, prevent_default=True, stop_propagation=False)

    def on_closing() -> bool | None:
        busy = app.queue.running and app.queue.current_id
        if busy and os.name == "nt":
            ok = window.create_confirmation_dialog(
                "Quit HandBroken?",
                "A file is being encoded. Quitting cancels it; the original stays untouched "
                "and the file goes back to the queue for next time.")
            if not ok:
                return False
        return None

    window.events.loaded += on_loaded
    window.events.closing += on_closing

    # If the web engine never comes up (e.g. WebView2 "resource in use" right
    # after a crash), don't leave an empty window: close it and let app.py fall
    # back to the browser.
    failed = threading.Event()

    def watchdog() -> None:
        if not window.events.loaded.wait(LOAD_TIMEOUT):
            logger.error(f"App window didn't load within {LOAD_TIMEOUT}s")
            failed.set()
            try:
                window.destroy()
            except Exception:
                pass

    threading.Thread(target=watchdog, name="window-watchdog", daemon=True).start()

    storage = paths.STATE_DIR / "webview"
    storage.mkdir(parents=True, exist_ok=True)
    try:
        # private_mode=False keeps localStorage (last folder, last scan) between launches
        webview.start(private_mode=False, storage_path=str(storage))
    finally:
        server.stop_app(app)
        httpd.shutdown()
        httpd.server_close()
    if failed.is_set():
        raise RuntimeError("the app window didn't start")


def message(title: str, text: str) -> None:
    """Small native message box (Windows); stdout elsewhere."""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)   # MB_ICONINFORMATION
            return
        except Exception:
            pass
    print(f"{title}: {text}", flush=True)
