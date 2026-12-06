"""Manifest sync (diff, restore, adopt) and HostPolicy safety invariants."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.check import run_check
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
from scripts.sync import (
    ManifestError,
    adopt_app,
    inspect_drift,
    load_manifest,
    restore_app,
)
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


def test_manifest_loads_all_apps_and_linux_lite(tmp_path: Path) -> None:
    mappings = load_manifest(REPO_ROOT)
    expected_apps = {
        "aerospace",
        "amp",
        "antigravity",
        "atuin",
        "bat",
        "btop",
        "cursor",
        "duckdb",
        "gh",
        "ghostty",
        "ghui",
        "git",
        "herdr",
        "hushlogin",
        "ignore",
        "karabiner-elements",
        "lazygit",
        "linearmouse",
        "mise",
        "nushell",
        "rex",
        "skillshare",
        "starship",
        "tmux",
        "try-rs",
        "tv",
        "vim",
        "visual-studio-code",
        "yazi",
        "zsh",
    }
    assert set(mappings) == expected_apps
    assert "zed" not in mappings
    linux_lite = {name for name, m in mappings.items() if m.linux_lite}
    assert linux_lite == {"amp", "atuin", "btop", "git", "herdr", "mise", "rex"}

    # Reject dot paths (Path('.').parts == ()) in both home and xdg.
    for key in ("home", "xdg"):
        bad_repo = tmp_path / f"bad_{key}"
        bad_repo.mkdir()
        (bad_repo / "manifest.toml").write_text(f'[apps.x]\n{key} = ["."]\n')
        with pytest.raises(ManifestError, match="non-empty relative"):
            load_manifest(bad_repo)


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

    # Legacy parent-directory symlink (~/.config/demo -> reference/.config/demo)
    # must be recognized as already converged and never move reference files!
    legacy_home = tmp_path / "legacy_home"
    (legacy_home / ".config").mkdir(parents=True)
    (legacy_home / ".demo").symlink_to(repo / "reference/.demo")
    (legacy_home / ".config/demo").symlink_to(repo / "reference/.config/demo")
    assert inspect_drift(repo, legacy_home, app="demo", require_links=True) == []
    rc_leg, leg_msgs = restore_app(repo, legacy_home, "demo", apply=True)
    assert rc_leg == 0
    assert any("already converged" in m for m in leg_msgs)
    assert (repo / "reference/.config/demo/app.conf").read_text() == "ref-xdg\n"
    assert not (repo / "reference/.config/demo/app.conf").is_symlink()


def test_restore_rolls_back_backup_when_symlink_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_mini_repo(tmp_path)
    home = tmp_path / "home"
    (home / ".config/demo").mkdir(parents=True)
    (home / ".demo").write_text("precious-live\n")
    (home / ".config/demo/app.conf").symlink_to(
        repo / "reference/.config/demo/app.conf"
    )

    real_symlink_to = Path.symlink_to

    def fail_on_demo(
        self: Path, target: str | Path, target_is_directory: bool = False
    ) -> None:
        if self == home / ".demo":
            raise OSError("simulated symlink failure")
        real_symlink_to(self, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", fail_on_demo)
    rc, msgs = restore_app(repo, home, "demo", apply=True)
    assert rc == 1
    assert any("restored original live path" in m for m in msgs)
    assert (home / ".demo").is_file()
    assert (home / ".demo").read_text() == "precious-live\n"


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

    # Dirty second target (or ignored file) must abort the whole batch before ANY write!
    (repo / ".gitignore").write_text("*.ignored\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "ignore"], cwd=repo, check=True)
    (home / ".config/demo/app.conf").unlink()
    (home / ".config/demo/app.conf").write_text("second-edit\n")
    (repo / "reference/.config/demo/app.conf").write_text("dirty-second\n")
    rc_dirty, dirty_msgs = adopt_app(repo, home, "demo", apply=True)
    assert rc_dirty == 1
    assert any("uncommitted" in m for m in dirty_msgs)
    assert (repo / "reference/.demo").read_text() == "ref-home\n"

    # Clean reference targets -> adopt copies live into reference/, then removes deleted live!
    subprocess.run(
        ["git", "checkout", "--", "reference/.config/demo/app.conf"],
        cwd=repo,
        check=True,
    )
    rc_ok, _ = adopt_app(repo, home, "demo", apply=True)
    assert rc_ok == 0
    assert (repo / "reference/.demo").read_text() == "adopted-value\n"
    assert (repo / "reference/.config/demo/app.conf").read_text() == "second-edit\n"

    # Commit adopted changes, delete live .demo, verify adopt removes reference/.demo.
    subprocess.run(["git", "commit", "-q", "-am", "adopted"], cwd=repo, check=True)
    (home / ".demo").unlink()
    rc_prev_rm, rm_prev_msgs = adopt_app(repo, home, "demo", apply=False)
    assert rc_prev_rm == 0
    assert any("PLANNED remove" in m for m in rm_prev_msgs)
    rc_rm, _ = adopt_app(repo, home, "demo", apply=True)
    assert rc_rm == 0
    assert not (repo / "reference/.demo").exists()

    # Symlinked live parent escaping $HOME must be refused before reading.
    outside = tmp_path / "outside_live"
    outside.mkdir()
    (outside / "app.conf").write_text("secret-outside\n")
    esc_home = tmp_path / "esc_home"
    (esc_home / ".config").mkdir(parents=True)
    (esc_home / ".config/demo").symlink_to(outside)
    subprocess.run(["git", "commit", "-q", "-am", "rm"], cwd=repo, check=True)
    rc_esc, esc_msgs = adopt_app(repo, esc_home, "demo", apply=True)
    assert rc_esc == 1
    assert any("outside" in m for m in esc_msgs)
    assert (repo / "reference/.config/demo/app.conf").read_text() == "second-edit\n"


def test_check_catches_nested_dangling_links_git_perms_and_doctor_failures(
    tmp_path: Path,
) -> None:
    repo = _make_mini_repo(tmp_path)
    home = tmp_path / "home"
    (home / ".config/zed").mkdir(parents=True)
    (home / ".config/zed/settings.json").symlink_to(
        repo / "reference/.config/zed/settings.json"
    )
    private = home / ".private.gitconfig"
    private.write_text("[user]\n\tname = Test\n\temail = t@e.com\n")
    private.chmod(0o664)
    (home / ".gitconfig").write_text("[core]\n\teditor = vim\n")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name, body in (
        ("mise", "#!/bin/sh\nexit 1\n"),
        (
            "macos-session-health",
            '#!/bin/sh\necho \'[{"loaded": true, "last_snapshot_status": "error", "last_delivery_error": "timeout"}]\'\n',
        ),
    ):
        exe = fake_bin / name
        exe.write_text(body)
        exe.chmod(0o755)
    (home / ".local/bin").mkdir(parents=True)
    (home / ".local/bin/mise").symlink_to(fake_bin / "mise")

    def finder(tool: str) -> str | None:
        if (fake_bin / tool).exists():
            return str(fake_bin / tool)
        if tool in {"git", "uv", "python"}:
            return "/usr/bin/true"
        return None

    rc, issues = run_check(
        repo,
        home,
        include_doctor=True,
        system_name="Darwin",
        executable_finder=finder,
    )
    joined = "\n".join(f"{lvl} {msg}" for lvl, msg in issues)
    assert rc == 1
    assert "dangling_link" in joined and "zed/settings.json" in joined
    assert "group/world-writable" in joined
    assert "does not include ~/.private.gitconfig" in joined
    assert "optional.starship" in joined
    assert "last snapshot status=error" in joined
    assert "last notification delivery error" in joined
    assert "ERROR mise.doctor" in joined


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
