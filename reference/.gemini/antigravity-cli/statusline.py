#!/usr/bin/python3

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_SUBPROCESS_ERRORS = (OSError, subprocess.SubprocessError)
_PARSE_ERRORS = (OSError, ValueError, TypeError)
_BACKOFF_SCHEDULE = (5.0, 15.0, 30.0, 60.0)
_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60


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


def _prune_stale_cache(cache_dir: Path, now: float, keep_names: frozenset[str]) -> None:
    if cache_dir.is_symlink() or not cache_dir.is_dir():
        return
    try:
        with os.scandir(cache_dir) as entries:
            for entry in entries:
                name = entry.name
                if name in keep_names or not name.startswith("agy-"):
                    continue
                if not name.endswith((".state", ".fail")):
                    continue
                if entry.is_symlink():
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if now - st.st_mtime > _CACHE_TTL_SECONDS:
                    with contextlib.suppress(OSError):
                        Path(entry.path).unlink(missing_ok=True)
    except OSError:
        pass


def _read_fail_state(fail_file: Path, cache_key: str) -> tuple[int, float]:
    try:
        if fail_file.is_symlink():
            return 0, 0.0
        data = json.loads(fail_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("key") == cache_key:
            return int(data["count"]), float(data["retry_after"])
    except _PARSE_ERRORS:
        pass
    return 0, 0.0


def _report_rex_resume(state: dict) -> None:
    token = os.environ.get("OSC7577_TOKEN")
    if not token:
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
    token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
    cache_key = f"{conv_id}\t{cwd_str}\t{token_hash}"

    cache_dir = _xdg_dir("XDG_CACHE_HOME", "~/.cache") / "rex-osc7577"
    cache_file = cache_dir / f"agy-{ppid}.state"
    fail_file = cache_dir / f"agy-{ppid}.fail"
    try:
        if (
            not cache_dir.is_symlink()
            and not cache_file.is_symlink()
            and cache_file.read_text(encoding="utf-8") == cache_key
        ):
            return
    except OSError:
        pass

    now = time.time()
    fail_count, retry_after = _read_fail_state(fail_file, cache_key)
    if fail_count > 0 and now < retry_after:
        return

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
    succeeded = False
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
        succeeded = res.returncode == 0
    except _SUBPROCESS_ERRORS:
        succeeded = False

    with contextlib.suppress(OSError):
        if succeeded:
            _write_cache_atomic(cache_dir, cache_file, cache_key)
            if not fail_file.is_symlink():
                fail_file.unlink(missing_ok=True)
            _prune_stale_cache(
                cache_dir, now, frozenset({cache_file.name, fail_file.name})
            )
        else:
            next_count = fail_count + 1
            delay = _BACKOFF_SCHEDULE[min(next_count - 1, len(_BACKOFF_SCHEDULE) - 1)]
            _write_cache_atomic(
                cache_dir,
                fail_file,
                json.dumps({
                    "key": cache_key,
                    "count": next_count,
                    "retry_after": round(now + delay, 3),
                }),
            )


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
