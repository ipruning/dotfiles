"""Generator output transforms, direct-binary wrappers, and plugin safety."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.generate import (
    GenerateSpec,
    bake_starship_continuation,
    guarded_activation,
    run_generate,
    shim_aware_finder,
)


def _spec(
    name: str, tool: str, command: tuple[str, ...] = ("/bin/true",)
) -> GenerateSpec:
    return GenerateSpec(name=name, tool=tool, command=command)


def test_guarded_activation_rewrites_atuin_zoxide_mise_and_starship() -> None:
    atuin_zsh = guarded_activation(
        _spec("function.atuin", "atuin"),
        "__atuin_search_cmd() {\natuin history start\n}\n"
        "(ATUIN_SHELL=zsh atuin __internal prepare-search-index >/dev/null 2>&1 &)\n",
    )
    assert "_dotfiles_atuin()" in atuin_zsh
    assert "_dotfiles_atuin history start" in atuin_zsh
    assert "_dotfiles_atuin_prepare_search_index()" in atuin_zsh
    assert "(( ! $+functions[_dotfiles_load_zle_plugins] ))" in atuin_zsh

    atuin_bash = guarded_activation(
        _spec("function.atuin-bash", "atuin"),
        "atuin history start\n"
        "ATUIN_QUERY=$READLINE_LINE atuin search --interactive\n"
        "(ATUIN_SHELL=bash atuin __internal prepare-search-index >/dev/null 2>&1 &)\n",
    )
    assert "_dotfiles_atuin()" in atuin_bash
    assert "DOTFILES_ATUIN_USE_SHIM" in atuin_bash
    assert "_dotfiles_atuin search --interactive" in atuin_bash
    assert "if [[ -t 0 && -t 1 ]]; then" in atuin_bash

    zoxide_zsh = guarded_activation(
        _spec("function.zoxide", "zoxide"),
        "\\command zoxide query\n",
    )
    assert "_dotfiles_zoxide()" in zoxide_zsh
    assert "_dotfiles_zoxide query" in zoxide_zsh

    zoxide_bash = guarded_activation(
        _spec("function.zoxide-bash", "zoxide"),
        "\\command zoxide add\n",
    )
    assert "_dotfiles_zoxide()" in zoxide_bash
    assert "_dotfiles_zoxide add" in zoxide_bash

    mise_bash = guarded_activation(
        _spec("function.mise-bash", "mise", ("/usr/local/bin/mise",)),
        "export PATH='/tmp/bin:'\"$PATH\"\nmise() { :; }\n",
    )
    assert "export PATH='/tmp/bin:'" not in mise_bash
    assert "/usr/local/bin/mise" in mise_bash

    mise_nu = guarded_activation(
        _spec("function.mise-nu", "mise", ("/usr/local/bin/mise",)),
        "$env.PATH = (r#'/tmp/bin'# | split row ':')\nlet x = 1\n",
    )
    assert "$env.PATH =" not in mise_nu
    assert "let x = 1" in mise_nu

    starship_zsh = guarded_activation(
        _spec("function.starship", "starship"),
        'PROMPT="$(/opt/homebrew/bin/starship prompt)"\n',
    )
    assert "if [ ! -x /opt/homebrew/bin/starship ]" in starship_zsh


def test_bake_starship_continuation_both_shells(tmp_path: Path) -> None:
    fake_starship = tmp_path / "starship"
    fake_starship.write_text("#!/bin/sh\nprintf '>> '\n")
    fake_starship.chmod(0o755)

    zsh_out = bake_starship_continuation(
        _spec("function.starship", "starship"),
        f'PROMPT2="$({fake_starship} prompt --continuation)"\n',
        tmp_path,
    )
    assert "PROMPT2=$'>> '" in zsh_out
    assert "--continuation" not in zsh_out

    bash_out = bake_starship_continuation(
        _spec("function.starship-bash", "starship"),
        f'PS2="$({fake_starship} prompt --continuation)"\n',
        tmp_path,
    )
    assert "PS2=$'>> '" in bash_out


def test_generated_atuin_and_zoxide_prefer_direct_binary_in_real_zsh(
    tmp_path: Path,
) -> None:
    zsh = shutil.which("zsh")
    if not zsh:
        pytest.skip("zsh not installed")

    home = tmp_path / "home"
    shim_dir = home / ".local/share/mise/shims"
    direct_atuin = (
        home
        / ".local/share/mise/installs/cargo-https-github-com-ipruning-atuin/global/bin/atuin"
    )
    direct_zoxide = home / ".local/share/mise/installs/zoxide/global/zoxide"
    for p, tag in (
        (shim_dir / "atuin", "shim-atuin"),
        (shim_dir / "zoxide", "shim-zoxide"),
        (direct_atuin, "direct-atuin"),
        (direct_zoxide, "direct-zoxide"),
    ):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"#!/bin/sh\necho {tag}\n")
        p.chmod(0o755)

    atuin_script = guarded_activation(
        _spec("function.atuin", "atuin"),
        'print -r -- "A=$(atuin history list)"\n',
    )
    zoxide_script = guarded_activation(
        _spec("function.zoxide", "zoxide"),
        'print -r -- "Z=$(\\command zoxide query)"\n',
    )
    (tmp_path / "atuin.zsh").write_text(atuin_script)
    (tmp_path / "zoxide.zsh").write_text(zoxide_script)

    env = {
        "HOME": str(home),
        "PATH": f"{shim_dir}:/usr/bin:/bin",
        "MISE_DATA_DIR": str(home / ".local/share/mise"),
    }
    r1 = subprocess.run(
        [zsh, "-fc", f"source {tmp_path}/atuin.zsh; source {tmp_path}/zoxide.zsh"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, r1.stderr
    assert "A=direct-atuin" in r1.stdout
    assert "Z=direct-zoxide" in r1.stdout

    env_shim = {**env, "DOTFILES_ATUIN_USE_SHIM": "1", "DOTFILES_ZOXIDE_USE_SHIM": "1"}
    r2 = subprocess.run(
        [zsh, "-fc", f"source {tmp_path}/atuin.zsh; source {tmp_path}/zoxide.zsh"],
        env=env_shim,
        check=False,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, r2.stderr
    assert "A=shim-atuin" in r2.stdout
    assert "Z=shim-zoxide" in r2.stdout


def test_run_generate_rejects_symlinked_and_dirty_plugin_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    (repo / "generated/plugins").mkdir(parents=True)
    home.mkdir()

    def only_git(name: str) -> str | None:
        return shutil.which("git") if name == "git" else None

    # Symlinked plugin directory must fail without mutating target.
    outside = tmp_path / "outside_plugin"
    outside.mkdir()
    (repo / "generated/plugins/fzf-tab").symlink_to(outside)
    rc, _ = run_generate(
        repo,
        home,
        apply=True,
        network=False,
        executable_finder=only_git,
    )
    assert rc == 1

    # Dirty tracked plugin repo must also fail.
    (repo / "generated/plugins/fzf-tab").unlink()
    plugin = repo / "generated/plugins/fzf-tab"
    plugin.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=plugin, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=plugin, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=plugin, check=True)
    (plugin / "a.zsh").write_text("clean\n")
    subprocess.run(["git", "add", "a.zsh"], cwd=plugin, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=plugin, check=True)
    (plugin / "a.zsh").write_text("dirty\n")

    rc2, _ = run_generate(
        repo,
        home,
        apply=True,
        network=False,
        executable_finder=only_git,
    )
    assert rc2 == 1
    assert os.access(plugin / "a.zsh", os.R_OK)


def test_run_generate_validates_parent_symlinks_empty_output_and_stale_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    (repo / "generated").mkdir(parents=True)
    home.mkdir()

    # Symlinked generated/functions must fail before running any generator.
    outside = tmp_path / "outside_funcs"
    outside.mkdir()
    (repo / "generated/functions").symlink_to(outside)
    rc_sym, sym_msgs = run_generate(
        repo, home, apply=False, network=False, executable_finder=lambda _n: None
    )
    assert rc_sym == 1
    assert any("symlink" in m for m in sym_msgs)
    (repo / "generated/functions").unlink()

    # Empty generator output fails and preserves existing file.
    (repo / "generated/functions").mkdir(parents=True)
    existing = repo / "generated/functions/_zoxide.zsh"
    existing.write_text("# keep me\n")
    empty_zoxide = tmp_path / "zoxide"
    empty_zoxide.write_text("#!/bin/sh\nexit 0\n")
    empty_zoxide.chmod(0o755)
    rc_empty, empty_msgs = run_generate(
        repo,
        home,
        apply=True,
        network=False,
        executable_finder=lambda n: str(empty_zoxide) if n == "zoxide" else None,
    )
    assert rc_empty == 1
    assert any("empty output" in m for m in empty_msgs)
    assert existing.read_text() == "# keep me\n"

    # Absent tool removes stale managed file on apply (and previews remove).
    rc_prev, prev_msgs = run_generate(
        repo, home, apply=False, network=False, executable_finder=lambda _n: None
    )
    assert rc_prev == 0
    assert any("PLANNED remove" in m and "_zoxide.zsh" in m for m in prev_msgs)
    assert existing.exists()
    rc_rm, _ = run_generate(
        repo, home, apply=True, network=False, executable_finder=lambda _n: None
    )
    assert rc_rm == 0
    assert not existing.exists()

    # shim_aware_finder skips stale shim without active install and falls back to PATH.
    shims = home / ".local/share/mise/shims"
    shims.mkdir(parents=True)
    stale_shim = shims / "demo-tool"
    stale_shim.write_text("#!/bin/sh\nexit 1\n")
    stale_shim.chmod(0o755)
    fallback_dir = tmp_path / "sysbin"
    fallback_dir.mkdir()
    real_bin = fallback_dir / "demo-tool"
    real_bin.write_text("#!/bin/sh\nexit 0\n")
    real_bin.chmod(0o755)
    monkeypatch.setenv("MISE_DATA_DIR", str(home / ".local/share/mise"))
    monkeypatch.setenv("PATH", f"{shims}:{fallback_dir}")
    finder = shim_aware_finder(
        lambda name: str(stale_shim) if name == "demo-tool" else None,
        home=home,
    )
    assert finder("demo-tool") == str(real_bin)

    # When `mise bin-paths` fails, keep the shim instead of falsely treating the tool as absent.
    broken_mise = home / ".local/bin/mise"
    broken_mise.parent.mkdir(parents=True, exist_ok=True)
    broken_mise.write_text("#!/bin/sh\nexit 1\n")
    broken_mise.chmod(0o755)
    only_shim_finder = shim_aware_finder(
        lambda name: (
            str(stale_shim)
            if name == "demo-tool"
            else (str(broken_mise) if name == "mise" else None)
        ),
        home=home,
    )
    assert only_shim_finder("demo-tool") == str(stale_shim)


def test_run_generate_compiles_and_cleans_zsh_zwc(tmp_path: Path) -> None:
    zsh = shutil.which("zsh")
    if not zsh:
        pytest.skip("zsh not installed")

    repo = tmp_path / "repo"
    home = tmp_path / "home"
    (repo / "generated/functions").mkdir(parents=True)
    home.mkdir()

    fake_zoxide = tmp_path / "zoxide"
    fake_zoxide.write_text("#!/bin/sh\nprintf 'j() { :; }\\n'\n")
    fake_zoxide.chmod(0o755)

    def with_zoxide(name: str) -> str | None:
        if name == "zoxide":
            return str(fake_zoxide)
        if name == "zsh":
            return zsh
        return None

    rc_prev, prev_msgs = run_generate(
        repo, home, apply=False, network=False, executable_finder=with_zoxide
    )
    assert rc_prev == 0
    assert any("PLANNED zcompile" in m for m in prev_msgs)

    rc_apply, apply_msgs = run_generate(
        repo, home, apply=True, network=False, executable_finder=with_zoxide
    )
    assert rc_apply == 0, apply_msgs
    target = repo / "generated/functions/_zoxide.zsh"
    zwc = repo / "generated/functions/_zoxide.zsh.zwc"
    assert target.is_file()
    assert zwc.is_file()
    assert any("UPDATED zcompile (1 files)" in m for m in apply_msgs)

    # Second run sees up-to-date .zwc without recompiling.
    rc_again, again_msgs = run_generate(
        repo, home, apply=True, network=False, executable_finder=with_zoxide
    )
    assert rc_again == 0, again_msgs
    assert any("UNCHANGED zcompile" in m for m in again_msgs)

    # Incompatible read-only bytecode (e.g. after a Zsh upgrade) is rebuilt without leaving `.zwc.old`.
    zwc.unlink()
    zwc.write_bytes(b"stale-abi")
    zwc.chmod(0o444)
    rc_abi, abi_msgs = run_generate(
        repo, home, apply=True, network=False, executable_finder=with_zoxide
    )
    assert rc_abi == 0, abi_msgs
    assert any("UPDATED zcompile (1 files)" in m for m in abi_msgs)
    assert not (repo / "generated/functions/_zoxide.zsh.zwc.old").exists()
    assert (
        subprocess.run(
            [zsh, "-fc", f'zcompile -t -- "{zwc}"'],
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )

    # Updating generated source replaces bytecode immediately.
    fake_zoxide.write_text("#!/bin/sh\nprintf 'j() { echo v2; }\\n'\n")
    rc_upd, upd_msgs = run_generate(
        repo, home, apply=True, network=False, executable_finder=with_zoxide
    )
    assert rc_upd == 0, upd_msgs
    assert any("UPDATED zcompile (1 files)" in m for m in upd_msgs)
    out = subprocess.check_output(
        [zsh, "-fc", f"source {target}; j"], text=True
    ).strip()
    assert out == "v2"

    # Removing an absent tool cleans up its sidecar .zwc as well.
    rc_rm, rm_msgs = run_generate(
        repo,
        home,
        apply=True,
        network=False,
        executable_finder=lambda n: zsh if n == "zsh" else None,
    )
    assert rc_rm == 0, rm_msgs
    assert not target.exists()
    assert not zwc.exists()

    # Mismatched /etc/zshrc removes any stale macOS mirror stamp on Darwin.
    stamp = repo / "generated/macos-etc-zshrc.stamp"
    stamp.write_text("1:2:3:4\n")
    fake_etc = tmp_path / "etc_zshrc"
    fake_etc.write_text("# modified macOS /etc/zshrc\n")
    rc_st, st_msgs = run_generate(
        repo,
        home,
        apply=True,
        network=False,
        executable_finder=lambda _n: None,
        system_name="Darwin",
        etc_zshrc=fake_etc,
    )
    assert rc_st == 0, st_msgs
    assert not stamp.exists()
    assert any("REMOVED zsh.global_zshrc_stamp" in m for m in st_msgs)
