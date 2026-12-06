"""Inspect host capabilities without installing or changing them."""

from __future__ import annotations

import argparse
import os
import platform
import shlex
import shutil
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from ruamel.yaml import YAML, YAMLError

from .check_git import private_git_findings
from .check_herdr import inspect_herdr
from .check_macos import (
    maxfiles_findings,
    session_health_findings,
)
from .check_mise import (
    mise_installation_findings,
    mise_project_uv_finding,
    mise_runtime_binding_finding,
    mise_shim_finding,
    mise_systemd_shim_findings,
)
from .check_paths import host_path_findings
from .check_skillshare import skillshare_findings, skillshare_ownership_finding
from .generate import shim_aware_finder
from .generate_specs import COMPLETION_SPECS, FUNCTION_SPECS, PLUGIN_SPECS
from .host_policy import (
    HostPolicy,
    HostPolicyError,
    host_policy_path,
    load_host_policy,
)
from .mise import canonical_mise_executable
from .models import CheckReport, ExecutableFinder, Finding, Severity
from .profiles import HostProfile, resolve_profile
from .render import emit_json, finding_document, render_findings

AUDIT_ONLY_NON_APPLICABLE_CHECKS = frozenset(
    {
        "reference.host_paths",
        "shell.bash",
        "shell.plugins",
        "shell.completions",
        "shell.functions",
        "executable.starship",
        "executable.herdr",
        "executable.atuin",
        "executable.zoxide",
        "executable.hunk",
        "executable.lazygit",
        "executable.lazydocker",
    },
)
AUDIT_ONLY_NON_APPLICABLE_PREFIXES = ("generated.",)


def _apply_audit_only_applicability(findings: list[Finding]) -> list[Finding]:
    return [
        (
            Finding(
                finding.check,
                None,
                finding.code,
                finding.message,
                finding.path,
            )
            if finding.check in AUDIT_ONLY_NON_APPLICABLE_CHECKS
            or finding.check.startswith(AUDIT_ONLY_NON_APPLICABLE_PREFIXES)
            else finding
        )
        for finding in findings
    ]


def _check_executable(
    tool: str,
    *,
    required: bool,
    executable_finder: ExecutableFinder,
    missing_action: str | None = None,
) -> Finding:
    executable = executable_finder(tool)
    if executable:
        return Finding(
            f"executable.{tool}",
            Severity.OK,
            f"executable.{tool}.ready",
            f"{tool} is available",
            Path(executable),
        )
    severity = Severity.ERROR if required else Severity.WARN
    return Finding(
        f"executable.{tool}",
        severity,
        f"executable.{tool}.missing",
        f"{tool} is not available on PATH",
        action=missing_action or f"Install {tool} if this host needs that capability.",
    )


def _host_policy_finding(home: Path) -> tuple[Finding | None, HostPolicy | None]:
    path = host_policy_path(home)
    if not path.exists() and not path.is_symlink():
        return None, HostPolicy()
    try:
        policy = load_host_policy(home)
    except HostPolicyError as error:
        return (
            Finding(
                "host_policy.mode",
                Severity.ERROR,
                "host_policy.invalid",
                str(error),
                path,
                f"Edit or remove {path} before using dotfiles operations.",
            ),
            None,
        )
    if policy.audit_only:
        return (
            Finding(
                "host_policy.mode",
                Severity.OK,
                "host_policy.audit_only",
                "Host policy permits inspection but disables mutating dotfiles operations",
                path,
            ),
            policy,
        )
    return (
        Finding(
            "host_policy.mode",
            Severity.OK,
            "host_policy.managed",
            "Host policy permits managed dotfiles operations",
            path if path.is_file() else None,
        ),
        policy,
    )


def _gh_config_path(
    home: Path,
    env: Mapping[str, str] | None = None,
) -> Path:
    if env is not None:
        if gh_config_dir := env.get("GH_CONFIG_DIR", "").strip():
            return Path(gh_config_dir).expanduser() / "config.yml"
        if xdg_config_home := env.get("XDG_CONFIG_HOME", "").strip():
            return Path(xdg_config_home).expanduser() / "gh" / "config.yml"
    return home / ".config/gh/config.yml"


def _gh_pager_finding(
    home: Path,
    *,
    executable_finder: ExecutableFinder,
    env: Mapping[str, str] | None = None,
) -> Finding | None:
    config_path = _gh_config_path(home, env)
    config_pager: str | None = None
    if config_path.is_file():
        try:
            data = YAML(typ="safe").load(config_path.read_text())
        except (OSError, UnicodeError) as error:
            return Finding(
                "gh.pager",
                Severity.WARN,
                "gh.pager_unreadable",
                f"gh configuration could not be read ({type(error).__name__})",
                config_path,
                f"Inspect {config_path} or preview with mise run restore -- gh.",
            )
        except YAMLError as error:
            mark = getattr(error, "problem_mark", None)
            line = getattr(mark, "line", None)
            column = getattr(mark, "column", None)
            location = (
                f" at line {line + 1}, column {column + 1}"
                if isinstance(line, int) and isinstance(column, int)
                else ""
            )
            return Finding(
                "gh.pager",
                Severity.WARN,
                "gh.pager_unreadable",
                f"gh configuration could not be parsed ({type(error).__name__}{location})",
                config_path,
                f"Inspect {config_path} or preview with mise run restore -- gh.",
            )
        if isinstance(data, dict):
            raw_pager = data.get("pager")
            if isinstance(raw_pager, str) and raw_pager:
                config_pager = raw_pager

    pager: str | None = None
    env_source: str | None = None
    if env is not None and "GH_PAGER" in env:
        if not env["GH_PAGER"]:
            return None
        pager = env["GH_PAGER"]
        env_source = "GH_PAGER"
    elif config_pager is not None:
        pager = config_pager
    elif env is not None and env.get("PAGER"):
        pager = env["PAGER"]
        env_source = "PAGER"
    else:
        return None

    source_path = None if env_source is not None else config_path
    try:
        tokens = shlex.split(pager)
    except ValueError:
        tokens = []
    if not tokens:
        return Finding(
            "gh.pager",
            Severity.WARN,
            "gh.pager_invalid",
            (
                f"gh pager from {env_source} is invalid or blank"
                if env_source is not None
                else "gh pager configuration has invalid shell quoting or is blank"
            ),
            source_path,
            (
                f"Update or unset {env_source}."
                if env_source is not None
                else f"Update {config_path} (preview with mise run restore -- gh)."
            ),
        )
    command = tokens[0]
    command_path = Path(command).expanduser()
    resolved = (
        str(command_path)
        if command_path.is_absolute()
        and command_path.is_file()
        and os.access(command_path, os.X_OK)
        else executable_finder(command)
    )
    if resolved:
        return Finding(
            "gh.pager",
            Severity.OK,
            "gh.pager_ready",
            f"gh pager executable '{command}' is available",
            Path(resolved),
        )
    return Finding(
        "gh.pager",
        Severity.WARN,
        "gh.pager_missing",
        (
            f"gh pager executable '{command}' from {env_source} is not available on PATH"
            if env_source is not None
            else f"gh pager executable '{command}' is not available on PATH"
        ),
        source_path,
        (
            f"Update or unset {env_source}, or install the configured pager."
            if env_source is not None
            else f"Sync {config_path} (preview with mise run restore -- gh) or install the configured pager."
        ),
    )


def _file_capability(
    check: str,
    file_path: Path,
    label: str,
    missing_action: str | None = None,
) -> Finding:
    exists = file_path.is_file()
    return Finding(
        check,
        Severity.OK if exists else Severity.WARN,
        f"{check}_{'ready' if exists else 'missing'}",
        f"{label} {'exists' if exists else 'is missing'}",
        file_path,
        None if exists else missing_action,
    )


def _owned_generated_capability(
    check: str,
    file_path: Path,
    label: str,
    *,
    tool_available: bool,
) -> Finding | None:
    action = "Run mise run generate, then mise run generate -- --apply."
    if tool_available:
        return _file_capability(check, file_path, label, action)
    if file_path.exists() or file_path.is_symlink():
        return Finding(
            check,
            Severity.WARN,
            f"{check}_stale",
            f"{label} is stale because its generator is not available",
            file_path,
            action,
        )
    return None


def _generated_directory_finding(directory_path: Path, label: str) -> Finding:
    if directory_path.is_symlink():
        return Finding(
            f"shell.{label}",
            Severity.WARN,
            f"shell.{label}_symlinked",
            f"Generated shell {label} directory is a symlink",
            directory_path,
            "Remove the symlink before regenerating repository-owned generated state.",
        )
    if not directory_path.is_dir():
        return Finding(
            f"shell.{label}",
            Severity.WARN,
            f"shell.{label}_missing",
            f"Generated shell {label} directory is missing",
            directory_path,
            "Run mise run generate, which owns this generated state.",
        )
    populated = any(
        child.name != ".gitkeep"
        for child in directory_path.rglob("*")
        if child.is_file() or child.is_symlink()
    )
    return Finding(
        f"shell.{label}",
        Severity.OK if populated else Severity.WARN,
        f"shell.{label}_{'ready' if populated else 'empty'}",
        f"Generated shell {label} directory "
        f"{'contains generated data' if populated else 'contains no generated data'}",
        directory_path,
        None if populated else "Run mise run generate if the host uses it.",
    )


# Deep enough to reach XDG app configs such as ~/.config/Code/User/settings.json
# (mapped by mackup/applications/visual-studio-code.cfg); deeper macOS paths
# under Library are covered by the dedicated area scan below.
HOME_LINK_SCAN_DEPTH = 4
LIBRARY_LINK_SCAN_DEPTH = 4
LIBRARY_LINK_SCAN_AREAS = ("Library/Application Support", "Library/Preferences")
HOME_LINK_SKIP_ROOT_DIRS = frozenset({
    "Library",
    ".cache",
    ".npm",
    ".bun",
    ".cargo",
    ".rustup",
    ".orbstack",
    ".docker",
    ".Trash",
    "__pycache__",
})
LINK_SCAN_SKIP_NESTED_DIRS = frozenset({
    "Cache",
    "Caches",
    "Code Cache",
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "GraphiteDawnCache",
    "GrShaderCache",
    "ShaderCache",
    "IndexedDB",
    "Local Storage",
    "Session Storage",
    "Service Worker",
    "ServiceWorker",
    "CachedData",
    "blob_storage",
    "CacheStorage",
    "WebStorage",
    "Crashpad",
    "Partitions",
    "File System",
    "Shared Dictionary",
    "Network",
    "node_modules",
    ".git",
    "__pycache__",
})


@dataclass(frozen=True)
class SymlinkScan:
    links: tuple[Path, ...]
    unreadable_paths: tuple[Path, ...]


def _collect_symlinks(
    root: Path,
    depth: int,
    *,
    skip_names: frozenset[str],
    hidden_root_entries_only: bool = False,
) -> SymlinkScan:
    links: list[Path] = []
    unreadable_paths: list[Path] = []
    root_str = str(root)
    pending: list[tuple[str, int]] = [(root_str, depth)]
    while pending:
        directory, remaining = pending.pop()
        is_root = directory == root_str
        try:
            with os.scandir(directory) as scanner:
                entries = list(scanner)
        except OSError:
            unreadable_paths.append(Path(directory))
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    links.append(Path(entry.path))
                    continue
                name = entry.name
                if hidden_root_entries_only and is_root and not name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if is_root and name in skip_names:
                        continue
                    if not is_root and name in LINK_SCAN_SKIP_NESTED_DIRS:
                        continue
                    if remaining > 1:
                        pending.append((entry.path, remaining - 1))
            except OSError:
                unreadable_paths.append(Path(entry.path))
                continue
    return SymlinkScan(tuple(links), tuple(unreadable_paths))


def _dangling_repo_link_findings(repo_root: Path, home: Path) -> list[Finding]:
    """Report $HOME symlinks into the repository whose targets are gone."""
    repository = repo_root.resolve()
    home_scan = _collect_symlinks(
        home,
        HOME_LINK_SCAN_DEPTH,
        skip_names=HOME_LINK_SKIP_ROOT_DIRS,
        hidden_root_entries_only=True,
    )
    links = list(home_scan.links)
    unreadable_paths = list(home_scan.unreadable_paths)
    for area in LIBRARY_LINK_SCAN_AREAS:
        area_root = home / area
        if area_root.is_dir():
            area_scan = _collect_symlinks(
                area_root, LIBRARY_LINK_SCAN_DEPTH, skip_names=frozenset()
            )
            links.extend(area_scan.links)
            unreadable_paths.extend(area_scan.unreadable_paths)
    findings = []
    for link in sorted(links):
        try:
            raw_target = link.readlink()
        except OSError:
            unreadable_paths.append(link)
            continue
        target = Path(raw_target)
        if not target.is_absolute():
            target = link.parent / target
        target = Path(os.path.normpath(target))
        if not target.is_relative_to(repository) or link.exists():
            continue
        findings.append(
            Finding(
                "home.repo_links",
                Severity.WARN,
                "home.dangling_repo_link",
                f"Symlink into the repository is dangling (-> {raw_target})",
                link,
                "Remove the link, or restore its application with "
                "mise run restore -- <application> --apply.",
            ),
        )
    if unreadable_paths:
        unique_unreadable_paths = sorted(set(unreadable_paths))
        findings.append(
            Finding(
                "home.repo_links",
                Severity.WARN,
                "home.repo_links_inspection_unavailable",
                f"Repository symlink inspection could not read {len(unique_unreadable_paths)} paths; first unreadable path: {unique_unreadable_paths[0]}",
                unique_unreadable_paths[0],
                "Inspect path permissions before relying on the repository symlink result.",
            ),
        )
    if not findings:
        findings.append(
            Finding(
                "home.repo_links",
                Severity.OK,
                "home.repo_links_clean",
                "No dangling repository symlinks under $HOME",
            ),
        )
    return findings


def _bash_integration_finding(
    repo_root: Path,
    home: Path,
    *,
    mutation_allowed: bool = True,
) -> Finding:
    bashrc = home / ".bashrc"
    module_path = repo_root.resolve() / "shell/bash/init.bash"
    try:
        configured = bashrc.is_file() and str(module_path) in bashrc.read_text()
    except (OSError, UnicodeError) as error:
        return Finding(
            "shell.bash",
            Severity.WARN,
            "shell.bash_unavailable",
            f"Bash integration could not be inspected: {error}",
            bashrc,
            "Inspect ~/.bashrc readability before changing Bash integration.",
        )
    return Finding(
        "shell.bash",
        Severity.OK if configured else Severity.WARN,
        "shell.bash_ready" if configured else "shell.bash_missing",
        "Bash loads the Linux Lite module"
        if configured
        else "Bash does not load the Linux Lite module",
        bashrc,
        None
        if configured
        else (
            "Preview with mise run setup-linux-lite, then apply with "
            "mise run setup-linux-lite -- --apply."
            if mutation_allowed
            else "Host policy disables dotfiles setup; keep Bash with its host owner."
        ),
    )


def _repo_commands_path_finding(repo_root: Path) -> Finding:
    commands = (repo_root / "commands").resolve()
    active_directories = {
        Path(entry).expanduser().resolve()
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry
    }
    exposed = commands if commands in active_directories else None
    return Finding(
        "shell.repo_commands",
        Severity.WARN if exposed else Severity.OK,
        ("shell.repo_commands_exposed" if exposed else "shell.repo_commands_isolated"),
        (
            "Linux PATH exposes the repository commands/ directory"
            if exposed
            else "Linux PATH does not expose the repository commands/ directory"
        ),
        exposed,
        (
            "Remove dotfiles commands from Bash or global mise PATH configuration."
            if exposed
            else None
        ),
    )


def inspect_host(
    repo_root: Path,
    home: Path,
    *,
    executable_finder: ExecutableFinder = shutil.which,
    system_name: str | None = None,
    profile: str | HostProfile = HostProfile.AUTO,
    env: Mapping[str, str] | None = None,
) -> CheckReport:
    """Return explicit required and optional capabilities for this host."""
    active_system = system_name or platform.system()
    active_profile = resolve_profile(profile, active_system)
    required_commands = (
        ("git", "mise")
        if active_profile is HostProfile.LINUX_LITE
        else ("git", "python", "uv", "mise")
    )
    policy_finding, host_policy = _host_policy_finding(home)
    policy_valid = host_policy is not None
    findings = [policy_finding] if policy_finding else []
    findings.extend(
        _check_executable(
            command,
            required=True,
            executable_finder=executable_finder,
        )
        for command in required_commands
    )
    skillshare_finding = _check_executable(
        "skillshare",
        required=False,
        executable_finder=executable_finder,
    )
    owned_tool_finder = shim_aware_finder(executable_finder, home=home)

    # Pre-submit independent read-only I/O checks concurrently on real host runs.
    project_uv_future: Future[Finding | None] | None = None
    git_future: Future[list[Finding]] | None = None
    skillshare_owner_future: Future[Finding | None] | None = None
    dangling_future: Future[list[Finding]] | None = None
    host_paths_future: Future[list[Finding]] | None = None
    session_health_future: Future[list[Finding]] | None = None
    maxfiles_future: Future[list[Finding]] | None = None
    pool: ThreadPoolExecutor | None = None
    if executable_finder is shutil.which:
        pool = ThreadPoolExecutor(max_workers=6)
        if policy_valid:
            project_uv_future = pool.submit(mise_project_uv_finding, repo_root, home)
            skillshare_owner_future = pool.submit(
                skillshare_ownership_finding, home, skillshare_finding.path
            )
        git_future = pool.submit(private_git_findings, home)
        dangling_future = pool.submit(_dangling_repo_link_findings, repo_root, home)
        host_paths_future = pool.submit(
            host_path_findings, repo_root, home, active_system
        )
        if active_profile is not HostProfile.LINUX_LITE:
            if active_system == "Darwin":
                session_health_future = pool.submit(
                    session_health_findings, executable_finder
                )
                maxfiles_future = pool.submit(
                    maxfiles_findings, executable_finder, repo_root
                )
            # Warm the single `mise bin-paths` call concurrently.
            first_tool = next(
                (spec.tool for spec in FUNCTION_SPECS if spec.tool != "mise"), None
            )
            if first_tool is not None:
                pool.submit(owned_tool_finder, first_tool)

    try:
        if policy_valid:
            findings.extend(
                mise_installation_findings(
                    home,
                    executable_finder=executable_finder,
                    scan_host_path=executable_finder is shutil.which,
                ),
            )
            if mise_shims := mise_shim_finding(
                home,
                dotfiles_managed=not host_policy.audit_only,
            ):
                findings.append(mise_shims)
            if project_uv_future is not None and (
                project_uv := project_uv_future.result()
            ):
                findings.append(project_uv)
        if policy_valid and active_system == "Linux":
            findings.extend(mise_systemd_shim_findings(home))
        findings.extend(
            git_future.result()
            if git_future is not None
            else private_git_findings(home)
        )
        findings.append(skillshare_finding)
        findings.extend(skillshare_findings(home))
        if skillshare_owner_future is not None and (
            ownership := skillshare_owner_future.result()
        ):
            findings.append(ownership)
        findings.extend((
            _check_executable(
                "starship", required=False, executable_finder=executable_finder
            ),
            _check_executable(
                "herdr",
                required=False,
                executable_finder=executable_finder,
                missing_action="Install Herdr with its official installer: "
                "curl -fsSL https://herdr.dev/install.sh | sh",
            ),
        ))
        findings.extend(inspect_herdr(home))
        effective_env = (
            env
            if env is not None
            else (os.environ if executable_finder is shutil.which else None)
        )
        if gh_pager := _gh_pager_finding(
            home,
            executable_finder=executable_finder,
            env=effective_env,
        ):
            findings.append(gh_pager)
        for command in ("atuin", "zoxide", "hunk", "lazygit", "lazydocker"):
            findings.append(
                _check_executable(
                    command,
                    required=False,
                    executable_finder=executable_finder,
                    missing_action=(
                        "Preview with mise run mise-sync, then apply with "
                        "mise run mise-sync -- --apply."
                    ),
                ),
            )
        findings.append(
            _check_executable(
                "btop",
                required=False,
                executable_finder=executable_finder,
                missing_action=(
                    "Install btop with Homebrew: brew install btop."
                    if active_system == "Darwin"
                    else (
                        "Preview with mise run mise-sync, then apply with "
                        "mise run mise-sync -- --apply."
                    )
                ),
            ),
        )
        findings.extend(
            dangling_future.result()
            if dangling_future is not None
            else _dangling_repo_link_findings(repo_root, home)
        )
        findings.extend(
            host_paths_future.result()
            if host_paths_future is not None
            else host_path_findings(repo_root, home, active_system)
        )
        if active_profile is HostProfile.LINUX_LITE:
            findings.extend((
                _bash_integration_finding(
                    repo_root,
                    home,
                    mutation_allowed=bool(host_policy and not host_policy.audit_only),
                ),
                _repo_commands_path_finding(repo_root),
            ))
            if host_policy and host_policy.audit_only:
                findings = _apply_audit_only_applicability(findings)
            return CheckReport(
                schema_version=1,
                findings=tuple(findings),
                profile=active_profile,
            )
        if active_system == "Darwin":
            findings.extend(
                session_health_future.result()
                if session_health_future is not None
                else session_health_findings(executable_finder)
            )
            findings.extend(
                maxfiles_future.result()
                if maxfiles_future is not None
                else maxfiles_findings(executable_finder, repo_root)
            )
        findings.append(
            _check_executable(
                "tv",
                required=False,
                executable_finder=executable_finder,
            ),
        )
        findings.append(
            _file_capability(
                "television.config",
                home / ".config/television/config.toml",
                "Television configuration",
            ),
        )
        for directory in ("plugins", "completions", "functions"):
            findings.append(
                _generated_directory_finding(
                    repo_root / "generated" / directory, directory
                ),
            )
        if policy_valid:
            mise_binding = mise_runtime_binding_finding(
                repo_root / "generated/functions/_mise.bash",
                home,
            )
            if mise_binding:
                findings.append(mise_binding)
        for function_spec in FUNCTION_SPECS:
            tool = function_spec.tool
            tool_available = (
                policy_valid and canonical_mise_executable(home) is not None
                if tool == "mise"
                else owned_tool_finder(tool) is not None
            )
            finding = _owned_generated_capability(
                f"generated.function.{function_spec.name}",
                repo_root / "generated/functions" / function_spec.filename,
                f"Generated {tool} {function_spec.shell} initialization",
                tool_available=tool_available,
            )
            if finding:
                findings.append(finding)
        for name, tool, _command, filename, _environment in COMPLETION_SPECS:
            tool_available = (
                policy_valid and canonical_mise_executable(home) is not None
                if tool == "mise"
                else owned_tool_finder(tool) is not None
            )
            finding = _owned_generated_capability(
                f"generated.completion.{name}",
                repo_root / "generated/completions" / filename,
                f"Generated {name} completion",
                tool_available=tool_available,
            )
            if finding:
                findings.append(finding)
        for name, _source, _revision, entrypoint in PLUGIN_SPECS:
            findings.append(
                _file_capability(
                    f"generated.plugin.{name}",
                    repo_root / "generated/plugins" / name / entrypoint,
                    f"Zsh plugin {name}",
                    "Run mise run generate, then mise run generate -- --apply.",
                ),
            )
        generated_plugins = repo_root / "generated/plugins"
        owned_plugins = {name for name, _source, _revision, _entrypoint in PLUGIN_SPECS}
        if generated_plugins.is_dir():
            for plugin_path in sorted(generated_plugins.iterdir()):
                if plugin_path.name in owned_plugins or plugin_path.name == ".gitkeep":
                    continue
                findings.append(
                    Finding(
                        f"generated.plugin.{plugin_path.name}",
                        Severity.WARN,
                        f"generated.plugin.{plugin_path.name}_unowned",
                        f"Generated plugin {plugin_path.name} has no repository owner",
                        plugin_path,
                        "Remove it explicitly if obsolete, or declare it in scripts/generate_specs.py.",
                    ),
                )
        if active_system == "Darwin":
            findings.append(
                _check_executable(
                    "launchctl",
                    required=False,
                    executable_finder=executable_finder,
                ),
            )
        else:
            findings.append(
                Finding(
                    "macos.launchctl",
                    None,
                    "macos.launchctl_skipped",
                    f"launchctl is not applicable on {active_system}",
                ),
            )
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
    if host_policy and host_policy.audit_only:
        findings = _apply_audit_only_applicability(findings)
    return CheckReport(
        schema_version=1,
        findings=tuple(findings),
        profile=active_profile,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect this host's capabilities.")
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="emit the report as JSON on stdout",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="treat warn findings as failures",
    )
    parser.add_argument(
        "--profile",
        choices=[profile.value for profile in HostProfile],
        default=HostProfile.AUTO.value,
        help="host profile that selects which capabilities to inspect",
    )
    parser.add_argument(
        "--include-ok",
        action="store_true",
        help="also list ok findings (default: warn, error, and skipped only)",
    )
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    report = inspect_host(
        repo_root,
        Path.home(),
        profile=args.profile,
        env=os.environ,
    )
    if args.as_json:
        document = finding_document(
            report,
            operation="check",
            strict=args.strict,
        )
        document["profile"] = report.profile.value
        emit_json(document)
    else:
        print(f"Profile: {report.profile.value}")
        render_findings(report, include_ok=args.include_ok)
    return 0 if report.is_ok(strict=args.strict) else 1


if __name__ == "__main__":
    raise SystemExit(main())
