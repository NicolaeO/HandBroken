"""
app.py — HandBroken entry point (also the PyInstaller entry for the portable build).

  handbroken                      start the UI in its own window (drag and drop files/folders)
  handbroken --browser            use your web browser instead of the app window
  handbroken --port 9000          different port
  handbroken --host 0.0.0.0       reachable from your LAN (access token printed; browser only)
  handbroken --no-browser         server only (no window, no browser tab)
  handbroken scan|encode|run|clean|revert|preview ...   the classic CLI (see run.py)
"""

import argparse
import logging
import sys
from datetime import datetime

CLI_COMMANDS = {"scan", "encode", "run", "clean", "revert", "preview"}


def _setup_logging() -> None:
    import paths
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    paths.LOGS_DIR.mkdir(exist_ok=True)
    log_file = paths.LOGS_DIR / f"app_{datetime.now():%Y-%m-%d_%H-%M-%S}.log"
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(fh)
    if sys.stdout is not None:              # None in the windowed (no-console) build
        sh = logging.StreamHandler(sys.stdout)
        sh.setLevel(logging.WARNING)        # keep the console quiet; UI has a log panel
        sh.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        root.addHandler(sh)


def _running_instance() -> str | None:
    """URL of a HandBroken UI already running from this data folder, if any."""
    import json
    import urllib.request

    import paths
    try:
        info = json.loads((paths.STATE_DIR / "instance.json").read_text(encoding="utf-8"))
        url = info["url"]
        with urllib.request.urlopen(url + "api/state", timeout=2) as r:
            if "version" in json.loads(r.read().decode("utf-8")):
                return url
    except Exception:
        pass
    return None


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in CLI_COMMANDS:
        import run
        run.main(sys.argv[1:])
        return

    parser = argparse.ArgumentParser(prog="handbroken", description="HandBroken — batch AV1 transcoder UI")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1 = this PC only)")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--browser", action="store_true",
                        help="Open the UI in your web browser instead of its own window")
    parser.add_argument("--no-browser", action="store_true", help="Server only: no window, no browser tab")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args()

    import server
    if args.version:
        print(server.VERSION)
        return
    _setup_logging()

    local = args.host in ("127.0.0.1", "localhost", "::1")
    running = _running_instance()
    if running and local:
        # One app per data folder: two would run two encode queues over the same files.
        if args.browser:
            import webbrowser
            webbrowser.open(running)
        else:
            import desktop
            desktop.message("HandBroken", "HandBroken is already running.\n\n"
                            f"Switch to its window, or open {running} in a browser.")
        return
    if local and not (args.browser or args.no_browser):
        import desktop
        if desktop.available():
            httpd, url, app = server.start_server(args.host, args.port)
            try:
                desktop.run(httpd, url, app, server.VERSION)
                return
            except Exception as e:
                # No usable GUI backend (e.g. Linux without GTK/Qt WebKit) → browser
                logging.getLogger(__name__).warning(f"Couldn't open the app window ({e}); using the browser")
                print(f"  Couldn't open the app window ({e}).\n  Opening in your browser instead.", flush=True)
                httpd.server_close()
        else:
            print("  pywebview isn't installed, so the UI opens in your browser.\n"
                  "  For the app window (and drag and drop): pip install pywebview", flush=True)
    server.serve(args.host, args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
