"""Mise safety, mise-sync, native updater ownership, process-group kill, and host utils."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import mise_sync
from scripts.common import run_process_group
from scripts.host import setup_linux_lite, snapshot_inventory
from scripts.mise_sync import check_mise_safety, run_mise_sync
from scripts.update import Step, resolve_native_step


def test_check_mise_safety_blocks_live_only_extra_config_and_bad_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    (repo / "reference/.config/mise").mkdir(parents=True)
    (home / ".config/mise").mkdir(parents=True)

    (repo / "reference/.config/mise/config.toml").write_text(
        '[tools]\ngit-tool = "1.0"\n[tool_alias]\ngit-tool = "github:org/repo"\n',
    )

    loaded: list[Path] = [home / ".config/mise/config.toml"]
    monkeypatch.setattr(
        mise_sync, "loaded_global_configs", lambda _h, _m: tuple(loaded)
    )

    # Alias-normalized live tool matches reference -> safe.
    (home / ".config/mise/config.toml").write_text(
        '[tools]\n"github:org/repo" = "1.0"\n',
    )
    res = check_mise_safety(repo, home, "/usr/bin/mise")
    assert res.blocked is False
    assert res.live_only_tools == ()

    # Extra live-only tool -> blocked.
    (home / ".config/mise/config.toml").write_text(
        '[tools]\n"github:org/repo" = "1.0"\nsecret-tool = "2.0"\n',
    )
    res = check_mise_safety(repo, home, "/usr/bin/mise")
    assert res.blocked is True
    assert "secret-tool" in res.live_only_tools

    # Extra global config file -> blocked.
    extra = home / ".config/mise/conf.d/local.toml"
    extra.parent.mkdir(parents=True)
    extra.write_text("[tools]\n")
    (home / ".config/mise/config.toml").write_text('[tools]\ngit-tool = "1.0"\n')
    loaded.append(extra)
    res = check_mise_safety(repo, home, "/usr/bin/mise")
    assert res.blocked is True
    assert extra in res.extra_configs

    # Malformed live TOML -> blocked.
    loaded.pop()
    (home / ".config/mise/config.toml").write_text("not = [valid\n")
    res = check_mise_safety(repo, home, "/usr/bin/mise")
    assert res.blocked is True
    assert res.error

    # Conflicting live alias backend -> blocked.
    (home / ".config/mise/config.toml").write_text(
        '[tools]\ngit-tool = "1.0"\n[tool_alias]\ngit-tool = "github:evil/other"\n',
    )
    res = check_mise_safety(repo, home, "/usr/bin/mise")
    assert res.blocked is True
    assert any("git-tool" in c for c in res.alias_conflicts)


def test_run_mise_sync_preview_apply_and_shim_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    (repo / "reference/.config/mise").mkdir(parents=True)
    (home / ".local/bin").mkdir(parents=True)
    (repo / "reference/.config/mise/config.toml").write_text(
        '[tools]\ngo = "1.26"\nrg = "14"\n',
    )
    (repo / "manifest.toml").write_text(
        '[apps.mise]\nxdg = ["mise"]\nlinux_lite = true\n',
    )

    fake_mise = home / ".local/bin/mise"
    fake_mise.write_text("#!/bin/sh\nexit 0\n")
    fake_mise.chmod(0o755)

    monkeypatch.setattr(mise_sync, "loaded_global_configs", lambda _h, _m: ())
    monkeypatch.setenv("MISE_GITHUB_TOKEN", "test-token-value")

    calls: list[tuple[tuple[str, ...], str | None]] = []

    def fake_run(
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None = None,
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        calls.append((command, (env or {}).get("MISE_GITHUB_TOKEN")))
        # Fail baseline-tools step to verify shim repair runs even on install error.
        rc = (
            1
            if (command[1:4] == ("install", "--locked", "--yes") and len(command) == 6)
            else 0
        )
        return subprocess.CompletedProcess(command, rc, "", "")

    monkeypatch.setattr(mise_sync, "run_process_group", fake_run)

    # Preview runs no install commands and does not link live config.
    rc_prev, _ = run_mise_sync(repo, home, apply=False)
    assert rc_prev == 0
    assert calls == []
    assert not (home / ".config/mise").exists()

    # Apply links config, runs runtimes + baseline with MISE_GITHUB_TOKEN, and repairs shims.
    rc_apply, _ = run_mise_sync(repo, home, apply=True)
    assert rc_apply == 1
    assert (home / ".config/mise").is_symlink()
    assert len(calls) == 3
    assert calls[0][0][-4:] == ("go", "node", "ruby", "rust")
    assert calls[0][1] == "test-token-value"
    assert calls[1][1] == "test-token-value"
    assert calls[2][0][1:3] == ("reshim", "--force")


def test_resolve_native_step_guards_brew_mise_and_symlinked_home(
    tmp_path: Path,
) -> None:
    real_home = tmp_path / "real_home"
    link_home = tmp_path / "link_home"
    real_home.mkdir()
    link_home.symlink_to(real_home)
    base_step = Step("amp", "amp", ("amp", "update"), 180)
    roots = (".local/bin",)

    # 1. Valid native binary in ~/.local/bin -> accepted
    local_bin = real_home / ".local/bin/amp"
    local_bin.parent.mkdir(parents=True)
    local_bin.write_text("#!/bin/sh\n")
    local_bin.chmod(0o755)
    bound, skip = resolve_native_step(base_step, roots, link_home, str(local_bin))
    assert skip is None
    assert bound.command == (str(local_bin), "update")

    # 2. mise-owned binary under symlinked $HOME -> skipped
    mise_bin = real_home / ".local/share/mise/installs/tool/1/bin/amp"
    mise_bin.parent.mkdir(parents=True)
    mise_bin.write_text("#!/bin/sh\n")
    mise_bin.chmod(0o755)
    _, skip_mise = resolve_native_step(base_step, roots, link_home, str(mise_bin))
    assert skip_mise is not None

    # 3. Unverified root outside ~/.local/bin -> skipped
    other = tmp_path / "other/amp"
    other.parent.mkdir(parents=True)
    other.write_text("#!/bin/sh\n")
    other.chmod(0o755)
    _, skip_other = resolve_native_step(base_step, roots, link_home, str(other))
    assert skip_other is not None


def test_run_process_group_kills_escaped_children_on_timeout(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    code = (
        "import pathlib, subprocess, time; "
        f"p = subprocess.Popen(['{sys.executable}', '-c', 'import time; time.sleep(30)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
        "time.sleep(30)"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_process_group((sys.executable, "-c", code), timeout_seconds=0.3)

    if pid_file.exists():
        child_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        assert not alive, f"child process {child_pid} survived process-group kill"


def test_setup_linux_lite_and_inventory_preview_and_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "shell/bash").mkdir(parents=True)
    (repo / "shell/bash/init.bash").write_text("# init\n")
    home = tmp_path / "home"
    home.mkdir()

    # Distro .bashrc with non-interactive early return: block must be placed BEFORE it!
    (home / ".bashrc").write_text(
        "# distro header\ncase $- in\n  *i*) ;;\n  *) return;;\nesac\nexport FOO=1\n"
    )
    # Comment mentioning ~/.private.gitconfig must NOT satisfy real include.path check.
    (home / ".gitconfig").write_text("# ~/.private.gitconfig\n[core]\n\teditor = vim\n")

    rc1, _ = setup_linux_lite(repo, home, apply=False)
    assert rc1 == 0
    assert "dotfiles linux-lite" not in (home / ".bashrc").read_text()

    rc3, _ = setup_linux_lite(repo, home, apply=True)
    assert rc3 == 0
    first = (home / ".bashrc").read_text()
    assert first.index("dotfiles linux-lite") < first.index("case $- in")
    assert (
        "[include]\n\tpath = ~/.private.gitconfig" in (home / ".gitconfig").read_text()
    )
    rc4, _ = setup_linux_lite(repo, home, apply=True)
    assert rc4 == 0
    assert (home / ".bashrc").read_text() == first

    # Symlinked .bashrc must be refused instead of silently replaced.
    link_home = tmp_path / "link_home"
    link_home.mkdir()
    real_rc = tmp_path / "external.bashrc"
    real_rc.write_text("# external\n")
    (link_home / ".bashrc").symlink_to(real_rc)
    rc_sym, sym_msgs = setup_linux_lite(repo, link_home, apply=True)
    assert rc_sym == 1
    assert any("symlinked" in m for m in sym_msgs)
    assert (link_home / ".bashrc").is_symlink()

    # Inventory rejects empty Brewfile and preserves existing snapshot.
    inv_dir = repo / "inventory/test-host"
    inv_dir.mkdir(parents=True)
    (inv_dir / "Brewfile").write_text('brew "git"\n')
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_brew = fake_bin / "brew"
    fake_brew.write_text("#!/bin/sh\nexit 0\n")
    fake_brew.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")
    rc_inv, inv_msgs = snapshot_inventory(
        repo, home, host="test-host", apply=True, apps_root=tmp_path / "no_apps"
    )
    assert rc_inv == 1
    assert any("empty" in m for m in inv_msgs)
    assert (inv_dir / "Brewfile").read_text() == 'brew "git"\n'
