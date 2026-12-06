"""Generator output transforms, direct-binary wrappers, and plugin safety."""

from __future__ import annotations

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
)


def _spec(
    name: str, tool: str, command: tuple[str, ...] = ("/bin/true",)
) -> GenerateSpec:
    return GenerateSpec(name=name, tool=tool, command=command)


def test_guarded_activation_rewrites_atuin_zoxide_mise_and_starship() -> None:
    atuin_zsh = guarded_activation(
        _spec("function.atuin", "atuin"),
        "__atuin_search_cmd() {\natuin history start\n}\n",
    )
    assert "_dotfiles_atuin()" in atuin_zsh
    assert "_dotfiles_atuin history start" in atuin_zsh

    atuin_bash = guarded_activation(
        _spec("function.atuin-bash", "atuin"),
        "atuin history start\nATUIN_QUERY=$READLINE_LINE atuin search --interactive\n",
    )
    assert "_dotfiles_atuin()" in atuin_bash
    assert "DOTFILES_ATUIN_USE_SHIM" in atuin_bash
    assert "_dotfiles_atuin search --interactive" in atuin_bash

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
