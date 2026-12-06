#!/usr/bin/python3

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile


def _report_rex_resume(state: dict) -> None:
    if not os.environ.get("OSC7577_TOKEN"):
        return
    conv_id = state.get("conversation_id") or state.get("session_id")
    if not isinstance(conv_id, str) or not conv_id:
        return
    reporter = os.path.expanduser("~/.config/rex/osc7577-report.py")
    if not os.path.isfile(reporter):
        return

    workspace = state.get("workspace") or {}
    cwd = state.get("cwd") or (
        workspace.get("current_dir") if isinstance(workspace, dict) else None
    )
    cwd_str = cwd if isinstance(cwd, str) else ""
    ppid = os.getppid()
    cache_key = f"{conv_id}\t{cwd_str}"

    cache_dir = os.path.join(tempfile.gettempdir(), f"rex-osc7577-{os.getuid()}")
    cache_file = os.path.join(cache_dir, f"agy-{ppid}.state")
    try:
        with open(cache_file, "r", encoding="utf-8") as fh:
            if fh.read() == cache_key:
                return
    except OSError:
        pass

    cmd = [
        "/usr/bin/python3",
        reporter,
        "agy",
        "--quiet",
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
            os.makedirs(cache_dir, mode=0o700, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as fh:
                fh.write(cache_key)
    except Exception:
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
    print(f"{model_name} · Context {context_usage} · Quota min {quota} · Queue {queued}")


if __name__ == "__main__":
    main()
