#!/usr/bin/python3

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_SUBPROCESS_ERRORS = (OSError, subprocess.SubprocessError)


def _xdg_dir(env_name: str, default_rel: str) -> Path:
    raw = os.environ.get(env_name, "").strip()
    return Path(raw).expanduser() if raw else Path(default_rel).expanduser()


def _write_cache_atomic(cache_dir: Path, cache_file: Path, value: str) -> None:
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if cache_dir.is_symlink():
        return
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(cache_dir),
            prefix=".agy-",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(value)
        tmp_path.replace(cache_file)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def _report_rex_resume(state: dict) -> None:
    if not os.environ.get("OSC7577_TOKEN"):
        return
    conv_id = state.get("conversation_id") or state.get("session_id")
    if not isinstance(conv_id, str) or not conv_id:
        return
    reporter = _xdg_dir("XDG_CONFIG_HOME", "~/.config") / "rex" / "osc7577-report.py"
    if not reporter.is_file():
        return

    workspace = state.get("workspace") or {}
    cwd = state.get("cwd") or (
        workspace.get("current_dir") if isinstance(workspace, dict) else None
    )
    cwd_str = cwd if isinstance(cwd, str) else ""
    ppid = os.getppid()
    cache_key = f"{conv_id}\t{cwd_str}"

    cache_dir = _xdg_dir("XDG_CACHE_HOME", "~/.cache") / "rex-osc7577"
    cache_file = cache_dir / f"agy-{ppid}.state"
    try:
        if (
            not cache_dir.is_symlink()
            and not cache_file.is_symlink()
            and cache_file.read_text(encoding="utf-8") == cache_key
        ):
            return
    except OSError:
        pass

    cmd = [
        "/usr/bin/python3",
        str(reporter),
        "agy",
        "--quiet",
        "--strict-exit",
        "--id",
        conv_id,
        "--pid",
        str(ppid),
    ]
    if cwd_str:
        cmd.extend(["--cwd", cwd_str])
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
        if res.returncode == 0:
            _write_cache_atomic(cache_dir, cache_file, cache_key)
    except _SUBPROCESS_ERRORS:
        pass


def main() -> None:
    state = json.load(sys.stdin)
    _report_rex_resume(state)

    model = state.get("model") or {}
    model_name = model.get("display_name") or model.get("id") or "Model —"
    effort = model.get("effort")
    if effort and not model_name.casefold().endswith(f"({effort.casefold()})"):
        model_name = f"{model_name} ({effort})"

    context = state.get("context_window") or {}
    used = context.get("used_percentage")
    context_usage = f"{used:.1f}%" if isinstance(used, (int, float)) else "—"

    quotas = state.get("quota") or {}
    remaining = [
        bucket["remaining_fraction"]
        for bucket in quotas.values()
        if not bucket.get("disabled")
        and isinstance(bucket.get("remaining_fraction"), (int, float))
    ]
    quota = f"{min(remaining):.0%}" if remaining else "—"

    queued = state.get("pending_input_count", 0)
    print(
        f"{model_name} · Context {context_usage} · Quota min {quota} · Queue {queued}"
    )


if __name__ == "__main__":
    main()
