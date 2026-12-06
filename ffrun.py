"""
ffrun.py — run ffmpeg with machine-readable progress, cancellation and a
captured stderr tail. Shared by the transcoder, the preview engine and the UI.
"""

import collections
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

logger = logging.getLogger(__name__)

# AMF loads onnxruntime and spams stderr with CPU topology lines — not useful in error reports
_NOISE = re.compile(r"onnxruntime|consist of logical processors|^\s*\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ \[V:")

# Hide console windows for child processes on Windows (matters for the packaged app)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


@dataclass
class FFResult:
    returncode: int
    cancelled: bool = False
    aborted_reason: str = ""
    stderr_tail: list[str] = field(default_factory=list)
    stalled: bool = False
    progressed: bool = False      # ffmpeg reported any encoded output time
    attempts: int = 1
    output: str | None = None     # output file actually written (run_retry may rename)

    @property
    def ok(self) -> bool:
        return (self.returncode == 0 and not self.cancelled and not self.aborted_reason
                and not self.stalled)

    def error_text(self, lines: int = 6) -> str:
        return "\n".join(self.stderr_tail[-lines:])


def run(cmd: list[str], *,
        duration: float | None = None,
        on_progress: Callable[[dict], None] | None = None,
        cancel: threading.Event | None = None,
        watchdog: Callable[[], str | None] | None = None,
        stall_timeout: float = 30.0) -> FFResult:
    """
    Run an ffmpeg command. `cmd[0]` must be the ffmpeg executable.

    duration     total media seconds being encoded (for percent / ETA)
    on_progress  called ~2x/second with {percent, out_time, fps, speed, eta_sec, size_bytes}
    cancel       set it to stop ffmpeg; result.cancelled will be True
    watchdog     called with each progress tick; return a reason string to abort
    stall_timeout  kill ffmpeg if the encoded timestamp doesn't advance for this long
    """
    full = [cmd[0], "-hide_banner", "-nostdin", "-nostats",
            "-progress", "pipe:1", "-stats_period", "0.5", *cmd[1:]]
    if "-loglevel" not in cmd and "-v" not in cmd:
        full[1:1] = ["-loglevel", "warning"]

    proc = subprocess.Popen(
        full,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        creationflags=_NO_WINDOW,
    )

    tail: collections.deque[str] = collections.deque(maxlen=60)
    last_activity = [time.monotonic()]
    stalled = [False]

    def _drain_stderr():
        # NB: stderr does NOT count as activity — a hung av1_amf session can keep
        # emitting onnxruntime noise while encoding nothing.
        for line in proc.stderr:
            line = line.rstrip()
            if line and not _NOISE.search(line):
                tail.append(line)

    state = {"aborted": "", "progressed": False}

    def _stop():
        try:
            proc.terminate()
        except OSError:
            pass

    def _read_stdout():
        block: dict[str, str] = {}
        last_out = -1.0
        for line in proc.stdout:
            key, _, val = line.strip().partition("=")
            if not key:
                continue
            block[key] = val
            if key != "progress":
                continue
            # one complete progress block
            info = _parse_block(block, duration)
            block = {}
            # Activity = encoded time actually advancing. A wedged av1_amf session
            # keeps printing progress blocks every 0.5 s with a frozen out_time.
            if info["out_time"] > last_out or info["done"]:
                last_out = info["out_time"]
                last_activity[0] = time.monotonic()
            if info["out_time"] > 0:
                state["progressed"] = True
            if on_progress:
                try:
                    on_progress(info)
                except Exception:
                    pass
            if watchdog and not state["aborted"]:
                reason = watchdog()
                if reason:
                    state["aborted"] = reason
                    _stop()

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err.start()
    t_out.start()

    # Supervise from this thread, so a wedged ffmpeg (prints nothing, ignores
    # kill while stuck in the GPU driver) can never block the caller forever.
    # Progress blocks normally arrive every 0.5 s → long silence = hung.
    stopped_at = None
    abandoned = False
    while t_out.is_alive() or proc.poll() is None:
        t_out.join(0.5)
        now = time.monotonic()
        if stopped_at is None:
            if cancel is not None and cancel.is_set():
                stopped_at = now
            elif now - last_activity[0] > stall_timeout:
                stalled[0] = True
                stopped_at = now
            if stopped_at is not None:
                _stop()
        elif proc.poll() is None and now - stopped_at > 3:
            try:
                proc.kill()
            except OSError:
                pass
            if now - stopped_at > 10:
                # Still alive after kill → stuck in a driver call. Give up on it;
                # Windows reaps it once the driver lets go.
                abandoned = True
                logger.warning(f"  ffmpeg (pid {proc.pid}) did not exit after kill — abandoning it")
                break
        elif proc.poll() is not None and now - stopped_at > 3:
            break   # process gone; reader thread may still hold a dead pipe

    t_err.join(timeout=2)
    cancelled = cancel is not None and cancel.is_set()
    if stalled[0]:
        tail.append(f"ffmpeg stopped responding for {stall_timeout:.0f}s and was killed")
    rc = proc.poll()
    return FFResult(rc if rc is not None else -1, cancelled, state["aborted"], list(tail),
                    stalled[0] or abandoned, state["progressed"])


def run_retry(cmd: list[str], *, retries: int = 2, **kw) -> FFResult:
    """
    ffrun.run, retried when ffmpeg died or hung before encoding anything.

    av1_amf with preanalysis crashes (0xC0000409) or wedges at init in roughly
    1 of 10 sessions on RDNA3 (driver 32.0.32029, Nov 2026), independent of
    spacing between sessions. A wedged process can keep its output file open
    after being killed, so each retry writes to a fresh file name
    (<stem>_r2<ext> …) — use result.output for the file actually produced.
    Real errors (bad options) also fail without progress; retrying those costs ~1 s.
    """
    out = cmd[-1]
    res = run(cmd, **kw)
    res.output = out
    attempt = 1
    while (not res.ok and not res.cancelled and not res.aborted_reason
           and not res.progressed and attempt <= retries):
        attempt += 1
        logger.warning(f"  ffmpeg {'hung' if res.stalled else f'failed (exit {res.returncode})'} "
                       f"before encoding started — retrying ({attempt}/{retries + 1})")
        time.sleep(0.5)
        p = os.path.splitext(out)
        retry_out = f"{p[0]}_r{attempt}{p[1]}"
        res = run([*cmd[:-1], retry_out], **kw)
        res.output = retry_out
    res.attempts = attempt
    return res


def _parse_block(b: dict, duration: float | None) -> dict:
    def _f(k, default=0.0):
        try:
            return float(b.get(k, "").rstrip("x") or default)
        except ValueError:
            return default

    out_us = _f("out_time_us") or _f("out_time_ms")   # out_time_ms is actually µs
    out_time = max(0.0, out_us / 1_000_000)
    speed = _f("speed")
    pct = None
    eta = None
    if duration and duration > 0:
        pct = min(100.0, out_time / duration * 100)
        if speed > 0:
            eta = max(0.0, (duration - out_time) / speed)
    return {
        "percent":    pct,
        "out_time":   out_time,
        "fps":        _f("fps"),
        "speed":      speed,
        "eta_sec":    eta,
        "size_bytes": int(_f("total_size")),
        "done":       b.get("progress") == "end",
    }


def run_simple(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    """Run a short ffmpeg/ffprobe command, capturing output (UTF-8 safe, no console window)."""
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, creationflags=_NO_WINDOW)
