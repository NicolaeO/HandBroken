"""
app.py — HandBroken entry point (also the PyInstaller entry for the portable build).

  handbroken                      start the web UI (opens your browser)
  handbroken --port 9000          different port
  handbroken --host 0.0.0.0       reachable from your LAN (access token printed)
  handbroken --no-browser         don't open a browser tab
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
    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.WARNING)            # keep the console quiet; UI has a log panel
    sh.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(fh)
    root.addHandler(sh)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in CLI_COMMANDS:
        import run
        run.main(sys.argv[1:])
        return

    parser = argparse.ArgumentParser(prog="handbroken", description="HandBroken — batch AV1 transcoder UI")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1 = this PC only)")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--no-browser", action="store_true", help="Don't open a browser tab")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args()

    import server
    if args.version:
        print(server.VERSION)
        return
    _setup_logging()
    server.serve(args.host, args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
