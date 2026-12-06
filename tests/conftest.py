"""Shared fixtures for repository behavior tests."""

from __future__ import annotations

import contextlib
import importlib
import io
import os
import subprocess
import sys
from functools import cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def mackup_cfg(applications: str = "") -> str:
    """Return a minimal Mackup storage config selecting the given applications."""
    return (
        "[storage]\nengine = file_system\npath = dotfiles\n"
        f"directory = reference\n[applications_to_sync]\n{applications}"
    )


@cache
def _uv_environment() -> tuple[str, str]:
    uv_dir = Path(
        subprocess.run(
            ["mise", "which", "uv"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip(),
    ).parent
    uv_cache = subprocess.run(
        [uv_dir / "uv", "cache", "dir"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return str(uv_dir), uv_cache


def run_scripts_module(
    module: str,
    home: Path,
    *arguments: str,
    with_uv: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a scripts.<module> CLI as a subprocess against an isolated home."""
    environment = os.environ.copy()
    environment["HOME"] = str(home)
    environment["XDG_CONFIG_HOME"] = str(home / ".config")
    if with_uv:
        uv_dir, uv_cache = _uv_environment()
        environment["PATH"] = f"{uv_dir}{os.pathsep}{environment['PATH']}"
        environment["UV_CACHE_DIR"] = uv_cache
    return subprocess.run(
        [sys.executable, "-m", f"scripts.{module}", *arguments],
        cwd=REPO_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )


def run_module_inprocess(
    module: str,
    home: Path,
    *arguments: str,
    env_updates: dict[str, str | None] | None = None,
    repo_root: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run scripts.<module> in-process with isolated HOME/env and captured output."""
    loaded = importlib.import_module(f"scripts.{module}")
    saved_env = os.environ.copy()
    stdout = io.StringIO()
    stderr = io.StringIO()
    returncode = 0
    try:
        os.environ["HOME"] = str(home)
        os.environ["XDG_CONFIG_HOME"] = str(home / ".config")
        if env_updates:
            for key, value in env_updates.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                if repo_root is not None and hasattr(loaded, "run_cli"):
                    result = loaded.run_cli(
                        list(arguments), home=home, repo_root=repo_root
                    )
                else:
                    result = loaded.main(list(arguments))
                returncode = result[0] if isinstance(result, tuple) else int(result)
            except SystemExit as exit_signal:
                code = exit_signal.code
                if code is None:
                    returncode = 0
                elif isinstance(code, int):
                    returncode = code
                else:
                    stderr.write(f"{code}\n")
                    returncode = 1
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
    return subprocess.CompletedProcess(
        [sys.executable, "-m", f"scripts.{module}", *arguments],
        returncode,
        stdout.getvalue(),
        stderr.getvalue(),
    )
