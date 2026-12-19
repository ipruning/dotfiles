"""Focused behavioral tests for surviving commands/ scripts and Rex OSC wrapper."""

import ast
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from scripts.common import REPO_ROOT


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return path


def test_stdlib_python_commands_parse_py39_and_help() -> None:
    found: list[str] = []
    for entry in sorted((REPO_ROOT / "commands").iterdir()):
        if (
            not entry.is_file()
            or entry.name.startswith(".")
            or not os.access(entry, os.X_OK)
        ):
            continue
        first_line = entry.read_text().splitlines()[0]
        if first_line == "#!/usr/bin/python3":
            found.append(entry.name)
            ast.parse(entry.read_text(), filename=str(entry), feature_version=(3, 9))
            r = subprocess.run(
                [sys.executable, str(entry), "--help"],
                check=False,
                capture_output=True,
                text=True,
            )
            assert r.returncode == 0, f"{entry.name}: {r.stderr}"
    assert set(found) == {"autocorrect-text", "pmt", "ports", "scratch", "ssh-hosts"}


def test_autocorrect_text_batches_paragraphs_and_converts_quotes(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    counter = tmp_path / "calls.txt"
    _write_exec(
        bin_dir / "autocorrect",
        f"""#!/bin/sh
echo call >> "{counter}"
cat
""",
    )
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin"}
    sample = "这是\u201c第一段\u201d。\n\n这是\u201c第二段\u201d和\u2018嵌套\u2019。\n"
    r = subprocess.run(
        [sys.executable, str(REPO_ROOT / "commands/autocorrect-text")],
        input=sample,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert len(counter.read_text().splitlines()) == 1
    assert "「第一段」" in r.stdout
    assert "「第二段」" in r.stdout
    assert "『嵌套』" in r.stdout

    # Missing autocorrect binary must exit non-zero on CJK input.
    r_miss = subprocess.run(
        [sys.executable, str(REPO_ROOT / "commands/autocorrect-text")],
        input="你好 world\n",
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert r_miss.returncode != 0


def test_pmt_wraps_stdin_and_fails_on_missing_file(tmp_path: Path) -> None:
    r = subprocess.run(
        [sys.executable, str(REPO_ROOT / "commands/pmt"), "Summarize this"],
        input="hello world\n",
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert "hello world" in r.stdout
    assert "Summarize this" in r.stdout

    missing = tmp_path / "nope.txt"
    for args in (["-f", str(missing)], [f"@{missing}"]):
        r_bad = subprocess.run(
            [sys.executable, str(REPO_ROOT / "commands/pmt"), *args],
            check=False,
            capture_output=True,
            text=True,
        )
        assert r_bad.returncode == 1


def test_skillshare_source_version_descriptions_and_doctor_without_cli(
    tmp_path: Path,
) -> None:
    cmd = [sys.executable, str(REPO_ROOT / "commands/skillshare-source")]
    r_ver = subprocess.run(
        [*cmd, "--version"], check=False, capture_output=True, text=True
    )
    assert r_ver.returncode == 0
    assert r_ver.stdout.strip()

    home = tmp_path / "home"
    skills = home / "skills"
    nested = skills / "group/demo-skill"
    nested.mkdir(parents=True)
    (nested / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo desc\n---\n"
    )
    (home / ".config/skillshare").mkdir(parents=True)
    (home / ".config/skillshare/config.yaml").write_text(
        f"sources:\n  skills: {skills}\ntargets:\n  universal:\n    path: {home / '.agents/skills'}\n",
    )
    (home / ".config/skillshare/sources.json").write_text(
        json.dumps({"demo": str(skills)}),
    )

    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    r_doc = subprocess.run(
        [*cmd, "doctor", "--json"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    # Missing skillshare CLI reports ok=false cleanly (exit 1, no crash) and still counts skills.
    assert r_doc.returncode == 1, r_doc.stderr
    data = json.loads(r_doc.stdout)
    assert data["sources"][0]["skill_count"] == 1
    assert any(
        check["label"] == "skillshare" and check["ok"] is False
        for check in data["checks"]
    )

    # Missing universal target path fails descriptions cleanly.
    (home / ".config/skillshare/config.yaml").write_text(
        f"sources:\n  skills: {skills}\n"
    )
    r_desc = subprocess.run(
        [*cmd, "descriptions"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert r_desc.returncode != 0


def test_ttok_counts_stdin_tokens() -> None:
    r = subprocess.run(
        [sys.executable, str(REPO_ROOT / "commands/ttok")],
        input="hello world\n",
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert int(r.stdout.strip()) >= 2


def test_ports_scratch_clipboard_and_opener(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    log = tmp_path / "log.txt"

    # scratch creates file and passes it to $EDITOR
    editor = _write_exec(bin_dir / "ed", f'#!/bin/sh\necho "$1" > "{log}"\n')
    r_s = subprocess.run(
        [sys.executable, str(REPO_ROOT / "commands/scratch")],
        env={
            "HOME": str(tmp_path),
            "EDITOR": str(editor),
            "PATH": f"{bin_dir}:/usr/bin:/bin",
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert r_s.returncode == 0, r_s.stderr
    created = Path(log.read_text().strip())
    assert created.is_file()

    # ports fails cleanly without listing tool and never launches watch
    r_p = subprocess.run(
        [sys.executable, str(REPO_ROOT / "commands/ports")],
        env={"HOME": str(tmp_path), "PATH": str(bin_dir)},
        check=False,
        capture_output=True,
        text=True,
    )
    assert r_p.returncode != 0

    # c / p prefer wl-copy / wl-paste when WAYLAND_DISPLAY is set
    _write_exec(bin_dir / "wl-copy", f'#!/bin/sh\ncat > "{tmp_path / "clip.txt"}"\n')
    _write_exec(bin_dir / "wl-paste", f'#!/bin/sh\ncat "{tmp_path / "clip.txt"}"\n')
    wl_env = {
        "HOME": str(tmp_path),
        "WAYLAND_DISPLAY": "wayland-1",
        "PATH": f"{bin_dir}:/usr/bin:/bin",
    }
    assert (
        subprocess.run(
            [str(REPO_ROOT / "commands/c")],
            input="copied",
            env=wl_env,
            check=False,
            text=True,
        ).returncode
        == 0
    )
    r_paste = subprocess.run(
        [str(REPO_ROOT / "commands/p")],
        env=wl_env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert r_paste.returncode == 0
    assert r_paste.stdout == "copied"


def test_ssh_hosts_reads_recursive_include_patterns(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    include_dir = ssh_dir / "conf.d"
    include_dir.mkdir(parents=True)
    (ssh_dir / "config").write_text(
        "Include conf.d/*.conf conf.d/missing-?.conf\n"
        "Host root-host *\n"
        "Include conf.d/nested.conf\n"
    )
    (include_dir / "10-first.conf").write_text(
        "Host first-host 192.0.2.10\nInclude conf.d/nested/*.conf\n"
    )
    (include_dir / "20-second.conf").write_text("Host second-host first-host\n")
    nested_dir = include_dir / "nested"
    nested_dir.mkdir()
    (nested_dir / "30-third.conf").write_text("Host third-host\n")

    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "commands/ssh-hosts")],
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "first-host",
        "192.0.2.10",
        "third-host",
        "second-host",
        "root-host",
    ]


def test_rex_osc7501_wrap_missing_command_and_directed_sigint(tmp_path: Path) -> None:
    import signal
    import time

    wrapper = REPO_ROOT / "reference/.config/rex/osc7501-wrap.py"
    r = subprocess.run(
        [sys.executable, str(wrapper), "nonexistent-binary-xyz-12345"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 127
    assert "Traceback" not in r.stderr

    # Directed SIGINT to non-TTY wrapper PID must forward SIGINT to child and exit 130.
    ready = tmp_path / "ready"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(wrapper),
            sys.executable,
            "-c",
            f"import pathlib, time; pathlib.Path({str(ready)!r}).write_text('ok'); time.sleep(30)",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 3.0
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready.exists()
    proc.send_signal(signal.SIGINT)
    rc = proc.wait(timeout=3)
    assert rc != 0


def test_pep723_scripts_match_uv_lock_and_python_targets() -> None:
    uv_lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text())
    locked = {
        pkg["name"].lower().replace("_", "-"): pkg["version"]
        for pkg in uv_lock["package"]
        if pkg["name"] != "dotfiles"
    }
    pep723_re = re.compile(r"# /// script\n(.*?)# ///", re.DOTALL)
    pep723_found: set[str] = set()
    for entry in sorted((REPO_ROOT / "commands").iterdir()):
        if not entry.is_file() or entry.name.startswith("."):
            continue
        text = entry.read_text()
        if not text.startswith("#!/usr/bin/env -S uv run --script"):
            continue
        pep723_found.add(entry.name)
        ast.parse(text, filename=str(entry), feature_version=(3, 11))
        match = pep723_re.search(text)
        assert match is not None, f"{entry.name}: missing PEP 723 metadata block"
        block = "\n".join(
            line[2:] if line.startswith("# ") else line[1:]
            for line in match.group(1).splitlines()
        )
        meta = tomllib.loads(block)
        assert meta.get("tool", {}).get("uv", {}).get("exclude-newer"), (
            f"{entry.name}: missing [tool.uv] exclude-newer"
        )
        for dep in meta.get("dependencies") or []:
            assert "==" in dep, f"{entry.name}: expected exact pin, got {dep!r}"
            name, version = dep.split("==", 1)
            norm = name.strip().lower().replace("_", "-")
            assert locked.get(norm) == version.strip(), (
                f"{entry.name}: {norm}=={version.strip()} != uv.lock {locked.get(norm)}"
            )
    assert pep723_found == {"get-transcript", "skillshare-source", "ttok"}

    for ref_py in sorted((REPO_ROOT / "reference").rglob("*.py")):
        ast.parse(ref_py.read_text(), filename=str(ref_py), feature_version=(3, 9))

    ruff_cfg = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["tool"]["ruff"]
    included = set(ruff_cfg["extend-include"])
    expected_extensionless: set[str] = set()
    for path in (REPO_ROOT / "commands").rglob("*"):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if path.suffix or path.is_symlink() or not path.is_file():
            continue
        head = path.read_text(errors="replace").splitlines()[:2]
        first = head[0] if head else ""
        second = head[1] if len(head) >= 2 else ""
        if first.startswith("#!") and (
            "python" in first
            or "uv run" in first
            or second.lstrip().startswith(('""":', "''':"))
        ):
            expected_extensionless.add(rel)
    assert included == expected_extensionless
