import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

import scripts.check as check_module
import scripts.check_git as check_git_module
import scripts.check_mise as check_mise_module
import scripts.check_skillshare as check_skillshare_module
from scripts.check import inspect_host
from scripts.check_paths import host_path_findings
from scripts.models import Finding, Severity


def test_inspect_host_reports_capabilities_and_their_invalid_transition(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    source = home / "Developer/ipruning/skills"
    source.mkdir(parents=True)
    (home / ".config/skillshare").mkdir(parents=True)
    (home / ".config/skillshare/config.yaml").write_text(
        "sources:\n"
        "  skills: ~/Developer/ipruning/skills\n"
        "targets:\n"
        "  claude:\n"
        "    skills:\n"
        "      path: ~/.claude/skills/\n"
        "  universal:\n"
        "    skills:\n"
        "      path: ~/.agents/skills\n",
    )
    (home / ".claude/skills").mkdir(parents=True)
    (home / ".agents/skills").mkdir(parents=True)
    (home / ".config/television").mkdir(parents=True)
    (home / ".config/television/config.toml").write_text("[ui]\n")
    (home / ".gitconfig").write_text(
        "[include]\n  path = ~/.private.gitconfig\n",
    )
    private_gitconfig = home / ".private.gitconfig"
    private_gitconfig.write_text(
        "[user]\n  name = Test User\n  email = test@example.com\n"
    )
    private_gitconfig.chmod(0o600)
    canonical_mise = home / ".local/bin/mise"
    canonical_mise.parent.mkdir(parents=True)
    canonical_mise.write_text("#!/bin/sh\nexit 0\n")
    canonical_mise.chmod(0o755)
    for directory in ("plugins", "completions", "functions"):
        (repo_root / "generated" / directory).mkdir(parents=True)
        marker = ".gitkeep" if directory == "plugins" else "generated.txt"
        (repo_root / "generated" / directory / marker).write_text(
            "generated\n",
        )
    runtime_files = (
        "generated/functions/_starship.zsh",
        "generated/functions/_atuin.zsh",
        "generated/functions/_zoxide.zsh",
        "generated/functions/_tv.zsh",
        "generated/functions/_starship.bash",
        "generated/functions/_atuin.bash",
        "generated/functions/_zoxide.bash",
        "generated/functions/_mise.bash",
        "generated/functions/_mise.nu",
        "generated/functions/_zoxide.nu",
        "generated/completions/_codex",
        "generated/completions/_hunk",
        "generated/completions/_lazygit",
        "generated/completions/_mise",
        "generated/completions/_uv",
        "generated/plugins/fzf-tab/fzf-tab.plugin.zsh",
        "generated/plugins/zsh-autosuggestions/zsh-autosuggestions.zsh",
        "generated/plugins/fast-syntax-highlighting/fast-syntax-highlighting.plugin.zsh",
    )
    for relative_path in runtime_files:
        runtime_path = repo_root / relative_path
        runtime_path.parent.mkdir(parents=True, exist_ok=True)
        runtime_path.write_text("runtime\n")
    (repo_root / "generated/functions/_mise.bash").write_text(
        f"command {canonical_mise}\n",
    )

    tools = tmp_path / "tools"
    tools.mkdir()
    skillshare = tools / "skillshare"
    skillshare.write_text("#!/bin/sh\nexit 0\n")
    skillshare.chmod(0o755)
    session_health = _session_health_stub(
        tmp_path,
        {
            "installed": True,
            "loaded": True,
            "notification_configured": True,
            "last_snapshot_at": datetime
            .now(UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
        },
    )
    maxfiles = _maxfiles_stub(
        tmp_path,
        {
            "installed": True,
            "binary": True,
            "loaded": True,
            "soft_limit": "8192",
            "hard_limit": "65536",
            "limits_satisfied": True,
        },
    )
    _write_module_source(
        repo_root / "services/macos-maxfiles/macos-maxfiles",
        "SOFT_LIMIT = 8192\nHARD_LIMIT = 65536",
    )

    available = {
        "git",
        "python",
        "uv",
        "mise",
        "skillshare",
        "tv",
        "launchctl",
        "starship",
        "herdr",
        "atuin",
        "btop",
        "zoxide",
        "hunk",
        "lazygit",
        "lazydocker",
        "codex",
        "macos-session-health",
        "macos-maxfiles",
    }

    def finder(command: str) -> str | None:
        if command not in available:
            return None
        if command == "skillshare":
            return str(skillshare)
        if command == "macos-session-health":
            return str(session_health)
        if command == "macos-maxfiles":
            return str(maxfiles)
        if command == "mise":
            return str(canonical_mise)
        return f"/tools/{command}"

    healthy = inspect_host(
        repo_root,
        home,
        executable_finder=finder,
        system_name="Darwin",
    )

    assert healthy.is_ok() is True
    assert all(finding.severity is Severity.OK for finding in healthy.findings)

    private_gitconfig.unlink()
    source.rmdir()
    (repo_root / "generated/functions/_mise.bash").unlink()
    degraded = inspect_host(
        repo_root,
        home,
        executable_finder=finder,
        system_name="Darwin",
    )
    findings = {finding.code: finding for finding in degraded.findings}

    assert degraded.is_ok() is True
    assert findings["git.private_file_missing"].severity is Severity.WARN
    assert findings["skillshare.source_missing"].severity is Severity.WARN
    assert findings["generated.function.mise-bash_missing"].severity is Severity.WARN
    assert degraded.is_ok(strict=True) is False

    (home / ".gitconfig").write_text(
        "# path = ~/.private.gitconfig\n",
    )
    commented = inspect_host(
        repo_root,
        home,
        executable_finder=finder,
        system_name="Darwin",
    )
    findings = {finding.code: finding for finding in commented.findings}
    assert findings["git.private_include_missing"].severity is Severity.WARN


def test_inspect_host_reports_duplicate_mise_and_stale_runtime_binding(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    canonical = home / ".local/bin/mise"
    alternate = tmp_path / "package-manager/bin/mise"
    generated = repo_root / "generated/functions/_mise.bash"
    for executable in (canonical, alternate):
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    shims = home / ".local/share/mise/shims"
    shims.mkdir(parents=True)
    python_shim = shims / "python3"
    python_shim.symlink_to(alternate)
    generated.parent.mkdir(parents=True)
    generated.write_text(f"command {alternate}\n")

    def alternate_finder(command: str) -> str | None:
        return str(alternate) if command == "mise" else f"/tools/{command}"

    conflicted = inspect_host(
        repo_root,
        home,
        executable_finder=alternate_finder,
        system_name="Linux",
        profile="full",
    )
    findings = {finding.check: finding for finding in conflicted.findings}

    assert findings["mise.canonical"].severity is Severity.OK
    assert findings["mise.installations"].code == "mise.installations_multiple"
    assert findings["mise.installations"].severity is Severity.WARN
    assert findings["mise.shims"].code == "mise.shims_stale"
    assert findings["mise.shims"].severity is Severity.WARN
    assert (
        findings["generated.function.mise_binding"].code
        == "generated.function.mise_binding_mismatch"
    )

    python_shim.unlink()
    python_shim.symlink_to(canonical)
    alternate.unlink()
    generated.write_text(f"command {canonical}\n")
    repaired = inspect_host(
        repo_root,
        home,
        executable_finder=lambda command: (
            str(canonical) if command == "mise" else f"/tools/{command}"
        ),
        system_name="Linux",
        profile="full",
    )
    findings = {finding.check: finding for finding in repaired.findings}

    assert findings["mise.installations"].code == "mise.installations_single"
    assert findings["mise.installations"].severity is Severity.OK
    assert findings["mise.shims"].code == "mise.shims_ready"
    assert findings["mise.shims"].severity is Severity.OK
    assert (
        findings["generated.function.mise_binding"].code
        == "generated.function.mise_binding_ready"
    )

    canonical.unlink()
    missing = inspect_host(
        repo_root,
        home,
        executable_finder=lambda command: (
            str(canonical) if command == "mise" else f"/tools/{command}"
        ),
        system_name="Linux",
        profile="full",
    )
    missing_canonical = next(
        finding for finding in missing.findings if finding.check == "mise.canonical"
    )
    assert missing_canonical.code == "mise.canonical_missing_or_invalid"
    assert missing_canonical.severity is Severity.WARN
    stale_runtime = next(
        finding
        for finding in missing.findings
        if finding.check == "generated.function.mise-bash"
    )
    assert stale_runtime.code == "generated.function.mise-bash_stale"
    assert stale_runtime.severity is Severity.WARN


def test_mise_installation_scan_finds_an_alternate_later_on_path(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    canonical = home / ".local/bin/mise"
    alternate = tmp_path / "package-manager/bin/mise"
    for executable in (canonical, alternate):
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    monkeypatch.setenv(
        "PATH",
        f"{canonical.parent}:{alternate.parent}",
    )
    monkeypatch.setattr(check_mise_module, "MISE_COMMON_LOCATIONS", ())

    findings = check_mise_module.mise_installation_findings(
        home,
        executable_finder=lambda _command: str(canonical),
        scan_host_path=True,
    )

    assert findings[1].code == "mise.installations_multiple"
    assert findings[1].path == alternate

    alternate.unlink()
    repaired = check_mise_module.mise_installation_findings(
        home,
        executable_finder=lambda _command: str(canonical),
        scan_host_path=True,
    )
    assert repaired[1].code == "mise.installations_single"
    assert repaired[1].severity is Severity.OK


def test_mise_project_uv_reports_valid_and_broken_backend_layouts(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "mise.toml").write_text('[tools]\nuv = "0.11.29"\n')
    home = tmp_path / "home"
    canonical = home / ".local/bin/mise"
    canonical.parent.mkdir(parents=True)
    canonical.write_text(
        "#!/bin/sh\n"
        'test "$1" = which\n'
        'test "$2" = uv\n'
        "printf '%s\\n' /mise/installs/uv/0.11.29/uv\n",
    )
    canonical.chmod(0o755)

    ready = check_mise_module.mise_project_uv_finding(repo_root, home)

    assert ready is not None
    assert ready.code == "mise.project_uv_ready"
    assert ready.severity is Severity.OK
    assert ready.path == Path("/mise/installs/uv/0.11.29/uv")

    canonical.write_text("#!/bin/sh\nexit 1\n")
    broken = check_mise_module.mise_project_uv_finding(repo_root, home)

    assert broken is not None
    assert broken.code == "mise.project_uv_unresolved"
    assert broken.severity is Severity.WARN
    assert broken.path == repo_root / "mise.toml"
    assert "mise ls uv --installed --json" in (broken.action or "")
    assert "Reinstall the exact locked uv version" in (broken.action or "")


def test_linux_systemd_check_reports_global_mise_shim_dependencies(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_units = tmp_path / "systemd"
    user_units = home / ".config/systemd/user"
    system_units.mkdir()
    user_units.mkdir(parents=True)
    worker = system_units / "worker.service"
    worker.write_text("[Service]\nExecStart=/usr/bin/worker\n")
    drop_in = system_units / "worker.service.d/override.conf"
    drop_in.parent.mkdir()
    safe = user_units / "pueued.service"
    safe.write_text("[Service]\nExecStart=/usr/bin/pueued -vv\n")

    for execution_directive in check_mise_module.SYSTEMD_SERVICE_EXEC_DIRECTIVES:
        drop_in.write_text(
            f"[Service]\n{execution_directive} = "
            "/root/.local/share/mise/shims/pueued --token=private\n"
        )
        findings = check_mise_module.mise_systemd_shim_findings(
            home,
            system_unit_directory=system_units,
        )

        assert len(findings) == 1
        assert findings[0].code == "mise.systemd_shim_dependency"
        assert findings[0].severity is Severity.WARN
        assert findings[0].path == drop_in
        assert execution_directive in findings[0].message
        assert "private" not in findings[0].message

    drop_in.write_text(
        "[Service]\nExecStart=/root/.local/bin/mise -C /root/project exec -- pueued\n"
    )
    repaired = check_mise_module.mise_systemd_shim_findings(
        home,
        system_unit_directory=system_units,
    )
    assert repaired[0].code == "mise.systemd_shims_clean"
    assert repaired[0].severity is Severity.OK


def test_linux_systemd_read_failure_suppresses_clean_finding(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    system_units = tmp_path / "systemd"
    system_units.mkdir()
    unreadable_unit = system_units / "worker.service"
    unreadable_unit.write_text("[Service]\nExecStart=/usr/bin/worker\n")
    original_read_text = Path.read_text

    def read_text(file_path: Path, *args, **kwargs):
        if file_path == unreadable_unit:
            raise PermissionError("denied")
        return original_read_text(file_path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)

    findings = check_mise_module.mise_systemd_shim_findings(
        home,
        system_unit_directory=system_units,
    )

    assert [finding.code for finding in findings] == [
        "mise.systemd_shims_inspection_unavailable"
    ]
    assert findings[0].path == unreadable_unit


def test_linux_systemd_check_scans_global_and_data_user_unit_paths(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_units = tmp_path / "systemd/system"
    system_units.mkdir(parents=True)
    user_unit_directories = (
        system_units.parent / "user",
        home / ".local/share/systemd/user",
    )

    for unit_directory in user_unit_directories:
        unit_directory.mkdir(parents=True)
        unit = unit_directory / "worker.service"
        unit.write_text("[Service]\nExecStart=/root/.local/share/mise/shims/worker\n")

        findings = check_mise_module.mise_systemd_shim_findings(
            home,
            system_unit_directory=system_units,
        )

        assert len(findings) == 1
        assert findings[0].code == "mise.systemd_shim_dependency"
        assert findings[0].path == unit
        unit.unlink()


def test_inspect_host_reports_symlinked_generated_directories(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    external = tmp_path / "external-functions"
    home.mkdir()
    external.mkdir()
    (external / "generated.zsh").write_text("external\n")
    functions = repo_root / "generated/functions"
    functions.parent.mkdir(parents=True)
    functions.symlink_to(external, target_is_directory=True)

    report = inspect_host(
        repo_root,
        home,
        executable_finder=lambda _command: None,
        system_name="Darwin",
        profile="full",
    )
    findings = {finding.code: finding for finding in report.findings}

    finding = findings["shell.functions_symlinked"]
    assert finding.severity is Severity.WARN
    assert finding.path == functions
    assert finding.action is not None
    assert "Remove the symlink" in finding.action


def test_inspect_host_reports_empty_generated_state_without_running_skillshare(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    source = home / "skills"
    source.mkdir(parents=True)
    config_path = home / ".config/skillshare/config.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text("sources:\n  skills: ~/skills\n")
    for directory in ("plugins", "completions", "functions"):
        generated = repo_root / "generated" / directory
        generated.mkdir(parents=True)
        (generated / ".gitkeep").touch()

    tool_path = tmp_path / "skillshare"
    invocation_marker = tmp_path / "skillshare-ran"
    tool_path.write_text(
        f"#!/bin/sh\ntouch {invocation_marker}\nexit 1\n",
    )
    tool_path.chmod(0o755)

    def finder(command: str) -> str | None:
        if command == "skillshare":
            return str(tool_path)
        return f"/tools/{command}"

    report = inspect_host(
        repo_root,
        home,
        executable_finder=finder,
        system_name="Darwin",
        profile="full",
    )
    findings = {finding.code: finding for finding in report.findings}

    assert not invocation_marker.exists()
    assert findings["skillshare.config_ready"].severity is Severity.OK
    assert findings["skillshare.source_ready"].severity is Severity.OK
    assert findings["shell.plugins_empty"].severity is Severity.WARN
    assert findings["shell.completions_empty"].severity is Severity.WARN
    assert findings["shell.functions_empty"].severity is Severity.WARN


@pytest.mark.parametrize("use_shim", [True, False])
def test_skillshare_ownership_reports_independent_mise_and_homebrew_owners(
    tmp_path: Path,
    monkeypatch,
    use_shim: bool,
) -> None:
    home = tmp_path / "home"
    canonical_mise = home / ".local/bin/mise"
    canonical_mise.parent.mkdir(parents=True)
    canonical_mise.write_text("#!/bin/sh\nexit 0\n")
    canonical_mise.chmod(0o755)
    mise_install = home / ".local/share/mise/installs/skillshare/0.20.20"
    mise_install.mkdir(parents=True)
    mise_binary = mise_install / "skillshare"
    mise_binary.write_text("#!/bin/sh\nexit 0\n")
    mise_binary.chmod(0o755)
    brew_binary = tmp_path / "Cellar/skillshare/0.20.22/bin/skillshare"
    brew_binary.parent.mkdir(parents=True)
    brew_binary.write_text("#!/bin/sh\nexit 0\n")
    brew_binary.chmod(0o755)
    brew_link = tmp_path / "homebrew/bin/skillshare"
    brew_link.parent.mkdir(parents=True)
    brew_link.symlink_to(brew_binary)
    shim = home / ".local/share/mise/shims/skillshare"
    shim.parent.mkdir(parents=True)
    shim.symlink_to(canonical_mise)
    inventory = json.dumps(
        [
            {
                "version": "0.20.20",
                "install_path": str(mise_install),
                "installed": True,
                "active": False,
            },
        ],
    )

    def fake_run(command, **_kwargs):
        assert tuple(command) == (
            str(canonical_mise),
            "ls",
            "skillshare",
            "--installed",
            "--json",
        )
        return check_skillshare_module.subprocess.CompletedProcess(
            command,
            0,
            inventory,
            "",
        )

    monkeypatch.setattr(check_skillshare_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        check_skillshare_module,
        "SKILLSHARE_SYSTEM_PATHS",
        (brew_link,),
    )
    finding = check_skillshare_module.skillshare_ownership_finding(
        home, shim if use_shim else mise_binary
    )

    assert finding is not None
    assert finding.code == "skillshare.ownership_multiple"
    assert finding.severity is Severity.WARN
    assert "mise 0.20.20 (inactive)" in finding.message
    assert "Homebrew" in finding.message
    assert "system/PATH" not in finding.message
    assert "mise ls" in (finding.action or "")
    assert "brew list" in (finding.action or "")


def test_skillshare_health_reads_configuration_without_running_the_cli(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    source = home / "skills"
    target = home / ".agents/skills"
    source.mkdir(parents=True)
    target.mkdir(parents=True)
    config = home / ".config/skillshare/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "sources:\n"
        "  skills: ~/skills\n"
        "targets:\n"
        "  universal:\n"
        "    skills:\n"
        "      path: ~/.agents/skills\n"
        "      mode: merge\n",
    )

    def fail_run(*_args, **_kwargs):
        raise AssertionError("read-only Skillshare inspection must not run its CLI")

    monkeypatch.setattr(check_skillshare_module.subprocess, "run", fail_run)

    findings = check_skillshare_module.skillshare_findings(home)
    by_code = {finding.code: finding for finding in findings}

    assert by_code["skillshare.config_ready"].severity is Severity.OK
    assert by_code["skillshare.source_ready"].path == source
    assert by_code["skillshare.target_ready"].path == target
    assert "merge mode" in by_code["skillshare.target_ready"].message


def test_skillshare_health_reports_missing_source_and_target(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config = home / ".config/skillshare/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "sources:\n"
        "  skills: ~/missing\n"
        "targets:\n"
        "  universal:\n"
        "    skills:\n"
        "      path: ~/.agents/skills\n"
        "      mode: copy\n",
    )

    findings = check_skillshare_module.skillshare_findings(home)
    by_code = {finding.code: finding for finding in findings}

    assert by_code["skillshare.source_missing"].severity is Severity.WARN
    assert by_code["skillshare.target_directory_missing"].severity is Severity.WARN
    assert "copy mode" in by_code["skillshare.target_directory_missing"].message


def test_skillshare_health_rejects_invalid_configuration_shape(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config = home / ".config/skillshare/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "sources:\n  skills: ~/skills\ntargets:\n  - universal\n",
    )

    findings = check_skillshare_module.skillshare_findings(home)

    assert len(findings) == 1
    assert findings[0].code == "skillshare.config_invalid"
    assert findings[0].severity is Severity.WARN


def test_skillshare_ownership_deduplicates_a_link_to_the_mise_install(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    canonical_mise = home / ".local/bin/mise"
    canonical_mise.parent.mkdir(parents=True)
    canonical_mise.write_text("#!/bin/sh\nexit 0\n")
    canonical_mise.chmod(0o755)
    mise_install = home / ".local/share/mise/installs/skillshare/0.20.20"
    installed_binary = mise_install / "bin/skillshare"
    installed_binary.parent.mkdir(parents=True)
    installed_binary.write_text("#!/bin/sh\nexit 0\n")
    installed_binary.chmod(0o755)
    local_link = home / ".local/bin/skillshare"
    local_link.symlink_to(installed_binary)
    inventory = json.dumps(
        [
            {
                "version": "0.20.20",
                "install_path": str(mise_install),
                "installed": True,
                "active": True,
            },
        ],
    )

    monkeypatch.setattr(
        check_skillshare_module.subprocess,
        "run",
        lambda command, **_kwargs: check_skillshare_module.subprocess.CompletedProcess(
            command,
            0,
            inventory,
            "",
        ),
    )
    monkeypatch.setattr(
        check_skillshare_module,
        "SKILLSHARE_SYSTEM_PATHS",
        (),
    )
    finding = check_skillshare_module.skillshare_ownership_finding(home, local_link)

    assert finding is not None
    assert finding.code == "skillshare.ownership_single"
    assert finding.severity is Severity.OK


def test_skillshare_ownership_deduplicates_shim_with_symlinked_home(
    tmp_path: Path,
    monkeypatch,
) -> None:
    actual_home = tmp_path / "actual-home"
    actual_home.mkdir()
    home = tmp_path / "home"
    home.symlink_to(actual_home, target_is_directory=True)
    canonical_mise = home / ".local/bin/mise"
    canonical_mise.parent.mkdir(parents=True)
    canonical_mise.write_text("#!/bin/sh\nexit 0\n")
    canonical_mise.chmod(0o755)
    shim = home / ".local/share/mise/shims/skillshare"
    shim.parent.mkdir(parents=True)
    shim.symlink_to(canonical_mise)
    monkeypatch.setattr(
        check_skillshare_module,
        "SKILLSHARE_SYSTEM_PATHS",
        (),
    )

    owners = check_skillshare_module._candidate_skillshare_owners(home, shim, [])

    assert owners == {}


def test_skillshare_ownership_reports_invalid_mise_inventory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    canonical_mise = home / ".local/bin/mise"
    canonical_mise.parent.mkdir(parents=True)
    canonical_mise.write_text("#!/bin/sh\nexit 0\n")
    canonical_mise.chmod(0o755)
    monkeypatch.setattr(
        check_skillshare_module.subprocess,
        "run",
        lambda command, **_kwargs: check_skillshare_module.subprocess.CompletedProcess(
            command,
            0,
            "not-json",
            "",
        ),
    )

    finding = check_skillshare_module.skillshare_ownership_finding(home, None)

    assert finding is not None
    assert finding.severity is Severity.WARN
    assert finding.code == "skillshare.ownership_unavailable"
    assert "invalid JSON" in finding.message


def test_linux_lite_check_omits_macos_and_optional_desktop_capabilities(
    tmp_path: Path,
) -> None:
    report = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=lambda command: f"/tools/{command}",
        system_name="Linux",
        profile="auto",
    )

    findings = {finding.check: finding for finding in report.findings}
    checks = set(findings)
    assert "shell.bash" in checks
    assert findings["executable.herdr"].severity is Severity.OK
    assert "television.config" not in checks
    assert not any(check.startswith("zellij.") for check in checks)
    assert "macos.launchctl" not in checks


def test_shared_terminal_tool_checks_report_optional_capability_transition(
    tmp_path: Path,
) -> None:
    unavailable: set[str] = set()

    def finder(command: str) -> str | None:
        return None if command in unavailable else f"/tools/{command}"

    ready = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=finder,
        system_name="Linux",
    )
    ready_findings = {finding.check: finding for finding in ready.findings}
    for command in ("hunk", "lazygit", "lazydocker"):
        assert ready_findings[f"executable.{command}"].severity is Severity.OK

    unavailable.update(("hunk", "lazygit", "lazydocker"))
    degraded = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=finder,
        system_name="Linux",
    )
    degraded_findings = {finding.check: finding for finding in degraded.findings}

    for command in ("hunk", "lazygit", "lazydocker"):
        assert degraded_findings[f"executable.{command}"].severity is Severity.WARN
        assert degraded_findings[f"executable.{command}"].action == (
            "Preview with mise run mise-sync, then apply with "
            "mise run mise-sync -- --apply."
        )


def test_btop_check_reports_platform_owned_install_action(tmp_path: Path) -> None:
    def finder(command: str) -> str | None:
        return None if command == "btop" else f"/tools/{command}"

    linux = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=finder,
        system_name="Linux",
    )
    linux_finding = next(
        finding for finding in linux.findings if finding.check == "executable.btop"
    )
    assert linux_finding.severity is Severity.WARN
    assert linux_finding.action == (
        "Preview with mise run mise-sync, then apply with mise run mise-sync -- --apply."
    )

    macos = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=finder,
        system_name="Darwin",
    )
    macos_finding = next(
        finding for finding in macos.findings if finding.check == "executable.btop"
    )
    assert macos_finding.severity is Severity.WARN
    assert macos_finding.action == "Install btop with Homebrew: brew install btop."


def test_linux_lite_check_requires_only_git_and_mise_and_reports_exposed_commands(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    commands_dir = repo_root / "commands"
    commands_dir.mkdir(parents=True)
    monkeypatch.setenv("PATH", f"{commands_dir}:/usr/bin:/bin")

    report = inspect_host(
        repo_root,
        home,
        executable_finder=lambda command: (
            f"/tools/{command}" if command in {"git", "mise"} else None
        ),
        system_name="Linux",
    )
    findings = {finding.check: finding for finding in report.findings}

    executable_checks = {
        finding.check
        for finding in report.findings
        if finding.check.startswith("executable.")
    }
    assert executable_checks == {
        "executable.atuin",
        "executable.btop",
        "executable.git",
        "executable.herdr",
        "executable.hunk",
        "executable.lazydocker",
        "executable.lazygit",
        "executable.mise",
        "executable.skillshare",
        "executable.starship",
        "executable.zoxide",
    }
    assert findings["executable.herdr"].severity is Severity.WARN
    assert findings["executable.herdr"].action == (
        "Install Herdr with its official installer: "
        "curl -fsSL https://herdr.dev/install.sh | sh"
    )
    for command in ("atuin", "zoxide"):
        assert findings[f"executable.{command}"].severity is Severity.WARN
        assert findings[f"executable.{command}"].action == (
            "Preview with mise run mise-sync, then apply with "
            "mise run mise-sync -- --apply."
        )
    for command in ("hunk", "lazygit", "lazydocker"):
        assert findings[f"executable.{command}"].severity is Severity.WARN
        assert findings[f"executable.{command}"].action == (
            "Preview with mise run mise-sync, then apply with "
            "mise run mise-sync -- --apply."
        )
    assert findings["shell.repo_commands"].severity is Severity.WARN
    assert findings["shell.repo_commands"].path == commands_dir

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    clean = inspect_host(
        repo_root,
        home,
        executable_finder=lambda command: (
            f"/tools/{command}" if command in {"git", "mise"} else None
        ),
        system_name="Linux",
    )
    clean_finding = next(
        finding for finding in clean.findings if finding.check == "shell.repo_commands"
    )
    assert clean_finding.severity is Severity.OK


def test_private_git_identity_requires_name_and_email_and_detects_transition(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[include]\n  path = ~/.private.gitconfig\n")
    private_config = home / ".private.gitconfig"
    private_config.write_text(
        "[user]\n  name = Test User\n  email = test@example.com\n"
    )
    private_config.chmod(0o600)

    healthy = inspect_host(
        repo_root,
        home,
        executable_finder=lambda command: (
            f"/tools/{command}" if command in {"git", "mise"} else None
        ),
        system_name="Linux",
    )
    healthy_identity = next(
        finding
        for finding in healthy.findings
        if finding.check == "git.private_identity"
    )
    assert healthy_identity.severity is Severity.OK

    private_config.write_text("[user]\n  email = test@example.com\n")
    degraded = inspect_host(
        repo_root,
        home,
        executable_finder=lambda command: (
            f"/tools/{command}" if command in {"git", "mise"} else None
        ),
        system_name="Linux",
    )
    degraded_identity = next(
        finding
        for finding in degraded.findings
        if finding.check == "git.private_identity"
    )
    assert degraded_identity.severity is Severity.WARN
    assert degraded_identity.code == "git.private_identity_missing"


@pytest.mark.parametrize(
    "include_header",
    [
        '[includeIf "hasconfig:remote.*.url:https://example.com/**"]',
        '[includeIf "gitdir:~/My Projects/"]',
    ],
)
def test_private_git_identity_accepts_complete_conditional_includes(
    tmp_path: Path,
    include_header: str,
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    identity_config = home / ".config/git/personal.gitconfig"
    identity_config.parent.mkdir(parents=True)
    identity_config.write_text(
        "[user]\n  name = Test User\n  email = test@example.com\n"
    )
    private_config = home / ".private.gitconfig"
    private_config.write_text(
        f"{include_header}\n  path = ~/.config/git/personal.gitconfig\n"
    )
    private_config.chmod(0o600)

    healthy = inspect_host(
        repo_root,
        home,
        executable_finder=lambda command: (
            f"/tools/{command}" if command in {"git", "mise"} else None
        ),
        system_name="Linux",
    )
    healthy_identity = next(
        finding
        for finding in healthy.findings
        if finding.check == "git.private_identity"
    )
    assert healthy_identity.severity is Severity.OK

    identity_config.write_text("[user]\n  name = Test User\n")
    degraded = inspect_host(
        repo_root,
        home,
        executable_finder=lambda command: (
            f"/tools/{command}" if command in {"git", "mise"} else None
        ),
        system_name="Linux",
    )
    degraded_identity = next(
        finding
        for finding in degraded.findings
        if finding.check == "git.private_identity"
    )
    assert degraded_identity.severity is Severity.WARN


def test_private_git_probe_failure_is_not_reported_as_missing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[include]\n  path = ~/.private.gitconfig\n")
    private_config = home / ".private.gitconfig"
    private_config.write_text(
        "[user]\n  name = Test User\n  email = test@example.com\n"
    )
    private_config.chmod(0o600)
    monkeypatch.setattr(
        check_git_module.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("git unavailable")),
    )

    findings = check_module.private_git_findings(home)
    codes = {finding.code for finding in findings}

    assert "git.private_include_unavailable" in codes
    assert "git.private_identity_unavailable" in codes
    assert "git.private_include_missing" not in codes
    assert "git.private_identity_missing" not in codes


def test_unreadable_bashrc_is_not_reported_as_missing(
    tmp_path: Path, monkeypatch
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    bashrc = home / ".bashrc"
    home.mkdir()
    bashrc.write_text("configured\n")
    original_read_text = Path.read_text

    def read_text(file_path: Path, *args, **kwargs):
        if file_path == bashrc:
            raise PermissionError("denied")
        return original_read_text(file_path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)

    finding = check_module._bash_integration_finding(repo_root, home)

    assert finding.code == "shell.bash_unavailable"
    assert finding.severity is Severity.WARN


def _session_health_stub(tmp_path: Path, record: dict[str, object]) -> Path:
    executable = tmp_path / "bin/macos-session-health"
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_text(
        f"#!/bin/sh\nprintf '%s\\n' {json.dumps(json.dumps([record]))}\n",
    )
    executable.chmod(0o755)
    return executable


def _session_health_codes(
    tmp_path: Path,
    record: dict[str, object],
) -> dict[str, str]:
    executable = _session_health_stub(tmp_path, record)

    def finder(command: str) -> str | None:
        if command == "macos-session-health":
            return str(executable)
        return (
            f"/tools/{command}" if command in {"git", "python", "uv", "mise"} else None
        )

    report = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=finder,
        system_name="Darwin",
        profile="macos",
    )
    return {
        finding.check: finding.code
        for finding in report.findings
        if finding.check.startswith("session_health.")
    }


def test_session_health_probe_reports_healthy_agent(tmp_path: Path) -> None:
    (tmp_path / "home").mkdir()
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    codes = _session_health_codes(
        tmp_path,
        {
            "installed": True,
            "loaded": True,
            "notification_configured": True,
            "last_snapshot_at": now,
        },
    )

    assert codes["session_health.agent"] == "session_health.agent_ready"
    assert codes["session_health.snapshot"] == "session_health.snapshot_recent"
    assert codes["session_health.notifications"] == "session_health.notifications_ready"


def test_session_health_probe_uses_direct_status_facts(tmp_path: Path) -> None:
    (tmp_path / "home").mkdir()
    codes = _session_health_codes(
        tmp_path,
        {
            "installed": True,
            "loaded": False,
            "notification_configured": True,
            "last_snapshot_at": "2026-01-01T00:00:00Z",
            "last_delivery_at": "2026-01-01T00:00:00Z",
            "last_delivery_sent": False,
            "last_delivery_error": "HTTP 503",
        },
    )

    assert codes["session_health.agent"] == "session_health.agent_down"
    assert codes["session_health.snapshot"] == "session_health.snapshot_stale"
    assert (
        codes["session_health.notifications"] == "session_health.last_delivery_failed"
    )


def test_session_health_probe_survives_naive_timestamp_and_failed_status(
    tmp_path: Path,
) -> None:
    (tmp_path / "home").mkdir()
    codes = _session_health_codes(
        tmp_path,
        {
            "installed": True,
            "loaded": True,
            "notification_configured": True,
            "last_snapshot_at": "2026-07-15T10:00:00",
        },
    )
    assert codes["session_health.snapshot"] == "session_health.snapshot_stale"

    executable = tmp_path / "bin/failing-session-health"
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_text('#!/bin/sh\necho "launchctl exploded" >&2\nexit 7\n')
    executable.chmod(0o755)
    report = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=lambda command: (
            str(executable)
            if command == "macos-session-health"
            else f"/tools/{command}"
        ),
        system_name="Darwin",
        profile="macos",
    )
    finding = next(
        finding
        for finding in report.findings
        if finding.check == "session_health.agent"
    )

    assert finding.code == "session_health.status_unavailable"
    assert "launchctl exploded" in finding.message


def test_session_health_probe_treats_absent_tool_as_optional_warning(
    tmp_path: Path,
) -> None:
    (tmp_path / "home").mkdir()
    report = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=lambda command: (
            f"/tools/{command}" if command in {"git", "python", "uv", "mise"} else None
        ),
        system_name="Darwin",
        profile="macos",
    )
    finding = next(
        finding
        for finding in report.findings
        if finding.check == "session_health.agent"
    )

    assert finding.severity is Severity.WARN
    assert finding.code == "session_health.missing"
    assert report.is_ok() is True


def _write_module_source(source: Path, body: str) -> None:
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(f"#!/usr/bin/env python3\n{body}\n")


def _maxfiles_stub(tmp_path: Path, record: dict[str, object]) -> Path:
    executable = tmp_path / "bin/macos-maxfiles"
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_text(
        f"#!/bin/sh\nprintf '%s\\n' {json.dumps(json.dumps(record))}\n",
    )
    executable.chmod(0o755)
    return executable


def _module_probe_findings(
    tmp_path: Path,
    finder,
    prefix: str,
) -> dict[str, Finding]:
    report = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=finder,
        system_name="Darwin",
        profile="macos",
    )
    return {
        finding.check: finding
        for finding in report.findings
        if finding.check.startswith(prefix)
    }


def test_maxfiles_probe_flags_limit_drift_and_unloaded_daemon(
    tmp_path: Path,
) -> None:
    (tmp_path / "home").mkdir()
    _write_module_source(
        tmp_path / "repo/services/macos-maxfiles/macos-maxfiles",
        "SOFT_LIMIT = 8192\nHARD_LIMIT = 65536",
    )
    stub = _maxfiles_stub(
        tmp_path,
        {
            "installed": True,
            "binary": True,
            "loaded": True,
            "soft_limit": "256",
            "hard_limit": "unlimited",
            "limits_satisfied": False,
        },
    )

    def finder(command: str) -> str | None:
        if command == "macos-maxfiles":
            return str(stub)
        return (
            f"/tools/{command}" if command in {"git", "python", "uv", "mise"} else None
        )

    drifted = _module_probe_findings(tmp_path, finder, "maxfiles.")
    assert drifted["maxfiles.daemon"].code == "maxfiles.daemon_ready"
    assert drifted["maxfiles.limits"].severity is Severity.WARN
    assert drifted["maxfiles.limits"].code == "maxfiles.limits_drift"
    action = drifted["maxfiles.limits"].action
    assert action is not None
    assert "install" in action

    _maxfiles_stub(
        tmp_path,
        {
            "installed": True,
            "binary": True,
            "loaded": True,
            "soft_limit": "8192",
            "hard_limit": "unlimited",
        },
    )
    unlimited = _module_probe_findings(tmp_path, finder, "maxfiles.")
    assert unlimited["maxfiles.limits"].code == "maxfiles.limits_effective"
    assert unlimited["maxfiles.limits"].severity is Severity.OK

    _maxfiles_stub(
        tmp_path,
        {
            "installed": True,
            "binary": True,
            "loaded": False,
            "soft_limit": "",
            "hard_limit": "",
        },
    )
    down = _module_probe_findings(tmp_path, finder, "maxfiles.")
    assert down["maxfiles.daemon"].code == "maxfiles.daemon_down"
    assert down["maxfiles.daemon"].severity is Severity.WARN
    assert "maxfiles.limits" not in down

    def absent_finder(command: str) -> str | None:
        return (
            f"/tools/{command}" if command in {"git", "python", "uv", "mise"} else None
        )

    missing = _module_probe_findings(tmp_path, absent_finder, "maxfiles.")
    assert missing["maxfiles.daemon"].code == "maxfiles.missing"


def test_maxfiles_probe_reads_real_python_service_constants(tmp_path: Path) -> None:
    from scripts.check_macos import maxfiles_findings

    repo_root = Path(__file__).resolve().parents[1]
    stub = _maxfiles_stub(
        tmp_path,
        {
            "installed": True,
            "binary": True,
            "loaded": True,
            "soft_limit": "256",
            "hard_limit": "unlimited",
            "limits_satisfied": False,
        },
    )
    findings = {
        finding.check: finding
        for finding in maxfiles_findings(
            lambda command: str(stub) if command == "macos-maxfiles" else None,
            repo_root,
        )
    }
    assert findings["maxfiles.limits"].code == "maxfiles.limits_drift"
    assert findings["maxfiles.limits"].severity is Severity.WARN


def test_bash_integration_recognizes_symlinked_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "workspace/dotfiles"
    (checkout / "shell/bash").mkdir(parents=True)
    (checkout / "shell/bash/init.bash").write_text("export READY=1\n")
    repo_link = tmp_path / "dotfiles"
    repo_link.symlink_to(checkout)
    home = tmp_path / "home"
    home.mkdir()
    module_path = checkout / "shell/bash/init.bash"
    (home / ".bashrc").write_text(
        f"# >>> dotfiles linux-lite >>>\n. {module_path}\n# <<< dotfiles linux-lite <<<\n",
    )

    report = inspect_host(
        repo_link,
        home,
        executable_finder=lambda command: (
            f"/tools/{command}" if command in {"git", "mise"} else None
        ),
        system_name="Linux",
    )
    bash_finding = next(
        finding for finding in report.findings if finding.check == "shell.bash"
    )

    assert bash_finding.severity is Severity.OK
    assert bash_finding.code == "shell.bash_ready"


def test_inspect_host_validates_skillshare_config_when_cli_is_missing(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    config_path = home / ".config/skillshare/config.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text("sources: [unterminated\n")

    report = inspect_host(
        repo_root,
        home,
        executable_finder=lambda _command: None,
        system_name="Linux",
    )

    findings = {finding.code: finding for finding in report.findings}
    assert findings["executable.skillshare.missing"].severity is Severity.WARN
    assert findings["skillshare.config_invalid"].severity is Severity.WARN
    assert findings["shell.bash_missing"].severity is Severity.WARN
    assert "macos.launchctl_skipped" not in findings


def test_inspect_host_reports_generated_plugins_without_an_owner(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    generated_plugins = repo_root / "generated/plugins"
    generated_plugins.mkdir(parents=True)
    stale_plugin = generated_plugins / "old-plugin"
    stale_plugin.mkdir()

    report = inspect_host(
        repo_root,
        home,
        executable_finder=lambda _command: None,
        system_name="Darwin",
        profile="full",
    )
    findings = {finding.code: finding for finding in report.findings}

    finding = findings["generated.plugin.old-plugin_unowned"]
    assert finding.severity is Severity.WARN
    assert finding.path == stale_plugin
    assert finding.action is not None
    assert "Remove it explicitly" in finding.action


def test_inspect_host_reports_stale_owned_completion_when_tool_is_missing(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    home = tmp_path / "home"
    stale = repo_root / "generated/completions/_hunk"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale\n")

    report = inspect_host(
        repo_root,
        home,
        executable_finder=lambda _command: None,
        system_name="Darwin",
        profile="full",
    )
    findings = {finding.code: finding for finding in report.findings}

    finding = findings["generated.completion.hunk_stale"]
    assert finding.severity is Severity.WARN
    assert finding.path == stale


def test_session_health_probe_reports_unconfigured_and_invalid_status(
    tmp_path: Path,
) -> None:
    (tmp_path / "home").mkdir()
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    codes = _session_health_codes(
        tmp_path,
        {
            "installed": True,
            "loaded": True,
            "notification_configured": False,
            "last_snapshot_at": now,
        },
    )
    assert (
        codes["session_health.notifications"]
        == "session_health.notifications_unconfigured"
    )

    garbled = tmp_path / "bin/garbled-session-health"
    garbled.parent.mkdir(parents=True, exist_ok=True)
    garbled.write_text("#!/bin/sh\necho this is not json\n")
    garbled.chmod(0o755)
    report = inspect_host(
        tmp_path / "repo",
        tmp_path / "home",
        executable_finder=lambda command: (
            str(garbled) if command == "macos-session-health" else f"/tools/{command}"
        ),
        system_name="Darwin",
        profile="macos",
    )
    finding = next(
        finding
        for finding in report.findings
        if finding.check == "session_health.agent"
    )

    assert finding.code == "session_health.status_invalid"


def test_dangling_repo_links_are_reported_and_track_target_removal(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    (repo_root / "reference").mkdir(parents=True)
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)

    healthy_target = repo_root / "reference/.zshrc"
    healthy_target.write_text("reference\n")
    (home / ".zshrc").symlink_to(healthy_target)
    (home / ".condarc").symlink_to(repo_root / "home/.condarc")
    (home / ".unrelated").symlink_to(tmp_path / "elsewhere/file")
    code_user = home / "Library/Application Support/Code/User"
    code_user.mkdir(parents=True)
    (code_user / "keybindings.json").symlink_to(repo_root / "assets/keybindings.json")
    # XDG app config at depth 4, inside the scan.
    code_xdg = home / ".config/Code/User"
    code_xdg.mkdir(parents=True)
    (code_xdg / "settings.json").symlink_to(repo_root / "reference/removed.json")
    # Depth 5, still beyond the scan and beyond any mapped path.
    deep = home / "a/b/c/d"
    deep.mkdir(parents=True)
    (deep / "too-deep").symlink_to(repo_root / "gone")

    findings = check_module._dangling_repo_link_findings(repo_root, home)
    dangling = {
        finding.path for finding in findings if finding.severity is Severity.WARN
    }

    assert dangling == {
        home / ".condarc",
        code_user / "keybindings.json",
        code_xdg / "settings.json",
    }
    assert all(
        finding.code == "home.dangling_repo_link"
        for finding in findings
        if finding.severity is Severity.WARN
    )

    healthy_target.unlink()
    degraded = check_module._dangling_repo_link_findings(repo_root, home)
    assert home / ".zshrc" in {
        finding.path for finding in degraded if finding.severity is Severity.WARN
    }


def test_home_without_repository_links_reports_clean(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    (repo_root / "reference").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".zshrc").write_text("plain file\n")

    findings = check_module._dangling_repo_link_findings(repo_root, home)

    assert [finding.code for finding in findings] == ["home.repo_links_clean"]
    assert findings[0].severity is Severity.OK


def test_repository_link_scan_failure_suppresses_clean_finding(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo_root = tmp_path / "dotfiles"
    repo_root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    real_scandir = check_module.os.scandir

    def failing_scandir(directory):
        if Path(directory) == home:
            raise PermissionError("denied")
        return real_scandir(directory)

    monkeypatch.setattr(check_module.os, "scandir", failing_scandir)

    findings = check_module._dangling_repo_link_findings(repo_root, home)

    assert [finding.code for finding in findings] == [
        "home.repo_links_inspection_unavailable"
    ]
    assert findings[0].severity is Severity.WARN


def test_repository_link_scan_ignores_unowned_visible_home_directories(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo_root = tmp_path / "dotfiles"
    repo_root.mkdir()
    home = tmp_path / "home"
    unowned_directory = home / "OrbStack/machine/root"
    unowned_directory.mkdir(parents=True)
    (home / ".config").mkdir()
    real_scandir = check_module.os.scandir

    def failing_scandir(directory):
        if Path(directory) == unowned_directory:
            raise PermissionError("denied")
        return real_scandir(directory)

    monkeypatch.setattr(check_module.os, "scandir", failing_scandir)

    findings = check_module._dangling_repo_link_findings(repo_root, home)

    assert [finding.code for finding in findings] == ["home.repo_links_clean"]


def test_repository_link_scan_checks_visible_top_level_symlinks(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    repo_root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "managed-link").symlink_to(repo_root / "missing")

    findings = check_module._dangling_repo_link_findings(repo_root, home)

    assert [finding.code for finding in findings] == ["home.dangling_repo_link"]


def test_host_paths_warn_only_for_live_configurations(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo_root = home / "dotfiles"
    live_reference = repo_root / "reference/.config/live/config.toml"
    unused_reference = repo_root / "reference/.config/unused/config.toml"
    for reference in (live_reference, unused_reference):
        reference.parent.mkdir(parents=True)
        reference.write_text(
            'trust = ["~/Developer/missing"]\napp = "/Applications/Missing.app"\n'
        )
    live = home / ".config/live/config.toml"
    live.parent.mkdir(parents=True)
    live.symlink_to(live_reference)

    darwin = host_path_findings(repo_root, home, "Darwin")
    assert {(finding.code, finding.path) for finding in darwin} == {
        ("reference.personal_workspace_missing", live_reference),
        ("reference.application_missing", live_reference),
    }

    linux = host_path_findings(repo_root, home, "Linux")
    assert [finding.code for finding in linux] == [
        "reference.personal_workspace_missing"
    ]

    (home / "Developer/missing").mkdir(parents=True)
    resolved = host_path_findings(repo_root, home, "Linux")
    assert [finding.code for finding in resolved] == ["reference.host_paths_resolved"]


def test_host_paths_use_toml_values_across_lines(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo_root = home / "dotfiles"
    reference = repo_root / "reference/.config/live/config.toml"
    reference.parent.mkdir(parents=True)
    reference.write_text(
        "# ~/Developer/comment-example\n"
        "command = '''\n"
        "# ~/Developer/in-multiline-value\n"
        "''' # ~/Developer/inline-example\n"
        '[nested]\npaths = ["~/Developer/in-array"]\n'
        '"~/Developer/in-key" = "label"\n'
    )
    live = home / ".config/live/config.toml"
    live.parent.mkdir(parents=True)
    live.symlink_to(reference)

    findings = host_path_findings(repo_root, home, "Linux")

    assert [finding.message for finding in findings] == [
        f"{live} refers to ~/Developer/in-multiline-value, which does not exist on this host",
        f"{live} refers to ~/Developer/in-array, which does not exist on this host",
        f"{live} refers to ~/Developer/in-key, which does not exist on this host",
    ]


def test_host_paths_report_invalid_live_toml(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo_root = home / "dotfiles"
    reference = repo_root / "reference/config.toml"
    reference.parent.mkdir(parents=True)
    reference.write_text('paths = ["~/Developer/example"\n')

    findings = host_path_findings(repo_root, home, "Linux")
    assert [finding.code for finding in findings] == ["reference.host_paths_resolved"]

    (home / "config.toml").symlink_to(reference)
    findings = host_path_findings(repo_root, home, "Linux")
    assert [(finding.code, finding.path) for finding in findings] == [
        ("reference.host_paths_toml_invalid", reference),
    ]


def test_host_paths_stop_before_an_escaped_quote(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo_root = home / "dotfiles"
    reference = repo_root / "reference/.config/live/config.toml"
    reference.parent.mkdir(parents=True)
    reference.write_text(
        'command = "case \\"$PWD/\\" in \\"$HOME/Developer/work/\\"*) echo ;; esac"\n'
    )
    live = home / ".config/live/config.toml"
    live.parent.mkdir(parents=True)
    live.symlink_to(reference)
    (home / "Developer/work").mkdir(parents=True)

    findings = host_path_findings(repo_root, home, "Linux")

    assert [finding.code for finding in findings] == ["reference.host_paths_resolved"]


def test_host_paths_warn_when_checkout_is_not_home_dotfiles(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo_root = tmp_path / "checkout"
    repo_root.mkdir()
    (repo_root / "tool.sh").write_text("plugin=~/dotfiles/generated/plugin.wasm\n")

    findings = host_path_findings(repo_root, home, "Linux")

    assert [finding.code for finding in findings] == [
        "reference.repo_location_mismatch"
    ]


def test_gh_pager_finding_reports_missing_and_available_executables(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    gh_config = home / ".config/gh/config.yml"
    gh_config.parent.mkdir(parents=True)
    gh_config.write_text("git_protocol: https\npager: delta\n")

    missing = check_module._gh_pager_finding(
        home,
        executable_finder=lambda name: None,
    )
    assert missing is not None
    assert missing.severity is Severity.WARN
    assert missing.code == "gh.pager_missing"
    assert missing.path == gh_config
    assert "delta" in missing.message

    gh_config.write_text(
        "pager: \"sh -c 'if command -v hunk >/dev/null; then exec hunk pager; fi'\"\n"
    )
    ready = check_module._gh_pager_finding(
        home,
        executable_finder=lambda name: "/bin/sh" if name == "sh" else None,
    )
    assert ready is not None
    assert ready.severity is Severity.OK
    assert ready.code == "gh.pager_ready"
    assert ready.path == Path("/bin/sh")


def test_gh_pager_finding_warns_on_invalid_quoting(tmp_path: Path) -> None:
    home = tmp_path / "home"
    gh_config = home / ".config/gh/config.yml"
    gh_config.parent.mkdir(parents=True)
    gh_config.write_text('pager: "sh -c \'unterminated"\n')

    finding = check_module._gh_pager_finding(
        home,
        executable_finder=lambda name: "/bin/sh" if name == "sh" else None,
    )
    assert finding is not None
    assert finding.severity is Severity.WARN
    assert finding.code == "gh.pager_invalid"
    assert "unterminated" not in finding.message


def test_gh_pager_finding_redacts_malformed_yaml_content(tmp_path: Path) -> None:
    home = tmp_path / "home"
    gh_config = home / ".config/gh/config.yml"
    gh_config.parent.mkdir(parents=True)
    gh_config.write_text('pager: "unterminated_secret_value\n')

    finding = check_module._gh_pager_finding(
        home,
        executable_finder=lambda name: "/bin/sh" if name == "sh" else None,
    )
    assert finding is not None
    assert finding.severity is Severity.WARN
    assert finding.code == "gh.pager_unreadable"
    assert finding.path == gh_config
    assert "unterminated_secret_value" not in finding.message
    assert "ScannerError at line 2, column 1" in finding.message


def test_gh_pager_finding_respects_gh_config_dir_and_xdg_precedence(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    default_config = home / ".config/gh/config.yml"
    default_config.parent.mkdir(parents=True)
    default_config.write_text("pager: fallback-pager\n")

    xdg_root = tmp_path / "xdg"
    xdg_config = xdg_root / "gh/config.yml"
    xdg_config.parent.mkdir(parents=True)
    xdg_config.write_text("pager: xdg-pager\n")

    custom_dir = tmp_path / "custom-gh"
    custom_config = custom_dir / "config.yml"
    custom_config.parent.mkdir(parents=True)
    custom_config.write_text("pager: custom-pager\n")

    default_finding = check_module._gh_pager_finding(
        home,
        executable_finder=lambda name: None,
        env={},
    )
    assert default_finding is not None
    assert default_finding.path == default_config
    assert "fallback-pager" in default_finding.message

    xdg_finding = check_module._gh_pager_finding(
        home,
        executable_finder=lambda name: None,
        env={"XDG_CONFIG_HOME": str(xdg_root)},
    )
    assert xdg_finding is not None
    assert xdg_finding.path == xdg_config
    assert "xdg-pager" in xdg_finding.message

    custom_finding = check_module._gh_pager_finding(
        home,
        executable_finder=lambda name: None,
        env={
            "XDG_CONFIG_HOME": str(xdg_root),
            "GH_CONFIG_DIR": str(custom_dir),
        },
    )
    assert custom_finding is not None
    assert custom_finding.path == custom_config
    assert "custom-pager" in custom_finding.message

    report = inspect_host(
        tmp_path / "repo",
        home,
        executable_finder=lambda name: None,
        system_name="Linux",
        profile="linux-lite",
        env={"XDG_CONFIG_HOME": str(xdg_root)},
    )
    gh_findings = [f for f in report.findings if f.check == "gh.pager"]
    assert len(gh_findings) == 1
    assert gh_findings[0].path == xdg_config
    assert gh_findings[0].code == "gh.pager_missing"


def test_gh_pager_finding_respects_gh_pager_and_pager_env_precedence(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"

    def finder(name: str) -> str | None:
        return "/bin/sh" if name == "sh" else None

    # Without config.yml, GH_PAGER and PAGER are still checked.
    env_missing = check_module._gh_pager_finding(
        home,
        executable_finder=finder,
        env={"GH_PAGER": "delta"},
    )
    assert env_missing is not None
    assert env_missing.severity is Severity.WARN
    assert env_missing.code == "gh.pager_missing"
    assert env_missing.path is None
    assert "GH_PAGER" in env_missing.message
    assert "delta" in env_missing.message

    pager_fallback = check_module._gh_pager_finding(
        home,
        executable_finder=finder,
        env={"PAGER": "delta"},
    )
    assert pager_fallback is not None
    assert pager_fallback.code == "gh.pager_missing"
    assert "PAGER" in pager_fallback.message

    # With a valid config.yml, GH_PAGER overrides config while config overrides PAGER.
    gh_config = home / ".config/gh/config.yml"
    gh_config.parent.mkdir(parents=True)
    gh_config.write_text("pager: sh\n")

    overridden_broken = check_module._gh_pager_finding(
        home,
        executable_finder=finder,
        env={"GH_PAGER": "delta"},
    )
    assert overridden_broken is not None
    assert overridden_broken.code == "gh.pager_missing"
    assert "GH_PAGER" in overridden_broken.message

    config_beats_pager = check_module._gh_pager_finding(
        home,
        executable_finder=finder,
        env={"PAGER": "delta"},
    )
    assert config_beats_pager is not None
    assert config_beats_pager.code == "gh.pager_ready"
    assert config_beats_pager.path == Path("/bin/sh")

    # Broken config is suppressed when GH_PAGER overrides or disables paging.
    gh_config.write_text("pager: delta\n")
    overridden_ok = check_module._gh_pager_finding(
        home,
        executable_finder=finder,
        env={"GH_PAGER": "sh"},
    )
    assert overridden_ok is not None
    assert overridden_ok.code == "gh.pager_ready"
    assert overridden_ok.path == Path("/bin/sh")

    assert (
        check_module._gh_pager_finding(
            home,
            executable_finder=finder,
            env={"GH_PAGER": ""},
        )
        is None
    )


def test_host_path_findings_ignores_template_placeholders_and_rex_fallbacks(
    tmp_path: Path,
) -> None:
    from scripts.check_paths import host_path_findings

    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    rex_dir = repo_root / "reference/.config/rex"
    rex_dir.mkdir(parents=True)
    (rex_dir / "actions.lua").write_text(
        'local s = f"~/Developer/worktrees/{wt}"\n'
        'local fallback = "/usr/local/bin/rex"\n'
    )
    (rex_dir / "watch.lua").write_text(
        'local fallback = "/usr/local/libexec/send-brrr"\n'
    )
    live_rex = home / ".config/rex"
    live_rex.mkdir(parents=True)
    (live_rex / "actions.lua").symlink_to(rex_dir / "actions.lua")
    (live_rex / "watch.lua").symlink_to(rex_dir / "watch.lua")

    findings = host_path_findings(repo_root, home, "Darwin")

    assert [(f.code, f.severity) for f in findings] == [
        ("reference.host_paths_resolved", Severity.OK)
    ]
