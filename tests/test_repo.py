"""Repository integrity, lockfile, lint, shell, and secret-scan invariants."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from scripts.common import REPO_ROOT
from scripts.lint import lint_repo, lint_shell, scan_push_secrets, scan_secrets


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=root,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=root,
        check=True,
    )


def test_repo_mise_lock_and_tasks() -> None:
    config = tomllib.loads((REPO_ROOT / "mise.toml").read_text())
    lockfile = tomllib.loads((REPO_ROOT / "mise.lock").read_text())

    assert config["settings"]["auto_install"] is False
    assert config["settings"]["lockfile"] is True
    assert config["settings"]["lockfile_platforms"] == ["macos-arm64", "linux-x64"]
    assert lockfile["lockfile_version"] == 5

    for tool, version in config["tools"].items():
        entries = lockfile["tools"][tool]
        assert len(entries) == 1
        assert entries[0]["version"] == version
        for plat in config["settings"]["lockfile_platforms"]:
            artifact = entries[0][f"platforms.{plat}"]
            assert artifact["url"].startswith("https://")
            assert artifact["checksum"].startswith("sha256:")

    task_cmds: list[str] = []
    for task in config["tasks"].values():
        run = task.get("run")
        items = run if isinstance(run, list) else [run]
        task_cmds.extend(cmd for cmd in items if isinstance(cmd, str))
    assert task_cmds
    assert all("uv run " not in cmd for cmd in task_cmds)


def test_global_mise_lock_and_sidecars() -> None:
    lock_root = REPO_ROOT / "reference/.config/mise"
    config = tomllib.loads((lock_root / "config.toml").read_text())
    lockfile = tomllib.loads((lock_root / "mise.lock").read_text())

    assert config["settings"]["auto_install"] is False
    assert lockfile["lockfile_version"] == 5
    version_only_backends = {"core:rust"}
    version_only_prefixes = ("cargo:", "gem:", "go:", "npm:", "pipx:", "vfox:")
    missing: list[str] = []

    for tool in config["tools"]:
        entries = lockfile["tools"].get(tool)
        if not entries:
            missing.append(f"{tool}:lock-entry")
            continue
        for entry in entries:
            backend = entry["backend"]
            if backend.startswith("npm:"):
                assert "aube" in entry
            if "aube" in entry:
                assert backend.startswith("npm:")
                pointer = entry["aube"]
                assert set(pointer) == {"path", "digest"}
                rel = Path(pointer["path"])
                assert not rel.is_absolute()
                assert ".." not in rel.parts
                sidecar_root = (lock_root / "locks").resolve()
                sidecar = (lock_root / rel).resolve()
                assert sidecar.is_relative_to(sidecar_root)
                graph = sidecar / "aube-lock.yaml"
                manifest = sidecar / "package.json"
                assert graph.is_file()
                assert manifest.is_file()
                assert pointer["digest"] == (
                    "sha256:" + hashlib.sha256(graph.read_bytes()).hexdigest()
                )
                pkg = backend.removeprefix("npm:")
                assert json.loads(manifest.read_text())["dependencies"] == {
                    pkg: entry["version"]
                }
                deps = YAML(typ="safe").load(graph)["importers"]["."]["dependencies"]
                assert deps[pkg]["specifier"] == entry["version"]
            if "uv" in entry:
                assert backend.startswith(("pypi:", "pipx:"))
                pointer = entry["uv"]
                assert set(pointer) == {"path", "digest"}
                rel = Path(pointer["path"])
                assert not rel.is_absolute()
                assert ".." not in rel.parts
                sidecar_root = (lock_root / "locks").resolve()
                sidecar = (lock_root / rel).resolve()
                assert sidecar.is_relative_to(sidecar_root)
                graph = sidecar / "uv.lock"
                manifest = sidecar / "pyproject.toml"
                assert graph.is_file()
                assert manifest.is_file()
                assert pointer["digest"] == (
                    "sha256:" + hashlib.sha256(graph.read_bytes()).hexdigest()
                )
                pkg = backend.split(":", 1)[1]
                assert tomllib.loads(manifest.read_text())["project"][
                    "dependencies"
                ] == [f"{pkg}=={entry['version']}"]
                assert any(
                    item["name"] == pkg and item["version"] == entry["version"]
                    for item in tomllib.loads(graph.read_text())["package"]
                )
                continue
            if backend in version_only_backends or backend.startswith(
                version_only_prefixes
            ):
                continue
            request = config["tools"][tool]
            systems = request.get("os") if isinstance(request, dict) else None
            for plat in config["settings"]["lockfile_platforms"]:
                if systems and plat.split("-")[0] not in systems:
                    continue
                if not entry.get(f"platforms.{plat}", {}).get("url"):
                    missing.append(f"{tool}@{entry['version']}:{plat}")

    assert missing == []


def test_lint_repo_clean_and_catches_violations(tmp_path: Path) -> None:
    assert lint_repo(REPO_ROOT) == []

    repo = tmp_path / "repo"
    (repo / "reference/.config/mise").mkdir(parents=True)
    (repo / "manifest.toml").write_text(
        '[apps.missing]\nhome = [".present", ".missing"]\n',
    )
    (repo / "reference/.present").write_text("ok\n")
    (repo / "reference/.config/mise/config.toml").write_text(
        '[tools]\nfoo = "1.0"\n[tool_alias]\na = "npm:pkg"\nb = "npm:pkg"\n',
    )
    (repo / "reference/.private_secret").write_text("x\n")
    bad_home = "/" + "Users/someone/secret"
    (repo / "reference/notes.txt").write_text(f"path = {bad_home}\n")
    _init_git_repo(repo)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    # Untracked reference file must still fail manifest Git-tracked check.
    (repo / "reference/.missing").write_text("untracked\n")

    # Tracked in Git index but deleted from working tree must also fail lint.
    (repo / "reference/.present").unlink()

    errors = lint_repo(repo)
    joined = "\n".join(errors)
    assert "private file must not be tracked" in joined
    assert "absolute home path" in joined
    assert "missing tracked reference path reference/.present" in joined
    assert "missing tracked reference path reference/.missing" in joined
    assert "duplicate backend" in joined


def test_lint_shell_clean_and_catches_syntax_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    (repo / "shell/bash").mkdir(parents=True)
    (repo / "shell/zsh").mkdir(parents=True)
    (repo / "shell/bash/ok.bash").write_text("echo ok\n")
    (repo / "shell/zsh/ok.zsh").write_text("print -r -- ok\n")
    _init_git_repo(repo)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)

    # Full repo shell check runs in `mise run shell`; here test loud zsh skip + syntax error.
    assert (
        lint_shell(
            repo,
            executable_finder=lambda n: None if n == "zsh" else shutil.which(n),
        )
        == []
    )
    assert "SKIPPED zsh -n" in capsys.readouterr().err

    (repo / "shell/bash/broken.bash").write_text("if true; then\n")
    subprocess.run(["git", "add", "shell/bash/broken.bash"], cwd=repo, check=True)
    errors = lint_shell(repo)
    assert any("broken.bash" in err for err in errors)


def test_scan_secrets_clean_and_catches_tracked_only(tmp_path: Path) -> None:
    if shutil.which("gitleaks") is None:
        pytest.skip("gitleaks not installed")

    # Full repo secret scan runs in `mise run secrets`; here test tracked vs untracked behavior.
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    fake_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"

    # Untracked secret must be ignored by tracked-file scan.
    (repo / "clean.txt").write_text("hello\n")
    subprocess.run(["git", "add", "clean.txt"], cwd=repo, check=True)
    (repo / "untracked.env").write_text(f"TOKEN={fake_pat}\n")
    rc_clean, out_clean = scan_secrets(repo)
    assert rc_clean == 0, out_clean

    # Tracked file with an uncommitted working-tree leak must be caught.
    (repo / "clean.txt").write_text(f"TOKEN={fake_pat}\n")
    rc_leak, out_leak = scan_secrets(repo)
    assert rc_leak != 0
    assert "clean.txt" in out_leak


def test_scan_push_secrets_handles_delete_add_delete_and_new_branch(
    tmp_path: Path,
) -> None:
    if shutil.which("gitleaks") is None:
        pytest.skip("gitleaks not installed")

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    fake_pat = "ghp_" + "B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8s9"

    (repo / "app.txt").write_text("base\n")
    subprocess.run(["git", "add", "app.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Simulate remote tracking ref at base_sha.
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", base_sha],
        cwd=repo,
        check=True,
    )

    # Branch deletion (all-zero TO_REF) exits 0 immediately.
    rc_del, _ = scan_push_secrets(
        repo, from_ref=base_sha, to_ref="0" * 40, remote_name="origin"
    )
    assert rc_del == 0

    # Add secret then delete it in next commit (net tree diff == empty): MUST be caught!
    (repo / "app.txt").write_text(f"TOKEN={fake_pat}\n")
    subprocess.run(["git", "commit", "-q", "-am", "add secret"], cwd=repo, check=True)
    (repo / "app.txt").write_text("base\n")
    subprocess.run(["git", "commit", "-q", "-am", "rm secret"], cwd=repo, check=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    rc_range, out_range = scan_push_secrets(
        repo, from_ref=base_sha, to_ref=head_sha, remote_name="origin"
    )
    assert rc_range != 0
    assert "app.txt" in out_range

    # New branch push (all-zero FROM_REF) with remote_name scans unpushed commits only.
    rc_new, out_new = scan_push_secrets(
        repo, from_ref="0" * 40, to_ref=head_sha, remote_name="origin"
    )
    assert rc_new != 0
    assert "app.txt" in out_new

    # Already-pushed ref (nothing unpushed relative to origin) exits 0 cleanly.
    rc_noop, _ = scan_push_secrets(
        repo, from_ref="0" * 40, to_ref=base_sha, remote_name="origin"
    )
    assert rc_noop == 0


def test_commands_readme_and_bootstrap_docs() -> None:
    readme = (REPO_ROOT / "commands/README.md").read_text()
    for entry in sorted((REPO_ROOT / "commands").iterdir()):
        if (
            entry.is_file()
            and not entry.name.startswith(".")
            and os.access(entry, os.X_OK)
        ):
            assert f"[{entry.name}]" in readme, (
                f"{entry.name} missing from commands/README.md"
            )

    root_readme = (REPO_ROOT / "README.md").read_text()
    mise_tools = tomllib.loads((REPO_ROOT / "mise.toml").read_text())["tools"]
    for tool in mise_tools:
        assert tool in root_readme, f"{tool} missing from README.md bootstrap section"

    # Retired commands must not remain referenced in manual Zed configs.
    for zed_file in ("manual/zed/tasks.json", "manual/zed/keymap.json"):
        text = (REPO_ROOT / zed_file).read_text()
        assert "zed-image-paste" not in text, zed_file
        assert "pi-tmux" not in text, zed_file
