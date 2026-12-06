"""Shared ownership policy for the mise executable."""

from __future__ import annotations

import os
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import cast

from .host_policy import configured_mise_path

MISE_RELATIVE_PATH = Path(".local/bin/mise")
PREFERRED_GITHUB_USERS = ("alex-jhs",)


def canonical_mise_path(home: Path) -> Path:
    return configured_mise_path(home) or home / MISE_RELATIVE_PATH


def canonical_mise_executable(home: Path) -> str | None:
    """Return the owner-selected mise binary when it is an executable file."""
    executable = canonical_mise_path(home)
    try:
        if not executable.is_file():
            return None
        if not os.access(executable, os.X_OK):
            return None
    except OSError:
        return None
    return str(executable)


def canonical_mise_environment(home: Path) -> dict[str, str]:
    """Return an environment where mise cannot choose another owner from PATH."""
    environment = os.environ.copy()
    canonical_directory = str(canonical_mise_path(home).parent)
    current_entries = environment.get("PATH", "").split(os.pathsep)
    environment["PATH"] = os.pathsep.join(
        [
            canonical_directory,
            *[
                entry
                for entry in current_entries
                if entry and entry != canonical_directory
            ],
        ],
    )
    return environment


def mise_github_environment(home: Path) -> dict[str, str]:
    """Return canonical mise env with a dynamic gh token when no static token is set."""
    environment = canonical_mise_environment(home)
    if environment.get("MISE_GITHUB_TOKEN") or environment.get("GH_TOKEN"):
        return environment
    gh = shutil.which("gh", path=environment.get("PATH", ""))
    if gh is None:
        return environment
    candidates: list[list[str]] = [
        [gh, "auth", "token", "--user", user] for user in PREFERRED_GITHUB_USERS
    ]
    candidates.append([gh, "auth", "token"])
    for command in candidates:
        try:
            completed = subprocess.run(
                command,
                env=environment,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except OSError, subprocess.TimeoutExpired:
            continue
        token = completed.stdout.strip()
        if completed.returncode == 0 and token:
            environment["MISE_GITHUB_TOKEN"] = token
            break
    return environment


def parse_tool_declaration(
    config_path: Path,
    *,
    required: bool = True,
    document: dict[str, object] | None = None,
) -> tuple[frozenset[str], dict[str, str]]:
    """Parse [tools], [alias], and [tool_alias] from a mise TOML config."""
    if document is None:
        try:
            with config_path.open("rb") as config_file:
                document = cast(dict[str, object], tomllib.load(config_file))
        except FileNotFoundError:
            if required:
                raise ValueError(f"{config_path} is missing") from None
            return frozenset[str](), {}
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise ValueError(
                f"{config_path} cannot be read as TOML: {error}"
            ) from error
    tools = document.get("tools", {})
    if not isinstance(tools, dict):
        raise ValueError(f"{config_path} [tools] must be a table")
    backend_aliases: dict[str, str] = {}
    for section in ("alias", "tool_alias"):
        aliases = document.get(section, {})
        if not isinstance(aliases, dict):
            raise ValueError(f"{config_path} [{section}] must be a table")
        for alias, value in aliases.items():
            if not isinstance(alias, str):
                raise ValueError(f"{config_path} [{section}] keys must be strings")
            backend_aliases.pop(alias, None)
            backend = value.get("backend") if isinstance(value, dict) else value
            if backend is None:
                continue
            if not isinstance(backend, str):
                raise ValueError(f"{config_path} [{section}] backends must be strings")
            backend_aliases[alias] = backend
    tool_names: set[str] = set()
    for tool in tools:
        if not isinstance(tool, str):
            raise ValueError(f"{config_path} [tools] keys must be strings")
        tool_names.add(tool)
    return frozenset(tool_names), backend_aliases
