"""Compose mise self-update, baseline refresh, host updates, and verification."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import update, upgrade_tools
from .host_policy import HostPolicyError
from .mise import (
    canonical_mise_environment,
    canonical_mise_executable,
    mise_github_environment,
)
from .models import ExecutableFinder, Status
from .process import run_process_group
from .render import emit_error

MISE_SELF_STEPS = frozenset({"mise.self"})
REMAINING_CHECK_TIMEOUT_SECONDS = 60
UV_OUTDATED_RE = re.compile(
    r"^[├└│\s─]+(?P<name>\S+)\s+(?P<current>v\S+).*?\(latest:\s*(?P<latest>[^)]+)\)"
)


@dataclass(frozen=True)
class RemainingUpdate:
    source: str
    detail: str


def _run_probe(
    source: str,
    command: tuple[str, ...],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> tuple[str | None, RemainingUpdate | None]:
    try:
        completed = run_process_group(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout_seconds=REMAINING_CHECK_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None, RemainingUpdate(
            source, f"check timed out after {REMAINING_CHECK_TIMEOUT_SECONDS}s"
        )
    except OSError as error:
        return None, RemainingUpdate(source, f"check failed ({error})")
    if completed.returncode != 0:
        return None, RemainingUpdate(
            source, f"check failed (command exited {completed.returncode})"
        )
    return completed.stdout or "", None


def _probe_mas(
    home: Path, executable_finder: ExecutableFinder
) -> tuple[RemainingUpdate, ...]:
    mas = executable_finder("mas")
    if mas is None:
        return ()
    stdout, failure = _run_probe("mas", (mas, "outdated"), cwd=home)
    if failure is not None or stdout is None:
        return (failure,) if failure is not None else ()
    return tuple(
        RemainingUpdate("mas", line.strip())
        for line in stdout.splitlines()
        if line.strip()
    )


def _probe_mise_repo_pins(
    repo_root: Path, home: Path, mise: str
) -> tuple[RemainingUpdate, ...]:
    if not (repo_root / "mise.toml").is_file():
        return ()
    source = "mise (repo pins)"
    stdout, failure = _run_probe(
        source,
        (mise, "outdated", "--bump", "--local", "--json"),
        cwd=repo_root,
        env=mise_github_environment(home),
    )
    if failure is not None or stdout is None:
        return (failure,) if failure is not None else ()
    try:
        document = json.loads(stdout or "{}")
    except json.JSONDecodeError:
        return (RemainingUpdate(source, "check failed (invalid JSON)"),)
    if not isinstance(document, dict):
        return (RemainingUpdate(source, "check failed (invalid JSON)"),)
    updates: list[RemainingUpdate] = []
    for name, raw_entry in sorted(document.items()):
        if not isinstance(name, str) or not isinstance(raw_entry, dict):
            continue
        current = raw_entry.get("current") or raw_entry.get("requested")
        bump = raw_entry.get("bump")
        latest = raw_entry.get("latest")
        target = bump if isinstance(bump, str) and bump else latest
        if (
            not isinstance(current, str)
            or not isinstance(target, str)
            or not target
            or target == current
            or (not isinstance(bump, str) and target == "HEAD")
        ):
            continue
        updates.append(RemainingUpdate(source, f"{name} {current} -> {target}"))
    return tuple(updates)


def _probe_uv_repo_deps(
    repo_root: Path, home: Path, mise: str
) -> tuple[RemainingUpdate, ...]:
    if not (repo_root / "uv.lock").is_file():
        return ()
    source = "uv (repo deps)"
    stdout, failure = _run_probe(
        source,
        (mise, "exec", "--", "uv", "tree", "--locked", "--outdated", "--depth", "1"),
        cwd=repo_root,
        env=canonical_mise_environment(home),
    )
    if failure is not None or stdout is None:
        return (failure,) if failure is not None else ()
    updates: list[RemainingUpdate] = []
    seen: set[str] = set()
    for line in stdout.splitlines():
        match = UV_OUTDATED_RE.match(line)
        if match is None:
            continue
        detail = (
            f"{match.group('name')} {match.group('current')} -> "
            f"{match.group('latest').strip()}"
        )
        if detail not in seen:
            seen.add(detail)
            updates.append(RemainingUpdate(source, detail))
    return tuple(updates)


def collect_remaining_updates(
    repo_root: Path,
    home: Path,
    *,
    mise: str | None = None,
    executable_finder: ExecutableFinder = shutil.which,
) -> tuple[RemainingUpdate, ...]:
    """Collect read-only reminders for updates upgrade-all leaves to the operator."""
    if mise is None or executable_finder is not shutil.which:
        items: list[RemainingUpdate] = list(_probe_mas(home, executable_finder))
        if mise is not None:
            items.extend(_probe_mise_repo_pins(repo_root, home, mise))
            items.extend(_probe_uv_repo_deps(repo_root, home, mise))
        return tuple(items)
    with ThreadPoolExecutor(max_workers=3) as pool:
        mas_future = pool.submit(_probe_mas, home, executable_finder)
        mise_future = pool.submit(_probe_mise_repo_pins, repo_root, home, mise)
        uv_future = pool.submit(_probe_uv_repo_deps, repo_root, home, mise)
        return (*mas_future.result(), *mise_future.result(), *uv_future.result())


def render_remaining_updates(items: tuple[RemainingUpdate, ...]) -> None:
    if not items:
        return
    print("Remaining manual updates (read-only check):")
    for item in items:
        print(f"  {item.source}: {item.detail}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="upgrade and verify")
    args = parser.parse_args(argv)
    arguments = ["--apply"] if args.apply else []
    home = Path.home()

    try:
        # Update mise before locking shared baselines so `mise lock` runs on the
        # newest binary and lockfile schema.
        self_report = (
            update.execute_updates(
                home,
                on_start=update.announce_step,
                only_steps=MISE_SELF_STEPS,
            )
            if args.apply
            else update.plan_updates(home, only_steps=MISE_SELF_STEPS)
        )
    except HostPolicyError as error:
        emit_error(
            "upgrade-all",
            str(error),
            as_json=False,
            apply=args.apply,
            code=error.code,
        )
        return 1
    update.render_steps(self_report)
    self_code = 0 if self_report.ok else 1

    baseline_code, baseline_report = upgrade_tools.run_cli(arguments)
    if baseline_code:
        return baseline_code

    skip_steps = set(MISE_SELF_STEPS)
    if baseline_report is not None and any(
        result.step.name == "yazi.packages"
        and result.status in (Status.PLANNED, Status.SUCCEEDED)
        for result in baseline_report.results
    ):
        skip_steps.add("yazi.packages")

    host_code = update.run_cli(arguments, skip_steps=frozenset(skip_steps))
    if not args.apply:
        print("Preview only. Re-run with -- --apply to upgrade and verify.")
        return self_code or host_code

    mise = canonical_mise_executable(home)
    if mise is None:
        print(
            "Canonical mise executable is unavailable for verification", file=sys.stderr
        )
        return 1
    repo_root = Path(__file__).resolve().parents[1]
    verify_code = subprocess.run(
        [mise, "run", "verify"],
        cwd=repo_root,
        check=False,
    ).returncode
    render_remaining_updates(collect_remaining_updates(repo_root, home, mise=mise))
    return self_code or host_code or verify_code


if __name__ == "__main__":
    sys.exit(main())
