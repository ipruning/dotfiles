from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import upgrade_all
from scripts.host_policy import HostPolicyError
from scripts.models import Status
from scripts.update_models import UpdateReport, UpdateResult, UpdateStep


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

    assert upgrade_all.main(["--apply"] if apply else []) == (7 if apply else 0)

    expected_events = (
        ["mise.self", "upgrade_tools", "update", "verify"]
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
