"""Manifest sync (diff, restore, adopt) and HostPolicy safety invariants."""

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.check import MACOS_ETC_ZSHRC_SHA256, check_macos_global_zshrc, run_check
from scripts.common import (
    REPO_ROOT,
    HostPolicyError,
    HostPolicyMutationError,
    format_stat_stamp,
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
        "workspace-mise",
        "yazi",
        "zsh",
    }
    assert set(mappings) == expected_apps
    assert "zed" not in mappings
    linux_lite = {name for name, m in mappings.items() if m.linux_lite}
    assert linux_lite == {
        "amp",
        "antigravity",
        "atuin",
        "btop",
        "git",
        "herdr",
        "mise",
        "rex",
        "workspace-mise",
    }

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

    # Regular hardlink to reference must NOT be treated as converged under require_links.
    hard_home = tmp_path / "hard_home"
    (hard_home / ".config/demo").mkdir(parents=True)
    os.link(repo / "reference/.demo", hard_home / ".demo")
    (hard_home / ".config/demo/app.conf").symlink_to(
        repo / "reference/.config/demo/app.conf"
    )
    hard_drifts = inspect_drift(repo, hard_home, app="demo", require_links=True)
    assert [(d.live.name, d.kind) for d in hard_drifts] == [(".demo", "modified")]
    rc_hard, _ = restore_app(repo, hard_home, "demo", apply=True)
    assert rc_hard == 0
    assert (hard_home / ".demo").is_symlink()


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

    # Deleting a top-level manifest entry in live must be refused by adopt (keep manifest valid).
    subprocess.run(["git", "commit", "-q", "-am", "adopted"], cwd=repo, check=True)
    (home / ".demo").unlink()
    rc_top_rm, top_rm_msgs = adopt_app(repo, home, "demo", apply=True)
    assert rc_top_rm == 1
    assert any("top-level manifest.toml entry" in m for m in top_rm_msgs)
    assert (repo / "reference/.demo").is_file()

    # Deleting a nested file inside a directory mapping IS adopted cleanly.
    dir_repo = tmp_path / "dir_repo"
    (dir_repo / "reference/.config/bundle").mkdir(parents=True)
    (dir_repo / "reference/.config/bundle/keep.txt").write_text("keep\n")
    (dir_repo / "reference/.config/bundle/drop.txt").write_text("drop\n")
    (dir_repo / "manifest.toml").write_text('[apps.bundle]\nxdg = ["bundle"]\n')
    subprocess.run(["git", "init", "-q"], cwd=dir_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=dir_repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=dir_repo, check=True)
    subprocess.run(["git", "add", "."], cwd=dir_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=dir_repo, check=True)
    dir_home = tmp_path / "dir_home"
    (dir_home / ".config/bundle").mkdir(parents=True)
    (dir_home / ".config/bundle/keep.txt").write_text("keep\n")
    rc_nested_rm, _ = adopt_app(dir_repo, dir_home, "bundle", apply=True)
    assert rc_nested_rm == 0
    assert not (dir_repo / "reference/.config/bundle/drop.txt").exists()

    # Non-Git repo must be refused fail-closed by adopt.
    nongit = _make_mini_repo(tmp_path / "nongit_wrap")
    ng_home = tmp_path / "ng_home"
    (ng_home / ".config/demo").mkdir(parents=True)
    (ng_home / ".demo").write_text("changed\n")
    (ng_home / ".config/demo/app.conf").symlink_to(
        nongit / "reference/.config/demo/app.conf"
    )
    rc_ng, ng_msgs = adopt_app(nongit, ng_home, "demo", apply=True)
    assert rc_ng == 1
    assert any("Git worktree" in m for m in ng_msgs)

    # Symlinked live path or live parent escaping $HOME must be refused (including only-reference).
    outside = tmp_path / "outside_live"
    outside.mkdir()
    esc_home = tmp_path / "esc_home"
    (esc_home / ".config").mkdir(parents=True)
    (esc_home / ".config/bundle").symlink_to(outside)
    subprocess.run(["git", "commit", "-q", "-am", "rm"], cwd=dir_repo, check=True)
    rc_esc, esc_msgs = adopt_app(dir_repo, esc_home, "bundle", apply=True)
    assert rc_esc == 1
    assert any("outside" in m for m in esc_msgs)

    esc_parent_home = tmp_path / "esc_parent_home"
    esc_parent_home.mkdir()
    (esc_parent_home / ".config").symlink_to(outside)
    rc_ep, ep_msgs = adopt_app(dir_repo, esc_parent_home, "bundle", apply=True)
    assert rc_ep == 1
    assert any("outside" in m for m in ep_msgs)
    assert (dir_repo / "reference/.config/bundle/keep.txt").is_file()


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

    (home / ".config/rex").mkdir(parents=True)
    (home / ".config/rex/init.lua").write_text("-- dummy\n")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name, body in (
        (
            "mise",
            '#!/bin/sh\nif [ "$1" = "audit" ]; then\n  printf \'%s\\n\' \'{"vulnerabilities":[{"tool":"gitleaks","version":"8.30.1","id":"CVE-2026-99999","severity":"medium","fixed":[],"summary":"demo advisory"}]}\'\n  exit 1\nfi\nexit 1\n',
        ),
        (
            "uv",
            '#!/bin/sh\nif [ "$1" = "audit" ]; then\n  printf \'%s\\n\' \'{"vulnerabilities":[{"name":"demo-pkg","version":"1.0.0","id":"GHSA-demo"}],"adverse_statuses":[]}\'\n  exit 1\nfi\nexit 0\n',
        ),
        (
            "rex",
            '#!/bin/sh\nprintf \'%s\\n\' \'{"settings_incomplete":true,"diagnostics":[{"severity":"warning","source":"init.lua:1","message":"bad flag"}],"resume_rules_omitted":[{"name":"copilot","reason":"removed"},{"name":"claude","reason":"mistake"}]}\'\nexit 0\n',
        ),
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
    assert (
        "WARN mise.audit: gitleaks@8.30.1 CVE-2026-99999 (medium, fixed=none): demo advisory"
        in joined
    )
    assert "WARN uv.audit: demo-pkg@1.0.0 GHSA-demo" in joined
    assert "ERROR rex.config: init.lua stopped before completing" in joined
    assert "WARN rex.config: init.lua:1: bad flag" in joined
    assert "WARN rex.config: resume rule 'claude' omitted (mistake)" in joined
    assert "copilot" not in joined


def test_check_macos_global_zshrc_and_generated_zwc(tmp_path: Path) -> None:
    # Missing /etc/zshrc emits a non-fatal warning.
    missing = check_macos_global_zshrc(tmp_path / "missing_zshrc")
    assert len(missing) == 1
    assert missing[0][0] == "WARN" and "missing" in missing[0][1]

    # Modified /etc/zshrc reports truncated hash without leaking file content.
    altered = tmp_path / "zshrc"
    altered.write_text("SECRET_CONTENT_DO_NOT_ECHO\n")
    drifted = check_macos_global_zshrc(altered)
    assert len(drifted) == 1
    assert drifted[0][0] == "WARN"
    assert MACOS_ETC_ZSHRC_SHA256[:12] in drifted[0][1]
    assert "SECRET_CONTENT_DO_NOT_ECHO" not in drifted[0][1]

    # Matching hash returns no warnings; missing/stale stamp emits a warning.
    sample_digest = hashlib.sha256(altered.read_bytes()).hexdigest()
    assert check_macos_global_zshrc(altered, expected_sha256=sample_digest) == []
    stamp = tmp_path / "macos-etc-zshrc.stamp"
    missing_stamp = check_macos_global_zshrc(
        altered, expected_sha256=sample_digest, stamp_path=stamp
    )
    assert len(missing_stamp) == 1 and "stamp" in missing_stamp[0][1]
    st = altered.stat()
    stamp.write_text(format_stat_stamp(st))
    assert (
        check_macos_global_zshrc(
            altered, expected_sha256=sample_digest, stamp_path=stamp
        )
        == []
    )
    # Changing ctime invalidates the stamp even if size and mtime match.
    stamp.write_text(
        f"{st.st_dev}:{st.st_ino}:{st.st_size}:{int(st.st_mtime)}:{int(st.st_ctime) + 1}\n"
    )
    stale_ctime = check_macos_global_zshrc(
        altered, expected_sha256=sample_digest, stamp_path=stamp
    )
    assert len(stale_ctime) == 1 and "stamp" in stale_ctime[0][1]

    # Stale, missing, or ABI-incompatible .zwc sidecar warns when zsh is present.
    repo = _make_mini_repo(tmp_path / "zwc_repo")
    home = tmp_path / "zwc_home"
    (home / ".local/bin").mkdir(parents=True)
    fake_mise = home / ".local/bin/mise"
    fake_mise.write_text("#!/bin/sh\nexit 0\n")
    fake_mise.chmod(0o755)
    gen_dir = repo / "generated/functions"
    gen_dir.mkdir(parents=True)
    src = gen_dir / "_demo.zsh"
    src.write_text(":\n")
    real_zsh = shutil.which("zsh")

    def finder(tool: str) -> str | None:
        if tool == "zsh":
            return real_zsh or "/usr/bin/true"
        return "/usr/bin/true" if tool in {"git", "mise", "uv", "python"} else None

    rc, issues = run_check(repo, home, system_name="Linux", executable_finder=finder)
    assert rc == 0
    assert any(
        lvl == "WARN" and "generated.zwc" in msg and "_demo.zsh" in msg
        for lvl, msg in issues
    )

    zwc = gen_dir / "_demo.zsh.zwc"
    if real_zsh:
        # Incompatible / corrupt bytecode fails `zcompile -t` even when newer.
        zwc.write_bytes(b"not-valid-zwc")
        _, issues_bad = run_check(
            repo, home, system_name="Linux", executable_finder=finder
        )
        assert any(
            lvl == "WARN" and "generated.zwc" in msg and "_demo.zsh" in msg
            for lvl, msg in issues_bad
        )
        subprocess.run([real_zsh, "-fc", f'zcompile -- "{src}"'], check=True)
    else:
        zwc.write_bytes(b"fake")
    _, issues_fresh = run_check(
        repo, home, system_name="Linux", executable_finder=finder
    )
    assert not any("generated.zwc" in msg for _, msg in issues_fresh)

    # Older .zwc triggers stale warning.
    old_ns = src.stat().st_mtime_ns - 5_000_000_000
    os.utime(zwc, ns=(old_ns, old_ns))
    _, issues_stale = run_check(
        repo, home, system_name="Linux", executable_finder=finder
    )
    assert any(
        lvl == "WARN" and "generated.zwc" in msg and "_demo.zsh" in msg
        for lvl, msg in issues_stale
    )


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
