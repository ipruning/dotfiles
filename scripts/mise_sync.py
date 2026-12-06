"""Synchronize global mise config/lock safely, install locked tools, and reshim."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .common import (
    REPO_ROOT,
    HostPolicyError,
    canonical_mise_environment,
    canonical_mise_executable,
    canonical_mise_path,
    mise_github_environment,
    mutation_allowed,
    parse_tool_declaration,
    require_mutation_allowed,
    run_process_group,
    same_file,
)
from .sync import restore_app

PREREQUISITE_RUNTIMES = ("go", "node", "ruby", "rust")


@dataclass(frozen=True)
class MiseSafety:
    live_only_tools: tuple[str, ...] = ()
    extra_configs: tuple[Path, ...] = ()
    alias_conflicts: tuple[str, ...] = ()
    error: str | None = None

    @property
    def blocked(self) -> bool:
        return bool(
            self.live_only_tools
            or self.extra_configs
            or self.alias_conflicts
            or self.error
        )


def loaded_global_configs(home: Path, mise: str) -> tuple[Path, ...]:
    r = subprocess.run(
        (mise, "config", "ls", "--json", "--quiet", "-C", str(home)),
        check=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=canonical_mise_environment(home),
        timeout=30,
    )
    if r.returncode != 0:
        raise RuntimeError(f"mise config ls failed: {(r.stderr or r.stdout).strip()}")
    doc = json.loads(r.stdout)
    if not isinstance(doc, list):
        raise ValueError("mise config ls returned non-list JSON")
    paths: list[Path] = []
    for item in doc:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise ValueError("mise config ls returned invalid entry")
        p = Path(item["path"]).expanduser()
        if not p.is_absolute():
            p = home / p
        p = p.absolute()
        if p.suffix == ".toml" or item.get("tools"):
            paths.append(p)
    return tuple(dict.fromkeys(paths))


def check_mise_safety(repo_root: Path, home: Path, mise: str | None) -> MiseSafety:
    """Verify linking reference/.config/mise/ will not drop live-only tools or configs."""
    ref_cfg = repo_root / "reference/.config/mise/config.toml"
    live_cfg = (home / ".config/mise/config.toml").absolute()
    try:
        ref_tools, ref_aliases = parse_tool_declaration(ref_cfg, required=True)
        configs = loaded_global_configs(home, mise) if mise else (live_cfg,)
        if not any(same_file(p, live_cfg) for p in configs):
            configs = (*configs, live_cfg)
        extra = tuple(p for p in configs if not same_file(p, live_cfg))
        ref_backend_to_alias = {
            backend: alias for alias, backend in ref_aliases.items()
        }
        live_only: set[str] = set()
        alias_conflicts: set[str] = set()
        for cfg_path in configs:
            if same_file(cfg_path, ref_cfg):
                continue
            tools, live_aliases = parse_tool_declaration(cfg_path, required=False)
            for alias, backend in live_aliases.items():
                if alias in ref_aliases and ref_aliases[alias] != backend:
                    alias_conflicts.add(
                        f"{alias} (live={backend}, reference={ref_aliases[alias]})"
                    )
            for tool in tools:
                live_backend = live_aliases.get(tool, tool)
                ref_backend = ref_aliases.get(tool, tool)
                if (
                    tool in live_aliases
                    and tool in ref_tools
                    and live_backend != ref_backend
                ):
                    alias_conflicts.add(
                        f"{tool} (live={live_backend}, reference={ref_backend})"
                    )
                    continue
                normalized = ref_backend_to_alias.get(live_backend, live_backend)
                if normalized not in ref_tools and tool not in ref_tools:
                    live_only.add(tool)
        return MiseSafety(
            tuple(sorted(live_only)),
            extra,
            tuple(sorted(alias_conflicts)),
        )
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as error:
        return MiseSafety(error=str(error))


def run_mise_sync(
    repo_root: Path, home: Path, *, apply: bool = False
) -> tuple[int, list[str]]:
    """Preview or converge global mise config, locked baseline tools, and shims."""
    if apply:
        require_mutation_allowed(home)
    mise = canonical_mise_executable(home)
    safety = check_mise_safety(repo_root, home, mise)
    messages: list[str] = []

    if safety.error:
        messages.append(f"ERROR   mise safety: {safety.error}")
    if safety.extra_configs:
        messages.append(
            "ERROR   extra global mise configs: "
            + ", ".join(str(p) for p in safety.extra_configs)
        )
    if safety.live_only_tools:
        messages.append(
            "ERROR   live-only global tools: " + ", ".join(safety.live_only_tools)
        )
    if safety.alias_conflicts:
        messages.append(
            "ERROR   conflicting live tool aliases: "
            + ", ".join(safety.alias_conflicts)
        )
    if safety.blocked:
        # Audit-only previews observe drift without failing exit code.
        return (0 if (not apply and not mutation_allowed(home)) else 1), messages

    if mise is None:
        msg = f"canonical mise executable missing: {canonical_mise_path(home)}"
        return 1, [f"ERROR   {msg}"]

    restore_rc, restore_msgs = restore_app(repo_root, home, "mise", apply=apply)
    messages.extend(restore_msgs)
    if restore_rc != 0:
        return 1, messages

    steps: tuple[tuple[str, tuple[str, ...], bool], ...] = (
        (
            "mise.runtimes",
            (
                mise,
                "install",
                "--locked",
                "--yes",
                "-C",
                str(home),
                *PREREQUISITE_RUNTIMES,
            ),
            True,
        ),
        (
            "mise.baseline-tools",
            (mise, "install", "--locked", "--yes", "-C", str(home)),
            True,
        ),
        ("mise.shims", (mise, "reshim", "--force", "-C", str(home)), False),
    )
    if not apply:
        for name, cmd, _use_gh in steps:
            messages.append(f"PLANNED {name}: {' '.join(cmd)}")
        return 0, messages

    gh_env = mise_github_environment(home)
    base_env = canonical_mise_environment(home)
    failed = False
    runtimes_failed = False

    for name, cmd, use_gh in steps:
        if name == "mise.baseline-tools" and runtimes_failed:
            messages.append(f"SKIPPED {name}: prerequisite runtimes failed")
            continue
        try:
            r = run_process_group(
                cmd,
                env=gh_env if use_gh else base_env,
                capture_output=False,
                timeout_seconds=1800,
            )
            if r.returncode != 0:
                messages.append(f"ERROR   {name}: exited {r.returncode}")
                failed = True
                if name == "mise.runtimes":
                    runtimes_failed = True
            else:
                messages.append(f"OK      {name}")
        except (OSError, subprocess.TimeoutExpired) as error:
            messages.append(f"ERROR   {name}: {error}")
            failed = True
            if name == "mise.runtimes":
                runtimes_failed = True

    return (1 if failed else 0), messages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Converge global mise config, locked tools, and shims."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply config links and install locked tools.",
    )
    args = parser.parse_args(argv)
    try:
        rc, lines = run_mise_sync(REPO_ROOT, Path.home(), apply=args.apply)
        for line in lines:
            print(line, file=sys.stderr if line.startswith("ERROR") else sys.stdout)
        return rc
    except HostPolicyError as error:
        print(f"ERROR   {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
