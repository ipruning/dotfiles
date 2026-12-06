"""Host software updates, shared baseline upgrades, full upgrade-all, and cleanup."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from .common import (
    REPO_ROOT,
    ExecutableFinder,
    HostPolicyError,
    canonical_mise_environment,
    canonical_mise_executable,
    canonical_mise_path,
    format_command,
    load_host_policy,
    mise_github_environment,
    parse_tool_declaration,
    require_mutation_allowed,
    run_process_group,
    same_file,
)
from .generate import run_generate
from .mise_sync import check_mise_safety, loaded_global_configs

MANAGER_ROOTS = (Path("/opt/homebrew"), Path("/usr/bin"))


@dataclass(frozen=True)
class Step:
    name: str
    tool: str
    command: tuple[str, ...]
    timeout: int = 300
    cwd: Path | None = None
    env: tuple[tuple[str, str], ...] = ()
    stdin_text: str | None = None
    use_mise_gh: bool = False
    use_mise_env: bool = False


def native_updaters(home: Path) -> tuple[tuple[Step, tuple[str, ...]], ...]:
    local_bin = str(home / ".local/bin")
    return (
        (
            Step(
                "sprite.version", "sprite", ("sprite", "upgrade"), 300, stdin_text="y\n"
            ),
            (".local/bin",),
        ),
        (Step("amp", "amp", ("amp", "update"), 300), (".amp/bin",)),
        (Step("agy", "agy", ("agy", "update"), 600), (".local/bin",)),
        (
            Step("claude", "claude", ("claude", "update"), 1800),
            (".local/share/claude/versions",),
        ),
        (
            Step(
                "tigris",
                "tigris",
                ("tigris", "update"),
                300,
                env=(
                    ("TIGRIS_INSTALL_DIR", local_bin),
                    ("TIGRIS_SKIP_PATH", "1"),
                    ("HOME", "/var/empty"),
                ),
            ),
            (".local/bin",),
        ),
        (Step("herdr", "herdr", ("herdr", "update"), 900), (".local/bin/herdr",)),
        (
            Step("pi", "pi", ("pi", "update"), 600),
            (".pi/agent/bin", ".pi/agent/install"),
        ),
        (
            Step("pi.extensions", "pi", ("pi", "update", "--extensions"), 600),
            (".pi/agent/bin", ".pi/agent/install"),
        ),
        (
            Step("codex", "codex", ("codex", "update"), 900),
            (".codex/packages/standalone",),
        ),
        (
            Step(
                "droid",
                "droid",
                ("droid", "update"),
                900,
                env=(("FACTORY_DROID_AUTO_UPDATE_ENABLED", "true"),),
            ),
            (".local/bin",),
        ),
        (Step("grok", "grok", ("grok", "update"), 600), (".grok",)),
        (
            Step("claude-science", "claude-science", ("claude-science", "update"), 900),
            (".claude-science/bin",),
        ),
        (Step("ntn", "ntn", ("ntn", "update"), 300), (".local/bin",)),
        (Step("rotom", "rotom", ("rotom", "update"), 300), (".local/bin",)),
        (Step("jh", "jh", ("jh", "upgrade"), 300), (".local/bin",)),
    )


def resolve_native_step(
    step: Step, roots: tuple[str, ...], home: Path, resolved: str
) -> tuple[Step, str | None]:
    """Verify native binary ownership; refuse package-manager or mise-owned binaries."""
    path = Path(resolved)
    target = path.resolve()
    mise_data = Path(os.environ.get("MISE_DATA_DIR") or home / ".local/share/mise")
    mise_root = mise_data.resolve()
    if (
        target.is_relative_to(mise_root)
        or path.is_relative_to(mise_data)
        or path.is_relative_to(mise_root)
        or "Cellar" in target.parts
        or any(target.is_relative_to(root) for root in MANAGER_ROOTS)
    ):
        return step, f"{path} is package-manager owned; skipped"
    home_root = home.resolve()
    if not any(target.is_relative_to(home_root / root) for root in roots):
        return step, f"{path} has no verified native owner; skipped"
    return replace(step, command=(str(path), *step.command[1:])), None


def _is_standalone_mise(home: Path, mise: str) -> bool:
    policy = load_host_policy(home)
    if policy.mise_path is not None:
        return False
    target = Path(mise).resolve()
    return not (
        "Cellar" in target.parts
        or any(target.is_relative_to(root) for root in MANAGER_ROOTS)
    )


def _verify_mise_declaration_matches(
    repo_root: Path, home: Path, mise: str
) -> str | None:
    """Confirm active global mise config and lockfile match repository reference."""
    safety = check_mise_safety(repo_root, home, mise)
    if safety.error:
        return safety.error
    if safety.extra_configs:
        return "extra global mise configs active: " + ", ".join(
            str(p) for p in safety.extra_configs
        )
    if safety.live_only_tools:
        return "live-only global tools conflict with reference: " + ", ".join(
            safety.live_only_tools
        )
    if safety.alias_conflicts:
        return "live alias backend conflict with reference: " + ", ".join(
            safety.alias_conflicts
        )
    ref_dir = repo_root / "reference/.config/mise"
    live_dir = home / ".config/mise"
    for filename in ("config.toml", "mise.lock"):
        ref_file = ref_dir / filename
        live_file = live_dir / filename
        if not ref_file.is_file():
            continue
        if not live_file.is_file():
            return f"live {live_file} missing; run mise run mise-sync -- --apply first"
        if (
            not same_file(live_file, ref_file)
            and live_file.read_bytes() != ref_file.read_bytes()
        ):
            return (
                f"live {live_file} differs from reference {ref_file}; "
                "reconcile with mise-sync before update"
            )
    return None


def _installed_owned_mise_tools(
    repo_root: Path, home: Path, mise: str
) -> tuple[str, ...]:
    ref_cfg = repo_root / "reference/.config/mise/config.toml"
    ref_tools, ref_aliases = parse_tool_declaration(ref_cfg, required=True)
    r = run_process_group(
        (mise, "ls", "--installed", "--json", "-C", str(home)),
        env=canonical_mise_environment(home),
        timeout_seconds=120,
    )
    if r.returncode != 0:
        raise RuntimeError(f"mise ls failed: {r.stderr.strip()}")
    doc = json.loads(r.stdout)
    if not isinstance(doc, dict):
        raise RuntimeError("mise ls returned non-object JSON")
    backend_to_alias = {b: a for a, b in ref_aliases.items()}
    owned: set[str] = set()
    for name in doc:
        if not isinstance(name, str):
            continue
        canonical = backend_to_alias.get(name, name)
        if canonical in ref_tools:
            owned.add(canonical)
    return tuple(sorted(owned))


def _needs_sprite_force(output: str) -> bool:
    lower = output.lower()
    return "--force" in lower and any(
        hint in lower
        for hint in ("not a tty", "not a terminal", "stdin", "non-interactive")
    )


def _run_step(step: Step, home: Path) -> int:
    print(f"RUN     {step.name}: {format_command(step.command)}", flush=True)
    env: dict[str, str] | None = None
    if step.use_mise_gh:
        env = mise_github_environment(home)
    elif step.use_mise_env:
        env = canonical_mise_environment(home)
    elif step.env:
        env = os.environ.copy()
    if env is not None and step.env:
        env.update(dict(step.env))
    try:
        if step.name == "sprite.version":
            r = run_process_group(
                step.command,
                cwd=step.cwd or home,
                env=env,
                capture_output=True,
                timeout_seconds=step.timeout,
                stdin_text=step.stdin_text,
            )
            combined = f"{r.stdout}{r.stderr}"
            if r.stdout:
                sys.stdout.write(r.stdout)
            if r.stderr:
                sys.stderr.write(r.stderr)
            if r.returncode != 0 and _needs_sprite_force(combined):
                r = run_process_group(
                    (*step.command, "--force"),
                    cwd=step.cwd or home,
                    env=env,
                    capture_output=False,
                    timeout_seconds=step.timeout,
                )
        else:
            r = run_process_group(
                step.command,
                cwd=step.cwd or home,
                env=env,
                capture_output=False,
                timeout_seconds=step.timeout,
                stdin_text=step.stdin_text,
            )
        if r.returncode != 0:
            print(f"ERROR   {step.name}: exited {r.returncode}", file=sys.stderr)
        return r.returncode
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"ERROR   {step.name}: {error}", file=sys.stderr)
        return 1


def run_update_host(
    repo_root: Path,
    home: Path,
    *,
    apply: bool = False,
    executable_finder: ExecutableFinder = shutil.which,
    skip_mise_self: bool = False,
    skip_yazi: bool = False,
) -> int:
    """Preview or update host package managers, locked mise tools, native CLIs, and generated/."""
    if apply:
        require_mutation_allowed(home)
    steps: list[Step] = []

    if brew := executable_finder("brew"):
        no_cleanup = (("HOMEBREW_NO_INSTALL_CLEANUP", "1"),)
        steps.extend((
            Step("brew.metadata", "brew", (brew, "update"), 300),
            Step(
                "brew.formulae",
                "brew",
                (brew, "upgrade", "--formula"),
                1800,
                env=no_cleanup,
            ),
            Step(
                "brew.casks",
                "brew",
                (brew, "upgrade", "--cask"),
                1800,
                env=no_cleanup,
            ),
        ))

    pre_failed = False
    if mise := canonical_mise_executable(home):
        if not skip_mise_self and _is_standalone_mise(home, mise):
            steps.append(
                Step(
                    "mise.self",
                    "mise",
                    (mise, "self-update", "--yes"),
                    300,
                    use_mise_env=True,
                )
            )
        conflict = _verify_mise_declaration_matches(repo_root, home, mise)
        if conflict:
            print(f"ERROR   mise ownership conflict: {conflict}", file=sys.stderr)
            pre_failed = True
        else:
            try:
                owned = _installed_owned_mise_tools(repo_root, home, mise)
                if owned:
                    steps.extend((
                        Step(
                            "mise.installed-tools",
                            "mise",
                            (
                                mise,
                                "install",
                                "--locked",
                                "--yes",
                                "-C",
                                str(home),
                                *owned,
                            ),
                            1800,
                            use_mise_gh=True,
                        ),
                        Step(
                            "mise.shims",
                            "mise",
                            (mise, "reshim", "--force", "-C", str(home)),
                            300,
                            use_mise_env=True,
                        ),
                    ))
            except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as error:
                print(f"ERROR   mise.installed-tools: {error}", file=sys.stderr)
                pre_failed = True

    if (bun := executable_finder("bun")) and (
        home / ".bun/install/global/package.json"
    ).is_file():
        steps.append(Step("bun.global", "bun", (bun, "update", "-g"), 600))
    if uv := executable_finder("uv"):
        steps.append(Step("uv.tools", "uv", (uv, "tool", "upgrade", "--all"), 600))
    if tldr := executable_finder("tldr"):
        steps.append(Step("tldr.pages", "tldr", (tldr, "--update"), 180))
    if not skip_yazi and (ya := executable_finder("ya")):
        steps.append(
            Step("yazi.packages", "ya", (ya, "pkg", "install", "--discard"), 300)
        )
    if gh := executable_finder("gh"):
        steps.append(
            Step("gh.extensions", "gh", (gh, "extension", "upgrade", "--all"), 300)
        )

    for step, roots in native_updaters(home):
        if step.tool == "herdr" and os.environ.get("HERDR_ENV") == "1":
            continue
        found = executable_finder(step.tool)
        if not found:
            continue
        bound, skip_reason = resolve_native_step(step, roots, home, found)
        if skip_reason:
            print(f"SKIPPED {step.name}: {skip_reason}")
        else:
            steps.append(bound)

    if not apply:
        for step in steps:
            print(f"PLANNED {step.name}: {format_command(step.command)}")
        return 1 if pre_failed else 0

    failed = pre_failed
    for step in steps:
        if _run_step(step, home) != 0:
            failed = True
    gen_rc, gen_lines = run_generate(repo_root, home, apply=True, network=False)
    for line in gen_lines:
        print(line, file=sys.stderr if line.startswith("ERROR") else sys.stdout)
    return 1 if (failed or gen_rc != 0) else 0


def run_upgrade_baseline(
    repo_root: Path,
    home: Path,
    *,
    apply: bool = False,
    executable_finder: ExecutableFinder = shutil.which,
) -> int:
    """Preview or advance the shared mise lockfile and linked Yazi package.toml."""
    if apply:
        require_mutation_allowed(home)
    steps: list[Step] = []

    if mise := canonical_mise_executable(home):
        ref = repo_root / "reference/.config/mise/config.toml"
        live = home / ".config/mise/config.toml"
        ref_locks = ref.with_name("locks")
        live_locks = live.with_name("locks")
        locks_ok = not ref_locks.exists() or same_file(live_locks, ref_locks)
        if not (
            same_file(live, ref)
            and same_file(live.with_name("mise.lock"), ref.with_name("mise.lock"))
            and locks_ok
        ):
            print(
                "ERROR   live mise config/lock/locks must link to this checkout",
                file=sys.stderr,
            )
            return 1
        configs = loaded_global_configs(home, mise)
        if len(configs) != 1 or not (
            configs[0].name == live.name and same_file(configs[0].parent, live.parent)
        ):
            print(
                "ERROR   mise must load the shared config at its live path",
                file=sys.stderr,
            )
            return 1
        steps.append(
            Step(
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
                cwd=home,
                use_mise_gh=True,
            )
        )

    if ya := executable_finder("ya"):
        if same_file(
            home / ".config/yazi/package.toml",
            repo_root / "reference/.config/yazi/package.toml",
        ):
            steps.append(
                Step("yazi.packages", "ya", (ya, "pkg", "upgrade"), 300, cwd=home)
            )
        else:
            print(
                "SKIPPED yazi.packages: live package.toml does not link to this checkout"
            )

    if not apply:
        for step in steps:
            print(f"PLANNED {step.name}: {format_command(step.command)}")
        return 0

    return 1 if any(_run_step(step, home) != 0 for step in steps) else 0


def _probe_remaining(repo_root: Path, home: Path) -> list[str]:
    probes: list[tuple[str, tuple[str, ...], Path]] = []
    if mas := shutil.which("mas"):
        probes.append(("mas", (mas, "outdated"), home))
    if mise := canonical_mise_executable(home):
        probes.append((
            "repo.mise",
            (mise, "outdated", "--bump", "--local", "--json"),
            repo_root,
        ))
    if uv := shutil.which("uv"):
        probes.append((
            "repo.uv-lock",
            (uv, "lock", "--upgrade", "--dry-run"),
            repo_root,
        ))

    def run_one(item: tuple[str, tuple[str, ...], Path]) -> list[str]:
        label, cmd, cwd = item
        try:
            r = run_process_group(cmd, cwd=cwd, timeout_seconds=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            return [f"WARN    {label}: probe failed ({error})"]
        if r.returncode != 0:
            detail = (r.stderr or r.stdout).strip().splitlines()
            first = detail[0] if detail else f"exited {r.returncode}"
            return [f"WARN    {label}: probe failed ({first})"]
        if label == "repo.mise":
            raw = r.stdout.strip()
            if not raw or raw in {"{}", "[]"}:
                return []
            try:
                doc = json.loads(raw)
                if isinstance(doc, dict):
                    return [
                        f"INFO    repo.mise: {name} {info.get('current', '?')} -> {info.get('latest', '?')}"
                        for name, info in sorted(doc.items())
                        if isinstance(info, dict)
                    ]
            except json.JSONDecodeError:
                pass
            return [f"INFO    repo.mise: {raw.splitlines()[0]}"]
        if label == "repo.uv-lock":
            combined = (r.stderr + "\n" + r.stdout).splitlines()
            changes = [
                ln.strip()
                for ln in combined
                if ln.strip().startswith((
                    "Update ",
                    "Add ",
                    "Remove ",
                    "Updated ",
                    "Added ",
                    "Removed ",
                ))
            ]
            return [f"INFO    repo.uv-lock: {ln}" for ln in changes]
        lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
        return [f"INFO    {label}: {ln}" for ln in lines]

    out: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for batch in pool.map(run_one, probes):
            out.extend(batch)
    return out


def run_upgrade_all(
    repo_root: Path,
    home: Path,
    *,
    apply: bool = False,
    executable_finder: ExecutableFinder = shutil.which,
) -> int:
    """Preview or run full upgrade: mise self-update, shared baseline, host updates, verify, remaining probes."""
    if apply:
        require_mutation_allowed(home)
    failed = False

    mise = canonical_mise_executable(home)
    ran_mise_self = False
    if mise and _is_standalone_mise(home, mise):
        self_step = Step(
            "mise.self",
            "mise",
            (mise, "self-update", "--yes"),
            300,
            use_mise_env=True,
        )
        ran_mise_self = True
        if not apply:
            print(f"PLANNED {self_step.name}: {format_command(self_step.command)}")
        elif _run_step(self_step, home) != 0:
            failed = True

    base_rc = run_upgrade_baseline(
        repo_root, home, apply=apply, executable_finder=executable_finder
    )
    if base_rc != 0:
        failed = True

    yazi_linked = same_file(
        home / ".config/yazi/package.toml",
        repo_root / "reference/.config/yazi/package.toml",
    )
    host_rc = run_update_host(
        repo_root,
        home,
        apply=apply,
        executable_finder=executable_finder,
        skip_mise_self=ran_mise_self,
        skip_yazi=yazi_linked,
    )
    if host_rc != 0:
        failed = True

    if not apply:
        print("PLANNED verify: mise run verify")
        return 1 if failed else 0

    verify_cmd = (mise or "mise", "run", "verify")
    v = run_process_group(
        verify_cmd,
        cwd=repo_root,
        capture_output=False,
        timeout_seconds=600,
    )
    if v.returncode != 0:
        failed = True
    for note in _probe_remaining(repo_root, home):
        print(note)
    return 1 if failed else 0


def run_clean(
    home: Path,
    *,
    apply: bool = False,
    executable_finder: ExecutableFinder = shutil.which,
) -> int:
    if apply:
        require_mutation_allowed(home)
    steps: list[Step] = []
    if mise := canonical_mise_executable(home):
        cmd = (mise, "prune", "--yes") if apply else (mise, "prune", "--dry-run")
        steps.append(Step("mise.prune", "mise", cmd, 300, use_mise_env=True))
    if brew := executable_finder("brew"):
        steps.extend((
            Step(
                "brew.autoremove",
                "brew",
                (brew, "autoremove") if apply else (brew, "autoremove", "--dry-run"),
                300,
            ),
            Step(
                "brew.cleanup",
                "brew",
                (brew, "cleanup") if apply else (brew, "cleanup", "--dry-run"),
                300,
            ),
        ))
    # In preview mode, run pure-Rust `mise prune --dry-run` to show concrete items,
    # but only print planned commands for Homebrew because even `brew --dry-run` can
    # trigger Portable Ruby self-bootstrap on hosts lacking it.
    failed = False
    for step in steps:
        if not apply and step.tool == "brew":
            print(f"PLANNED {step.name}: {format_command(step.command)}")
        elif _run_step(step, home) != 0:
            failed = True
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Update host tools, advance shared baselines, or clean caches."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, desc in (
        ("host", "Update host package managers, locked mise tools, and native CLIs."),
        (
            "baseline",
            "Advance shared mise.lock and Yazi package.toml on the maintenance host.",
        ),
        ("all", "Run host update, verify, and report remaining manual updates."),
        ("clean", "Prune unused mise tool versions and Homebrew caches."),
    ):
        p = sub.add_parser(name, help=desc)
        p.add_argument(
            "--apply", action="store_true", help="Apply updates instead of previewing."
        )
    args = parser.parse_args(argv)
    home = Path.home()
    try:
        if args.command == "host":
            return run_update_host(REPO_ROOT, home, apply=args.apply)
        if args.command == "baseline":
            return run_upgrade_baseline(REPO_ROOT, home, apply=args.apply)
        if args.command == "all":
            return run_upgrade_all(REPO_ROOT, home, apply=args.apply)
        return run_clean(home, apply=args.apply)
    except (HostPolicyError, RuntimeError, ValueError) as error:
        print(f"ERROR   {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
