"""Profile interactive Zsh startup time."""

from __future__ import annotations

import argparse
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

TRACE_LINE = re.compile(r"\+(\d+\.\d+)> (.+)")
# First matching keyword wins; values group related keywords into one bucket.
CATEGORIES = (
    ("mise", "mise"),
    ("brew", "brew"),
    ("atuin", "atuin"),
    ("starship", "starship"),
    ("zoxide", "zoxide"),
    ("compinit", "compinit"),
    ("zcompdump", "compinit"),
    ("fzf", "fzf-tab"),
    ("ftb", "fzf-tab"),
    ("fast-syntax", "syntax-hl"),
    ("fast_highlight", "syntax-hl"),
    ("autosuggestions", "autosuggestions"),
)
BLUE, RED, YELLOW, GRAY, RESET = (
    "\033[34m",
    "\033[31m",
    "\033[33m",
    "\033[90m",
    "\033[0m",
)


def _positive(value: str) -> int:
    if not value.isdigit() or int(value) <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer (got: {value})")
    return int(value)


def _nonnegative(value: str) -> int:
    if not value.isdigit():
        raise argparse.ArgumentTypeError(
            f"must be a nonnegative integer (got: {value})"
        )
    return int(value)


def parse_trace(lines: list[str]) -> list[tuple[float, str]]:
    return [
        (float(match[1]), match[2][:120])
        for line in lines
        if (match := TRACE_LINE.match(line))
    ]


def render_profile(times: list[tuple[float, str]]) -> str:
    total_ms = (times[-1][0] - times[0][0]) * 1000
    durations = [
        ((after[0] - before[0]) * 1000, before[1])
        for before, after in itertools.pairwise(times)
    ]
    lines = [f"\n{BLUE}=== TOP 20 Slowest Commands ==={RESET}"]
    for duration, command in sorted(durations, key=lambda item: -item[0])[:20]:
        color = RED if duration >= 5 else YELLOW if duration >= 1 else RESET
        lines.append(f"{color}{duration:8.2f} ms{RESET} | {command[:70]}")

    categories: defaultdict[str, float] = defaultdict(float)
    for duration, command in durations:
        lowered = command.lower()
        for keyword, category in CATEGORIES:
            if keyword in lowered:
                categories[category] += duration
                break

    lines += [
        f"\n{BLUE}=== Total (trace): {total_ms:.1f} ms ==={RESET}",
        f"{GRAY}Note: xtrace adds overhead; treat values as relative, not absolute.{RESET}",
        f"\n{BLUE}=== By Category ==={RESET}",
    ]
    for category, spent in sorted(categories.items(), key=lambda item: -item[1]):
        percent = spent / total_ms * 100 if total_ms else 0.0
        color = RED if percent >= 10 else YELLOW if percent >= 5 else RESET
        lines.append(f"{color}{spent:7.1f} ms ({percent:4.1f}%){RESET} | {category}")
    other = total_ms - sum(categories.values())
    other_percent = other / total_ms * 100 if total_ms else 0.0
    lines.append(f"{other:7.1f} ms ({other_percent:4.1f}%) | other")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mise run zsh-profile --",
        description="Measure interactive Zsh startup time and print a trace profile.",
    )
    parser.add_argument(
        "runs",
        nargs="?",
        type=_positive,
        default=50,
        help="benchmark runs (default: 50)",
    )
    parser.add_argument(
        "warmup",
        nargs="?",
        type=_nonnegative,
        default=10,
        help="benchmark warmup runs (default: 10)",
    )
    args = parser.parse_args(argv)

    missing = [name for name in ("hyperfine", "zsh") if shutil.which(name) is None]
    if missing:
        print(
            f"error: missing required command(s): {' '.join(missing)}", file=sys.stderr
        )
        return 127

    print(
        f"info: benchmarking zsh startup ({args.runs} runs, {args.warmup} warmup)...",
        file=sys.stderr,
    )
    benchmark = subprocess.run(
        [
            "hyperfine",
            "zsh -i -c exit",
            "--warmup",
            str(args.warmup),
            "--runs",
            str(args.runs),
        ],
        check=False,
    )
    if benchmark.returncode != 0:
        return benchmark.returncode

    print("info: generating trace profile (interactive shell)...", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="zsh_profile.") as directory:
        trace_file = Path(directory) / "trace.log"
        subprocess.run(
            ["zsh", "-i", "-c", "exit"],
            env={
                **os.environ,
                "ZSH_TRACE_STARTUP": "1",
                "ZSH_TRACE_FILE": str(trace_file),
            },
            check=False,
        )
        if not trace_file.is_file():
            print(
                f"error: no trace file at {trace_file}; ensure ~/.zshrc has the "
                "ZSH_TRACE_STARTUP hook",
                file=sys.stderr,
            )
            return 1
        times = parse_trace(trace_file.read_text(errors="replace").splitlines())
    if len(times) < 2:
        print("error: no trace data found", file=sys.stderr)
        return 1
    print(render_profile(times))
    return 0


if __name__ == "__main__":
    sys.exit(main())
