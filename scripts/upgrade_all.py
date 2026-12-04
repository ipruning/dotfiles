"""Compose mise self-update, baseline refresh, host updates, and verification."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from . import update, upgrade_tools
from .host_policy import HostPolicyError
from .mise import canonical_mise_executable
from .models import Status
from .render import emit_error

MISE_SELF_STEPS = frozenset({"mise.self"})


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
    verify_code = subprocess.run(
        [mise, "run", "verify"],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
    ).returncode
    return self_code or host_code or verify_code


if __name__ == "__main__":
    sys.exit(main())
