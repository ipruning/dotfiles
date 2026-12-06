"""Read-only host inspection (`check`) and aggregated health check (`doctor`)."""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from .common import (
    REPO_ROOT,
    ExecutableFinder,
    HostPolicyError,
    canonical_mise_executable,
    canonical_mise_path,
    expand_home,
    load_host_policy,
)
from .lint import host_bound_paths, lint_repo
from .sync import inspect_drift

HOME_LINK_SKIP_DIRS = frozenset({
    "Applications",
    "Desktop",
    "Documents",
    "Downloads",
    "Library",
    "Movies",
    "Music",
    "Pictures",
    "Public",
    "Developer",
    ".Trash",
    ".cache",
    ".npm",
    ".bun",
    ".cargo",
    ".rustup",
    ".local",
    ".orbstack",
    ".docker",
    ".git",
    ".vscode",
    ".cursor",
})
MACOS_ONLY_PREFIXES = ("/Applications/", "/opt/homebrew")


def _check_git_private(home: Path) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    private = home / ".private.gitconfig"
    if not private.is_file():
        return [("WARN", f"git.private: missing {private}")]
    try:
        r = subprocess.run(
            ["git", "config", "--file", str(private), "--list", "-z"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return [("WARN", f"git.private: probe failed ({error})")]
    if r.returncode != 0:
        return [("WARN", f"git.private: unreadable ({r.stderr.strip()})")]
    entries = [e.split("\n", 1) for e in r.stdout.split("\0") if "\n" in e]
    keys = {k.lower() for k, _ in entries}
    if {"user.name", "user.email"} <= keys:
        return []
    # Check conditional includes for user.name + user.email.
    includes = sorted({
        expand_home(v, home)
        for k, v in entries
        if k.lower().startswith("includeif.") and k.lower().endswith(".path")
    })
    for inc in includes:
        if not inc.is_file():
            issues.append(("WARN", f"git.private: missing include {inc}"))
            continue
        ri = subprocess.run(
            ["git", "config", "--file", str(inc), "--list", "-z"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        ik = {e.split("\n", 1)[0].lower() for e in ri.stdout.split("\0") if "\n" in e}
        if not ({"user.name", "user.email"} <= ik):
            issues.append(("WARN", f"git.private: incomplete user.name/email in {inc}"))
    if not includes:
        issues.append(("WARN", f"git.private: missing user.name/email in {private}"))
    return issues


def _check_mise(home: Path) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    canonical = canonical_mise_path(home)
    if canonical_mise_executable(home) is None:
        return [("ERROR", f"mise.canonical: missing or broken {canonical}")]
    shims_dir = (
        Path(os.environ.get("MISE_DATA_DIR") or home / ".local/share/mise") / "shims"
    )
    if shims_dir.is_dir():
        canonical_real = canonical.resolve()
        for entry in shims_dir.iterdir():
            if entry.is_symlink():
                try:
                    if entry.resolve(strict=True) != canonical_real:
                        issues.append((
                            "WARN",
                            f"mise.shims: stale shim target {entry}",
                        ))
                        break
                except OSError:
                    issues.append(("WARN", f"mise.shims: broken shim {entry}"))
                    break
    return issues


def _check_host_paths(
    repo_root: Path, home: Path, system_name: str
) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    ref_root = repo_root / "reference"
    xdg_raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    xdg = Path(xdg_raw).expanduser() if xdg_raw else home / ".config"
    for bound in host_bound_paths(repo_root, reference_only=True):
        if bound.kind == "dotfiles_root":
            continue
        if system_name != "Darwin" and bound.raw.startswith(MACOS_ONLY_PREFIXES):
            continue
        try:
            rel = bound.source.relative_to(ref_root)
        except ValueError:
            continue
        live = (
            xdg.joinpath(*rel.parts[1:])
            if rel.parts and rel.parts[0] == ".config"
            else home / rel
        )
        if not (live.exists() or live.is_symlink()):
            continue
        raw = bound.raw.replace("\\ ", " ")
        if raw.startswith("/Applications/") and ".app/" in raw:
            raw = raw[: raw.index(".app/") + len(".app")]
        for prefix in ("$HOME/", "${HOME}/"):
            if raw.startswith(prefix):
                target = home / raw[len(prefix) :]
                break
        else:
            target = expand_home(raw, home)
        if not target.exists():
            loc = f"{live}:{bound.line}" if bound.line else str(live)
            issues.append(("WARN", f"host_paths: {loc} -> missing {bound.raw}"))
    return issues


def _check_dangling_repo_links(repo_root: Path, home: Path) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    repo_real = repo_root.resolve()
    roots = [home]
    config_dir = home / ".config"
    if config_dir.is_dir():
        roots.append(config_dir)
    for root in roots:
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if root == home and entry.name in HOME_LINK_SKIP_DIRS:
                        continue
                    if not entry.is_symlink():
                        continue
                    link = Path(entry.path)
                    try:
                        target = link.readlink()
                        resolved = (
                            target if target.is_absolute() else (link.parent / target)
                        )
                        if (
                            resolved.resolve(strict=False).is_relative_to(repo_real)
                            and not link.exists()
                        ):
                            issues.append((
                                "WARN",
                                f"dangling_link: {link} -> {target}",
                            ))
                    except OSError:
                        continue
        except OSError:
            continue
    return issues


def _check_skillshare(home: Path) -> list[tuple[str, str]]:
    cfg = home / ".config/skillshare/config.yaml"
    if not cfg.is_file():
        return []
    try:
        data = YAML(typ="safe").load(cfg.read_text())
    except (OSError, UnicodeError, YAMLError) as error:
        return [("WARN", f"skillshare: invalid YAML in {cfg} ({error})")]
    if not isinstance(data, dict):
        return [("WARN", f"skillshare: invalid config structure in {cfg}")]
    src = (
        (data.get("sources") or {}).get("skills")
        if isinstance(data.get("sources"), dict)
        else data.get("source")
    )
    if isinstance(src, str) and src and not expand_home(src, home).is_dir():
        return [("WARN", f"skillshare: active source missing ({src})")]
    return []


def _python_constant(source: Path, name: str) -> str | None:
    try:
        tree = ast.parse(source.read_text())
    except OSError, UnicodeError, SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == name
                    and isinstance(node.value, ast.Constant)
                ):
                    return str(node.value.value)
    return None


def _check_macos_services(
    repo_root: Path, executable_finder: ExecutableFinder
) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    if maxfiles := executable_finder("macos-maxfiles"):
        r = subprocess.run(
            [maxfiles, "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            issues.append(("WARN", f"maxfiles: status failed ({r.stderr.strip()})"))
        else:
            try:
                rec = json.loads(r.stdout)
                if not rec.get("loaded"):
                    issues.append(("WARN", "maxfiles: LaunchDaemon not loaded"))
                else:
                    satisfied = rec.get("limits_satisfied")
                    if isinstance(satisfied, bool):
                        if not satisfied:
                            issues.append((
                                "WARN",
                                f"maxfiles: limit drift ({rec.get('soft_limit')}/{rec.get('hard_limit')})",
                            ))
                    else:
                        src = repo_root / "services/macos-maxfiles/macos-maxfiles"
                        want_soft = _python_constant(src, "SOFT_LIMIT")
                        if want_soft and str(rec.get("soft_limit")) != want_soft:
                            issues.append((
                                "WARN",
                                f"maxfiles: soft limit {rec.get('soft_limit')} != {want_soft}",
                            ))
            except json.JSONDecodeError:
                issues.append(("WARN", "maxfiles: invalid JSON from status"))

    if health := executable_finder("macos-session-health"):
        r = subprocess.run(
            [health, "status", "--format", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            issues.append((
                "WARN",
                f"session_health: status failed ({r.stderr.strip()})",
            ))
        else:
            try:
                recs = json.loads(r.stdout)
                rec = recs[0] if isinstance(recs, list) and recs else recs
                if not isinstance(rec, dict) or not rec.get("loaded"):
                    issues.append(("WARN", "session_health: LaunchAgent not loaded"))
            except json.JSONDecodeError:
                issues.append(("WARN", "session_health: invalid JSON from status"))

    if watchdog := executable_finder("cursoruiviewservice-watchdog"):
        r = subprocess.run(
            [watchdog, "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            issues.append((
                "WARN",
                f"cursoruiview_watchdog: status failed ({r.stderr.strip()})",
            ))
        else:
            try:
                rec = json.loads(r.stdout)
                if not isinstance(rec, dict) or not rec.get("loaded"):
                    issues.append((
                        "WARN",
                        "cursoruiview_watchdog: LaunchAgent not loaded",
                    ))
            except json.JSONDecodeError:
                issues.append((
                    "WARN",
                    "cursoruiview_watchdog: invalid JSON from status",
                ))
    return issues


def _run_external_doctor(name: str, cmd: tuple[str, ...]) -> tuple[str, str] | None:
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        return ("WARN", f"{name}: failed ({error})")
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        first = detail[0] if detail else f"exited {r.returncode}"
        return ("WARN", f"{name}: {first}")
    return None


def run_check(
    repo_root: Path,
    home: Path,
    *,
    include_doctor: bool = False,
    system_name: str | None = None,
    executable_finder: ExecutableFinder = shutil.which,
) -> tuple[int, list[tuple[str, str]]]:
    """Run read-only host checks (and optional aggregated doctor checks) concurrently."""
    sys_name = system_name or platform.system()
    try:
        policy = load_host_policy(home)
    except HostPolicyError as error:
        return 1, [("ERROR", f"host_policy: {error}")]

    issues: list[tuple[str, str]] = []
    for tool in ("git", "mise", "uv", "python"):
        if executable_finder(tool) is None:
            issues.append(("ERROR", f"executable.{tool}: missing on PATH"))

    tasks = [
        lambda: _check_mise(home),
        lambda: _check_git_private(home),
        lambda: _check_host_paths(repo_root, home, sys_name),
        lambda: _check_dangling_repo_links(repo_root, home),
        lambda: _check_skillshare(home),
    ]
    if sys_name == "Darwin":
        tasks.append(lambda: _check_macos_services(repo_root, executable_finder))
    if not policy.audit_only:
        gen_dir = repo_root / "generated/functions"
        if not gen_dir.is_dir():
            issues.append((
                "WARN",
                f"generated: missing {gen_dir} (run mise run generate -- --apply)",
            ))
    if include_doctor:

        def _lint_task() -> list[tuple[str, str]]:
            return [("ERROR", f"lint: {e}") for e in lint_repo(repo_root)]

        def _diff_task() -> list[tuple[str, str]]:
            drifts = inspect_drift(repo_root, home)
            return [("WARN", f"diff: {len(drifts)} drift item(s)")] if drifts else []

        tasks.extend((_lint_task, _diff_task))
        for name, tool, args in (
            ("mise.doctor", "mise", ("doctor",)),
            ("brew.doctor", "brew", ("doctor",)),
            ("gh.auth", "gh", ("auth", "status")),
        ):
            if exe := executable_finder(tool):
                tasks.append(
                    lambda n=name, c=(exe, *args): (
                        [res] if (res := _run_external_doctor(n, c)) else []
                    )
                )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for batch in pool.map(lambda fn: fn(), tasks):
            issues.extend(batch)

    has_error = any(level == "ERROR" for level, _ in issues)
    return (1 if has_error else 0), issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect host health and repository readiness."
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Include doctor checks (lint, diff, mise/brew/gh).",
    )
    args = parser.parse_args(argv)
    rc, issues = run_check(REPO_ROOT, Path.home(), include_doctor=args.all)
    if not issues:
        print("OK      all checks passed")
        return 0
    for level, msg in issues:
        print(f"{level:7s} {msg}", file=sys.stderr if level == "ERROR" else sys.stdout)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
