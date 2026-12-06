"""Read-only macOS service and module checks."""

from __future__ import annotations

import ast
import datetime as dt
import json
import subprocess
from pathlib import Path

from .models import ExecutableFinder, Finding, Severity

SESSION_HEALTH_SNAPSHOT_MAX_AGE = dt.timedelta(minutes=30)


def session_health_findings(
    executable_finder: ExecutableFinder,
    *,
    now: dt.datetime | None = None,
) -> list[Finding]:
    executable = executable_finder("macos-session-health")
    if executable is None:
        return [
            Finding(
                "session_health.agent",
                Severity.WARN,
                "session_health.missing",
                "macos-session-health is not installed",
                action=(
                    "Preview with services/macos-session-health/macos-session-health install, then apply with services/macos-session-health/macos-session-health install --apply."
                ),
            ),
        ]
    try:
        completed = subprocess.run(
            [str(executable), "status", "--format", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return [
            Finding(
                "session_health.agent",
                Severity.WARN,
                "session_health.status_unavailable",
                f"macos-session-health status could not run: {error}",
                action="Run macos-session-health status and resolve the failure.",
            ),
        ]
    if completed.returncode != 0 and not completed.stdout.strip():
        detail = completed.stderr.strip() or f"exit {completed.returncode}"
        return [
            Finding(
                "session_health.agent",
                Severity.WARN,
                "session_health.status_unavailable",
                f"macos-session-health status failed: {detail}",
                action="Run macos-session-health status and resolve the failure.",
            ),
        ]
    try:
        records = json.loads(completed.stdout)
        record = records[0]
        installed = bool(record["installed"])
        loaded = bool(record["loaded"])
        last_snapshot_at = str(record.get("last_snapshot_at") or "")
        configured = bool(record.get("notification_configured"))
        last_delivery_at = str(record.get("last_delivery_at") or "")
        last_delivery_sent = record.get("last_delivery_sent")
        last_delivery_error = str(record.get("last_delivery_error") or "")
    except (json.JSONDecodeError, LookupError, TypeError, ValueError) as error:
        return [
            Finding(
                "session_health.agent",
                Severity.WARN,
                "session_health.status_invalid",
                f"macos-session-health status returned an invalid report: {error}",
                action="Run macos-session-health status --format json.",
            ),
        ]

    agent_ready = installed and loaded
    if completed.returncode != 0 and agent_ready:
        return [
            Finding(
                "session_health.agent",
                Severity.WARN,
                "session_health.status_unavailable",
                f"macos-session-health status contradicted exit {completed.returncode}",
                action="Run macos-session-health status and resolve the failure.",
            )
        ]
    findings = [
        Finding(
            "session_health.agent",
            Severity.OK if agent_ready else Severity.WARN,
            "session_health.agent_ready"
            if agent_ready
            else "session_health.agent_down",
            "session-health LaunchAgent is installed and loaded"
            if agent_ready
            else "session-health LaunchAgent is not running",
            action=(
                None
                if agent_ready
                else "Preview with services/macos-session-health/macos-session-health install, then apply with services/macos-session-health/macos-session-health install --apply."
            ),
        ),
    ]

    snapshot_fresh = False
    if last_snapshot_at:
        try:
            last = dt.datetime.fromisoformat(last_snapshot_at)
            current = now or dt.datetime.now(dt.UTC)
            snapshot_fresh = current - last <= SESSION_HEALTH_SNAPSHOT_MAX_AGE
        except ValueError, TypeError:
            snapshot_fresh = False
    findings.append(
        Finding(
            "session_health.snapshot",
            Severity.OK if snapshot_fresh else Severity.WARN,
            "session_health.snapshot_recent"
            if snapshot_fresh
            else "session_health.snapshot_stale",
            f"last snapshot: {last_snapshot_at}"
            if last_snapshot_at
            else "no snapshot has been recorded",
            action=(
                None
                if snapshot_fresh
                else "Inspect launchd logs; the agent may have silently stopped."
            ),
        ),
    )

    if not configured:
        findings.append(
            Finding(
                "session_health.notifications",
                Severity.WARN,
                "session_health.notifications_unconfigured",
                "notification delivery is not configured",
                action="Provide BRRR_SECRET via ~/.config/brrr/env.",
            ),
        )
    elif last_delivery_at and last_delivery_sent is False:
        findings.append(
            Finding(
                "session_health.notifications",
                Severity.WARN,
                "session_health.last_delivery_failed",
                f"last delivery at {last_delivery_at} failed: {last_delivery_error or 'no error detail'}",
                action="Run macos-session-health notify-test --apply to send a current test notification.",
            ),
        )
    else:
        findings.append(
            Finding(
                "session_health.notifications",
                Severity.OK,
                "session_health.notifications_ready",
                "notification delivery is configured",
            ),
        )
    return findings


def _module_source_constant(source: Path, name: str) -> str | None:
    try:
        text = source.read_text()
    except OSError, UnicodeError:
        return None
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, (int, str))
                and any(
                    isinstance(target, ast.Name) and target.id == name
                    for target in node.targets
                )
            ):
                return str(node.value.value)
    for line in text.splitlines():
        if line.startswith(f'{name}="') and line.rstrip().endswith('"'):
            return line.rstrip()[len(name) + 2 : -1]
    return None


def _limit_satisfied(actual: str, expected: str) -> bool:
    """Return whether a launchd limit meets or exceeds its target."""
    if actual == expected or actual == "unlimited":
        return True
    try:
        return int(actual) >= int(expected)
    except ValueError:
        return False


def maxfiles_findings(
    executable_finder: ExecutableFinder,
    repo_root: Path,
) -> list[Finding]:
    executable = executable_finder("macos-maxfiles")
    if executable is None:
        return [
            Finding(
                "maxfiles.daemon",
                Severity.WARN,
                "maxfiles.missing",
                "macos-maxfiles is not installed",
                action="Preview with services/macos-maxfiles/macos-maxfiles install, then apply with services/macos-maxfiles/macos-maxfiles install --apply.",
            ),
        ]
    try:
        completed = subprocess.run(
            [str(executable), "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        record = json.loads(completed.stdout)
        installed = bool(record["installed"])
        loaded = bool(record["loaded"])
        soft_limit = str(record.get("soft_limit") or "")
        hard_limit = str(record.get("hard_limit") or "")
        reported_satisfied = record.get("limits_satisfied")
        limits_satisfied = (
            reported_satisfied if isinstance(reported_satisfied, bool) else None
        )
    except (
        OSError,
        subprocess.TimeoutExpired,
        json.JSONDecodeError,
        LookupError,
        TypeError,
        ValueError,
    ) as error:
        return [
            Finding(
                "maxfiles.daemon",
                Severity.WARN,
                "maxfiles.status_unavailable",
                f"macos-maxfiles status could not be read: {error}",
                action="Run macos-maxfiles status --json and resolve the failure.",
            ),
        ]

    agent_ready = installed and loaded
    if completed.returncode != 0 and agent_ready:
        return [
            Finding(
                "maxfiles.daemon",
                Severity.WARN,
                "maxfiles.status_unavailable",
                f"macos-maxfiles status contradicted exit {completed.returncode}",
                action="Run macos-maxfiles status --json and resolve the failure.",
            )
        ]
    findings = [
        Finding(
            "maxfiles.daemon",
            Severity.OK if agent_ready else Severity.WARN,
            "maxfiles.daemon_ready" if agent_ready else "maxfiles.daemon_down",
            "maxfiles LaunchDaemon is installed and loaded"
            if agent_ready
            else "maxfiles LaunchDaemon is not loaded",
            action=(
                None
                if agent_ready
                else "Preview with services/macos-maxfiles/macos-maxfiles install, then apply with services/macos-maxfiles/macos-maxfiles install --apply."
            ),
        ),
    ]
    source = repo_root / "services/macos-maxfiles/macos-maxfiles"
    expected_soft = _module_source_constant(source, "SOFT_LIMIT")
    expected_hard = _module_source_constant(source, "HARD_LIMIT")
    if agent_ready and (
        limits_satisfied is not None or (expected_soft and expected_hard)
    ):
        matches = (
            limits_satisfied
            if limits_satisfied is not None
            else (
                _limit_satisfied(soft_limit, expected_soft or "")
                and _limit_satisfied(hard_limit, expected_hard or "")
            )
        )
        target_label = (
            f"the configured {expected_soft}/{expected_hard}"
            if expected_soft and expected_hard
            else "the configured limits"
        )
        findings.append(
            Finding(
                "maxfiles.limits",
                Severity.OK if matches else Severity.WARN,
                "maxfiles.limits_effective" if matches else "maxfiles.limits_drift",
                (
                    f"effective maxfiles limits {soft_limit}/{hard_limit} satisfy "
                    f"{target_label}"
                    if matches
                    else (
                        f"effective maxfiles limits {soft_limit or 'unknown'}/"
                        f"{hard_limit or 'unknown'} fall below {target_label}"
                    )
                ),
                action=(
                    None
                    if matches
                    else "Reapply the limit: preview with services/macos-maxfiles/macos-maxfiles install, then apply with services/macos-maxfiles/macos-maxfiles install --apply."
                ),
            ),
        )
    return findings
