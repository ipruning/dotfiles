"""Real Zsh, Bash, Starship env cache, lazy compinit, openv, and Television tests."""

import os
import pty
import re
import select
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from scripts.common import MACOS_ETC_ZSHRC_STAMP, REPO_ROOT, format_stat_stamp
from scripts.generate import GenerateSpec, guarded_activation


def _run_pty_zsh(env: dict[str, str], command: str, timeout: float = 8.0) -> str:
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        ["zsh", "-i"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        close_fds=True,
    )
    os.close(slave)
    buf = bytearray()
    sent = False
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            r, _, _ = select.select([master], [], [], 0.15)
            if r:
                try:
                    chunk = os.read(master, 4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                except OSError:
                    break
            elif not sent and len(buf) > 0:
                os.write(master, f"{command}; exit\n".encode())
                sent = True
            if proc.poll() is not None and not r:
                break
        if not sent:
            os.write(master, f"{command}; exit\n".encode())
        proc.wait(timeout=3)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        os.close(master)
    return buf.decode(errors="replace")


def test_zsh_startup_and_lazy_compinit_in_real_pty(tmp_path: Path) -> None:
    if not shutil.which("zsh"):
        pytest.skip("zsh not installed")

    # Build an isolated DOTFILES_ROOT with a deterministic compdef caller and a
    # private file so the test works in clean CI checkouts without generated/.
    fake_root = tmp_path / "dotfiles"
    shutil.copytree(REPO_ROOT / "shell", fake_root / "shell")
    (fake_root / "shell/zsh/env.private.zsh").write_text(
        'export DOTFILES_TEST_SECRET="TOP_SECRET_VALUE_999"\n'
        "_demo_comp() { :; }\n"
        "compdef _demo_comp demo-cmd\n"
    )
    trace_file = tmp_path / "trace.log"

    home = tmp_path / "home"
    home.mkdir()
    (home / ".zshenv").symlink_to(REPO_ROOT / "reference/.zshenv")
    (home / ".zshrc").symlink_to(REPO_ROOT / "reference/.zshrc")

    env = {
        "HOME": str(home),
        "ZDOTDIR": str(home),
        "DOTFILES_ROOT": str(fake_root),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "TERM": "xterm-256color",
    }

    # Non-interactive zsh -i -c with ZSH_TRACE_STARTUP=1 must NOT leak env.private.zsh secrets.
    r = subprocess.run(
        ["zsh", "-i", "-c", "print -r -- READY=$DOTFILES_TEST_SECRET"],
        env={**env, "ZSH_TRACE_STARTUP": "1", "ZSH_TRACE_FILE": str(trace_file)},
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert r.returncode == 0, r.stderr
    assert "READY=TOP_SECRET_VALUE_999" in r.stdout
    assert "TOP_SECRET_VALUE_999" not in trace_file.read_text(errors="replace")

    # Interactive PTY triggers zle-line-init -> lazy compinit runs, removes stub,
    # and replays queued `compdef _demo_comp demo-cmd` with exact argument boundaries!
    out = _run_pty_zsh(
        {**env, "PWD": str(REPO_ROOT)},
        'print -r -- "STUB=$+functions[_dotfiles_init_compinit] Q=$+_dotfiles_compdef_queue COMP=${_comps[demo-cmd]:-NONE} W=$(bindkey ^W)"',
    )
    assert "STUB=0 Q=0" in out, out
    assert "COMP=_demo_comp" in out, out
    assert "backward-kill-word" in out, out


def test_zsh_atuin_prepare_search_index_deferred_to_tty(tmp_path: Path) -> None:
    if not shutil.which("zsh"):
        pytest.skip("zsh not installed")

    fake_root = tmp_path / "dotfiles"
    shutil.copytree(REPO_ROOT / "shell", fake_root / "shell")
    (fake_root / "generated/functions").mkdir(parents=True)
    marker = tmp_path / "index_warmed"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_atuin = fake_bin / "atuin"
    fake_atuin.write_text(
        f'#!/bin/sh\n[ "$1" = "__internal" ] && [ "$2" = "prepare-search-index" ] && echo warmed > {shlex.quote(str(marker))}\n'
    )
    fake_atuin.chmod(0o755)

    stub_atuin = guarded_activation(
        GenerateSpec("function.atuin", "atuin", (str(fake_atuin),)),
        "__atuin_search_cmd() {\natuin history start\n}\n"
        "(ATUIN_SHELL=zsh atuin __internal prepare-search-index >/dev/null 2>&1 &)\n",
    )
    (fake_root / "generated/functions/_atuin.zsh").write_text(stub_atuin)

    home = tmp_path / "home"
    home.mkdir()
    (home / ".zshenv").symlink_to(REPO_ROOT / "reference/.zshenv")
    (home / ".zshrc").symlink_to(REPO_ROOT / "reference/.zshrc")
    env = {
        "HOME": str(home),
        "ZDOTDIR": str(home),
        "DOTFILES_ROOT": str(fake_root),
        "DOTFILES_ATUIN_USE_SHIM": "1",
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "TERM": "xterm-256color",
    }

    # Non-TTY `zsh -i -c` must not spawn prepare-search-index.
    r = subprocess.run(
        ["zsh", "-i", "-c", "exit"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert r.returncode == 0, r.stderr
    time.sleep(0.1)
    assert not marker.exists()

    # Interactive PTY runs prepare-search-index inside zle-line-init and cleans up helper.
    out = _run_pty_zsh(
        env,
        'print -r -- "HELPER=$+functions[_dotfiles_atuin_prepare_search_index]"',
    )
    assert "HELPER=0" in out, out
    deadline = time.monotonic() + 2.0
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.read_text().strip() == "warmed"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS /etc/zshrc mirror")
def test_macos_pure_zsh_global_zshrc_mirror(tmp_path: Path) -> None:
    fake_root = tmp_path / "dotfiles"
    shutil.copytree(REPO_ROOT / "shell", fake_root / "shell")
    (fake_root / "generated").mkdir()
    etc_st = Path("/etc/zshrc").stat()
    stamp = fake_root / "generated" / MACOS_ETC_ZSHRC_STAMP
    stamp.write_text(format_stat_stamp(etc_st))
    home = tmp_path / "home"
    home.mkdir()
    for name in (".zshenv", ".zprofile", ".zshrc"):
        (home / name).symlink_to(REPO_ROOT / "reference" / name)

    # Probe whether native `/etc/zshrc` ran its unprefixed `locale LC_CTYPE` fork.
    locale_marker = tmp_path / "native_locale_called"
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_locale = fake_bin / "locale"
    fake_locale.write_text(
        f'#!/bin/sh\necho called > {shlex.quote(str(locale_marker))}\nexec /usr/bin/locale "$@"\n'
    )
    fake_locale.chmod(0o755)

    base_env = {
        "HOME": str(home),
        "ZDOTDIR": str(home),
        "DOTFILES_ROOT": str(fake_root),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "TERM": "xterm-256color",
    }
    probe = (
        'print -r -- "GRCS=$([[ -o global_rcs ]] && echo 1 || echo 0) '
        "MARK=$+_dotfiles_skipped_global_zshrc "
        "FN=$+functions[_dotfiles_should_skip_global_zshrc] "
        "COMB=$([[ -o combining_chars ]] && echo 1 || echo 0) "
        "HIST=${HISTFILE}:${HISTSIZE}:${SAVEHIST} "
        "LOG=${+dis_builtins[log]} "
        'KEYDEL=${+key[Delete]}"'
    )

    # Non-login interactive UTF-8 shell mirrors /etc/zshrc without running `locale`.
    r_utf8 = subprocess.run(
        ["/bin/zsh", "-i", "-c", probe],
        env={**base_env, "LANG": "en_US.UTF-8"},
        check=True,
        capture_output=True,
        text=True,
    )
    assert (
        f"GRCS=1 MARK=0 FN=0 COMB=1 HIST={home}/.zsh_history:2000:1000 LOG=1 KEYDEL=1"
        in r_utf8.stdout
    ), r_utf8.stdout
    assert not locale_marker.exists()

    # Locale edge cases must match `/usr/bin/locale LC_CTYPE` exactly.
    for extra_env in (
        {"LANG": "C"},
        {"LANG": "UTF-8"},
        {"LC_ALL": "UTF-8"},
        {"LC_CTYPE": "UTF-8"},
        {"LANG": "en_US.UTF-8", "LC_CTYPE": "UTF-8"},
        {"LANG": "bogus.UTF-8", "LC_CTYPE": "en_US.UTF-8"},
        {"LANG": "en_US.UTF-8", "LC_TIME": "bogus"},
    ):
        expected_comb = (
            "1"
            if subprocess.check_output(
                ["/usr/bin/locale", "LC_CTYPE"],
                env={"PATH": "/usr/bin:/bin", **extra_env},
                text=True,
            ).strip()
            == "UTF-8"
            else "0"
        )
        r_loc = subprocess.run(
            ["/bin/zsh", "-i", "-c", probe],
            env={**base_env, **extra_env},
            check=True,
            capture_output=True,
            text=True,
        )
        assert f"GRCS=1 MARK=0 FN=0 COMB={expected_comb}" in r_loc.stdout, (
            extra_env,
            r_loc.stdout,
        )

    # Login interactive shell still runs /etc/zprofile (`path_helper` adds /usr/sbin) and restores global_rcs.
    r_login = subprocess.run(
        ["/bin/zsh", "-l", "-i", "-c", f'{probe}; print -r -- "P=$PATH"'],
        env={**base_env, "LANG": "en_US.UTF-8"},
        check=True,
        capture_output=True,
        text=True,
    )
    assert "GRCS=1 MARK=0 FN=0 COMB=1" in r_login.stdout, r_login.stdout
    assert "/usr/sbin" in r_login.stdout, r_login.stdout

    # Explicit --no-globalrcs must remain off.
    r_nog = subprocess.run(
        ["/bin/zsh", "--no-globalrcs", "-i", "-c", probe],
        env={**base_env, "LANG": "en_US.UTF-8"},
        check=True,
        capture_output=True,
        text=True,
    )
    assert "GRCS=0 MARK=0 FN=0" in r_nog.stdout, r_nog.stdout

    # LOCAL_OPTIONS enabled at launch must still disable global_rcs in startup scope (no double init).
    locale_marker.unlink(missing_ok=True)
    r_localopts = subprocess.run(
        ["/bin/zsh", "-o", "local_options", "-i", "-c", probe],
        env={**base_env, "LANG": "en_US.UTF-8"},
        check=True,
        capture_output=True,
        text=True,
    )
    assert "GRCS=1 MARK=0 FN=0 COMB=1" in r_localopts.stdout, r_localopts.stdout
    assert not locale_marker.exists()

    # Empty ZDOTDIR (set to "") causes Zsh to look under `/` instead of `$HOME`; keep global_rcs on.
    priv_zdot = home / ".zshenv.private.zsh"
    priv_zdot.write_text('ZDOTDIR=""\n')
    try:
        locale_marker.unlink(missing_ok=True)
        r_empty_zdot = subprocess.run(
            [
                "/bin/zsh",
                "-i",
                "-c",
                'print -r -- "GRCS=$([[ -o global_rcs ]] && echo 1 || echo 0)"',
            ],
            env={**base_env, "LANG": "en_US.UTF-8"},
            check=True,
            capture_output=True,
            text=True,
        )
        assert "GRCS=1" in r_empty_zdot.stdout, r_empty_zdot.stdout
        assert locale_marker.exists()
    finally:
        priv_zdot.unlink()

    # Unexported LANG in .zshenv.private.zsh must NOT turn on COMBINING_CHARS.
    priv = home / ".zshenv.private.zsh"
    priv.write_text("LANG=en_US.UTF-8\n")
    try:
        r_unexp = subprocess.run(
            ["/bin/zsh", "-i", "-c", probe],
            env=base_env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert "GRCS=1 MARK=0 FN=0 COMB=0" in r_unexp.stdout, r_unexp.stdout
    finally:
        priv.unlink()

    # Stale ctime alone invalidates the stamp and falls back to native `/etc/zshrc`.
    stamp.write_text(
        f"{etc_st.st_dev}:{etc_st.st_ino}:{etc_st.st_size}:{int(etc_st.st_mtime)}:{int(etc_st.st_ctime) + 1}\n"
    )
    locale_marker.unlink(missing_ok=True)
    r_stale = subprocess.run(
        ["/bin/zsh", "-i", "-c", probe],
        env={**base_env, "LANG": "en_US.UTF-8"},
        check=True,
        capture_output=True,
        text=True,
    )
    assert "GRCS=1 MARK=0 FN=0 COMB=1" in r_stale.stdout, r_stale.stdout
    assert locale_marker.exists()

    # Custom/unlinked `.zshrc` (even with the restore line inside a comment) keeps global_rcs enabled.
    stamp.write_text(format_stat_stamp(etc_st))
    unlinked_home = tmp_path / "unlinked_home"
    unlinked_home.mkdir()
    (unlinked_home / ".zshenv").symlink_to(REPO_ROOT / "reference/.zshenv")
    (unlinked_home / ".zprofile").symlink_to(REPO_ROOT / "reference/.zprofile")
    (unlinked_home / ".zshrc").write_text(
        "# if (( ${+_dotfiles_skipped_global_zshrc} )); then\n"
        'print -r -- "GRCS=$([[ -o global_rcs ]] && echo 1 || echo 0) MARK=$+_dotfiles_skipped_global_zshrc"\n'
    )
    for flags in (["-i", "-c", "exit"], ["-l", "-i", "-c", "exit"]):
        r_custom = subprocess.run(
            ["/bin/zsh", *flags],
            env={**base_env, "HOME": str(unlinked_home), "ZDOTDIR": str(unlinked_home)},
            check=True,
            capture_output=True,
            text=True,
        )
        assert "GRCS=1 MARK=0" in r_custom.stdout, (flags, r_custom.stdout)


def test_zsh_atuin_uuidv7_and_prompt_env_cache(tmp_path: Path) -> None:
    if not shutil.which("zsh"):
        pytest.skip("zsh not installed")

    home = tmp_path / "home"
    jhs_dir = home / "Developer/jihuanshe/demo"
    personal_dir = home / "Developer/ipruning/demo"
    (jhs_dir / ".git").mkdir(parents=True)
    (personal_dir / ".git").mkdir(parents=True)
    (home / ".config/gh").mkdir(parents=True)
    # Place enterprise.github.com BEFORE github.com to verify exact top-level host matching.
    (home / ".config/gh/hosts.yml").write_text(
        "enterprise.github.com:\n    user: ent-user\ngithub.com:\n    user: ipruning\nghe.example.com:\n    user: corp-user\n"
    )
    (home / ".modal.toml").write_text(
        '[inactive]\nactive = false\n\n[cacopa]\nactive = true\nenvironment = "dev"\n',
    )
    (home / ".sticky_note").write_text("focus mode\n")

    fake_root = tmp_path / "dotfiles"
    (fake_root / "shell/zsh").mkdir(parents=True)
    (fake_root / "generated/functions").mkdir(parents=True)
    for name in ("env.zsh", "macos.zsh", "surge.zsh"):
        shutil.copy2(REPO_ROOT / "shell/zsh" / name, fake_root / "shell/zsh" / name)
    (fake_root / "generated/functions/_starship.zsh").write_text("# stub\n")
    (fake_root / "generated/functions/_atuin.zsh").write_text("# stub\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("starship", "atuin"):
        exe = fake_bin / tool
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)

    script = f"""
export HOME={shlex.quote(str(home))}
export DOTFILES_ROOT={shlex.quote(str(fake_root))}
source {shlex.quote(str(fake_root / "shell/zsh/env.zsh"))}
print -r -- "UUID1=$ATUIN_SESSION"
unset ATUIN_SESSION
source {shlex.quote(str(fake_root / "shell/zsh/env.zsh"))}
print -r -- "UUID2=$ATUIN_SESSION"
cd {shlex.quote(str(personal_dir))}
_dotfiles_refresh_prompt_env
print -r -- "PER_GH=$DOTFILES_GH_USER MODAL=$DOTFILES_MODAL_PROFILE STICKY=$DOTFILES_STICKY_NOTE"
GH_HOST=ghe.example.com _dotfiles_refresh_prompt_env
print -r -- "GHE_GH=$DOTFILES_GH_USER"
cd {shlex.quote(str(jhs_dir))}
_dotfiles_refresh_prompt_env
print -r -- "JHS_GH=$DOTFILES_GH_USER"
"""
    r = subprocess.run(
        ["zsh", "-fc", script],
        env={"HOME": str(home), "PATH": f"{fake_bin}:/usr/bin:/bin"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""
    lines = r.stdout.splitlines()
    # Cold parse of both hosts.yml and .modal.toml must emit zero stray lines (e.g. Zsh duplicate `local`).
    assert len(lines) == 5, lines
    kv = dict(line.split("=", 1) for line in lines if "=" in line)
    uuid_re = re.compile(r"^[0-9a-f]{12}7[0-9a-f]{3}[89ab][0-9a-f]{15}$")
    assert uuid_re.match(kv["UUID1"]), kv["UUID1"]
    assert uuid_re.match(kv["UUID2"]), kv["UUID2"]
    assert kv["UUID1"] != kv["UUID2"]
    assert "PER_GH=ipruning" in r.stdout
    assert "GHE_GH=corp-user" in r.stdout
    assert "MODAL=cacopa dev" in r.stdout
    assert "STICKY=focus mode" in r.stdout
    assert "JHS_GH=alex-jhs" in r.stdout


def test_openv_handles_missing_args_and_op_failure(tmp_path: Path) -> None:
    if not shutil.which("zsh"):
        pytest.skip("zsh not installed")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_op = bin_dir / "op"
    fake_op.write_text("#!/bin/sh\necho 'op auth error' >&2\nexit 1\n")
    fake_op.chmod(0o755)
    env_file = tmp_path / "app.env"
    env_file.write_text("SECRET=op://vault/item/field\n")

    script = f"""
export PATH={shlex.quote(str(bin_dir))}:/usr/bin:/bin
export DOTFILES_ROOT={shlex.quote(str(REPO_ROOT))}
source {shlex.quote(str(REPO_ROOT / "shell/zsh/env.zsh"))}
openv {shlex.quote(str(env_file))}
"""
    r = subprocess.run(
        ["zsh", "-fc", script], check=False, capture_output=True, text=True
    )
    assert r.returncode != 0
    assert "op auth error" in r.stderr


def test_bash_init_non_interactive_path_and_interactive_startup(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for rel in (".local/bin", ".bun/bin", ".local/share/mise/shims"):
        (home / rel).mkdir(parents=True)
    env = {
        "HOME": str(home),
        "DOTFILES_ROOT": str(REPO_ROOT),
        "PATH": "/usr/bin:/bin",
    }
    init_file = shlex.quote(str(REPO_ROOT / "shell/bash/init.bash"))

    # Non-interactive source populates PATH cleanly.
    r1 = subprocess.run(
        ["bash", "-c", f"source {init_file} && printf '%s\\n' \"$PATH\""],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, r1.stderr
    assert f"{home}/.local/bin" in r1.stdout
    assert f"{home}/.bun/bin" in r1.stdout
    assert f"{home}/.local/share/mise/shims" in r1.stdout

    # Interactive source exits cleanly and exposes Bash Starship prompt env hook.
    fake_root = tmp_path / "bash_dotfiles"
    (fake_root / "shell/bash").mkdir(parents=True)
    (fake_root / "generated/functions").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "shell/bash/init.bash", fake_root / "shell/bash/init.bash")
    (fake_root / "generated/functions/_starship.bash").write_text("# stub\n")
    fake_starship = home / ".local/bin/starship"
    fake_starship.write_text("#!/bin/sh\nexit 0\n")
    fake_starship.chmod(0o755)
    per_repo = home / "Developer/ipruning/demo"
    jhs_repo = home / "Developer/jihuanshe/demo"
    (per_repo / ".git").mkdir(parents=True)
    (jhs_repo / ".git").mkdir(parents=True)
    (home / ".config/gh").mkdir(parents=True)
    (home / ".config/gh/hosts.yml").write_text(
        "enterprise.github.com:\n    user: ent-user\ngithub.com:\n    user: ipruning\n"
    )
    (home / ".sticky_note").write_text("bash-note\n")
    r2 = subprocess.run(
        [
            "bash",
            "-ic",
            (
                f"source {shlex.quote(str(fake_root / 'shell/bash/init.bash'))} && "
                f"cd {shlex.quote(str(per_repo))} && _dotfiles_refresh_prompt_env && "
                'printf "P=%s N=%s\\n" "$DOTFILES_GH_USER" "$DOTFILES_STICKY_NOTE" && '
                f"cd {shlex.quote(str(jhs_repo))} && _dotfiles_refresh_prompt_env && "
                'printf "J=%s\\n" "$DOTFILES_GH_USER" && '
                f"cd {shlex.quote(str(home))} && _dotfiles_refresh_prompt_env && "
                'printf "OUT=%s\\n" "${DOTFILES_GH_USER:-EMPTY}"'
            ),
        ],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, r2.stderr
    assert "P=ipruning N=bash-note" in r2.stdout
    assert "J=alex-jhs" in r2.stdout
    assert "OUT=EMPTY" in r2.stdout


def test_television_triggers_and_preview_quoting() -> None:
    cfg = tomllib.loads(
        (REPO_ROOT / "reference/.config/television/config.toml").read_text()
    )
    cable_dir = REPO_ROOT / "reference/.config/television/cable"
    cable_names = {p.stem for p in cable_dir.glob("*.toml")}

    seen: dict[str, str] = {}
    for channel, commands in cfg["shell_integration"]["channel_triggers"].items():
        assert channel in cable_names
        for cmd in commands:
            assert cmd not in seen, f"duplicate trigger {cmd}: {seen[cmd]} vs {channel}"
            seen[cmd] = channel

    quote_transform = "replace:s/'/'\"'\"'/g"
    for path in cable_dir.glob("*.toml"):
        channel = tomllib.loads(path.read_text())
        preview = channel.get("preview")
        if isinstance(preview, dict) and isinstance(preview.get("command"), str):
            command = preview["command"]
            shlex.split(re.sub(r"\{[^}]+\}", "ENTRY", command))
            if "{" in command:
                assert quote_transform in command, path
