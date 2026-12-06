import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

# These tests induce a write failure by making a directory read-only. Root
# bypasses directory permission checks (CAP_DAC_OVERRIDE), so the failure path
# never triggers and the assertions are meaningless — skip them there.
skip_as_root = pytest.mark.skipif(
    os.geteuid() == 0,
    reason="permission-denied write failure cannot be induced as root",
)


def test_skillshare_source_reports_version() -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/skillshare-source"

    completed = subprocess.run(
        [sys.executable, str(executable), "--version"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    assert re.fullmatch(r"skillshare-source \d+\.\d+\.\d+", completed.stdout.strip())


def test_skillshare_source_requires_universal_target_path(
    tmp_path: Path,
) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/skillshare-source"
    config = tmp_path / "skillshare/config.yaml"
    config.parent.mkdir()
    target = tmp_path / "installed-skills"
    skill = target / "example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: example\ndescription: Example skill.\n---\n"
    )
    config.write_text(f"targets:\n  universal:\n    skills:\n      path: {target}\n")

    configured = subprocess.run(
        [sys.executable, str(executable), "descriptions"],
        env={**os.environ, "SKILLSHARE_CONFIG": str(config)},
        check=False,
        capture_output=True,
        text=True,
    )

    assert configured.returncode == 0
    assert json.loads(configured.stdout) == {
        "name": "example",
        "path": "example",
        "description": "Example skill.",
    }

    config.write_text(
        "targets:\n  claude:\n    skills:\n      path: ~/.claude/skills\n"
    )
    missing = subprocess.run(
        [sys.executable, str(executable), "descriptions"],
        env={**os.environ, "SKILLSHARE_CONFIG": str(config)},
        check=False,
        capture_output=True,
        text=True,
    )

    assert missing.returncode == 1
    assert "no usable targets.universal.skills.path" in missing.stderr


def test_zsh_profile_validates_arguments_before_tools(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import zsh_profile

    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(SystemExit) as help_exit:
        zsh_profile.main(["--help"])
    assert help_exit.value.code == 0
    assert (
        "usage: mise run zsh-profile -- [-h] [runs] [warmup]" in capsys.readouterr().out
    )

    for args, diagnostic in (
        (["1", "2", "3"], "unrecognized arguments: 3"),
        (["0"], "must be a positive integer (got: 0)"),
        (["invalid"], "must be a positive integer (got: invalid)"),
        (["1", "-1"], "must be a nonnegative integer (got: -1)"),
    ):
        with pytest.raises(SystemExit) as rejected:
            zsh_profile.main(args)
        assert rejected.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert diagnostic in captured.err

    assert zsh_profile.main(["1", "0"]) == 127
    assert "missing required command(s): hyperfine zsh" in capsys.readouterr().err


def test_zsh_profile_reports_trace_hotspots_by_category() -> None:
    from scripts.zsh_profile import parse_trace, render_profile

    times = parse_trace([
        "+1.000> source /x/_starship.zsh",
        "noise without a timestamp",
        "+1.008> compinit -i -C",
        "+1.010> echo done",
    ])
    assert [command for _, command in times] == [
        "source /x/_starship.zsh",
        "compinit -i -C",
        "echo done",
    ]
    report = render_profile(times)
    assert "Total (trace): 10.0 ms" in report
    assert "8.0 ms (80.0%)\033[0m | starship" in report
    assert "2.0 ms (20.0%)\033[0m | compinit" in report
    assert "0.0 ms ( 0.0%) | other" in report


def _write_executable(path: Path, contents: str) -> None:
    path.write_text(contents)
    path.chmod(0o755)


def test_pi_session_export_requires_an_explicit_command(tmp_path: Path) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/pi-session-export"
    input_path = tmp_path / "session.jsonl"
    input_path.write_text("")

    completed = subprocess.run(
        [sys.executable, str(executable), str(input_path)],
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 2
    assert "invalid choice" in completed.stderr
    assert "convert" in completed.stderr


def test_pi_session_export_keeps_data_derived_names_inside_output_dir(
    tmp_path: Path,
) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/pi-session-export"
    input_path = tmp_path / "session.jsonl"
    output_dir = tmp_path / "out"
    input_path.write_text(json.dumps({"type": "session", "id": "session-123"}) + "\n")

    completed = subprocess.run(
        [
            sys.executable,
            str(executable),
            "convert",
            str(input_path),
            "--output-dir",
            str(output_dir),
        ],
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    raw_path = output_dir / "session-123.jsonl"
    turns_path = output_dir / "session-123.turns.with-tools.jsonl"
    assert raw_path.is_file()
    assert turns_path.is_file()
    assert raw_path.read_text() == input_path.read_text()
    assert raw_path.parent == turns_path.parent == output_dir


@pytest.mark.parametrize(
    "name", ("../escaped", "/tmp/escaped", "nested/name", "nested\\name")
)
def test_pi_session_export_rejects_path_like_names(tmp_path: Path, name: str) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/pi-session-export"
    input_path = tmp_path / "session.jsonl"
    output_dir = tmp_path / "out"
    input_path.write_text(json.dumps({"type": "session", "id": name}) + "\n")

    completed = subprocess.run(
        [
            sys.executable,
            str(executable),
            "convert",
            str(input_path),
            "--output-dir",
            str(output_dir),
        ],
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 2
    assert "single filename component" in completed.stderr
    assert not output_dir.exists()
    assert not (tmp_path / "escaped.jsonl").exists()


def test_pi_session_export_rejects_path_like_stem(tmp_path: Path) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/pi-session-export"
    input_path = tmp_path / "session.jsonl"
    output_dir = tmp_path / "out"
    input_path.write_text(json.dumps({"type": "session", "id": "session-123"}) + "\n")

    completed = subprocess.run(
        [
            sys.executable,
            str(executable),
            "convert",
            str(input_path),
            "--output-dir",
            str(output_dir),
            "--stem",
            "../escaped",
        ],
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 2
    assert "single filename component" in completed.stderr
    assert not output_dir.exists()
    assert not (tmp_path / "escaped.jsonl").exists()


def test_pi_session_export_rejects_symlinked_output_destination(tmp_path: Path) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/pi-session-export"
    input_path = tmp_path / "session.jsonl"
    output_dir = tmp_path / "out"
    outside = tmp_path / "outside.jsonl"
    output_dir.mkdir()
    outside.write_text("keep\n")
    (output_dir / "session-123.jsonl").symlink_to(outside)
    input_path.write_text(json.dumps({"type": "session", "id": "session-123"}) + "\n")

    completed = subprocess.run(
        [
            sys.executable,
            str(executable),
            "convert",
            str(input_path),
            "--output-dir",
            str(output_dir),
        ],
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 2
    assert "symlinked output destination" in completed.stderr
    assert outside.read_text() == "keep\n"
    assert not (output_dir / "session-123.turns.with-tools.jsonl").exists()


@skip_as_root
def test_skillshare_exec_restore_failure_overrides_child_success(
    tmp_path: Path,
) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/skillshare-source"
    config_dir = tmp_path / "skillshare"
    config_dir.mkdir()
    config = config_dir / "config.yaml"
    original = tmp_path / "original"
    temporary = tmp_path / "temporary"
    config.write_text(f"source: {original}\n")
    (config_dir / "sources.json").write_text(json.dumps({"temporary": str(temporary)}))
    tool_bin = tmp_path / "bin"
    tool_bin.mkdir()
    _write_executable(
        tool_bin / "skillshare",
        f'#!/bin/sh\nprintf \'%s\\n\' \'{{"source":{{"path":"{original}"}}}}\'\n',
    )
    child = tmp_path / "child"
    _write_executable(child, f"#!/bin/sh\nchmod 555 '{config_dir}'\nexit 0\n")
    try:
        completed = subprocess.run(
            [sys.executable, str(executable), "exec", "temporary", "--", str(child)],
            env={
                **os.environ,
                "PATH": f"{tool_bin}:{os.environ['PATH']}",
                "SKILLSHARE_CONFIG": str(config),
            },
            capture_output=True,
            text=True,
        )
    finally:
        config_dir.chmod(0o755)
    assert completed.returncode != 0
    assert "Failed to restore source" in completed.stderr
    assert "Restore manually by editing" in completed.stderr
    # The manual-restore hint must name the nested key skillshare actually
    # reads, not the shadowed legacy `source` key.
    assert "skills:" in completed.stderr
    assert "\n  source:" not in completed.stderr


def test_skillshare_exec_requires_a_command_before_switching_source(
    tmp_path: Path,
) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/skillshare-source"
    config_dir = tmp_path / "skillshare"
    config_dir.mkdir()
    config = config_dir / "config.yaml"
    config.write_text("source: /original\n")
    (config_dir / "sources.json").write_text(json.dumps({"temporary": "/temporary"}))

    completed = subprocess.run(
        [sys.executable, str(executable), "exec", "temporary", "--"],
        env={**os.environ, "SKILLSHARE_CONFIG": str(config)},
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 2
    assert "Missing argument 'cmd'." in completed.stderr
    assert config.read_text() == "source: /original\n"


@skip_as_root
def test_skillshare_exec_switch_failure_preserves_config(tmp_path: Path) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/skillshare-source"
    config_dir = tmp_path / "skillshare"
    config_dir.mkdir()
    config = config_dir / "config.yaml"
    original = tmp_path / "original"
    original_contents = f"source: {original}\nother: retained\n"
    config.write_text(original_contents)
    (config_dir / "sources.json").write_text(json.dumps({"temporary": "/temporary"}))
    tool_bin = tmp_path / "bin"
    tool_bin.mkdir()
    _write_executable(
        tool_bin / "skillshare",
        f'#!/bin/sh\nprintf \'%s\\n\' \'{{"source":{{"path":"{original}"}}}}\'\n',
    )

    config_dir.chmod(0o555)
    try:
        completed = subprocess.run(
            [sys.executable, str(executable), "exec", "temporary", "--", "true"],
            env={
                **os.environ,
                "PATH": f"{tool_bin}:{os.environ['PATH']}",
                "SKILLSHARE_CONFIG": str(config),
            },
            capture_output=True,
            text=True,
        )
    finally:
        config_dir.chmod(0o755)

    assert completed.returncode == 1
    assert "Failed to switch source" in completed.stderr
    assert "Traceback" not in completed.stderr
    assert config.read_text() == original_contents
    assert not list(config_dir.glob(".config.yaml.*"))


def test_skillshare_exec_preserves_symlinked_config(tmp_path: Path) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/skillshare-source"
    config_dir = tmp_path / "skillshare"
    config_dir.mkdir()
    actual_config = tmp_path / "shared/config.yaml"
    actual_config.parent.mkdir()
    original = "/original"
    actual_config.write_text(f"source: {original}\nother: retained\n")
    config = config_dir / "config.yaml"
    config.symlink_to(actual_config)
    (config_dir / "sources.json").write_text(json.dumps({"temporary": "/temporary"}))
    tool_bin = tmp_path / "bin"
    tool_bin.mkdir()
    _write_executable(
        tool_bin / "skillshare",
        f'#!/bin/sh\nprintf \'%s\\n\' \'{{"source":{{"path":"{original}"}}}}\'\n',
    )

    completed = subprocess.run(
        [sys.executable, str(executable), "exec", "temporary", "--", "true"],
        env={
            **os.environ,
            "PATH": f"{tool_bin}:{os.environ['PATH']}",
            "SKILLSHARE_CONFIG": str(config),
        },
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    assert config.is_symlink()
    # The round-trip migrates the legacy top-level key to sources.skills and
    # preserves unrelated keys; assert semantically, not byte-for-byte.
    content = actual_config.read_text()
    assert not any(line.startswith("source:") for line in content.splitlines())
    assert "skills: /original" in content
    assert "other: retained" in content


def test_skillshare_switch_writes_the_nested_sources_skills_key(
    tmp_path: Path,
) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/skillshare-source"
    config_dir = tmp_path / "skillshare"
    config_dir.mkdir()
    config = config_dir / "config.yaml"
    # Legacy top-level key on input; the switch must migrate to sources.skills,
    # the key skillshare actually reads, not leave a shadowed `source`.
    config.write_text("source: /original\nother: retained\n")
    (config_dir / "sources.json").write_text(
        json.dumps({"original": "/original", "temporary": "/temporary"})
    )
    tool_bin = tmp_path / "bin"
    tool_bin.mkdir()
    _write_executable(
        tool_bin / "skillshare",
        '#!/bin/sh\nprintf \'%s\\n\' \'{"source":{"path":"/original"}}\'\n',
    )

    completed = subprocess.run(
        [sys.executable, str(executable), "switch", "temporary"],
        env={
            **os.environ,
            "PATH": f"{tool_bin}:{os.environ['PATH']}",
            "SKILLSHARE_CONFIG": str(config),
        },
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    content = config.read_text()
    assert "  skills: /temporary" in content
    assert not any(line.startswith("source:") for line in content.splitlines())
    assert "other: retained" in content


def test_skillshare_add_preserves_symlinked_sources_registry(tmp_path: Path) -> None:
    executable = Path(__file__).resolve().parents[1] / "commands/skillshare-source"
    config_dir = tmp_path / "skillshare"
    config_dir.mkdir()
    config = config_dir / "config.yaml"
    config.write_text("source: /original\n")
    actual_registry = tmp_path / "shared/sources.json"
    actual_registry.parent.mkdir()
    actual_registry.write_text(json.dumps({"original": "/original"}))
    registry = config_dir / "sources.json"
    registry.symlink_to(actual_registry)
    added_source = tmp_path / "added"
    added_source.mkdir()

    completed = subprocess.run(
        [sys.executable, str(executable), "add", "added", str(added_source)],
        env={**os.environ, "SKILLSHARE_CONFIG": str(config)},
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    assert registry.is_symlink()
    assert json.loads(actual_registry.read_text()) == {
        "original": "/original",
        "added": str(added_source),
    }


REPO_ROOT = Path(__file__).resolve().parents[1]
BIN = REPO_ROOT / "commands"
SPECIAL_NAMES = [
    "space path",
    "single'quote",
    'double"quote',
    "back\\slash",
    "line\nbreak",
    "triple'''quote",
]


def _session_for(directory: Path) -> str:
    path = str(directory.resolve())
    base = re.sub(r"[^0-9A-Za-z]+", "_", Path(path).name).strip("_")
    digest = subprocess.run(
        ["git", "hash-object", "--stdin"],
        input=path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout[:8]
    return f"{base}-{digest}"


def test_link_reads_zellij_dump_screen_from_stdout(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    argv_log = tmp_path / "argv"
    _write_executable(
        fake_bin / "zellij",
        "#!/bin/bash\nprintf '%s\\0' \"$@\" >\"$ARGV_LOG\"\nprintf 'screen output'\n",
    )
    code = (
        "import importlib.machinery, importlib.util; "
        f"loader=importlib.machinery.SourceFileLoader('link', {str(BIN / 'link')!r}); "
        "spec=importlib.util.spec_from_loader('link', loader); "
        "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
        "print(module.get_zellij_screen(), end='')"
    )

    completed = subprocess.run(
        [sys.executable, "-c", code],
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "ZELLIJ": "1",
            "ARGV_LOG": str(argv_log),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    assert completed.stdout == "screen output"
    assert argv_log.read_bytes().split(b"\0")[:-1] == [b"action", b"dump-screen"]


def test_link_fails_without_stdin_or_zellij_input() -> None:
    completed = subprocess.run(
        [sys.executable, BIN / "link"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 1
    assert "no input" in completed.stderr
    assert "pipe text on stdin" in completed.stderr
    assert "Zellij" in completed.stderr


def test_link_rejects_non_exact_fzf_selection(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    open_log = tmp_path / "open.log"
    _write_executable(
        fake_bin / "fzf", "#!/bin/bash\ncat >/dev/null\necho example.com\n"
    )
    _write_executable(fake_bin / "open", '#!/bin/bash\necho "$*" >"$OPEN_LOG"\n')

    completed = subprocess.run(
        [sys.executable, BIN / "link"],
        input="https://example.com\n",
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "OPEN_LOG": str(open_log),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0
    assert "No matching item found" in completed.stderr
    assert not open_log.exists()


def test_pi_tmux_requires_git(tmp_path: Path) -> None:
    completed = subprocess.run(
        [sys.executable, BIN / "pi-tmux"],
        cwd=tmp_path,
        env={**os.environ, "PATH": ""},
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 127
    assert completed.stdout == ""
    assert "git is required" in completed.stderr


def test_pmt_wraps_stdin_context_and_instructions() -> None:
    completed = subprocess.run(
        [sys.executable, BIN / "pmt", "hello", "world"],
        input="supporting context\n",
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    assert completed.stdout == (
        "<other_context>\nsupporting context\n</other_context>\n\n"
        "<user_instructions>\nhello world\n</user_instructions>\n\n"
    )


@pytest.mark.parametrize("special_name", SPECIAL_NAMES)
def test_zed_image_paste_passes_special_paths_only_as_argv(
    tmp_path: Path, special_name: str
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    argv_log = tmp_path / "argv"
    script_log = tmp_path / "script"
    _write_executable(
        fake_bin / "osascript",
        '#!/bin/bash\nprintf \'%s\\0\' "$@" >"$ARGV_LOG"\ncat >"$SCRIPT_LOG"\ntouch "$2"\nprintf ok\n',
    )
    _write_executable(fake_bin / "pbcopy", '#!/bin/bash\ncat >"$PBCOPY_LOG"\n')
    worktree = tmp_path / special_name
    editor_dir = worktree / "docs"
    editor_dir.mkdir(parents=True)
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "ZED_FILE": "note.md",
        "ZED_WORKTREE_ROOT": str(worktree),
        "IMG_SAVE_PATH": "images",
        "ZED_STEM": "note",
        "ZED_DIRNAME": str(editor_dir),
        "ARGV_LOG": str(argv_log),
        "SCRIPT_LOG": str(script_log),
        "PBCOPY_LOG": str(tmp_path / "clipboard"),
    }

    completed = subprocess.run(
        [sys.executable, BIN / "zed-image-paste"], env=env, check=False
    )

    assert completed.returncode == 0
    argv = argv_log.read_bytes().split(b"\0")[:-1]
    assert argv[0] == b"-"
    assert Path(os.fsdecode(argv[1])).parent == worktree / "images"
    assert str(worktree) not in script_log.read_text()


@pytest.mark.parametrize("special_name", SPECIAL_NAMES)
def test_amp_ghostty_passes_quoted_commands_as_argv(
    tmp_path: Path, special_name: str
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    argv_log = tmp_path / "argv"
    _write_executable(
        fake_bin / "osascript",
        '#!/bin/bash\nprintf \'%s\\0\' "$@" >"$ARGV_LOG"\ncat >"$SCRIPT_LOG"\n',
    )
    for command in ("amp", "lazygit", "yazi"):
        _write_executable(
            fake_bin / command, '#!/bin/bash\nprintf "%s\\0" "$(pwd -P)"\n'
        )
    directory = tmp_path / special_name
    directory.mkdir()
    script_log = tmp_path / "script"
    env = {
        **os.environ,
        "OSTYPE": "darwin",
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "ARGV_LOG": str(argv_log),
        "SCRIPT_LOG": str(script_log),
    }

    completed = subprocess.run(
        [sys.executable, BIN / "amp-ghostty", directory], env=env, check=False
    )

    assert completed.returncode == 0
    argv = [os.fsdecode(value) for value in argv_log.read_bytes().split(b"\0")[:-1]]
    assert argv[0] == "-"
    for command, expected_program in zip(
        argv[1:], ("amp", "lazygit", "yazi"), strict=True
    ):
        assert command.endswith(f" && {expected_program}")
    executed = subprocess.run(
        [
            "/bin/bash",
            "-c",
            "\n".join(argv[1:]),
        ],
        env={**env, "PATH": f"{fake_bin}:/usr/bin:/bin"},
        check=True,
        capture_output=True,
    )
    reported = [os.fsdecode(item) for item in executed.stdout.split(b"\0")[:-1]]
    assert reported == [str(directory.resolve())] * 3
    script = script_log.read_text()
    assert str(directory.resolve()) not in script


@pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/Applications/Ghostty.app").is_dir(),
    reason="Ghostty AppleScript compilation requires its installed macOS dictionary",
)
def test_amp_ghostty_applescript_compiles(tmp_path: Path) -> None:
    tree = ast.parse((BIN / "amp-ghostty").read_text())
    applescript = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "APPLESCRIPT" for t in node.targets)
    )
    completed = subprocess.run(
        ["/usr/bin/osacompile", "-o", str(tmp_path / "compiled.scpt")],
        input=applescript,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr


SHELL_COMMANDS = [
    "c",
    "d",
    "dateutc",
    "g",
    "o",
    "p",
    "repoprompt",
]
# Python ports of former shell commands keep their exact argument contract.
STRICT_PYTHON_COMMANDS = ["amp-ghostty", "pi-tmux", "ports"]
PYTHON_COMMANDS = [
    "amp-ghostty",
    "autocorrect-text",
    "chatgpt",
    "get-codex-dump",
    "get-transcript",
    "link",
    "pi-session-export",
    "pi-tmux",
    "pmt",
    "ports",
    "scratch",
    "skillshare-source",
    "ttok",
    "zed-image-paste",
]


@pytest.fixture(scope="module")
def discovery_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the read-only fake tool bin directory once per test module."""
    fake_bin = tmp_path_factory.mktemp("discovery-bin")
    (fake_bin / "bash").symlink_to("/bin/bash")
    for name in (
        "atuin",
        "date",
        "dirname",
        "git",
        "lazydocker",
        "lazygit",
        "lsof",
        "mkdir",
        "mktemp",
        "open",
        "osascript",
        "pbcopy",
        "pbpaste",
        "ss",
        "tmux",
        "viddy",
        "vim",
        "wl-copy",
        "wl-paste",
        "xdg-open",
        "xclip",
        "zellij",
    ):
        _write_executable(
            fake_bin / name,
            '#!/bin/bash\nprintf \'%s\\n\' "${0##*/} $*" >>"$EFFECTS_LOG"\n',
        )
    return fake_bin


def _discovery_environment(
    tmp_path: Path, fake_bin: Path
) -> tuple[dict[str, str], Path]:
    """Isolate host state and log external boundaries, not command logic."""
    log = tmp_path / "effects.log"
    for name in ("home", "work", "temp", "cache"):
        (tmp_path / name).mkdir()
    env = {
        **os.environ,
        "PATH": str(fake_bin),
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "temp"),
        "XDG_CONFIG_HOME": str(tmp_path / "home/config"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "TIKTOKEN_CACHE_DIR": str(tmp_path / "cache"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "BASH_ENV": "/dev/null",
        "ENV": "/dev/null",
        "VISUAL": "vim",
        "EDITOR": "vim",
        "ZELLIJ": "1",
        "ZED_FILE": "note.md",
        "ZED_WORKTREE_ROOT": str(tmp_path / "work"),
        "IMG_SAVE_PATH": "images",
        "ZED_STEM": "note",
        "ZED_DIRNAME": str(tmp_path / "work"),
        "EFFECTS_LOG": str(log),
    }
    return env, log


def _assert_no_discovery_effects(tmp_path: Path, log: Path) -> None:
    assert not log.exists()
    for name in ("home", "work", "temp", "cache"):
        assert list((tmp_path / name).iterdir()) == []


@pytest.mark.parametrize("command", SHELL_COMMANDS)
@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_shell_help_is_local_and_has_no_effects(
    tmp_path: Path, discovery_bin: Path, command: str, flag: str
) -> None:
    env, log = _discovery_environment(tmp_path, discovery_bin)
    completed = subprocess.run(
        [BIN / command, flag],
        env=env,
        cwd=tmp_path / "work",
        input="must not copy this\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 0, completed.stderr
    assert "Usage:" in completed.stdout
    assert completed.stderr == ""
    _assert_no_discovery_effects(tmp_path, log)


@pytest.mark.parametrize("command", PYTHON_COMMANDS)
def test_python_help_has_no_command_effects(
    tmp_path: Path, discovery_bin: Path, command: str
) -> None:
    env, log = _discovery_environment(tmp_path, discovery_bin)
    # Use the already-provisioned interpreter: uv's launcher can provision an
    # environment even for --help, which is a separate dependency boundary.
    completed = subprocess.run(
        [sys.executable, BIN / command, "--help"],
        env=env,
        cwd=tmp_path / "work",
        input="must not send this\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr
    assert "usage:" in completed.stdout.lower()
    assert completed.stderr == ""
    _assert_no_discovery_effects(tmp_path, log)


@pytest.mark.parametrize("command", ["chatgpt", "pmt", "ttok", *STRICT_PYTHON_COMMANDS])
def test_python_short_help_has_no_command_effects(
    tmp_path: Path, discovery_bin: Path, command: str
) -> None:
    env, log = _discovery_environment(tmp_path, discovery_bin)
    completed = subprocess.run(
        [sys.executable, BIN / command, "-h"],
        env=env,
        cwd=tmp_path / "work",
        input="must not send this\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr
    assert "Usage:" in completed.stdout
    _assert_no_discovery_effects(tmp_path, log)


def _invocation(command: str) -> list[str | Path]:
    if command in PYTHON_COMMANDS:
        return [sys.executable, BIN / command]
    return [BIN / command]


@pytest.mark.parametrize(
    "command",
    [c for c in SHELL_COMMANDS if c not in {"d", "g"}] + STRICT_PYTHON_COMMANDS,
)
@pytest.mark.parametrize("args", [["--invalid"], ["--help", "extra"]])
def test_rejected_arguments_have_no_effects(
    tmp_path: Path, discovery_bin: Path, command: str, args: list[str]
) -> None:
    env, log = _discovery_environment(tmp_path, discovery_bin)
    completed = subprocess.run(
        [*_invocation(command), *args],
        env=env,
        cwd=tmp_path / "work",
        input="must not copy this\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 2
    assert completed.stdout == ""
    assert completed.stderr
    _assert_no_discovery_effects(tmp_path, log)


@pytest.mark.parametrize(
    "command,args",
    [
        ("o", ["one", "two"]),
        ("o", [""]),
        ("ports", ["--watch", "extra"]),
        ("amp-ghostty", ["one", "two"]),
        ("amp-ghostty", [""]),
        ("amp-ghostty", ["-"]),
    ],
)
def test_rejected_operands_have_no_effects(
    tmp_path: Path, discovery_bin: Path, command: str, args: list[str]
) -> None:
    env, log = _discovery_environment(tmp_path, discovery_bin)
    completed = subprocess.run(
        [*_invocation(command), *args],
        env=env,
        cwd=tmp_path / "work",
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 2
    assert completed.stderr
    _assert_no_discovery_effects(tmp_path, log)


def _filtered_bin(tmp_path: Path, source_bin: Path, *, exclude: set[str]) -> Path:
    filtered = tmp_path / "bin"
    filtered.mkdir()
    for entry in source_bin.iterdir():
        if entry.name not in exclude:
            (filtered / entry.name).symlink_to(entry)
    return filtered


@pytest.mark.parametrize(
    "ostype,listing",
    [
        ("darwin", "lsof -nP -iTCP -sTCP:LISTEN"),
        ("linux-gnu", "ss -tulpn"),
    ],
)
@pytest.mark.parametrize("watch", [False, True])
@pytest.mark.parametrize("has_viddy", [False, True])
def test_ports_only_watches_when_explicit(
    tmp_path: Path,
    discovery_bin: Path,
    ostype: str,
    listing: str,
    watch: bool,
    has_viddy: bool,
) -> None:
    fake_bin = (
        discovery_bin
        if has_viddy
        else _filtered_bin(tmp_path, discovery_bin, exclude={"viddy"})
    )
    env, log = _discovery_environment(tmp_path, fake_bin)
    completed = subprocess.run(
        [sys.executable, BIN / "ports", *(["--watch"] if watch else [])],
        env={**env, "OSTYPE": ostype},
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    if watch and not has_viddy:
        assert completed.returncode == 1
        assert "requires viddy" in completed.stderr
        assert not log.exists()
    else:
        assert completed.returncode == 0, completed.stderr
        expected = f"viddy --interval 1s {listing}" if watch else listing
        assert log.read_text().splitlines() == [expected]


def test_scratch_creates_a_file_and_invokes_selected_editor(tmp_path: Path) -> None:
    editor = tmp_path / "editor"
    log = tmp_path / "editor.argv"
    _write_executable(editor, '#!/bin/bash\nprintf \'%s\\0\' "$@" >"$EDITOR_LOG"\n')
    completed = subprocess.run(
        [sys.executable, BIN / "scratch"],
        env={
            **os.environ,
            "TMPDIR": str(tmp_path),
            "VISUAL": f"{editor} --wait",
            "EDITOR_LOG": str(log),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 0, completed.stderr
    args = log.read_bytes().split(b"\0")[:-1]
    assert args[0] == b"--wait"
    assert len(args) == 2
    retained_file = Path(os.fsdecode(args[1]))
    assert retained_file.parent.resolve() == tmp_path.resolve()
    assert retained_file.is_file()


def test_scratch_falls_back_from_a_missing_absolute_editor(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "editor.argv"
    _write_executable(
        fake_bin / "my-editor", '#!/bin/bash\nprintf \'%s\\0\' "$@" >"$EDITOR_LOG"\n'
    )
    completed = subprocess.run(
        [sys.executable, BIN / "scratch"],
        env={
            "PATH": str(fake_bin),
            "TMPDIR": str(tmp_path),
            "VISUAL": "/missing/host/my-editor -n",
            "EDITOR": "/missing/other",
            "EDITOR_LOG": str(log),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 0, completed.stderr
    args = log.read_bytes().split(b"\0")[:-1]
    assert args[0] == b"-n" and len(args) == 2


@pytest.mark.parametrize("nested", [False, True])
def test_pi_tmux_attaches_or_switches_to_existing_session(
    tmp_path: Path, nested: bool
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "tmux.log"
    _write_executable(
        fake_bin / "tmux",
        '#!/bin/bash\nprintf \'%s\\n\' "$*" >>"$TMUX_LOG"\n'
        'if [[ $1 == list-windows ]]; then printf "pi\\n"; fi\n',
    )
    session = _session_for(tmp_path)
    completed = subprocess.run(
        [sys.executable, BIN / "pi-tmux"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "TMUX": "test-session" if nested else "",
            "TMUX_LOG": str(log),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 0, completed.stderr
    expected = [f"has-session -t {session}", f"list-windows -t {session} -F #W"]
    if nested:
        expected.extend([
            f"switch-client -t {session}",
            f"select-window -t {session}:pi",
        ])
    else:
        expected.extend([f"select-window -t {session}:pi", f"attach -t {session}"])
    assert log.read_text().splitlines() == expected


@pytest.mark.parametrize("ostype,tool", [("darwin", "lsof"), ("linux-gnu", "ss")])
def test_ports_missing_listing_tool_does_not_launch_watcher(
    tmp_path: Path, discovery_bin: Path, ostype: str, tool: str
) -> None:
    fake_bin = _filtered_bin(tmp_path, discovery_bin, exclude={tool})
    env, log = _discovery_environment(tmp_path, fake_bin)
    completed = subprocess.run(
        [sys.executable, BIN / "ports", "--watch"],
        env={**env, "OSTYPE": ostype},
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 1
    assert f"required command not found: {tool}" in completed.stderr
    assert not log.exists()


def test_command_index_covers_every_executable() -> None:
    index = (BIN / "README.md").read_text()
    commands = [
        path.name
        for path in BIN.iterdir()
        if path.is_file() and os.access(path, os.X_OK)
    ]
    for command in commands:
        assert f"]({command})" in index


def test_clipboard_commands_prefer_wayland_when_available(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "clip.log"
    for tool in ("wl-copy", "wl-paste", "xclip"):
        _write_executable(
            fake_bin / tool,
            '#!/bin/bash\nprintf \'%s\\n\' "${0##*/} $*" >>"$CLIP_LOG"\n',
        )
    base_env = {"PATH": str(fake_bin), "CLIP_LOG": str(log)}

    copy_wayland = subprocess.run(
        ["/bin/bash", BIN / "c"],
        input="hello",
        env={**base_env, "WAYLAND_DISPLAY": "wayland-0"},
        capture_output=True,
        text=True,
        check=False,
    )
    paste_wayland = subprocess.run(
        ["/bin/bash", BIN / "p"],
        env={**base_env, "WAYLAND_DISPLAY": "wayland-0"},
        capture_output=True,
        text=True,
        check=False,
    )
    copy_x11 = subprocess.run(
        ["/bin/bash", BIN / "c"],
        input="hello",
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert copy_wayland.returncode == 0, copy_wayland.stderr
    assert paste_wayland.returncode == 0, paste_wayland.stderr
    assert copy_x11.returncode == 0, copy_x11.stderr
    assert log.read_text().splitlines() == [
        "wl-copy ",
        "wl-paste --no-newline",
        "xclip -selection clipboard",
    ]


def test_autocorrect_text_uses_cli_and_converts_quotes(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _write_executable(
        fake_bin / "autocorrect",
        "#!/bin/bash\n"
        'if [ "$1" = "--stdin" ] && [ "$2" = "--type" ] && [ "$3" = "txt" ]; then\n'
        '  sed "s/Hello世界/Hello 世界/g"\n'
        "  printf '\\n'\n"
        "else\n"
        "  exit 2\n"
        "fi\n",
    )
    sample = (
        "English paragraph stays untouched.\n\n"
        "Hello世界\uff0c这是\u201c测试\u201d与\u2018it\u2019s\u2019。"
    )
    completed = subprocess.run(
        [sys.executable, BIN / "autocorrect-text"],
        input=sample,
        env={"PATH": f"{fake_bin}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == (
        "English paragraph stays untouched.\n\n"
        "Hello 世界\uff0c这是「测试」与『it\u2019s』。"
    )

    missing = subprocess.run(
        [sys.executable, BIN / "autocorrect-text"],
        input="中文测试",
        env={"PATH": str(tmp_path / "empty")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode != 0
    assert "autocorrect CLI is not installed" in missing.stderr


@pytest.mark.parametrize(
    "ostype,args,expected",
    [
        ("darwin", [], "open ."),
        ("darwin25", ["./-dash"], "open ./-dash"),
        ("linux-gnu", ["https://example.com"], "xdg-open https://example.com"),
    ],
)
def test_o_opens_target_with_platform_opener(
    tmp_path: Path,
    discovery_bin: Path,
    ostype: str,
    args: list[str],
    expected: str,
) -> None:
    env, log = _discovery_environment(tmp_path, discovery_bin)
    completed = subprocess.run(
        [BIN / "o", *args],
        env={**env, "OSTYPE": ostype},
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 0, completed.stderr
    assert log.read_text().splitlines() == [expected]


def test_o_rejects_unsupported_os(tmp_path: Path, discovery_bin: Path) -> None:
    env, log = _discovery_environment(tmp_path, discovery_bin)
    completed = subprocess.run(
        [BIN / "o"],
        env={**env, "OSTYPE": "msys"},
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 1
    assert completed.stderr == "o: unsupported OS: msys\n"
    assert not log.exists()


@pytest.mark.parametrize(
    "command,tools,expected",
    [
        ("c", ["pbcopy", "xclip"], "pbcopy "),
        ("c", ["putclip"], "putclip "),
        ("c", ["wl-copy"], "wl-copy "),
        ("p", ["pbpaste", "xclip"], "pbpaste -Prefer txt"),
        ("p", ["xclip", "wl-paste"], "xclip -selection clipboard -o"),
        ("p", ["getclip"], "getclip "),
        ("c", [], None),
        ("p", [], None),
    ],
)
def test_clipboard_commands_fall_back_in_order(
    tmp_path: Path, command: str, tools: list[str], expected: str | None
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "clip.log"
    for tool in tools:
        _write_executable(
            fake_bin / tool,
            '#!/bin/bash\nprintf \'%s\\n\' "${0##*/} $*" >>"$CLIP_LOG"\n',
        )
    completed = subprocess.run(
        ["/bin/bash", BIN / command],
        input="hello",
        env={"PATH": str(fake_bin), "CLIP_LOG": str(log)},
        capture_output=True,
        text=True,
        check=False,
    )

    if expected is None:
        assert completed.returncode == 1
        assert "no clipboard tool found" in completed.stderr
        assert not log.exists()
    else:
        assert completed.returncode == 0, completed.stderr
        assert log.read_text().splitlines() == [expected]


def test_pi_tmux_creates_missing_session_and_window(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "tmux.log"
    _write_executable(
        fake_bin / "tmux",
        '#!/bin/bash\nprintf \'%s\\n\' "$*" >>"$TMUX_LOG"\n'
        "if [[ $1 == has-session || $1 == list-windows ]]; then exit 1; fi\n",
    )
    session = _session_for(tmp_path)
    directory = str(tmp_path.resolve())
    completed = subprocess.run(
        [sys.executable, BIN / "pi-tmux"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "TMUX": "",
            "TMUX_LOG": str(log),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 0, completed.stderr
    pi = 'zsh -i -c "pi"'
    assert log.read_text().splitlines() == [
        f"has-session -t {session}",
        f"new-session -d -s {session} -n pi -c {directory} {pi}",
        f"list-windows -t {session} -F #W",
        f"new-window -t {session} -n pi -c {directory} {pi}",
        f"select-window -t {session}:pi",
        f"attach -t {session}",
    ]


def test_get_codex_dump_preserves_assistant_output_text(tmp_path: Path) -> None:
    dump = tmp_path / "session.jsonl"
    dump.write_text(
        "\n".join([
            json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello user"}],
                },
            }),
            json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "hello assistant"}],
                },
            }),
        ])
        + "\n"
    )
    completed = subprocess.run(
        [sys.executable, BIN / "get-codex-dump", str(dump)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "<message_user>\nhello user\n</message_user>" in completed.stdout
    assert (
        "<message_assistant>\nhello assistant\n</message_assistant>" in completed.stdout
    )


@pytest.mark.parametrize(
    "args", [["-f", "/nonexistent/prompt.md"], ["@/nonexistent/prompt.md"]]
)
def test_pmt_fails_on_missing_explicit_file(args: list[str]) -> None:
    completed = subprocess.run(
        [sys.executable, BIN / "pmt", *args],
        input="",
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 1
    assert completed.stdout == ""
    assert "Failed to read file" in completed.stderr


def test_skillshare_source_doctor_counts_nested_skills(tmp_path: Path) -> None:
    source = tmp_path / "skills-src"
    (source / "top-skill").mkdir(parents=True)
    (source / "top-skill/SKILL.md").write_text("---\nname: top\n---\n")
    (source / "group/nested-skill").mkdir(parents=True)
    (source / "group/nested-skill/SKILL.md").write_text("---\nname: nested\n---\n")
    cfg_dir = tmp_path / "skillshare"
    cfg_dir.mkdir()
    config = cfg_dir / "config.yaml"
    config.write_text(f"source: {source}\n")
    (cfg_dir / "sources.json").write_text(json.dumps({"main": str(source)}))

    completed = subprocess.run(
        [sys.executable, BIN / "skillshare-source", "doctor", "--json"],
        env={
            **os.environ,
            "PATH": str(tmp_path / "empty-bin"),
            "SKILLSHARE_CONFIG": str(config),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    report = json.loads(completed.stdout)
    assert report["sources"][0]["skill_count"] == 2
    assert any(
        check["label"] == "skillshare" and check["ok"] is False
        for check in report["checks"]
    )


def test_autocorrect_text_batches_multiple_cjk_paragraphs_in_one_call(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "calls.log"
    _write_executable(
        fake_bin / "autocorrect",
        f'#!/bin/bash\nprintf "call\\n" >> "{calls}"\nsed "s/Hello世界/Hello 世界/g"\n',
    )
    sample = "Hello世界一\n\nEnglish untouched\n\nHello世界二\n\nHello世界三"
    completed = subprocess.run(
        [sys.executable, BIN / "autocorrect-text"],
        input=sample,
        env={"PATH": f"{fake_bin}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert (
        completed.stdout
        == "Hello 世界一\n\nEnglish untouched\n\nHello 世界二\n\nHello 世界三"
    )
    assert calls.read_text().splitlines() == ["call"]


def test_rex_osc7501_wrap_exits_127_on_missing_command() -> None:
    wrapper = (
        Path(__file__).resolve().parents[1] / "reference/.config/rex/osc7501-wrap.py"
    )
    completed = subprocess.run(
        [sys.executable, str(wrapper), "definitely-nonexistent-cmd-xyz"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 127
    assert "Traceback" not in completed.stderr


def test_stdlib_python_commands_parse_at_python39_and_run_help_directly() -> None:
    stdlib_commands = sorted(
        path
        for path in BIN.iterdir()
        if path.is_file()
        and os.access(path, os.X_OK)
        and path.read_text(errors="replace").startswith("#!/usr/bin/python3\n")
    )
    assert len(stdlib_commands) == 11
    for path in stdlib_commands:
        ast.parse(path.read_text(), filename=str(path), feature_version=(3, 9))
        completed = subprocess.run(
            [str(path), "--help"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        assert completed.returncode == 0, f"{path.name}: {completed.stderr}"
        assert "usage:" in completed.stdout.lower(), path.name
