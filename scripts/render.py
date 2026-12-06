"""Shared rendering for reports and CLI failure envelopes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from .mise import canonical_mise_environment
from .models import NOT_APPLICABLE, FindingReport, Severity


def finding_document(
    report: FindingReport,
    *,
    operation: str,
    strict: bool = False,
) -> dict[str, object]:
    return {
        "schema_version": report.schema_version,
        "operation": operation,
        "ok": report.is_ok(strict=strict),
        "summary": finding_counts(report),
        "findings": [
            {
                "check": finding.check,
                "severity": finding.severity.value if finding.severity else None,
                "applicable": finding.applicable,
                "code": finding.code,
                "message": finding.message,
                "path": str(finding.path) if finding.path else None,
                "action": finding.action,
            }
            for finding in report.findings
        ],
    }


def error_document(
    operation: str,
    code: str,
    message: str,
    *,
    apply: bool | None = None,
) -> dict[str, object]:
    document: dict[str, object] = {
        "schema_version": 1,
        "operation": operation,
        "ok": False,
        "error": {"code": code, "message": message},
    }
    if apply is not None:
        document["apply"] = apply
    return document


def emit_json(document: Mapping[str, object]) -> None:
    """Emit one canonical JSON document on stdout."""
    print(json.dumps(document, indent=2, sort_keys=True))


def combined_output(completed: subprocess.CompletedProcess[str]) -> str | None:
    """Join non-empty stdout and stderr into one diagnostic string."""
    return (
        "\n".join(
            part.strip()
            for part in (completed.stdout, completed.stderr)
            if part.strip()
        )
        or None
    )


def step_environment(
    home: Path,
    *,
    owner: str,
    extra: tuple[tuple[str, str], ...] = (),
) -> dict[str, str]:
    """Build a step environment bound to home and canonical mise when owned by mise."""
    environment = (
        canonical_mise_environment(home) if owner == "mise" else os.environ.copy()
    )
    environment.update(extra)
    environment["HOME"] = str(home)
    return environment


def emit_error(
    operation: str,
    message: str,
    *,
    as_json: bool,
    apply: bool | None = None,
    code: str | None = None,
) -> None:
    """Report a failed operation on both streams: prose to stderr, JSON to stdout."""
    error_code = code or f"{operation}.failed"
    print(f"ERROR {error_code} {message}", file=sys.stderr)
    if as_json:
        emit_json(error_document(operation, error_code, message, apply=apply))


def finding_counts(report: FindingReport) -> dict[str, int]:
    counts = {severity.value: 0 for severity in Severity}
    counts[NOT_APPLICABLE] = 0
    for finding in report.findings:
        counts[finding.label] += 1
    return counts


def render_findings(report: FindingReport, *, include_ok: bool) -> None:
    visible = [
        finding
        for finding in report.findings
        if include_ok or finding.severity is not Severity.OK
    ]
    if not visible:
        print("No findings.")
    for finding in visible:
        print(f"{finding.label.upper():7} {finding.code}")
        print(f"        {finding.message}")
        if finding.path:
            print(f"        {finding.path}")
        if finding.action:
            print(f"        action: {finding.action}")
    counts = finding_counts(report)
    print(
        "Summary: " + ", ".join(f"{count} {name}" for name, count in counts.items()),
    )
