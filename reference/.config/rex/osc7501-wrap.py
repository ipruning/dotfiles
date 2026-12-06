#!/usr/bin/python3
"""Run any command while reporting OSC 7501 (Program Status Protocol) to Rex.

Writes escape sequences directly to /dev/tty so command stdout/stderr stay
untouched even when piped. Cancellation contract: interactive users send
foreground process-group Ctrl-C (SIGINT), while programmatic callers should
cancel the wrapper with SIGTERM (unconditionally forwarded to the child).
Stdlib-only and Python 3.9+ compatible.
"""

from __future__ import annotations

import base64
import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def _b64(text: str) -> str:
    cleaned = "".join(
        ch if not (ord(ch) <= 0x1F or 0x7F <= ord(ch) <= 0x9F) else " " for ch in text
    ).strip()
    return base64.b64encode(cleaned[:512].encode()).decode("ascii")


def _safe_app(name: str) -> str:
    filtered = "".join(
        ch
        for ch in Path(name).name
        if ch.isascii() and (ch.isalnum() or ch in ("-", "_", "."))
    )
    return filtered[:64] or "cmd"


def _emit(state: str, app: str, msg: str, title: str | None = None) -> None:
    parts = [f"state={state}", f"app={app}"]
    if title:
        parts.append(f"title={_b64(title)}")
    if msg:
        parts.append(f"msg={_b64(msg)}")
    seq = f"\x1b]7501;{':'.join(parts)}\x1b\\".encode("ascii")
    try:
        fd = os.open("/dev/tty", os.O_WRONLY | os.O_NOCTTY)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.write(fd, seq)
    finally:
        os.close(fd)


def _fmt_elapsed(seconds: float) -> str:
    sec = round(seconds)
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m {rem}s" if rem else f"{mins}m"
    hours, rem_mins = divmod(mins, 60)
    return f"{hours}h {rem_mins}m" if rem_mins else f"{hours}h"


def _parse(argv: list[str]) -> tuple[str | None, str | None, list[str]]:
    app: str | None = None
    title: str | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            return app, title, argv[i + 1 :]
        if arg in ("-a", "--app") and i + 1 < len(argv):
            app = argv[i + 1]
            i += 2
            continue
        if arg in ("-t", "--title") and i + 1 < len(argv):
            title = argv[i + 1]
            i += 2
            continue
        if arg in ("-h", "--help"):
            print("Usage: rxs [--app NAME] [--title TEXT] [--] COMMAND [ARGS...]")
            raise SystemExit(0)
        break
    return app, title, argv[i:]


def main() -> int:
    app_arg, title, cmd = _parse(sys.argv[1:])
    if not cmd:
        print(
            "Usage: rxs [--app NAME] [--title TEXT] [--] COMMAND [ARGS...]",
            file=sys.stderr,
        )
        return 2

    app = _safe_app(app_arg or cmd[0])
    # Never echo full argv into Rex Activity unless the caller explicitly passes --title.
    display = title or Path(cmd[0]).name or app
    start = time.monotonic()
    _emit("working", app, display, title=title)

    try:
        proc = subprocess.Popen(cmd)
    except OSError as exc:
        _emit(
            "error",
            app,
            f"{display} failed to start ({exc.strerror or exc})",
            title=title,
        )
        print(f"rxs: {cmd[0]}: {exc.strerror or exc}", file=sys.stderr)
        return 126 if isinstance(exc, PermissionError) else 127

    def _is_foreground_tty() -> bool:
        for fd in (0, 1, 2):
            try:
                if os.isatty(fd) and os.tcgetpgrp(fd) == os.getpgrp():
                    return True
            except OSError:
                continue
        return False

    def _forward_signal(signum: int, _frame: object) -> None:
        if proc.poll() is not None:
            return
        if signum == signal.SIGINT:
            try:
                same_pgrp = os.getpgid(proc.pid) == os.getpgrp()
            except OSError:
                same_pgrp = False
            # Interactive Ctrl-C already delivers SIGINT to the whole foreground
            # process group; skip forwarding to avoid double-signaling the child.
            if same_pgrp and _is_foreground_tty():
                return
        with contextlib.suppress(OSError):
            proc.send_signal(signum)

    prev_int = signal.signal(signal.SIGINT, _forward_signal)
    prev_term = signal.signal(signal.SIGTERM, _forward_signal)
    try:
        rc = proc.wait()
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)

    elapsed = _fmt_elapsed(time.monotonic() - start)
    if rc == 0:
        _emit("done", app, f"{display} ({elapsed})", title=title)
    elif rc < 0:
        _emit(
            "error", app, f"{display} killed by signal {-rc} ({elapsed})", title=title
        )
        return 128 + (-rc)
    else:
        _emit("error", app, f"{display} failed (exit {rc}, {elapsed})", title=title)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
