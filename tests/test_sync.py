"""Manifest sync (diff, restore, adopt) and HostPolicy safety invariants."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.common import (
    REPO_ROOT,
    HostPolicyError,
    HostPolicyMutationError,
    load_host_policy,
    policy_path,
)
from scripts.generate import run_generate
from scripts.host import setup_linux_lite, snapshot_inventory
from scripts.mise_sync import run_mise_sync
from scripts.sync import adopt_app, inspect_drift, load_manifest, restore_app
from scripts.update import run_clean, run_update_host, run_upgrade_baseline


def _make_mini_repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / "reference/.config/demo").mkdir(parents=True)
    (repo / "reference/.demo").write_text("ref-home\n")
    (repo / "reference/.config/demo/app.conf").write_text("ref-xdg\n")
    (repo / "manifest.toml").write_text(
        '[apps.demo]\nhome = [".demo"]\nxdg = ["demo/app.conf"]\nlinux_lite = true\n',
    )
    return repo


def test_manifest_loads_all_apps_and_linux_lite() -> None:
    mappings = load_manifest(REPO_ROOT)
    assert len(mappings) >= 25
    linux_lite = {name for name, m in mappings.items() if m.linux_lite}
    assert linux_lite == {"amp", "atuin", "btop", "git", "herdr", "mise", "rex"}


def test_inspect_drift_detects_all_kinds_and_ignores_converged(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)
    home = tmp_path / "home"
    (home / ".config/demo").mkdir(parents=True)

    # only-reference on both initially
    drifts = inspect_drift(repo, home, app="demo")
    assert {d.kind for d in drifts} == {"only-reference"}
    assert len(drifts) == 2

    # Converged symlink for .demo, modified file for app.conf
    (home / ".demo").symlink_to(repo / "reference/.demo")
    (home / ".config/demo/app.conf").write_text("live-edited\n")
    drifts = inspect_drift(repo, home, app="demo")
    assert [(d.live.name, d.kind) for d in drifts] == [("app.conf", "modified")]

    # type-changed: directory in live where reference is file
    (home / ".config/demo/app.conf").unlink()
    (home / ".config/demo/app.conf").mkdir()
    drifts = inspect_drift(repo, home, app="demo")
    assert [(d.live.name, d.kind) for d in drifts] == [("app.conf", "type-changed")]

    # Converge both -> zero drift
    (home / ".config/demo/app.conf").rmdir()
    (home / ".config/demo/app.conf").symlink_to(
        repo / "reference/.config/demo/app.conf"
    )
    assert inspect_drift(repo, home, app="demo") == []


def test_restore_preview_apply_and_confines_symlink_escape(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)
    home = tmp_path / "home"
    (home / ".config/demo").mkdir(parents=True)
    (home / ".demo").write_text("existing-live\n")

    # Preview must not mutate live files.
    rc, msgs = restore_app(repo, home, "demo", apply=False)
    assert rc == 0
    assert any("PLANNED" in m for m in msgs)
    assert not (home / ".demo").is_symlink()

    # Apply backs up existing live file and links both paths.
    rc, _msgs = restore_app(repo, home, "demo", apply=True)
    assert rc == 0
    assert (home / ".demo").is_symlink()
    assert (home / ".demo").resolve() == (repo / "reference/.demo").resolve()
    assert (home / ".config/demo/app.conf").is_symlink()
    backups = list((home / ".local/state/dotfiles/restore-backups").rglob(".demo"))
    assert len(backups) == 1
    assert backups[0].read_text() == "existing-live\n"

    # Symlinked parent escaping $HOME must be refused.
    outside = tmp_path / "outside"
    outside.mkdir()
    escape_home = tmp_path / "escape_home"
    (escape_home / ".config").mkdir(parents=True)
    (escape_home / ".config/demo").symlink_to(outside)
    rc_esc, esc_msgs = restore_app(repo, escape_home, "demo", apply=True)
    assert rc_esc == 1
    assert any("outside" in m for m in esc_msgs)
    assert not (outside / "app.conf").exists()


def test_adopt_preview_apply_and_refuses_dirty_target(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    home = tmp_path / "home"
    (home / ".config/demo").mkdir(parents=True)
    (home / ".demo").write_text("adopted-value\n")
    (home / ".config/demo/app.conf").symlink_to(
        repo / "reference/.config/demo/app.conf"
    )

    # Preview does not mutate reference/.
    rc_prev, prev_msgs = adopt_app(repo, home, "demo", apply=False)
    assert rc_prev == 0
    assert any("PLANNED" in m for m in prev_msgs)
    assert (repo / "reference/.demo").read_text() == "ref-home\n"

    # Dirty reference target must be refused.
    (repo / "reference/.demo").write_text("dirty-uncommitted\n")
    rc_dirty, dirty_msgs = adopt_app(repo, home, "demo", apply=True)
    assert rc_dirty == 1
    assert any("uncommitted" in m for m in dirty_msgs)

    # Clean reference target -> adopt copies live into reference/.
    subprocess.run(["git", "checkout", "--", "reference/.demo"], cwd=repo, check=True)
    rc_ok, _ = adopt_app(repo, home, "demo", apply=True)
    assert rc_ok == 0
    assert (repo / "reference/.demo").read_text() == "adopted-value\n"


def test_host_policy_validation_and_audit_only_blocks_all_mutations(
    tmp_path: Path,
) -> None:
    repo = _make_mini_repo(tmp_path)
    home = tmp_path / "home"
    cfg = policy_path(home)
    cfg.parent.mkdir(parents=True)

    # Reject unknown keys and relative mise_path.
    cfg.write_text('mode = "managed"\nextra = true\n')
    with pytest.raises(HostPolicyError, match="unknown"):
        load_host_policy(home)

    cfg.write_text('mode = "audit-only"\nmise_path = "relative/mise"\n')
    with pytest.raises(HostPolicyError, match="absolute"):
        load_host_policy(home)

    # Valid audit-only policy blocks every mutating entrypoint.
    cfg.write_text('mode = "audit-only"\nmise_path = "/usr/bin/mise"\n')
    policy = load_host_policy(home)
    assert policy.audit_only is True
    assert policy.mise_path == Path("/usr/bin/mise")

    for call in (
        lambda: restore_app(repo, home, "demo", apply=True),
        lambda: adopt_app(repo, home, "demo", apply=True),
        lambda: run_generate(repo, home, apply=True, network=False),
        lambda: run_mise_sync(repo, home, apply=True),
        lambda: run_update_host(repo, home, apply=True),
        lambda: run_upgrade_baseline(repo, home, apply=True),
        lambda: run_clean(home, apply=True),
        lambda: setup_linux_lite(repo, home, apply=True),
        lambda: snapshot_inventory(repo, home, apply=True),
    ):
        with pytest.raises(HostPolicyMutationError):
            call()
