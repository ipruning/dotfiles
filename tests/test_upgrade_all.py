import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import upgrade_all
from scripts.host_policy import HostPolicyError
from scripts.models import Status
from scripts.update_models import UpdateReport, UpdateResult, UpdateStep
from scripts.upgrade_all import (
    RemainingUpdate,
    collect_remaining_updates,
    render_remaining_updates,
)


def _step_report(name: str, status: Status, *, apply: bool = False) -> UpdateReport:
    return UpdateReport(
        apply,
        (UpdateResult(UpdateStep(name, name.split(".")[0], (name,), 60), status),),
    )


@pytest.mark.parametrize("apply", [False, True])
def test_upgrade_all_updates_mise_first_dedups_yazi_and_only_verifies_after_apply(
    monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    events: list[str] = []
    self_status = Status.SUCCEEDED if apply else Status.PLANNED
    yazi_status = Status.SUCCEEDED if apply else Status.PLANNED

    def fake_self(*_args: object, **kwargs: object) -> UpdateReport:
        assert kwargs["only_steps"] == frozenset({"mise.self"})
        events.append("mise.self")
        return _step_report("mise.self", self_status, apply=apply)

    def fake_baseline(arguments: list[str]) -> tuple[int, UpdateReport]:
        assert arguments == (["--apply"] if apply else [])
        events.append("upgrade_tools")
        return 0, _step_report("yazi.packages", yazi_status, apply=apply)

    def fake_host(
        arguments: list[str], *, skip_steps: frozenset[str] = frozenset()
    ) -> int:
        assert arguments == (["--apply"] if apply else [])
        assert skip_steps == frozenset({"mise.self", "yazi.packages"})
        events.append("update")
        return 0

    def fake_verify(command: list[str], **_kwargs: object) -> Mock:
        assert command == ["/canonical/mise", "run", "verify"]
        events.append("verify")
        return Mock(returncode=7)

    def fake_remaining(
        repo_root: Path, home: Path, *, mise: str | None = None
    ) -> tuple[RemainingUpdate, ...]:
        assert repo_root == Path(upgrade_all.__file__).resolve().parents[1]
        assert isinstance(home, Path)
        assert mise == "/canonical/mise"
        events.append("remaining")
        return ()

    monkeypatch.setattr(
        upgrade_all.update,
        "execute_updates" if apply else "plan_updates",
        fake_self,
    )
    monkeypatch.setattr(upgrade_all.upgrade_tools, "run_cli", fake_baseline)
    monkeypatch.setattr(upgrade_all.update, "run_cli", fake_host)
    monkeypatch.setattr(upgrade_all.subprocess, "run", fake_verify)
    monkeypatch.setattr(
        upgrade_all, "canonical_mise_executable", lambda home: "/canonical/mise"
    )
    monkeypatch.setattr(upgrade_all, "collect_remaining_updates", fake_remaining)

    assert upgrade_all.main(["--apply"] if apply else []) == (7 if apply else 0)

    expected_events = (
        ["mise.self", "upgrade_tools", "update", "verify", "remaining"]
        if apply
        else ["mise.self", "upgrade_tools", "update"]
    )
    assert events == expected_events


def test_upgrade_all_keeps_yazi_install_when_baseline_skips_unlinked_yazi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_skip: list[frozenset[str]] = []
    monkeypatch.setattr(
        upgrade_all.update,
        "plan_updates",
        lambda *_a, **_k: _step_report("mise.self", Status.PLANNED),
    )
    monkeypatch.setattr(
        upgrade_all.upgrade_tools,
        "run_cli",
        lambda _args: (0, _step_report("yazi.packages", Status.SKIPPED)),
    )
    monkeypatch.setattr(
        upgrade_all.update,
        "run_cli",
        lambda _args, *, skip_steps=frozenset(): seen_skip.append(skip_steps) or 0,
    )

    assert upgrade_all.main([]) == 0
    assert seen_skip == [frozenset({"mise.self"})]


def test_upgrade_all_still_verifies_after_host_update_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verify = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(
        upgrade_all.update,
        "execute_updates",
        lambda *_a, **_k: _step_report("mise.self", Status.SUCCEEDED, apply=True),
    )
    monkeypatch.setattr(
        upgrade_all.upgrade_tools,
        "run_cli",
        lambda _args: (0, _step_report("yazi.packages", Status.SUCCEEDED, apply=True)),
    )
    monkeypatch.setattr(upgrade_all.update, "run_cli", lambda *_a, **_k: 1)
    monkeypatch.setattr(upgrade_all.subprocess, "run", verify)
    monkeypatch.setattr(
        upgrade_all, "canonical_mise_executable", lambda home: "/canonical/mise"
    )
    monkeypatch.setattr(upgrade_all, "collect_remaining_updates", lambda *_a, **_k: ())

    assert upgrade_all.main(["--apply"]) == 1
    verify.assert_called_once_with(
        ["/canonical/mise", "run", "verify"],
        cwd=Path(upgrade_all.__file__).resolve().parents[1],
        check=False,
    )


def test_upgrade_all_stops_after_baseline_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = Mock()
    run = Mock()
    monkeypatch.setattr(
        upgrade_all.update,
        "execute_updates",
        lambda *_a, **_k: _step_report("mise.self", Status.SUCCEEDED, apply=True),
    )
    monkeypatch.setattr(
        upgrade_all.upgrade_tools, "run_cli", Mock(return_value=(1, None))
    )
    monkeypatch.setattr(upgrade_all.update, "run_cli", host)
    monkeypatch.setattr(upgrade_all.subprocess, "run", run)

    assert upgrade_all.main(["--apply"]) == 1

    host.assert_not_called()
    run.assert_not_called()


def test_upgrade_all_stops_on_host_policy_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = Mock()
    host = Mock()
    run = Mock()

    def block(*_args: object, **_kwargs: object) -> UpdateReport:
        raise HostPolicyError("host_policy.audit_only", "audit-only host")

    monkeypatch.setattr(upgrade_all.update, "execute_updates", block)
    monkeypatch.setattr(upgrade_all.upgrade_tools, "run_cli", baseline)
    monkeypatch.setattr(upgrade_all.update, "run_cli", host)
    monkeypatch.setattr(upgrade_all.subprocess, "run", run)

    assert upgrade_all.main(["--apply"]) == 1

    baseline.assert_not_called()
    host.assert_not_called()
    run.assert_not_called()


def test_collect_remaining_updates_parses_mas_mise_and_uv_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "dotfiles"
    repo_root.mkdir()
    (repo_root / "mise.toml").write_text("[tools]\nuv = '0.13.10'\n")
    (repo_root / "uv.lock").write_text("version = 1\n")
    home = tmp_path / "home"
    home.mkdir()
    commands: list[tuple[tuple[str, ...], Path | None]] = []

    def fake_run(
        command: tuple[str, ...],
        *,
        cwd: Path | None = None,
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        commands.append((command, cwd))
        if command == ("/opt/homebrew/bin/mas", "outdated"):
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="6443975850  SenPlayer  (6.3.1 -> 6.3.3)\n",
                stderr="",
            )
        if command == ("/canonical/mise", "outdated", "--bump", "--local", "--json"):
            payload = {
                "uv": {
                    "name": "uv",
                    "requested": "0.13.10",
                    "current": "0.13.10",
                    "bump": "0.13.12",
                    "latest": "0.13.12",
                },
                "pinned-rev": {
                    "name": "pinned-rev",
                    "requested": "rev:abc",
                    "current": "rev:abc",
                    "bump": None,
                    "latest": "HEAD",
                },
            }
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(payload), stderr=""
            )
        assert command == (
            "/canonical/mise",
            "exec",
            "--",
            "uv",
            "tree",
            "--locked",
            "--outdated",
            "--depth",
            "1",
        )
        uv_output = (
            "dotfiles v0.1.0\n"
            "├── ruamel-yaml v0.19.1\n"
            "├── ty v1.0.0 (group: dev) (latest: v1.2.0)\n"
            "├── ty v1.0.0 (group: lint) (latest: v1.2.0)\n"
            "└── youtube-transcript-api v1.2.5 (group: dev) (latest: v1.2.6)\n"
        )
        return subprocess.CompletedProcess(command, 0, stdout=uv_output, stderr="")

    monkeypatch.setattr(upgrade_all, "run_process_group", fake_run)
    monkeypatch.setattr(
        upgrade_all, "mise_github_environment", lambda _home: {"PATH": "/canonical"}
    )
    monkeypatch.setattr(
        upgrade_all, "canonical_mise_environment", lambda _home: {"PATH": "/canonical"}
    )

    items = collect_remaining_updates(
        repo_root,
        home,
        mise="/canonical/mise",
        executable_finder=lambda tool: (
            "/opt/homebrew/bin/mas" if tool == "mas" else None
        ),
    )

    assert items == (
        RemainingUpdate("mas", "6443975850  SenPlayer  (6.3.1 -> 6.3.3)"),
        RemainingUpdate("mise (repo pins)", "uv 0.13.10 -> 0.13.12"),
        RemainingUpdate("uv (repo deps)", "ty v1.0.0 -> v1.2.0"),
        RemainingUpdate("uv (repo deps)", "youtube-transcript-api v1.2.5 -> v1.2.6"),
    )
    assert commands == [
        (("/opt/homebrew/bin/mas", "outdated"), home),
        (("/canonical/mise", "outdated", "--bump", "--local", "--json"), repo_root),
        (
            (
                "/canonical/mise",
                "exec",
                "--",
                "uv",
                "tree",
                "--locked",
                "--outdated",
                "--depth",
                "1",
            ),
            repo_root,
        ),
    ]


def test_collect_remaining_updates_handles_missing_and_failing_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "dotfiles"
    repo_root.mkdir()
    (repo_root / "mise.toml").write_text("[tools]\n")
    (repo_root / "uv.lock").write_text("version = 1\n")
    home = tmp_path / "home"
    home.mkdir()

    def fake_run(
        command: tuple[str, ...], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if command[1] == "outdated":
            raise subprocess.TimeoutExpired(command, 60)
        return subprocess.CompletedProcess(command, 2, stdout="", stderr="boom")

    monkeypatch.setattr(upgrade_all, "run_process_group", fake_run)
    monkeypatch.setattr(
        upgrade_all, "mise_github_environment", lambda _home: {"PATH": "/canonical"}
    )
    monkeypatch.setattr(
        upgrade_all, "canonical_mise_environment", lambda _home: {"PATH": "/canonical"}
    )

    items = collect_remaining_updates(
        repo_root,
        home,
        mise="/canonical/mise",
        executable_finder=lambda _tool: None,
    )

    assert items == (
        RemainingUpdate("mise (repo pins)", "check timed out after 60s"),
        RemainingUpdate("uv (repo deps)", "check failed (command exited 2)"),
    )


def test_render_remaining_updates_is_silent_when_empty_and_prints_items(
    capsys: pytest.CaptureFixture[str],
) -> None:
    render_remaining_updates(())
    assert capsys.readouterr().out == ""

    render_remaining_updates((
        RemainingUpdate("mas", "6443975850  SenPlayer  (6.3.1 -> 6.3.3)"),
    ))
    assert capsys.readouterr().out == (
        "Remaining manual updates (read-only check):\n"
        "  mas: 6443975850  SenPlayer  (6.3.1 -> 6.3.3)\n"
    )
