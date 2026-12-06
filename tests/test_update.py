import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.models import Status
from scripts.update import (
    UpdateStep,
    execute_updates,
    plan_updates,
)
from tests.conftest import run_module_inprocess


def _fake_tool(
    bin_dir: Path,
    name: str,
    log_path: Path,
    *,
    exit_code: int = 0,
    failure_output: bool = True,
    mise_inventory: str | None = None,
    delay_seconds: float = 0,
) -> None:
    native_dir = {
        "agy": ".local/bin",
        "amp": ".amp/bin",
        "claude": ".local/share/claude/versions",
        "pi": ".pi/agent/install",
        "sprite": ".local/bin",
        "tigris": ".local/bin",
        "herdr": ".local/bin",
        "codex": ".codex/packages/standalone/current/bin",
        "droid": ".local/bin",
        "grok": ".grok/downloads",
        "claude-science": ".claude-science/bin",
        "ntn": ".local/bin",
        "rotom": ".local/bin",
        "jh": ".local/bin",
    }
    if name in native_dir:
        home = bin_dir.parent / "home"
        target_dir = home / native_dir[name]
        target_dir.mkdir(parents=True, exist_ok=True)
        if bin_dir != target_dir:
            (bin_dir / name).symlink_to(target_dir / name)
        bin_dir = target_dir
    tool_path = bin_dir / name
    inventory = ""
    if name == "mise":
        inventory_document = mise_inventory or json.dumps(
            {"python": [{"version": "3.14.6", "installed": True}]},
        )
        config = tool_path.parents[2] / ".config/mise/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        source = (
            Path(__file__).resolve().parents[1] / "reference/.config/mise/config.toml"
        )
        if not config.exists():
            shutil.copy2(source, config)
        shutil.copy2(source.with_name("mise.lock"), config.with_name("mise.lock"))
        inventory = (
            'if [ "$1" = "config" ]; then\n'
            f"  printf '%s\\n' {shlex.quote(json.dumps([{'path': str(config), 'tools': []}]))}\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "activate" ] || [ "$1" = "completion" ]; then\n'
            "  printf '# shell runtime\\n'\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "ls" ]; then\n'
            f"  printf '%s\\n' {shlex.quote(inventory_document)}\n"
            "  exit 0\n"
            "fi\n"
        )
    failure = (
        (f"printf '%s\\n' 'simulated {name} failure' >&2\n" if failure_output else "")
        + f"exit {exit_code}\n"
        if exit_code
        else ""
    )
    delay = f"/bin/sleep {delay_seconds}\n" if delay_seconds else ""
    tool_path.write_text(
        "#!/bin/sh\n"
        f"{inventory}"
        f"printf '%s\\n' \"{name} $*\" >> {shlex.quote(str(log_path))}\n"
        f"{delay}"
        f"{failure}",
    )
    tool_path.chmod(0o755)


def _run_update(
    tmp_path: Path,
    *arguments: str,
    tools: tuple[str, ...] = ("brew", "mise", "amp"),
    failing_tool: str | None = None,
    failure_output: bool = True,
    mise_inventory: str | None = None,
    herdr_env: str | None = None,
    use_subprocess: bool = False,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    log_path = tmp_path / "invocations.log"
    for name in tools:
        tool_dir = home / ".local/bin" if name == "mise" else bin_dir
        tool_dir.mkdir(parents=True, exist_ok=True)
        _fake_tool(
            tool_dir,
            name,
            log_path,
            exit_code=7 if name == failing_tool else 0,
            failure_output=failure_output,
            mise_inventory=mise_inventory if name == "mise" else None,
        )
    project = tmp_path / "project"
    source_root = Path(__file__).resolve().parents[1]
    shutil.copytree(
        source_root / "reference/.config/mise", project / "reference/.config/mise"
    )
    path_value = os.pathsep.join((str(bin_dir), str(home / ".local/bin")))
    if use_subprocess:
        shutil.copytree(source_root / "scripts", project / "scripts")
        environment = os.environ.copy()
        environment.pop("HERDR_ENV", None)
        if herdr_env is not None:
            environment["HERDR_ENV"] = herdr_env
        environment["HOME"] = str(home)
        environment["PATH"] = path_value
        completed = subprocess.run(
            [sys.executable, "-m", "scripts.update", *arguments],
            cwd=project,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
    else:
        completed = run_module_inprocess(
            "update",
            home,
            *arguments,
            env_updates={"PATH": path_value, "HERDR_ENV": herdr_env},
            repo_root=project,
        )
    return completed, log_path


def test_update_previews_exact_plan_by_default_without_running_tools(
    tmp_path: Path,
) -> None:
    completed, log_path = _run_update(tmp_path, "--json")

    assert completed.returncode == 0
    document = json.loads(completed.stdout)
    assert document["schema_version"] == 1
    assert document["operation"] == "update"
    assert document["apply"] is False
    assert document["ok"] is True
    assert [
        (step["name"], step["status"], step["command"])
        for step in document["steps"]
        if step["status"] == "planned"
    ] == [
        ("brew.metadata", "planned", ["brew", "update"]),
        ("brew.formulae", "planned", ["brew", "upgrade", "--formula"]),
        ("brew.casks", "planned", ["brew", "upgrade", "--cask"]),
        (
            "mise.self",
            "planned",
            [
                str(tmp_path / "home/.local/bin/mise"),
                "self-update",
                "--yes",
                "--no-plugins",
            ],
        ),
        (
            "mise.installed-tools",
            "planned",
            [
                str(tmp_path / "home/.local/bin/mise"),
                "install",
                "--locked",
                "--yes",
                "-C",
                str(tmp_path / "home"),
                "python",
            ],
        ),
        (
            "mise.shims",
            "planned",
            [
                str(tmp_path / "home/.local/bin/mise"),
                "reshim",
                "--force",
                "-C",
                str(tmp_path / "home"),
            ],
        ),
        ("amp", "planned", [str(tmp_path / "bin/amp"), "update"]),
    ]
    assert document["summary"] == {"planned": 7, "skipped": 18}
    assert document["notes"] == [
        (
            "planned means the updater command is available; each updater "
            "determines whether an update exists during apply."
        ),
        (
            "mise.installed-tools consumes the shared lock without changing declarations; "
            "use upgrade-tools explicitly to advance the shared baseline."
        ),
    ]
    assert document["next"] == ["mise run update -- --apply"]
    steps = {step["name"]: step for step in document["steps"]}
    expected_mise_path = [str(tmp_path / "home/.local/bin")]
    assert steps["mise.self"]["environment"]["PATH_prepend"] == expected_mise_path
    assert (
        steps["mise.installed-tools"]["environment"]["PATH_prepend"]
        == expected_mise_path
    )
    assert steps["mise.shims"]["environment"]["PATH_prepend"] == expected_mise_path
    assert steps["brew.metadata"]["environment"]["PATH_prepend"] == []
    assert steps["brew.metadata"]["environment"]["variables"] == {}
    assert steps["brew.formulae"]["environment"]["variables"] == {
        "HOMEBREW_NO_INSTALL_CLEANUP": "1",
    }
    assert steps["brew.casks"]["environment"]["variables"] == {
        "HOMEBREW_NO_INSTALL_CLEANUP": "1",
    }
    assert steps["sprite.version"]["stdin"] == "y\n"
    assert not log_path.exists()


def test_update_apply_runs_curl_installed_self_updaters(tmp_path: Path) -> None:
    tools = (
        "agy",
        "tigris",
        "codex",
        "droid",
        "grok",
        "claude-science",
        "ntn",
        "rotom",
        "jh",
    )
    completed, log_path = _run_update(tmp_path, "--apply", "--json", tools=tools)

    document = json.loads(completed.stdout)
    steps = {step["name"]: step for step in document["steps"]}
    home = tmp_path / "home"
    for name in tools:
        assert steps[name]["status"] == "succeeded", steps[name]
        assert Path(steps[name]["command"][0]).resolve().is_relative_to(home)
    assert steps["tigris"]["environment"]["variables"] == {
        "TIGRIS_INSTALL_DIR": str(home / ".local/bin"),
        "TIGRIS_SKIP_PATH": "1",
        "HOME": "/var/empty",
    }
    assert steps["droid"]["environment"]["variables"] == {
        "FACTORY_DROID_AUTO_UPDATE_ENABLED": "true",
    }
    # The runtime refresh also invokes some fakes (e.g. `codex completion zsh`).
    assert {
        *(f"{name} update" for name in tools if name != "jh"),
        "jh upgrade",
    } <= set(log_path.read_text().splitlines())


def test_update_previews_pi_self_and_extensions_without_running_either(
    tmp_path: Path,
) -> None:
    completed, log_path = _run_update(tmp_path, "--json", tools=("pi",))

    assert completed.returncode == 0
    document = json.loads(completed.stdout)
    assert [
        (step["name"], step["command"])
        for step in document["steps"]
        if step["status"] == "planned"
    ] == [
        ("pi", [str(tmp_path / "bin/pi"), "update"]),
        ("pi.extensions", [str(tmp_path / "bin/pi"), "update", "--extensions"]),
    ]
    assert not log_path.exists()


def test_update_runs_pi_extensions_even_after_self_update_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "pi.log"
    pi = tmp_path / "home/.pi/agent/install/pi"
    pi.parent.mkdir(parents=True)
    (bin_dir / "pi").symlink_to(pi)
    pi.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"pi $*\" >> {shlex.quote(str(log_path))}\n"
        'if [ "$#" -eq 1 ]; then exit 7; fi\n'
        "exit 0\n",
    )
    pi.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    report = execute_updates(
        tmp_path / "home",
        capture_output=True,
    )

    assert report.ok is False
    assert [
        (result.step.name, result.status, result.exit_code)
        for result in report.results
        if result.status is not Status.SKIPPED
    ] == [
        ("pi", Status.FAILED, 7),
        ("pi.extensions", Status.SUCCEEDED, 0),
    ]
    assert log_path.read_text().splitlines() == ["pi update", "pi update --extensions"]


def test_update_gives_package_managers_transaction_scale_timeouts(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    mise_bin = home / ".local/bin"
    mise_bin.mkdir(parents=True)
    _fake_tool(mise_bin, "mise", tmp_path / "mise.log")
    report = plan_updates(
        home,
        executable_finder=lambda tool: f"/tools/{tool}",
    )
    steps = {result.step.name: result.step for result in report.results}

    assert steps["brew.formulae"].timeout_seconds >= 3600
    assert steps["mise.installed-tools"].timeout_seconds >= 1800
    assert steps["claude"].timeout_seconds >= 1800
    assert steps["pi"].timeout_seconds >= 1800


def test_update_leaves_host_selected_mise_self_update_to_its_owner(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    mise = tmp_path / "system/bin/mise"
    mise.parent.mkdir(parents=True)
    mise.write_text("#!/bin/sh\nexit 0\n")
    mise.chmod(0o755)
    policy = home / ".config/dotfiles/policy.toml"
    policy.parent.mkdir(parents=True)
    policy.write_text(f'mode = "managed"\nmise_path = "{mise}"\n')

    report = plan_updates(
        home,
        executable_finder=lambda tool: str(mise) if tool == "mise" else None,
    )
    results = {result.step.name: result for result in report.results}

    assert results["mise.self"].status is Status.SKIPPED
    assert results["mise.self"].reason == (
        "host-selected mise is updated by its host owner"
    )


def test_update_runs_yazi_install_with_discard(tmp_path: Path) -> None:
    report = plan_updates(
        tmp_path / "home",
        executable_finder=lambda tool: "/tools/ya" if tool == "ya" else None,
    )

    yazi = next(
        result for result in report.results if result.step.name == "yazi.packages"
    )

    assert yazi.status is Status.PLANNED
    assert yazi.step.command == ("ya", "pkg", "install", "--discard")


def test_update_runs_sprite_upgrade(
    tmp_path: Path,
) -> None:
    report = plan_updates(
        tmp_path / "home",
        executable_finder=lambda tool: "/tools/sprite" if tool == "sprite" else None,
    )

    sprite = next(
        result for result in report.results if result.step.name == "sprite.version"
    )

    assert sprite.step.command == ("sprite", "upgrade")
    assert sprite.step.stdin_text == "y\n"


@pytest.mark.parametrize("capture_output", [False, True])
def test_update_confirms_sprite_in_noninteractive_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_output: bool,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    result_path = tmp_path / "sprite-result"
    sprite = home / ".local/bin/sprite"
    sprite.parent.mkdir(parents=True)
    sprite.write_text(
        "#!/bin/sh\n"
        'if IFS= read -r answer && [ "$answer" = y ]; then\n'
        f"  printf upgraded > {shlex.quote(str(result_path))}\n"
        "else\n"
        f"  printf cancelled > {shlex.quote(str(result_path))}\n"
        "fi\n"
    )
    sprite.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    report = execute_updates(
        home,
        executable_finder=lambda tool: str(sprite) if tool == "sprite" else None,
        capture_output=capture_output,
        progress_interval_seconds=1,
    )

    sprite_result = next(
        result for result in report.results if result.step.name == "sprite.version"
    )
    assert sprite_result.status is Status.SUCCEEDED
    assert result_path.read_text() == "upgraded"


@pytest.mark.parametrize("capture_output", [False, True])
def test_update_retries_sprite_with_force_on_noninteractive_tty_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_output: bool,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    log_path = tmp_path / "sprite.log"
    sprite = home / ".local/bin/sprite"
    sprite.parent.mkdir(parents=True)
    sprite.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"sprite $*\" >> {shlex.quote(str(log_path))}\n"
        'if [ "$2" = "--force" ]; then\n'
        "  printf 'Successfully upgraded\\n'\n"
        "  exit 0\n"
        "fi\n"
        "printf 'Error: cannot confirm upgrading to 2026-12-02: stdin is not a terminal; re-run with --force\\n' >&2\n"
        "exit 1\n"
    )
    sprite.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    report = execute_updates(
        home,
        executable_finder=lambda tool: str(sprite) if tool == "sprite" else None,
        capture_output=capture_output,
        progress_interval_seconds=1,
    )

    sprite_result = next(
        result for result in report.results if result.step.name == "sprite.version"
    )
    assert sprite_result.status is Status.SUCCEEDED
    assert sprite_result.step.command[-2:] == ("upgrade", "--force")
    assert sprite_result.step.stdin_text is None
    assert log_path.read_text().splitlines() == [
        "sprite upgrade",
        "sprite upgrade --force",
    ]


def test_update_does_not_retry_sprite_with_force_on_other_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    log_path = tmp_path / "sprite.log"
    sprite = home / ".local/bin/sprite"
    sprite.parent.mkdir(parents=True)
    sprite.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"sprite $*\" >> {shlex.quote(str(log_path))}\n"
        "printf 'Error: network unreachable\\n' >&2\n"
        "exit 1\n"
    )
    sprite.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    report = execute_updates(
        home,
        executable_finder=lambda tool: str(sprite) if tool == "sprite" else None,
        capture_output=True,
        progress_interval_seconds=1,
    )

    sprite_result = next(
        result for result in report.results if result.step.name == "sprite.version"
    )
    assert sprite_result.status is Status.FAILED
    assert sprite_result.step.command[-1] == "upgrade"
    assert log_path.read_text().splitlines() == ["sprite upgrade"]


def test_update_disables_homebrew_automatic_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    log_path = tmp_path / "brew.log"
    brew = bin_dir / "brew"
    brew.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = upgrade ]; then\n'
        '  printf "%s\\n" "$HOMEBREW_NO_INSTALL_CLEANUP" '
        f">> {shlex.quote(str(log_path))}\n"
        "fi\n"
    )
    brew.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    report = execute_updates(
        home,
        executable_finder=lambda tool: str(brew) if tool == "brew" else None,
    )

    assert report.ok is True
    assert log_path.read_text().splitlines() == ["1", "1"]


def test_update_reports_claude_failure_recovery_without_cleaning(
    tmp_path: Path,
) -> None:
    completed, _log_path = _run_update(
        tmp_path,
        "--apply",
        "--json",
        tools=("claude",),
        failing_tool="claude",
    )

    assert completed.returncode == 1
    document = json.loads(completed.stdout)
    claude = next(step for step in document["steps"] if step["name"] == "claude")
    assert claude["status"] == "failed"
    assert "retry `claude update`" in claude["reason"]
    assert ".cache/claude/staging" in claude["reason"]
    assert "not cleaned automatically" in claude["reason"]


def test_update_runs_available_tools_in_order_and_reports_skips(tmp_path: Path) -> None:
    completed, log_path = _run_update(tmp_path, "--apply", "--json")

    assert completed.returncode == 0
    document = json.loads(completed.stdout)
    assert document["apply"] is True
    assert document["ok"] is True
    assert document["summary"] == {"skipped": 18, "succeeded": 7}
    assert [
        (step["name"], step["status"], step["exit_code"])
        for step in document["steps"]
        if step["status"] != "skipped"
    ] == [
        ("brew.metadata", "succeeded", 0),
        ("brew.formulae", "succeeded", 0),
        ("brew.casks", "succeeded", 0),
        ("mise.self", "succeeded", 0),
        ("mise.installed-tools", "succeeded", 0),
        ("mise.shims", "succeeded", 0),
        ("amp", "succeeded", 0),
    ]
    assert log_path.read_text().splitlines() == [
        "brew update",
        "brew upgrade --formula",
        "brew upgrade --cask",
        "mise self-update --yes --no-plugins",
        f"mise install --locked --yes -C {tmp_path / 'home'} python",
        f"mise reshim --force -C {tmp_path / 'home'}",
        "amp update",
    ]


def test_update_executes_reshim_with_canonical_mise_first_on_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    canonical = home / ".local/bin/mise"
    canonical.parent.mkdir(parents=True)
    _fake_tool(canonical.parent, "mise", tmp_path / "mise.log")
    observed_path = ""

    def fake_inventory(command, **_kwargs):
        assert tuple(command[:2]) == (str(canonical), "ls")
        return subprocess.CompletedProcess(command, 0, "{}", "")

    def fake_run(step, **kwargs):
        nonlocal observed_path
        if step.command == (str(canonical), "reshim", "--force", "-C", str(home)):
            observed_path = kwargs["env"]["PATH"]
        return subprocess.CompletedProcess(step.command, 0, "", "")

    monkeypatch.setattr("scripts.update.run_process_group", fake_inventory)
    monkeypatch.setattr("scripts.update.run_with_progress", fake_run)

    report = execute_updates(
        home,
        executable_finder=lambda tool: str(canonical) if tool == "mise" else None,
    )

    assert report.ok is True
    assert observed_path.split(os.pathsep, maxsplit=1)[0] == str(canonical.parent)


def test_update_preview_human_output_points_to_apply(tmp_path: Path) -> None:
    completed, log_path = _run_update(tmp_path)

    assert completed.returncode == 0
    assert "PLANNED   brew.metadata: cd -- " in completed.stdout
    assert " && brew update" in completed.stdout
    assert (
        "No commands run. Re-run with --apply to update host tools." in completed.stdout
    )
    assert "RUN " not in completed.stdout
    assert "Next:" not in completed.stdout
    assert not log_path.exists()


def test_update_human_output_announces_commands_before_summary(tmp_path: Path) -> None:
    completed, _log_path = _run_update(tmp_path, "--apply", use_subprocess=True)

    assert completed.returncode == 0
    assert completed.stdout.splitlines()[0].startswith("RUN brew.metadata: cd -- ")
    assert completed.stdout.splitlines()[0].endswith(" && brew update")
    assert "SUCCEEDED brew.metadata" in completed.stdout
    assert ("Next:\n  mise run check\n") in completed.stdout
    assert "Summary: 7 succeeded, 18 skipped" in completed.stdout


@pytest.mark.parametrize("capture_output", [False, True])
def test_update_streams_progress_to_stderr(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    capture_output: bool,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    log_path = tmp_path / "invocations.log"
    _fake_tool(bin_dir, "amp", log_path, delay_seconds=0.08)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(home))

    report = execute_updates(
        home,
        executable_finder=lambda tool: str(bin_dir / "amp") if tool == "amp" else None,
        capture_output=capture_output,
        progress_interval_seconds=0.02,
    )

    assert report.ok is True
    assert log_path.read_text().splitlines() == ["amp update"]
    output = capfd.readouterr()
    assert output.out == ""
    assert f"[amp] RUN cd -- {home} && {bin_dir / 'amp'} update" in output.err
    assert "[amp] STILL RUNNING" in output.err
    assert "[amp] DONE exit=0" in output.err


def test_update_timeout_records_failure_tail_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    log_path = tmp_path / "invocations.log"
    _fake_tool(bin_dir, "amp", log_path)
    _fake_tool(bin_dir, "tigris", log_path)
    calls: list[tuple[str, ...]] = []

    def fake_run_process_group(command, **_kwargs):
        calls.append(tuple(command))
        if Path(command[0]).name == "amp":
            raise subprocess.TimeoutExpired(
                command, 300, output="partial out\n", stderr="partial err\n"
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("scripts.update.run_process_group", fake_run_process_group)

    report = execute_updates(
        home,
        executable_finder={
            "amp": str(bin_dir / "amp"),
            "tigris": str(bin_dir / "tigris"),
        }.get,
        capture_output=True,
    )

    by_name = {result.step.name: result for result in report.results}
    assert report.ok is False
    assert by_name["amp"].status is Status.FAILED
    assert by_name["amp"].reason == "timed out after 300s"
    assert by_name["amp"].stdout_tail == "partial out\n"
    assert by_name["amp"].stderr_tail == "partial err\n"
    assert by_name["tigris"].status is Status.SUCCEEDED
    assert len(calls) == 2


def test_update_failure_is_contextual_and_does_not_hide_later_results(
    tmp_path: Path,
) -> None:
    completed, log_path = _run_update(
        tmp_path,
        "--apply",
        "--json",
        tools=("amp", "tigris"),
        failing_tool="amp",
    )

    assert completed.returncode == 1
    document = json.loads(completed.stdout)
    assert document["ok"] is False
    results = {step["name"]: step for step in document["steps"]}
    assert results["amp"]["status"] == "failed"
    assert results["amp"]["exit_code"] == 7
    assert results["tigris"]["status"] == "succeeded"
    assert document["next"] == [
        "mise run check",
    ]
    assert log_path.read_text().splitlines() == ["amp update", "tigris update"]
    assert "[amp] FAIL command exited 7" in completed.stderr


def test_update_json_reports_a_quiet_command_failure_on_stderr(tmp_path: Path) -> None:
    completed, _log_path = _run_update(
        tmp_path,
        "--apply",
        "--json",
        tools=("amp",),
        failing_tool="amp",
        failure_output=False,
    )

    assert completed.returncode == 1
    assert json.loads(completed.stdout)["ok"] is False
    assert "[amp] FAIL command exited 7" in completed.stderr


def test_update_reports_timeout_and_launch_failures_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail_with_timeout(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(("amp", "update"), 300)

    monkeypatch.setattr("scripts.update.run_with_progress", fail_with_timeout)
    timeout_report = execute_updates(
        tmp_path,
        executable_finder=lambda tool: (
            str(tmp_path / ".amp/bin/amp") if tool == "amp" else None
        ),
        capture_output=True,
    )

    timeout_result = next(
        result for result in timeout_report.results if result.step.name == "amp"
    )
    assert timeout_result.status is Status.FAILED
    assert "[amp] FAIL timed out after 300s" in capsys.readouterr().err

    def fail_to_launch(*_args: object, **_kwargs: object) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr("scripts.update.run_with_progress", fail_to_launch)
    launch_report = execute_updates(
        tmp_path,
        executable_finder=lambda tool: (
            str(tmp_path / ".amp/bin/amp") if tool == "amp" else None
        ),
        capture_output=True,
    )

    launch_result = next(
        result for result in launch_report.results if result.step.name == "amp"
    )
    assert launch_result.status is Status.FAILED
    assert "[amp] FAIL permission denied" in capsys.readouterr().err


def test_update_mise_step_passes_only_installed_versions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mise = tmp_path / ".local/bin/mise"
    mise.parent.mkdir(parents=True)
    _fake_tool(mise.parent, "mise", tmp_path / "mise.log")
    inventory = json.dumps(
        {
            "python": [{"version": "3.14.6", "installed": True}],
            "cargo:https://github.com/ipruning/atuin": [
                {
                    "version": "rev:f12a28548ad2189de3a06be547999493f1614a78",
                    "installed": True,
                },
            ],
            "github:larksuite/cli": [
                {"version": "1.0.72", "installed": True},
            ],
        },
    )

    def fake_run(
        command: tuple[str, ...],
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        assert command[:3] == (
            str(mise),
            "ls",
            "--installed",
        )
        return subprocess.CompletedProcess(command, 0, inventory, "")

    monkeypatch.setattr("scripts.update.run_process_group", fake_run)
    report = plan_updates(
        tmp_path,
        executable_finder=lambda tool: "/tools/mise" if tool == "mise" else None,
    )

    result = next(
        result
        for result in report.results
        if result.step.name == "mise.installed-tools"
    )
    assert result.status is Status.PLANNED
    assert result.step.command == (
        str(mise),
        "install",
        "--locked",
        "--yes",
        "-C",
        str(tmp_path),
        "cargo:https://github.com/ipruning/atuin",
        "github:larksuite/cli",
        "python",
    )


def test_update_fails_closed_when_mise_inventory_is_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mise = tmp_path / ".local/bin/mise"
    mise.parent.mkdir(parents=True)
    mise.write_text("#!/bin/sh\nexit 0\n")
    mise.chmod(0o755)
    monkeypatch.setattr(
        "scripts.update.run_process_group",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, "not-json", ""
        ),
    )

    report = plan_updates(
        tmp_path,
        executable_finder=lambda tool: "/tools/mise" if tool == "mise" else None,
    )

    result = next(
        result
        for result in report.results
        if result.step.name == "mise.installed-tools"
    )
    assert result.status is Status.FAILED
    assert "invalid JSON" in (result.reason or "")
    assert report.ok is False


def test_update_apply_does_not_execute_a_failed_mise_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mise = tmp_path / ".local/bin/mise"
    mise.parent.mkdir(parents=True)
    mise.write_text("#!/bin/sh\nexit 0\n")
    mise.chmod(0o755)
    ran: list[tuple[str, ...]] = []

    def fake_run(command, **_kwargs):
        ran.append(tuple(command))
        if tuple(command[:2]) == (str(mise), "ls"):
            return subprocess.CompletedProcess(command, 0, "not-json", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("scripts.update.run_process_group", fake_run)

    report = execute_updates(
        tmp_path,
        executable_finder=lambda tool: "/tools/mise" if tool == "mise" else None,
    )

    mise_result = next(
        r for r in report.results if r.step.name == "mise.installed-tools"
    )
    assert mise_result.status is Status.FAILED
    # A failed inventory must not fall through to `mise upgrade` with no tool
    # arguments, which would upgrade every installed tool.
    assert not any(cmd[:2] == (str(mise), "upgrade") for cmd in ran)
    assert report.ok is False


def test_update_help_and_invalid_options_never_run_tools(tmp_path: Path) -> None:
    help_result, help_log = _run_update(tmp_path / "help", "--help")
    invalid_result, invalid_log = _run_update(tmp_path / "invalid", "--unknown")

    assert help_result.returncode == 0
    assert "--apply" in help_result.stdout
    assert "--json" in help_result.stdout
    assert not help_log.exists()
    assert invalid_result.returncode == 2
    assert "unrecognized arguments: --unknown" in invalid_result.stderr
    assert not invalid_log.exists()


def test_update_skips_mise_owned_native_self_update(tmp_path: Path) -> None:
    home = tmp_path / "home"
    pi = home / ".local/share/mise/installs/pi/1.0/bin/pi"
    pi.parent.mkdir(parents=True)
    pi.write_text("#!/bin/sh\nexit 0\n")
    pi.chmod(0o755)
    report = plan_updates(
        home, executable_finder=lambda tool: str(pi) if tool == "pi" else None
    )
    results = {result.step.name: result for result in report.results}
    assert results["pi"].status is Status.SKIPPED
    assert "package-manager owned" in (results["pi"].reason or "")
    assert results["pi.extensions"].status is Status.SKIPPED


def test_update_keeps_unknown_native_owner_read_only(tmp_path: Path) -> None:
    report = plan_updates(
        tmp_path,
        executable_finder=lambda tool: (
            "/usr/local/bin/tigris" if tool == "tigris" else None
        ),
    )
    result = next(result for result in report.results if result.step.name == "tigris")
    assert result.status is Status.SKIPPED
    assert "no verified native owner" in (result.reason or "")


def test_update_cli_refreshes_runtime_after_independent_failure(tmp_path: Path) -> None:
    completed, log = _run_update(
        tmp_path, "--apply", "--json", tools=("amp", "mise"), failing_tool="amp"
    )
    document = json.loads(completed.stdout)
    assert completed.returncode == 1
    assert document["generate"]["apply"] is True
    assert document["generate"]["ok"] is True
    assert any(
        step["name"] == "amp" and step["status"] == "failed"
        for step in document["steps"]
    )
    assert "amp update" in log.read_text()
    assert (tmp_path / "project/generated/functions/_mise.bash").is_file()


def _run_upgrade(
    tmp_path: Path,
    *arguments: str,
    linked: bool = True,
    locks_linked: bool = True,
    yazi_linked: bool | None = None,
    alternate_config: bool = False,
    use_subprocess: bool = False,
):
    source_root = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    source = project / "reference/.config/mise/config.toml"
    source.parent.mkdir(parents=True)
    shutil.copy2(
        source_root / "reference/.config/mise/mise.lock", source.with_name("mise.lock")
    )
    source_locks = source.with_name("locks")
    source_locks.mkdir()
    source.write_text(
        '[tools]\npython = "latest"\nzig = "0.16.0"\n'
        '"cargo:https://github.com/ipruning/atuin" = { version = "rev:abc" }\n'
    )
    home = tmp_path / "home"
    binary = home / ".local/bin"
    binary.mkdir(parents=True)
    log = tmp_path / "upgrade.log"
    _fake_tool(
        binary,
        "mise",
        log,
        mise_inventory=json.dumps({
            "python": [{"version": "3.14.6", "installed": True}],
            "zig": [{"version": "0.16.0", "installed": True}],
        }),
    )
    live = home / ".config/mise/config.toml"
    live.unlink()
    live_lock = live.with_name("mise.lock")
    live_lock.unlink()
    live_lock.symlink_to(source.with_name("mise.lock"))
    live_locks = live.with_name("locks")
    if locks_linked:
        live_locks.symlink_to(source_locks, target_is_directory=True)
    else:
        live_locks.mkdir()
    if linked:
        live.symlink_to(source)
    else:
        shutil.copy2(source, live)
    if alternate_config:
        alternate = home / "alternate/config.toml"
        alternate.parent.mkdir()
        alternate.symlink_to(source)
        mise = binary / "mise"
        mise.write_text(mise.read_text().replace(str(live), str(alternate)))
    if yazi_linked is not None:
        _fake_tool(binary, "ya", log)
        packages = project / "reference/.config/yazi/package.toml"
        packages.parent.mkdir(parents=True)
        packages.write_text("[[plugin.deps]]\n")
        live_packages = home / ".config/yazi/package.toml"
        live_packages.parent.mkdir(parents=True)
        if yazi_linked:
            live_packages.symlink_to(packages)
        else:
            shutil.copy2(packages, live_packages)
    if use_subprocess:
        shutil.copytree(source_root / "scripts", project / "scripts")
        env = os.environ.copy()
        env.update(HOME=str(home), PATH=str(binary))
        completed = subprocess.run(
            [sys.executable, "-m", "scripts.upgrade_tools", *arguments],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    else:
        completed = run_module_inprocess(
            "upgrade_tools",
            home,
            *arguments,
            env_updates={"PATH": str(binary)},
            repo_root=project,
        )
    return completed, log


def test_upgrade_tools_cli_previews_shared_scope_without_updating(
    tmp_path: Path,
) -> None:
    completed, log = _run_upgrade(tmp_path, "--json", use_subprocess=True)
    assert completed.returncode == 0, completed.stderr
    document = json.loads(completed.stdout)
    assert document["operation"] == "upgrade-tools"
    assert document["apply"] is False
    assert document["steps"][0]["command"][1:] == [
        "lock",
        "--global",
        "--bump",
        "-C",
        str(tmp_path / "home"),
    ]
    assert not log.exists()


def test_upgrade_tools_cli_requires_shared_config_link(tmp_path: Path) -> None:
    completed, log = _run_upgrade(
        tmp_path, "--apply", "--json", linked=False, yazi_linked=True
    )
    assert completed.returncode == 1
    document = json.loads(completed.stdout)
    assert document["steps"][0]["status"] == "failed"
    assert "must link" in document["steps"][0]["reason"]
    assert document["steps"][1]["status"] == "skipped"
    assert not log.exists()


def test_upgrade_tools_cli_requires_shared_locks_link(tmp_path: Path) -> None:
    completed, log = _run_upgrade(tmp_path, "--apply", "--json", locks_linked=False)
    assert completed.returncode == 1
    document = json.loads(completed.stdout)
    assert document["steps"][0]["status"] == "failed"
    assert "must link" in document["steps"][0]["reason"]
    assert not log.exists()


def test_upgrade_tools_cli_rejects_an_alternate_config_path(tmp_path: Path) -> None:
    completed, log = _run_upgrade(tmp_path, "--apply", "--json", alternate_config=True)
    assert completed.returncode == 1
    step = json.loads(completed.stdout)["steps"][0]
    assert step["status"] == "failed"
    assert "live path" in step["reason"]
    assert not log.exists()


def test_upgrade_tools_cli_refreshes_shared_lock_without_installing(
    tmp_path: Path,
) -> None:
    completed, log = _run_upgrade(tmp_path, "--apply", "--json")
    assert completed.returncode == 0, completed.stderr
    document = json.loads(completed.stdout)
    assert document["apply"] is True
    assert document["ok"] is True
    assert log.read_text().splitlines() == [
        f"mise lock --global --bump -C {tmp_path / 'home'}"
    ]


def test_upgrade_tools_advances_linked_yazi_plugins(tmp_path: Path) -> None:
    completed, log = _run_upgrade(tmp_path, "--apply", "--json", yazi_linked=True)
    assert completed.returncode == 0, completed.stderr
    steps = {step["name"]: step for step in json.loads(completed.stdout)["steps"]}
    assert steps["yazi.packages"]["status"] == "succeeded"
    assert "ya pkg upgrade" in log.read_text().splitlines()


def test_upgrade_tools_leaves_unlinked_yazi_plugins_alone(tmp_path: Path) -> None:
    completed, log = _run_upgrade(tmp_path, "--apply", "--json", yazi_linked=False)
    assert completed.returncode == 0, completed.stderr
    steps = {step["name"]: step for step in json.loads(completed.stdout)["steps"]}
    assert steps["yazi.packages"]["status"] == "skipped"
    assert "does not link" in steps["yazi.packages"]["reason"]
    assert "ya pkg upgrade" not in log.read_text()


def test_upgrade_tools_audit_only_keeps_preview_read_only(tmp_path: Path) -> None:
    completed, _ = _run_upgrade(tmp_path, "--json")
    home = tmp_path / "home"
    policy = home / ".config/dotfiles/policy.toml"
    policy.parent.mkdir(parents=True)
    policy.write_text('mode = "audit-only"\n')
    completed = run_module_inprocess(
        "upgrade_tools",
        home,
        "--apply",
        "--json",
        env_updates={"PATH": str(home / ".local/bin")},
        repo_root=tmp_path / "project",
    )
    document = json.loads(completed.stdout)
    assert completed.returncode == 1
    assert document["error"]["code"] == "host_policy.audit_only"
    assert not (tmp_path / "upgrade.log").exists()


def test_upgrade_tools_text_mode_prints_failure_stderr(tmp_path: Path) -> None:
    completed, _ = _run_upgrade(tmp_path, "--json")
    assert completed.returncode == 0
    mise_bin = tmp_path / "home/.local/bin/mise"
    head, body = mise_bin.read_text().split("\n", 1)
    mise_bin.write_text(
        f'{head}\nif [ "$1" = "lock" ]; then echo "HTTP 401 Bad credentials" >&2; exit 1; fi\n{body}'
    )
    mise_bin.chmod(0o755)
    failed = run_module_inprocess(
        "upgrade_tools",
        tmp_path / "home",
        "--apply",
        env_updates={"PATH": str(tmp_path / "home/.local/bin")},
        repo_root=tmp_path / "project",
    )
    assert failed.returncode == 1
    assert "HTTP 401 Bad credentials" in failed.stderr
    assert "mise run verify" not in failed.stdout.splitlines()


def test_upgrade_tools_resolves_dynamic_gh_token_only_for_mise(tmp_path: Path) -> None:
    completed, _ = _run_upgrade(tmp_path, "--json", yazi_linked=True)
    assert completed.returncode == 0
    bin_dir = tmp_path / "home/.local/bin"
    gh_bin = bin_dir / "gh"
    gh_bin.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "auth" ] && [ "$2" = "token" ] && [ "$4" = "alex-jhs" ]; then echo "dyn-alex-token"; exit 0; fi\n'
        "exit 1\n"
    )
    gh_bin.chmod(0o755)
    seen_mise = tmp_path / "seen-mise-token.txt"
    seen_ya = tmp_path / "seen-ya-token.txt"
    mise_bin = bin_dir / "mise"
    head, body = mise_bin.read_text().split("\n", 1)
    mise_bin.write_text(
        f'{head}\nif [ "$1" = "lock" ]; then printf "%s" "$MISE_GITHUB_TOKEN" > "{seen_mise}"; exit 0; fi\n{body}'
    )
    mise_bin.chmod(0o755)
    ya_bin = bin_dir / "ya"
    ya_bin.write_text(
        f'#!/bin/sh\nprintf "%s" "$MISE_GITHUB_TOKEN" > "{seen_ya}"\nexit 0\n'
    )
    ya_bin.chmod(0o755)
    result = run_module_inprocess(
        "upgrade_tools",
        tmp_path / "home",
        "--apply",
        "--json",
        env_updates={
            "PATH": str(bin_dir),
            "MISE_GITHUB_TOKEN": None,
            "GH_TOKEN": None,
        },
        repo_root=tmp_path / "project",
    )
    assert result.returncode == 0, result.stderr
    assert seen_mise.read_text() == "dyn-alex-token"
    assert seen_ya.read_text() == ""


def test_failed_report_retry_preserves_quoted_arguments_cwd_and_input(
    tmp_path: Path,
) -> None:
    from scripts.update import UpdateReport, UpdateResult, update_document

    working = tmp_path / "working space's"
    working.mkdir()
    literal = "literal $HOME $(touch unexpected)"
    step = UpdateStep(
        "fixture",
        "python",
        (
            sys.executable,
            "-c",
            "import json,os,sys; print(json.dumps([os.getcwd(),os.getenv('FIXTURE'),sys.argv[1],sys.stdin.read()]))",
            literal,
        ),
        10,
        cwd=working,
        environment=(("FIXTURE", "value with spaces"),),
        stdin_text="line one\nline two\n",
    )
    report = UpdateReport(True, (UpdateResult(step, Status.FAILED, exit_code=7),))
    retry = json.loads(json.dumps(update_document(report)))["steps"][0]["retry"]
    completed = subprocess.run(
        retry,
        shell=True,
        executable="/bin/sh",
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    assert json.loads(completed.stdout) == [
        str(working),
        "value with spaces",
        literal,
        "line one\nline two\n",
    ]
    assert not (working / "unexpected").exists()


def test_update_cli_installs_locked_target_when_only_older_version_is_installed(
    tmp_path: Path,
) -> None:
    inventory = json.dumps({
        "skillshare": [{"version": "0.9.1", "installed": True, "active": False}],
        "unowned-tool": [{"version": "1.0", "installed": True, "active": False}],
    })
    completed, log = _run_update(
        tmp_path, "--json", tools=("mise",), mise_inventory=inventory
    )
    assert completed.returncode == 0, completed.stderr
    binary = tmp_path / "home/.local/bin/mise"
    binary.write_text(
        binary.read_text().replace(
            'if [ "$1" = "ls" ]; then\n',
            'if [ "$1" = "ls" ]; then\n'
            '  case " $* " in *" --current "*) printf "{}\\n"; exit 0 ;; esac\n',
        )
    )
    lock = tmp_path / "home/.config/mise/mise.lock"
    before = lock.read_bytes()
    completed = run_module_inprocess(
        "update",
        tmp_path / "home",
        "--apply",
        "--json",
        env_updates={"PATH": str(binary.parent)},
        repo_root=tmp_path / "project",
    )
    assert completed.returncode == 0, completed.stderr
    document = json.loads(completed.stdout)
    step = next(
        step for step in document["steps"] if step["name"] == "mise.installed-tools"
    )
    assert step["status"] == "succeeded"
    assert step["command"][1:] == [
        "install",
        "--locked",
        "--yes",
        "-C",
        str(tmp_path / "home"),
        "skillshare",
    ]
    assert (
        f"mise install --locked --yes -C {tmp_path / 'home'} skillshare"
        in log.read_text().splitlines()
    )
    assert lock.read_bytes() == before


@pytest.mark.parametrize("herdr_env", [None, "", "0", "true"])
def test_update_cli_runs_native_herdr_self_update(
    tmp_path: Path, herdr_env: str | None
) -> None:
    completed, log = _run_update(
        tmp_path, "--apply", "--json", tools=("herdr",), herdr_env=herdr_env
    )
    assert completed.returncode == 0, completed.stderr
    document = json.loads(completed.stdout)
    step = next(step for step in document["steps"] if step["name"] == "herdr")
    assert step["status"] == "succeeded"
    assert step["command"][-1] == "update"
    assert Path(step["command"][0]).resolve() == tmp_path / "home/.local/bin/herdr"
    assert log.read_text().splitlines() == ["herdr update"]


@pytest.mark.parametrize("apply", [False, True])
def test_update_cli_skips_native_herdr_inside_session(
    tmp_path: Path, apply: bool
) -> None:
    arguments = ("--apply", "--json") if apply else ("--json",)
    completed, log = _run_update(
        tmp_path,
        *arguments,
        tools=("herdr", "pi"),
        failing_tool="herdr",
        herdr_env="1",
    )

    assert completed.returncode == 0, completed.stderr
    document = json.loads(completed.stdout)
    assert document["schema_version"] == 1
    assert document["operation"] == "update"
    assert document["apply"] is apply
    assert document["ok"] is True
    steps = {step["name"]: step for step in document["steps"]}
    herdr = steps["herdr"]
    assert herdr["status"] == "skipped"
    assert herdr["exit_code"] is None
    assert "inside a Herdr session" in herdr["reason"]
    assert "detach" in herdr["reason"]
    assert shlex.join(herdr["command"]) in herdr["reason"]
    assert Path(herdr["command"][0]).resolve() == tmp_path / "home/.local/bin/herdr"
    assert "outside Herdr" in herdr["reason"]
    assert herdr["retry"] is None
    assert steps["pi"]["status"] == ("succeeded" if apply else "planned")
    if apply:
        assert log.read_text().splitlines() == ["pi update", "pi update --extensions"]
        assert document["generate"]["ok"] is True
    else:
        assert not log.exists()
        assert document["generate"] is None


def test_update_cli_explains_herdr_session_skip_in_human_output(tmp_path: Path) -> None:
    completed, log = _run_update(
        tmp_path,
        "--apply",
        tools=("herdr", "pi"),
        failing_tool="herdr",
        herdr_env="1",
    )

    assert completed.returncode == 0, completed.stderr
    assert "SKIPPED   herdr: running inside a Herdr session" in completed.stdout
    assert f"{tmp_path}/bin/herdr update" in completed.stdout
    assert "outside Herdr" in completed.stdout
    assert "RUN herdr:" not in completed.stdout
    assert "SUCCEEDED pi" in completed.stdout
    assert "Generate: SUCCEEDED" in completed.stdout
    assert log.read_text().splitlines() == ["pi update", "pi update --extensions"]


def test_update_cli_reports_herdr_failure_outside_session(tmp_path: Path) -> None:
    completed, log = _run_update(
        tmp_path,
        "--apply",
        "--json",
        tools=("herdr",),
        failing_tool="herdr",
    )

    assert completed.returncode == 1
    document = json.loads(completed.stdout)
    herdr = next(step for step in document["steps"] if step["name"] == "herdr")
    assert document["ok"] is False
    assert herdr["status"] == "failed"
    assert herdr["exit_code"] == 7
    assert log.read_text().splitlines() == ["herdr update"]


@pytest.mark.parametrize("owner", ["mise", "brew"])
def test_update_cli_skips_package_owned_herdr_self_update(
    tmp_path: Path, owner: str
) -> None:
    completed, log = _run_update(tmp_path, "--json", tools=("herdr",))
    assert completed.returncode == 0, completed.stderr
    native = tmp_path / "home/.local/bin/herdr"
    package = (
        tmp_path / "home/.local/share/mise/installs/herdr/0.9.1/herdr"
        if owner == "mise"
        else tmp_path / "brew/Cellar/herdr/0.9.1/bin/herdr"
    )
    package.parent.mkdir(parents=True)
    native.rename(package)
    native.symlink_to(package)
    completed = run_module_inprocess(
        "update",
        tmp_path / "home",
        "--apply",
        "--json",
        env_updates={
            "PATH": os.pathsep.join((str(tmp_path / "bin"), str(native.parent))),
            "HERDR_ENV": "1",
        },
        repo_root=tmp_path / "project",
    )
    assert completed.returncode == 0, completed.stderr
    document = json.loads(completed.stdout)
    step = next(step for step in document["steps"] if step["name"] == "herdr")
    assert step["status"] == "skipped"
    assert "package-manager owned" in step["reason"]
    assert not log.exists()


def test_update_skips_bun_global_when_global_manifest_is_absent(
    tmp_path: Path,
) -> None:
    report = plan_updates(
        tmp_path / "home",
        executable_finder=lambda tool: "/tools/bun" if tool == "bun" else None,
    )

    bun = next(result for result in report.results if result.step.name == "bun.global")

    assert bun.status is Status.SKIPPED
    assert bun.reason == "no global Bun packages are installed"


def test_update_plans_and_runs_bun_global_when_manifest_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    manifest = home / ".bun/install/global/package.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"dependencies": {"example": "^1.0.0"}}\n')
    log_path = tmp_path / "bun.log"
    _fake_tool(bin_dir, "bun", log_path)
    monkeypatch.setenv("PATH", str(bin_dir))

    planned = plan_updates(home, only_steps=frozenset({"bun.global"}))
    assert [(r.step.name, r.status, r.step.command) for r in planned.results] == [
        ("bun.global", Status.PLANNED, ("bun", "update", "-g")),
    ]
    assert not log_path.exists()

    applied = execute_updates(
        home,
        capture_output=True,
        only_steps=frozenset({"bun.global"}),
    )
    assert applied.ok is True
    assert [(r.step.name, r.status, r.exit_code) for r in applied.results] == [
        ("bun.global", Status.SUCCEEDED, 0),
    ]
    assert log_path.read_text().splitlines() == ["bun update -g"]


def test_native_updater_skips_mise_owned_binary_under_symlinked_home(
    tmp_path: Path,
) -> None:
    from scripts.update_native import resolve_native_step

    real_home = tmp_path / "real-home"
    real_home.mkdir()
    home_link = tmp_path / "home-link"
    home_link.symlink_to(real_home, target_is_directory=True)
    mise_bin = real_home / ".local/share/mise/installs/herdr/1.0/herdr"
    mise_bin.parent.mkdir(parents=True)
    mise_bin.write_text("#!/bin/sh\nexit 0\n")
    mise_bin.chmod(0o755)
    local_bin = home_link / ".local/bin/herdr"
    local_bin.parent.mkdir(parents=True)
    local_bin.symlink_to(mise_bin)

    step = UpdateStep("herdr", "herdr", ("herdr", "update"), 60)
    _resolved_step, reason = resolve_native_step(
        step, (".local/bin",), home_link, str(local_bin)
    )

    assert reason is not None
    assert "package-manager owned" in reason


def test_upgrade_tools_emits_no_next_when_nothing_is_planned(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    completed = run_module_inprocess(
        "upgrade_tools",
        home,
        "--json",
        env_updates={"PATH": str(tmp_path / "empty-bin")},
        repo_root=tmp_path / "project",
    )
    assert completed.returncode == 0
    document = json.loads(completed.stdout)
    assert document["next"] == []
