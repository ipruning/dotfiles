#!/usr/bin/python3
"""Emit OSC 7577 (Program Resume Protocol) records on behalf of AI CLIs.

Shared reporter for Antigravity (hooks.json / statusline.py), Codex
(hooks.json), and Amp (plugins/rex-resume.ts). Stdlib-only and compatible with
macOS /usr/bin/python3 (3.9+) and Linux /usr/bin/python3.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
AMP_THREAD_RE = re.compile(
    r"^T-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
PS_BIN = shutil.which("ps") or "/bin/ps"
_PS_ERRORS = (OSError, subprocess.SubprocessError)
_JSON_ERRORS = (OSError, ValueError)
_RUN_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def _ps_info(pid: int) -> tuple[int, str, str] | None:
    """Return (ppid, tty, args) for pid in a single ps invocation, or None."""
    try:
        out = subprocess.check_output(
            [PS_BIN, "-o", "ppid=,tty=,args=", "-p", str(pid)],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except _PS_ERRORS:
        return None
    if not out:
        return None
    parts = out.split(None, 2)
    if len(parts) < 3:
        return None
    try:
        ppid = int(parts[0])
    except ValueError:
        return None
    return ppid, parts[1], parts[2].strip()


def _resolve_tty(tty: str) -> str | None:
    if not tty or tty in ("?", "??"):
        return None
    candidates = [f"/dev/{tty}"]
    if not tty.startswith("tty") and not tty.startswith("pts/"):
        candidates.append(f"/dev/tty{tty}")
    for path in candidates:
        try:
            st = Path(path).stat()
            if stat.S_ISCHR(st.st_mode):
                return path
        except OSError:
            continue
    return None


def _split_args(raw: str) -> list[str]:
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _is_interactive_owner(agent: str, tokens: list[str]) -> bool:
    if not tokens:
        return True
    rest = tokens[1:]

    if agent == "amp":
        # Amp runs plugins as `amp run .../plugin-runtime.ts <plugin>`
        if rest and rest[0] == "run":
            return False
        for tok in rest:
            if tok == "--":
                break
            if tok in ("-x", "--execute", "--no-tui") or tok.startswith("--execute="):
                return False
        return True

    if agent == "agy":
        if rest and rest[0] == "acp":
            return False
        for tok in rest:
            if tok in ("--", "-i", "--prompt-interactive"):
                break
            if tok in ("-p", "--print", "--prompt") or tok.startswith((
                "--print=",
                "--prompt=",
            )):
                return False
        return True

    if agent == "codex":
        return not (
            rest and rest[0] in ("exec", "e", "app-server", "mcp-server", "review")
        )

    return True


def _find_owner(agent: str, start_pid: int) -> tuple[int, str] | None:
    """Walk ancestor processes to find the interactive CLI (pid, tty_path)."""
    pid = start_pid
    seen = set()
    for _ in range(16):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        info = _ps_info(pid)
        if not info:
            break
        ppid, tty, raw_args = info
        tty_path = _resolve_tty(tty)
        if tty_path:
            tokens = _split_args(raw_args)
            argv0_base = Path(tokens[0]).name if tokens else ""
            if argv0_base == agent and _is_interactive_owner(agent, tokens):
                return pid, tty_path
        pid = ppid
    return None


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) <= 0x1F or 0x7F <= ord(ch) <= 0x9F for ch in value)


def _b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode("ascii")


def _emit_osc7577(
    tty_path: str,
    owner_pid: int,
    argv: list[str],
    token: str,
    cwd: str | None = None,
) -> bool:
    if not argv or any(_has_control_chars(a) for a in argv):
        return False
    parts = [
        f"pid={owner_pid}",
        f"time={int(time.time())}",
        "argv=" + ",".join(_b64(a) for a in argv),
    ]
    if (
        cwd
        and Path(cwd).is_absolute()
        and Path(cwd).is_dir()
        and not _has_control_chars(cwd)
    ):
        parts.append(f"cwd={_b64(cwd)}")
    body = ":".join(parts)
    mac = hashlib.sha256(f"{body}:{token}".encode()).hexdigest()
    seq = f"\x1b]7577;{body}:mac={mac}\x1b\\".encode("ascii")

    fd = os.open(tty_path, os.O_WRONLY | os.O_NOCTTY)
    try:
        view = memoryview(seq)
        total = 0
        while total < len(seq):
            written = os.write(fd, view[total:])
            if written <= 0:
                return False
            total += written
    finally:
        os.close(fd)
    return True


def _read_stdin_json() -> dict[str, object]:
    if sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return {}
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except _JSON_ERRORS:
        return {}


def _run(
    agent: str,
    explicit_id: str | None,
    explicit_cwd: str | None,
    start_pid: int,
) -> bool:
    token = os.environ.get("OSC7577_TOKEN")
    if not token:
        return False

    payload: dict[str, object] = {} if explicit_id else _read_stdin_json()

    if agent == "agy":
        conv_id = explicit_id or payload.get("conversationId")
        if not isinstance(conv_id, str) or not UUID_RE.match(conv_id):
            return False
        argv = ["agy", "--resume", conv_id]
        cwd_val = explicit_cwd or payload.get("cwd")
    elif agent == "codex":
        session_id = explicit_id or payload.get("session_id")
        if not isinstance(session_id, str) or not UUID_RE.match(session_id):
            return False
        argv = ["codex", "resume", session_id]
        cwd_val = explicit_cwd or payload.get("cwd")
    elif agent == "amp":
        thread_id = explicit_id or payload.get("thread_id")
        if not isinstance(thread_id, str) or not AMP_THREAD_RE.match(thread_id):
            return False
        argv = ["amp", "threads", "continue", thread_id]
        cwd_val = explicit_cwd or payload.get("cwd")
    else:
        return False

    owner = _find_owner(agent, start_pid)
    if not owner:
        return False
    owner_pid, tty_path = owner
    cwd = cwd_val if isinstance(cwd_val, str) else None
    return _emit_osc7577(tty_path, owner_pid, argv, token, cwd=cwd)


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("agent", choices=["agy", "codex", "amp"])
    parser.add_argument("--id", dest="explicit_id", default=None)
    parser.add_argument("--cwd", dest="explicit_cwd", default=None)
    parser.add_argument("--pid", dest="start_pid", type=int, default=0)
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--strict-exit", action="store_true")
    args = parser.parse_args()

    emitted = False
    try:
        start_pid = args.start_pid if args.start_pid > 1 else os.getppid()
        emitted = _run(args.agent, args.explicit_id, args.explicit_cwd, start_pid)
    except _RUN_ERRORS:
        emitted = False

    if args.agent == "agy" and not args.quiet:
        sys.stdout.write("{}\n")
        sys.stdout.flush()
    if args.strict_exit and not emitted:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
