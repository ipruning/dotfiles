"""Explicitly advance shared baselines (mise tools, Yazi plugins); `update` only installs them."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from .home_paths import same_file
from .host_policy import HostPolicyError, mutation_allowed, require_mutation_allowed
from .mise import (
    canonical_mise_executable,
    canonical_mise_path,
    mise_github_environment,
)
from .mise_sync import loaded_global_configs
from .models import ExecutableFinder, Status
from .render import emit_error, emit_json
from .update import (
    UpdateReport,
    UpdateResult,
    UpdateStep,
    run_with_progress,
    update_document,
)


def plan_upgrade_tools(
    repo_root: Path,
    home: Path,
    *,
    executable_finder: ExecutableFinder = shutil.which,
) -> UpdateReport:
    """Advance the shared baselines this checkout owns: mise tools and Yazi plugins."""
    return UpdateReport(
        False,
        (
            _mise_baseline(repo_root, home),
            _yazi_packages(repo_root, home, executable_finder),
        ),
    )


def _yazi_packages(
    repo_root: Path, home: Path, executable_finder: ExecutableFinder
) -> UpdateResult:
    # `ya pkg upgrade` rewrites package.toml revisions; `update` only runs
    # `ya pkg install --discard`, which deploys the revisions committed here
    # even when a plugin directory on another host still holds an older hash.
    step = UpdateStep("yazi.packages", "ya", ("ya", "pkg", "upgrade"), 300, cwd=home)
    executable = executable_finder("ya")
    if executable is None:
        return UpdateResult(step, Status.SKIPPED, reason="ya is not available on PATH")
    live = home / ".config/yazi/package.toml"
    reference = repo_root / "reference/.config/yazi/package.toml"
    if not same_file(live, reference):
        return UpdateResult(
            step,
            Status.SKIPPED,
            reason=f"{live} does not link to this checkout; preview mise run restore -- yazi",
        )
    return UpdateResult(
        replace(step, command=(executable, *step.command[1:])), Status.PLANNED
    )


def _mise_baseline(repo_root: Path, home: Path) -> UpdateResult:
    executable = canonical_mise_executable(home)
    step = UpdateStep(
        "mise.baseline",
        "mise",
        (
            str(canonical_mise_path(home)),
            "lock",
            "--global",
            "--bump",
            "-C",
            str(home),
        ),
        1800,
        path_prepend=(canonical_mise_path(home).parent,),
        cwd=home,
    )
    if executable is None:
        return UpdateResult(
            step,
            Status.SKIPPED,
            reason=f"{canonical_mise_path(home)} is missing, broken, or not executable",
        )
    try:
        reference = repo_root / "reference/.config/mise/config.toml"
        live = home / ".config/mise/config.toml"
        reference_locks = reference.with_name("locks")
        live_locks = live.with_name("locks")
        locks_linked = not reference_locks.exists() or (
            live_locks.exists() and live_locks.samefile(reference_locks)
        )
        if (
            not live.samefile(reference)
            or not live.with_name("mise.lock").samefile(
                reference.with_name("mise.lock")
            )
            or not locks_linked
        ):
            raise ValueError(
                "live global mise config, lock, and locks must link to this checkout; preview mise-sync"
            )
        configs = loaded_global_configs(home, executable)
        if len(configs) != 1 or not (
            configs[0].name == live.name and same_file(configs[0].parent, live.parent)
        ):
            raise ValueError(
                "mise must load the shared config at its live path; preview mise-sync"
            )
    except (OSError, ValueError, RuntimeError) as error:
        return UpdateResult(
            step,
            Status.FAILED if mutation_allowed(home) else Status.SKIPPED,
            reason=str(error),
        )
    return UpdateResult(step, Status.PLANNED)


def execute_upgrade_tools(repo_root: Path, home: Path) -> UpdateReport:
    require_mutation_allowed(home)
    plan = plan_upgrade_tools(repo_root, home)
    if not plan.ok:
        return UpdateReport(
            True,
            tuple(
                replace(
                    result, status=Status.SKIPPED, reason="ownership preflight failed"
                )
                if result.status is Status.PLANNED
                else result
                for result in plan.results
            ),
        )
    results = []
    for planned in plan.results:
        if planned.status is not Status.PLANNED:
            results.append(planned)
            continue
        try:
            env = mise_github_environment(home) if planned.step.tool == "mise" else None
            completed = run_with_progress(
                planned.step,
                env=env,
                progress_interval_seconds=30,
            )
            results.append(
                UpdateResult(
                    planned.step,
                    Status.SUCCEEDED if completed.returncode == 0 else Status.FAILED,
                    exit_code=completed.returncode,
                    reason=None
                    if completed.returncode == 0
                    else f"command exited {completed.returncode}",
                    stdout_tail=completed.stdout or None,
                    stderr_tail=completed.stderr or None,
                )
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            results.append(replace(planned, status=Status.FAILED, reason=str(error)))
    return UpdateReport(True, tuple(results))


def run_cli(
    argv: list[str] | None = None,
    *,
    home: Path | None = None,
    repo_root: Path | None = None,
) -> tuple[int, UpdateReport | None]:
    parser = argparse.ArgumentParser(
        description="Preview or advance the shared mise tool baseline and Yazi plugin revisions."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="advance the shared lock and Yazi plugin revisions (default: preview only)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="emit the report as JSON on stdout",
    )
    args = parser.parse_args(argv)
    resolved_home = home or Path.home()
    root = repo_root or Path(__file__).resolve().parents[1]
    try:
        allowed = mutation_allowed(resolved_home)
        report = (
            execute_upgrade_tools(root, resolved_home)
            if args.apply
            else plan_upgrade_tools(root, resolved_home)
        )
    except HostPolicyError as error:
        emit_error(
            "upgrade-tools",
            str(error),
            as_json=args.as_json,
            apply=args.apply,
            code=error.code,
        )
        return 1, None
    document = update_document(report, apply_allowed=allowed)
    document["operation"] = "upgrade-tools"
    document["notes"] = [
        "Advance shared baselines only on the maintenance host. Run mise run verify, review the mise config, lock, locked platform artifacts, and Yazi package.toml, and commit; other hosts then install them with mise run update."
    ]
    document["next"] = (
        [
            "mise run verify",
            "git diff -- reference/.config/mise reference/.config/yazi/package.toml",
        ]
        if args.apply
        and report.ok
        and any(result.status is Status.SUCCEEDED for result in report.results)
        else (
            ["mise run upgrade-tools -- --apply"]
            if not args.apply
            and allowed
            and report.ok
            and any(result.status is Status.PLANNED for result in report.results)
            else []
        )
    )
    if args.as_json:
        emit_json(document)
    else:
        for result in report.results:
            print(
                f"{result.status.value.upper():9} {result.step.name}: {' '.join(result.step.command)}"
            )
            if result.reason:
                print(
                    result.reason,
                    file=sys.stderr if result.status is Status.FAILED else sys.stdout,
                )
            if result.status is Status.FAILED:
                detail = (result.stderr_tail or result.stdout_tail or "").strip()
                if detail:
                    print(detail, file=sys.stderr)
        print(document["notes"][0])
        for command in document["next"]:
            print(command)
    return (0 if report.ok else 1), report


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv)[0]


if __name__ == "__main__":
    sys.exit(main())
