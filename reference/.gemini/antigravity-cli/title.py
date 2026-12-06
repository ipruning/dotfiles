#!/usr/bin/python3
"""Print a static terminal title for Antigravity CLI (OSC 2 via settings.json `title`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _short_dir(path: str | None) -> str:
    if not path:
        return ""
    trimmed = path.rstrip("/")
    if not trimmed:
        return "/"
    home = str(Path.home()).rstrip("/")
    if home and trimmed == home:
        return "~"
    return Path(trimmed).name or "/"


def main() -> None:
    try:
        state = json.load(sys.stdin)
    except (OSError, ValueError):
        return
    if not isinstance(state, dict):
        return

    raw_title = state.get("conversation_title")
    title = " ".join(raw_title.split()) if isinstance(raw_title, str) else ""
    if title:
        print(title)
        return

    workspace = state.get("workspace")
    cwd = state.get("cwd") or (
        workspace.get("current_dir") if isinstance(workspace, dict) else None
    )
    short = _short_dir(cwd if isinstance(cwd, str) else None)
    print(f"agy@{short}" if short else "agy")


if __name__ == "__main__":
    main()
