import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.generate import (
    GenerateAction,
    GenerateReport,
    GenerateResult,
    GenerateSpec,
    execute_generate,
    generate_next_commands,
    plan_generate,
    render_generate,
    shim_aware_finder,
)
from scripts.models import Status
from tests.conftest import run_module_inprocess


def _fake_tool(bin_dir: Path, name: str, body: str = "exit 0\n") -> None:
    tool_path = bin_dir / name
    tool_path.write_text(f"#!/bin/sh\n{body}")
    tool_path.chmod(0o755)


def test_generated_zsh_history_and_search_follow_mise_global_link(
    tmp_path: Path,
) -> None:
    if not (zsh := shutil.which("zsh")):
        pytest.skip("zsh is unavailable")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_tool(
        bin_dir,
        "atuin",
        """if [ "$1" = init ]; then
  /bin/cat <<'SCRIPT'
__atuin_search_cmd() {
    /bin/sh -c "PATH='$PATH' ATUIN_SESSION='' atuin search -i"
}
atuin history start
__atuin_search_cmd
SCRIPT
else printf 'path %s %s\\n' "$1" "$2"; fi
""",
    )
    installs = tmp_path / "installs/cargo-https-github-com-ipruning-atuin"
    for version in ("old", "new"):
        version_bin = installs / version / "bin"
        version_bin.mkdir(parents=True)
        _fake_tool(version_bin, "atuin", f'printf \'{version} %s %s\\n\' "$1" "$2"\n')
    repo = tmp_path / "repo"
    plan = plan_generate(
        repo,
        tmp_path,
        executable_finder={"atuin": str(bin_dir / "atuin")}.get,
        network=False,
    )
    assert execute_generate(plan, tmp_path).ok
    generated = repo / "generated/functions/_atuin.zsh"

    def history_and_search(use_shim: str = "0") -> list[str]:
        return subprocess.run(
            [zsh, "-fc", 'source "$1"', "zsh", str(generated)],
            env={
                "HOME": str(tmp_path),
                "MISE_DATA_DIR": str(tmp_path),
                "PATH": str(bin_dir),
                "DOTFILES_ATUIN_USE_SHIM": use_shim,
            },
            check=True,
            text=True,
            capture_output=True,
        ).stdout.splitlines()

    link = installs / "global"
    assert history_and_search() == ["path history start", "path search -i"]
    link.symlink_to("old")
    assert history_and_search() == ["old history start", "old search -i"]
    link.unlink()
    link.symlink_to("new")
    assert history_and_search() == ["new history start", "new search -i"]
    assert history_and_search("1") == ["path history start", "path search -i"]


def _git_plugin(target: Path) -> str:
    target.mkdir(parents=True, exist_ok=True)
    git = shutil.which("git")
    assert git is not None

    def run(*arguments: str) -> str:
        completed = subprocess.run(
            [git, "-C", str(target), *arguments],
            check=True,
            capture_output=True,
            text=True,
        )
        return completed.stdout.strip()

    run("init", "--quiet")
    (target / "fzf-tab.plugin.zsh").write_text("# plugin fixture\n")
    run("add", "fzf-tab.plugin.zsh")
    run(
        "-c",
        "user.name=Runtime Test",
        "-c",
        "user.email=runtime-test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "test: add plugin fixture",
    )
    return run("rev-parse", "HEAD")


def _run_runtime(
    repo_root: Path,
    home: Path,
    bin_dir: Path,
    *arguments: str,
    use_subprocess: bool = False,
) -> subprocess.CompletedProcess[str]:
    mise = bin_dir / "mise"
    canonical_mise = home / ".local/bin/mise"
    if mise.is_file() and not canonical_mise.exists():
        canonical_mise.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(mise, canonical_mise)
    cli_args = ("--repo-root", str(repo_root), *arguments)
    if use_subprocess:
        environment = os.environ.copy()
        environment["HOME"] = str(home)
        environment["PATH"] = str(bin_dir)
        return subprocess.run(
            [sys.executable, "-m", "scripts.generate", *cli_args],
            cwd=Path(__file__).resolve().parents[1],
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
    return run_module_inprocess(
        "generate",
        home,
        *cli_args,
        env_updates={"PATH": str(bin_dir)},
    )


def test_generate_previews_owned_refresh_by_default_without_writing(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    for name in ("mise", "starship", "atuin", "codex", "git", "bat"):
        _fake_tool(bin_dir, name)

    completed = _run_runtime(
        repo_root,
        home,
        bin_dir,
        "--json",
        use_subprocess=True,
    )

    assert completed.returncode == 0
    document = json.loads(completed.stdout)
    assert document["schema_version"] == 1
    assert document["operation"] == "generate"
    assert document["apply"] is False
    steps = {step["name"]: step for step in document["steps"]}
    assert steps["function.mise-bash"]["action"] == "generate"
    assert steps["function.starship"]["status"] == "planned"
    assert steps["function.atuin"]["status"] == "planned"
    assert steps["completion.codex"]["action"] == "generate"
    assert steps["completion.mise"]["action"] == "generate"
    assert steps["completion.op"]["status"] == "skipped"
    assert steps["plugin.fzf-tab"]["action"] == "clone"
    assert (
        steps["plugin.fzf-tab"]["revision"]
        == "24105b15714bfec37989ed5c5b6e60f572253019"
    )
    assert steps["plugin.zsh-autosuggestions"]["action"] == "clone"
    assert steps["plugin.fast-syntax-highlighting"]["action"] == "clone"
    assert steps["bat.cache"]["status"] == "planned"
    assert steps["zsh.compdump"]["status"] == "skipped"
    assert steps["zsh.compdump"]["target"] == str(home / ".zcompdump*")
    assert document["summary"] == {"planned": 12, "skipped": 12}
    assert not (repo_root / "generated").exists()


def test_generate_text_preview_exposes_pinned_revision(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(bin_dir, "git")

    completed = _run_runtime(repo_root, home, bin_dir)

    assert completed.returncode == 0
    assert "revision=24105b15714bfec37989ed5c5b6e60f572253019" in completed.stdout


def test_generate_refuses_symlinked_owned_directories(tmp_path: Path) -> None:
    cases = (
        (Path("generated"), ()),
        (Path("generated/functions"), ()),
        (Path("generated/completions"), ()),
        (Path("generated/plugins"), ()),
    )
    for relative_path, extra_arguments in cases:
        case_root = tmp_path / relative_path.as_posix().replace("/", "-")
        repo_root = case_root / "dotfiles"
        home = case_root / "home"
        bin_dir = case_root / "bin"
        outside = case_root / "outside"
        home.mkdir(parents=True)
        bin_dir.mkdir()
        outside.mkdir()
        symlink = repo_root / relative_path
        symlink.parent.mkdir(parents=True, exist_ok=True)
        symlink.symlink_to(outside, target_is_directory=True)

        completed = _run_runtime(
            repo_root,
            home,
            bin_dir,
            *extra_arguments,
            "--offline",
            "--apply",
            "--json",
        )

        assert completed.returncode == 1
        document = json.loads(completed.stdout)
        assert document["apply"] is True
        assert document["ok"] is False
        assert len(document["steps"]) == 1
        result = document["steps"][0]
        assert result["action"] == "validate"
        assert result["status"] == "failed"
        assert "directory is a symlink" in result["reason"]
        assert not any(outside.iterdir())


def test_generate_offline_apply_generates_and_removes_owned_shell_files(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    completions = repo_root / "generated/completions"
    completions.mkdir(parents=True)
    home.mkdir()
    bin_dir.mkdir()
    stale_completion = completions / "_op"
    stale_completion.write_text("stale\n")
    compdump = home / ".zcompdump-test"
    compdump.write_text("cache\n")
    for name in ("mise", "starship", "atuin", "codex"):
        _fake_tool(bin_dir, name, f"printf 'generated by {name}: %s\\n' \"$*\"\n")

    completed = _run_runtime(
        repo_root,
        home,
        bin_dir,
        "--offline",
        "--apply",
        "--json",
    )

    assert completed.returncode == 0
    document = json.loads(completed.stdout)
    assert document["apply"] is True
    assert document["ok"] is True
    results = {step["name"]: step for step in document["steps"]}
    assert results["function.mise-bash"]["status"] == "succeeded"
    assert results["completion.codex"]["status"] == "succeeded"
    assert results["completion.mise"]["status"] == "succeeded"
    assert results["completion.op"]["action"] == "remove"
    assert results["completion.op"]["status"] == "succeeded"
    assert results["plugin.fzf-tab"]["status"] == "skipped"
    assert document["summary"] == {"skipped": 14, "succeeded": 10}
    assert (
        (repo_root / "generated/functions/_mise.bash")
        .read_text()
        .endswith("generated by mise: activate bash\n")
    )
    assert (
        (repo_root / "generated/functions/_mise.nu")
        .read_text()
        .endswith("generated by mise: activate nu\n")
    )
    assert (completions / "_codex").read_text() == (
        "generated by codex: completion zsh\n"
    )
    assert not stale_completion.exists()
    assert not compdump.exists()


def test_generate_generates_mise_activation_with_the_canonical_binary(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    canonical_bin = home / ".local/bin"
    canonical_bin.mkdir(parents=True)
    _fake_tool(
        canonical_bin,
        "mise",
        "printf 'bound to %s\\n' \"$0\"\n",
    )
    _fake_tool(bin_dir, "mise", "printf 'wrong mise\\n'\n")

    completed = _run_runtime(
        repo_root,
        home,
        bin_dir,
        "--offline",
        "--apply",
        "--json",
    )

    assert completed.returncode == 0
    document = json.loads(completed.stdout)
    mise_step = next(
        step for step in document["steps"] if step["name"] == "function.mise-bash"
    )
    canonical_mise = canonical_bin / "mise"
    assert mise_step["command"] == [str(canonical_mise), "activate", "bash"]
    assert (
        (repo_root / "generated/functions/_mise.bash")
        .read_text()
        .endswith(f"bound to {canonical_mise}\n")
    )


def test_generate_removes_atuin_function_when_host_tool_is_unavailable(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    functions = repo_root / "generated/functions"
    functions.mkdir(parents=True)
    (functions / "_atuin.zsh").write_text("previously generated\n")

    completed = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply", "--json")

    assert completed.returncode == 0
    document = json.loads(completed.stdout)
    results = {step["name"]: step for step in document["steps"]}
    assert results["function.atuin"]["action"] == "remove"
    assert not (functions / "_atuin.zsh").exists()


@pytest.mark.parametrize("capture_output", [False, True])
def test_generate_timeout_reports_failure_and_runs_later_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture_output: bool
) -> None:
    spec = GenerateSpec(
        name="timeout",
        tool=None,
        command=("timeout-cmd",),
        timeout_seconds=2,
    )
    later = GenerateSpec(
        name="later",
        tool=None,
        command=("later-cmd",),
    )
    plan = GenerateReport(
        apply=False,
        results=tuple(
            GenerateResult(step, Status.PLANNED, GenerateAction.RUN)
            for step in (spec, later)
        ),
    )
    calls: list[str] = []

    def fake_run_command(
        active_spec: GenerateSpec, _home: Path, *, capture_output: bool
    ):
        calls.append(active_spec.name)
        if active_spec.name == "timeout":
            raise subprocess.TimeoutExpired(
                active_spec.command, active_spec.timeout_seconds
            )
        return subprocess.CompletedProcess(active_spec.command, 0, "", "")

    monkeypatch.setattr("scripts.generate.run_command", fake_run_command)

    report = execute_generate(plan, tmp_path, capture_output=capture_output)

    assert report.ok is False
    assert report.results[0].status is Status.FAILED
    assert report.results[0].reason == "timed out after 2s"
    assert report.results[1].status is Status.SUCCEEDED
    assert calls == ["timeout", "later"]


def test_generate_failed_preview_does_not_suggest_apply(tmp_path: Path, capsys) -> None:
    planned = GenerateResult(
        GenerateSpec(name="planned", tool=None, target=tmp_path / "planned"),
        Status.PLANNED,
        GenerateAction.GENERATE,
    )
    failed = GenerateResult(
        GenerateSpec(name="failed", tool=None, target=tmp_path / "failed"),
        Status.FAILED,
        GenerateAction.CLONE,
        "target is not a Git checkout",
    )

    report = GenerateReport(False, (planned, failed))
    assert generate_next_commands(report) == ()
    render_generate(report)
    output = capsys.readouterr()
    assert "target is not a Git checkout" in output.err
    assert "Resolve preview failures" in output.out
    assert "--apply" not in output.out
    assert "Next:" not in output.out


def test_generate_failed_clone_never_publishes_partial_checkout(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    target = repo_root / "generated/plugins/example"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(
        bin_dir,
        "git",
        'for final_argument do :; done\n/bin/mkdir -p "$final_argument/.git"\nexit 7\n',
    )
    monkeypatch.setenv("PATH", str(bin_dir))
    spec = GenerateSpec(
        name="plugin.example",
        tool="git",
        target=target,
        source="https://example.invalid/example.git",
        command=(
            "git",
            "clone",
            "--depth=1",
            "https://example.invalid/example.git",
            str(target),
        ),
    )
    report = execute_generate(
        GenerateReport(
            apply=False,
            results=(
                GenerateResult(
                    spec,
                    Status.PLANNED,
                    GenerateAction.CLONE,
                ),
            ),
        ),
        home,
    )

    assert report.ok is False
    assert report.results[0].exit_code == 7
    assert not target.exists()
    assert not list(target.parent.glob(".example.clone-*"))
    next_plan = plan_generate(
        repo_root,
        home,
        executable_finder=lambda tool: str(bin_dir / tool) if tool == "git" else None,
    )
    next_result = next(
        result for result in next_plan.results if result.spec.name == "plugin.fzf-tab"
    )
    assert next_result.action is GenerateAction.CLONE


def test_generate_successful_clone_atomically_publishes_checkout(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    target = repo_root / "generated/plugins/example"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(
        bin_dir,
        "git",
        'if [ "$1" = "clone" ]; then\n'
        "  for final_argument do :; done\n"
        '  /bin/mkdir -p "$final_argument/.git"\n'
        'elif [ "$1" = "-C" ] && [ "$3" = "checkout" ] && '
        '[ "$4" = "--detach" ] && '
        '[ "$5" = "0123456789abcdef0123456789abcdef01234567" ]; then\n'
        '  printf "%s\\n" "$5" >"$2/.checked-out-revision"\n'
        '  printf "checkout\\n" >"$2/plugin.zsh"\n'
        'elif [ "$3" = "rev-parse" ]; then\n'
        '  /bin/cat "$2/.checked-out-revision"\n'
        "else\n"
        "  exit 9\n"
        "fi\n",
    )
    monkeypatch.setenv("PATH", str(bin_dir))
    spec = GenerateSpec(
        name="plugin.example",
        tool="git",
        target=target,
        command=("git", "clone", "https://example.invalid/example.git", str(target)),
        revision="0123456789abcdef0123456789abcdef01234567",
    )
    report = execute_generate(
        GenerateReport(
            apply=False,
            results=(
                GenerateResult(
                    spec,
                    Status.PLANNED,
                    GenerateAction.CLONE,
                ),
            ),
        ),
        home,
    )

    assert report.ok is True
    assert (target / ".git").is_dir()
    assert (target / "plugin.zsh").read_text() == "checkout\n"
    assert (target / ".checked-out-revision").read_text().strip() == (
        "0123456789abcdef0123456789abcdef01234567"
    )
    assert not list(target.parent.glob(".example.clone-*"))


def test_generate_failed_update_verification_reports_state_without_rollback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    target = tmp_path / "generated/plugins/example"
    old_revision = "1111111111111111111111111111111111111111"
    new_revision = "2222222222222222222222222222222222222222"
    home.mkdir()
    bin_dir.mkdir()
    (target / ".git").mkdir(parents=True)
    (target / ".checked-out-revision").write_text(f"{old_revision}\n")
    _fake_tool(
        bin_dir,
        "git",
        'if [ "$1" = "-C" ] && [ "$3" = "fetch" ]; then\n'
        "  exit 0\n"
        'elif [ "$1" = "-C" ] && [ "$3" = "checkout" ]; then\n'
        '  if [ "$5" = "2222222222222222222222222222222222222222" ]; then\n'
        '    printf "wrong-revision\\n" >"$2/.checked-out-revision"\n'
        "  else\n"
        '    printf "%s\\n" "$5" >"$2/.checked-out-revision"\n'
        "  fi\n"
        'elif [ "$1" = "-C" ] && [ "$3" = "status" ]; then\n'
        "  exit 0\n"
        'elif [ "$1" = "-C" ] && [ "$3" = "rev-parse" ]; then\n'
        '  /bin/cat "$2/.checked-out-revision"\n'
        "else\n"
        "  exit 9\n"
        "fi\n",
    )
    monkeypatch.setenv("PATH", str(bin_dir))
    spec = GenerateSpec(
        name="plugin.example",
        tool="git",
        target=target,
        command=(
            "git",
            "-C",
            str(target),
            "fetch",
            "--depth=1",
            "origin",
            new_revision,
        ),
        revision=new_revision,
    )

    report = execute_generate(
        GenerateReport(
            apply=False,
            results=(
                GenerateResult(
                    spec,
                    Status.PLANNED,
                    GenerateAction.UPDATE,
                ),
            ),
        ),
        home,
    )

    assert report.ok is False
    assert "revision mismatch" in (report.results[0].reason or "")
    assert f"target revision: {new_revision}" in (report.results[0].reason or "")
    assert "actual revision: wrong-revision" in (report.results[0].reason or "")
    assert f"path: {target}" in (report.results[0].reason or "")
    assert "action: inspect the plugin checkout" in (report.results[0].reason or "")
    assert (target / ".checked-out-revision").read_text().strip() == "wrong-revision"


def test_generate_human_mode_announces_work_and_reports_failure_to_stderr(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(bin_dir, "mise", "exit 7\n")
    _fake_tool(bin_dir, "codex", "printf 'codex completion\\n'\n")

    completed = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply")

    assert completed.returncode == 1
    assert completed.stdout.splitlines()[0] == (
        f"RUN function.mise-bash: {home}/.local/bin/mise activate bash -> "
        f"{repo_root}/generated/functions/_mise.bash"
    )
    assert "[function.mise-bash] FAIL command exited 7" in completed.stderr
    assert (repo_root / "generated/completions/_codex").read_text() == (
        "codex completion\n"
    )


def test_generate_announces_the_exact_compdump_pattern(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    (home / ".zcompdump-test").write_text("cache\n")
    _fake_tool(bin_dir, "codex", "printf 'completion\n'\n")

    completed = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply")

    assert completed.returncode == 0
    assert (
        f"RUN zsh.compdump: remove {home}/.zcompdump*" in completed.stdout.splitlines()
    )
    assert not (home / ".zcompdump-test").exists()


def test_generate_human_preview_shows_commands_and_targets(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(bin_dir, "codex")

    completed = _run_runtime(repo_root, home, bin_dir, "--offline")

    assert completed.returncode == 0
    assert (
        f"PLANNED   completion.codex: {bin_dir}/codex completion zsh -> "
        f"{repo_root}/generated/completions/_codex"
    ) in completed.stdout
    apply_command = shlex.join(
        (
            "mise",
            "run",
            "generate",
            "--",
            "--repo-root",
            str(repo_root),
            "--offline",
            "--apply",
        ),
    )
    assert f"Next:\n  {apply_command}\n" in completed.stdout


def test_generate_preview_does_not_suggest_apply_when_every_step_is_skipped(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()

    completed = _run_runtime(repo_root, home, bin_dir, "--offline")

    assert completed.returncode == 0
    assert "No generate steps are available" in completed.stdout
    assert "--apply" not in completed.stdout


def test_generate_surfaces_operational_output_but_keeps_json_on_stdout(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(
        bin_dir,
        "bat",
        "printf 'cache rebuilt\\n'\nprintf 'cache note\\n' >&2\n",
    )

    human = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply")
    machine = _run_runtime(
        repo_root,
        home,
        bin_dir,
        "--offline",
        "--apply",
        "--json",
    )

    assert human.returncode == 0
    assert "cache rebuilt" in human.stdout
    assert "cache note" in human.stderr
    assert machine.returncode == 0
    assert json.loads(machine.stdout)["ok"] is True
    assert "[bat.cache] cache rebuilt" in machine.stderr
    assert "[bat.cache] cache note" in machine.stderr


def test_generate_json_keeps_captured_failure_detail(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(bin_dir, "bat", "printf 'cache failed\\n' >&2\nexit 7\n")

    completed = _run_runtime(
        repo_root,
        home,
        bin_dir,
        "--offline",
        "--apply",
        "--json",
    )

    result = next(
        step
        for step in json.loads(completed.stdout)["steps"]
        if step["name"] == "bat.cache"
    )
    assert completed.returncode == 1
    assert result["reason"] == "command exited 7: cache failed"
    assert result["exit_code"] == 7
    assert "[bat.cache] cache failed" in completed.stderr


def test_generate_partial_apply_keeps_exit_code_and_restart_handoff(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(bin_dir, "mise", "exit 7\n")
    _fake_tool(bin_dir, "codex", "printf 'codex completion\\n'\n")

    machine = _run_runtime(
        repo_root,
        home,
        bin_dir,
        "--offline",
        "--apply",
        "--json",
    )
    (repo_root / "generated/completions/_codex").unlink()
    human = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply")

    document = json.loads(machine.stdout)
    failed = next(
        step for step in document["steps"] if step["name"] == "function.mise-bash"
    )
    assert machine.returncode == 1
    assert failed["exit_code"] == 7
    assert document["shell_restart_required"] is True
    assert document["next"] == []
    assert human.returncode == 1
    assert (
        "Regenerated shell integrations are not active in existing shells."
        in human.stdout
    )
    assert "Restart the affected shell; for Zsh" in human.stdout
    assert "Next:" not in human.stdout


def _setup_mise_cache_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, Path, Path, Path, Path, dict[str, str]]:
    mise = shutil.which("mise")
    if mise is None:
        raise AssertionError("mise is required to verify this repository")
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    global_node = tmp_path / "global-node"
    project_node = tmp_path / "project-node"
    bin_dir = global_node / "bin"
    fallback_bin = tmp_path / "host-bin"
    project = home / "project"
    home.mkdir()
    project.mkdir()
    for directory, label in (
        (bin_dir, "global-node"),
        (project_node / "bin", "project-node"),
        (fallback_bin, "host-node"),
    ):
        directory.mkdir(parents=True)
        _fake_tool(directory, "node", f"printf '{label}\\n'\n")
    (bin_dir / "mise").symlink_to(Path(mise).resolve())
    isolated_environment = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "MISE_CONFIG_DIR": str(home / ".config/mise"),
        "MISE_DATA_DIR": str(home / ".local/share/mise"),
        "MISE_CACHE_DIR": str(home / ".cache/mise"),
        "MISE_STATE_DIR": str(home / ".local/state/mise"),
        "MISE_TRUSTED_CONFIG_PATHS": str(tmp_path),
    }
    for key, value in isolated_environment.items():
        monkeypatch.setenv(key, value)
    config = home / ".config/mise/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[tools]\nnode = "path:{global_node}"\n[settings]\nauto_install = false\n'
    )
    (project / "mise.toml").write_text(f'[tools]\nnode = "path:{project_node}"\n')
    completed = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply", "--json")
    assert completed.returncode == 0, completed.stderr
    return (
        repo_root,
        home,
        bin_dir,
        project_node,
        fallback_bin,
        project,
        isolated_environment,
    )


def test_generate_mise_cache_uses_the_consuming_shell_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shell_executable = shutil.which("bash")
    if shell_executable is None:
        pytest.skip("bash is not installed")
    (
        repo_root,
        home,
        bin_dir,
        project_node,
        fallback_bin,
        project,
        isolated_environment,
    ) = _setup_mise_cache_fixture(tmp_path, monkeypatch)

    activation = repo_root / "generated/functions/_mise.bash"
    baseline_path = f"{fallback_bin}:/usr/bin:/bin"
    # mise also makes its canonical executable available before saving PATH.
    original_path = f"{home / '.local/bin'}:{baseline_path}"
    probe = 'source "$1"; printf "%s\\n" "$__MISE_ORIG_PATH"; command -v node; node'
    consumed = subprocess.run(
        [
            shell_executable,
            "-c",
            (
                f'{probe}; "$2" -c {shlex.quote(probe)} nested "$1"; '
                'cd "$3"; _mise_hook; command -v node; node'
            ),
            "fresh",
            str(activation),
            shell_executable,
            str(project),
        ],
        cwd=home,
        env={**isolated_environment, "PATH": baseline_path},
        check=False,
        capture_output=True,
        text=True,
    )

    assert consumed.returncode == 0, consumed.stderr
    assert consumed.stdout.splitlines() == [
        original_path,
        str(bin_dir / "node"),
        "global-node",
        original_path,
        str(bin_dir / "node"),
        "global-node",
        str(project_node / "bin/node"),
        "project-node",
    ]


def test_generate_nu_mise_cache_uses_the_consuming_shell_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nu = shutil.which("nu")
    if nu is None:
        pytest.skip("nu is not installed")
    (
        repo_root,
        home,
        bin_dir,
        project_node,
        fallback_bin,
        project,
        isolated_environment,
    ) = _setup_mise_cache_fixture(tmp_path, monkeypatch)

    activation = repo_root / "generated/functions/_mise.nu"
    baseline_path = f"{fallback_bin}:/usr/bin:/bin"
    script = (
        f"source {json.dumps(str(activation))}\n"
        "print $env.__MISE_ORIG_PATH\n"
        "mise_hook\n"
        "print (which node | get path.0)\n"
        f"cd {json.dumps(str(project))}\n"
        "mise_hook\n"
        "print (which node | get path.0)\n"
    )
    consumed = subprocess.run(
        [nu, "--no-config-file", "-c", script],
        cwd=home,
        env={**isolated_environment, "PATH": baseline_path},
        check=False,
        capture_output=True,
        text=True,
    )

    assert consumed.returncode == 0, consumed.stderr
    assert consumed.stdout.splitlines() == [
        baseline_path,
        str(bin_dir / "node"),
        str(project_node / "bin/node"),
    ]


def test_generate_refuses_to_clobber_non_git_plugin_dirs(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(bin_dir, "git")
    (repo_root / "generated/plugins/fzf-tab").mkdir(parents=True)

    completed = _run_runtime(repo_root, home, bin_dir, "--json")

    assert completed.returncode == 1
    steps = {step["name"]: step for step in json.loads(completed.stdout)["steps"]}
    assert steps["plugin.fzf-tab"]["status"] == "failed"
    assert "not a Git checkout" in steps["plugin.fzf-tab"]["reason"]


def test_generate_refuses_symlinked_plugin_targets(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(bin_dir, "git")
    # A leftover symlink to an external checkout that has its own .git.
    external = tmp_path / "external-fzf-tab"
    (external / ".git").mkdir(parents=True)
    (external / "sentinel").write_text("do not touch\n")
    plugins = repo_root / "generated/plugins"
    plugins.mkdir(parents=True)
    (plugins / "fzf-tab").symlink_to(external)

    completed = _run_runtime(repo_root, home, bin_dir, "--json")

    assert completed.returncode == 1
    steps = {step["name"]: step for step in json.loads(completed.stdout)["steps"]}
    assert steps["plugin.fzf-tab"]["status"] == "failed"
    assert "symlink" in steps["plugin.fzf-tab"]["reason"]
    # The external checkout must be left untouched (no git pull ran there).
    assert (external / "sentinel").read_text() == "do not touch\n"
    assert (plugins / "fzf-tab").is_symlink()


def test_generate_refuses_symlinked_git_metadata(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    home.mkdir()
    plugin = repo_root / "generated/plugins/fzf-tab"
    external_plugin_git = tmp_path / "external-plugin.git"
    plugin.mkdir(parents=True)
    external_plugin_git.mkdir()
    (external_plugin_git / "sentinel").write_text("do not touch\n")
    (plugin / ".git").symlink_to(external_plugin_git)

    report = plan_generate(
        repo_root,
        home,
        executable_finder=lambda tool: f"/fake/{tool}",
        network=True,
    )

    results = {result.spec.name: result for result in report.results}
    assert report.ok is False
    assert results["plugin.fzf-tab"].status is Status.FAILED
    assert "Git metadata is a symlink" in (results["plugin.fzf-tab"].reason or "")
    assert (external_plugin_git / "sentinel").read_text() == "do not touch\n"


@pytest.mark.parametrize(
    ("kind", "expected_error"),
    [
        ("symlink", "Git metadata is a symlink"),
        ("gitdir_file", "Git metadata is not a directory"),
    ],
)
def test_generate_rechecks_plugin_git_metadata_before_update(
    tmp_path: Path, kind: str, expected_error: str
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    plugin = repo_root / "generated/plugins/fzf-tab"
    external_git = tmp_path / "external-plugin.git"
    home.mkdir()
    _git_plugin(plugin)
    external_git.mkdir()
    (external_git / "sentinel").write_text("do not touch\n")
    plan = plan_generate(
        repo_root,
        home,
        executable_finder=lambda tool: f"/fake/{tool}" if tool == "git" else None,
        network=True,
    )
    plugin_step = next(
        item for item in plan.results if item.spec.name == "plugin.fzf-tab"
    )
    plan = GenerateReport(
        apply=plan.apply,
        results=(plugin_step,),
        generated_root=plan.generated_root,
    )

    def replace_git_metadata(spec: GenerateSpec, _action: GenerateAction) -> None:
        if spec.name != "plugin.fzf-tab":
            return
        shutil.rmtree(plugin / ".git")
        if kind == "symlink":
            (plugin / ".git").symlink_to(external_git)
        else:
            (plugin / ".git").write_text(f"gitdir: {external_git}\n")

    report = execute_generate(plan, home, on_start=replace_git_metadata)

    result = next(item for item in report.results if item.spec.name == "plugin.fzf-tab")
    assert result.status is Status.FAILED
    assert expected_error in (result.reason or "")
    assert (external_git / "sentinel").read_text() == "do not touch\n"
    assert (
        (plugin / ".git").is_symlink()
        if kind == "symlink"
        else (plugin / ".git").is_file()
    )


def test_generate_rechecks_owned_directories_immediately_before_execution(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    outside = tmp_path / "outside"
    home.mkdir()
    bin_dir.mkdir()
    outside.mkdir()
    _fake_tool(bin_dir, "mise", "printf 'generated output\\n'\n")
    canonical_mise = home / ".local/bin/mise"
    canonical_mise.parent.mkdir(parents=True)
    shutil.copy2(bin_dir / "mise", canonical_mise)
    plan = plan_generate(
        repo_root,
        home,
        executable_finder=lambda tool: str(bin_dir / tool) if tool == "mise" else None,
        network=False,
    )

    replaced = False

    def replace_owned_directory(spec: GenerateSpec, _action: GenerateAction) -> None:
        nonlocal replaced
        if replaced or spec.name != "function.mise-bash":
            return
        functions = repo_root / "generated/functions"
        functions.parent.mkdir(parents=True)
        functions.symlink_to(outside, target_is_directory=True)
        replaced = True

    report = execute_generate(plan, home, on_start=replace_owned_directory)

    result = next(
        item for item in report.results if item.spec.name == "function.mise-bash"
    )
    assert result.status is Status.FAILED
    assert "directory is a symlink" in (result.reason or "")
    assert not any(outside.iterdir())


def test_generate_keeps_old_output_when_generator_prints_nothing(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    functions = repo_root / "generated/functions"
    functions.mkdir(parents=True)
    (functions / "_mise.bash").write_text("previous good output\n")
    _fake_tool(bin_dir, "mise", "exit 0\n")

    completed = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply", "--json")

    assert completed.returncode == 1
    steps = {step["name"]: step for step in json.loads(completed.stdout)["steps"]}
    assert steps["function.mise-bash"]["status"] == "failed"
    assert (functions / "_mise.bash").read_text() == "previous good output\n"


def test_shim_aware_finder_rejects_stale_mise_shims(
    tmp_path: Path,
    monkeypatch,
) -> None:
    data_dir = tmp_path / "mise-data"
    shims = data_dir / "shims"
    shims.mkdir(parents=True)
    monkeypatch.setenv("MISE_DATA_DIR", str(data_dir))
    for name in ("stale-tool", "good-tool"):
        _fake_tool(shims, name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_tool(
        bin_dir,
        "mise",
        'case "$2" in good-tool) exit 0 ;; *) exit 1 ;; esac\n',
    )
    _fake_tool(bin_dir, "plain-tool")
    executables = {
        "mise": str(bin_dir / "mise"),
        "stale-tool": str(shims / "stale-tool"),
        "good-tool": str(shims / "good-tool"),
        "plain-tool": str(bin_dir / "plain-tool"),
    }

    finder = shim_aware_finder(executables.get)

    assert finder("stale-tool") is None
    assert finder("good-tool") == str(shims / "good-tool")
    assert finder("plain-tool") == str(bin_dir / "plain-tool")


def test_shim_without_reachable_mise_counts_as_absent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    data_dir = tmp_path / "mise-data"
    shims = data_dir / "shims"
    shims.mkdir(parents=True)
    monkeypatch.setenv("MISE_DATA_DIR", str(data_dir))
    _fake_tool(shims, "orphan-tool")

    finder = shim_aware_finder({"orphan-tool": str(shims / "orphan-tool")}.get)

    assert finder("orphan-tool") is None


def test_generate_generates_with_native_tool_behind_stale_mise_shim(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo_root = tmp_path / "dotfiles"
    data_dir = home / ".local/share/mise"
    shims = data_dir / "shims"
    shims.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_tool(bin_dir, "mise", "exit 1\n")
    _fake_tool(shims, "codex", "exit 99\n")
    _fake_tool(bin_dir, "codex", "printf '# native completion\\n'\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MISE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PATH", os.pathsep.join((str(shims), str(bin_dir))))

    plan = plan_generate(repo_root, home, network=False)
    completion = next(
        result for result in plan.results if result.spec.name == "completion.codex"
    )
    assert completion.spec.command[0] == str(bin_dir / "codex")
    report = execute_generate(plan, home)

    assert report.ok
    assert (repo_root / "generated/completions/_codex").read_text() == (
        "# native completion\n"
    )


def test_generate_repeat_preserves_outputs_and_completion_cache(tmp_path: Path) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _fake_tool(bin_dir, "mise", "printf '# activation: %s\\n' \"$*\"\n")
    _fake_tool(bin_dir, "codex", "printf '# completion\\n'\n")
    first = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply", "--json")
    assert first.returncode == 0, first.stderr
    outputs = list((repo_root / "generated/functions").iterdir()) + list(
        (repo_root / "generated/completions").iterdir()
    )
    original = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in outputs}
    compdump = home / ".zcompdump-test"
    compdump.write_text("valid cache\n")

    repeated = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply", "--json")

    assert repeated.returncode == 0, repeated.stderr
    document = json.loads(repeated.stdout)
    assert document["shell_restart_required"] is False
    assert all(
        (path.read_bytes(), path.stat().st_mtime_ns) == state
        for path, state in original.items()
    )
    assert compdump.read_text() == "valid cache\n"
    assert (
        next(step for step in document["steps"] if step["name"] == "zsh.compdump")[
            "status"
        ]
        == "unchanged"
    )

    _fake_tool(bin_dir, "codex", "printf '# changed completion\\n'\n")
    changed = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply", "--json")
    assert changed.returncode == 0, changed.stderr
    assert not compdump.exists()
    assert json.loads(changed.stdout)["shell_restart_required"] is True


def test_generate_pinned_plugin_skips_fetch_and_preserves_dirty_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    home.mkdir()
    plugin = repo_root / "generated/plugins/fzf-tab"
    revision = _git_plugin(plugin)
    monkeypatch.setattr(
        "scripts.generate.PLUGIN_SPECS",
        (
            (
                "fzf-tab",
                "https://example.invalid/must-not-fetch.git",
                revision,
                "fzf-tab.plugin.zsh",
            ),
        ),
    )
    finder = {"git": shutil.which("git")}.get
    current_plan = plan_generate(repo_root, home, executable_finder=finder)
    current = next(
        item for item in current_plan.results if item.spec.name == "plugin.fzf-tab"
    )
    assert current.status is Status.UNCHANGED
    assert "current" in (current.reason or "")
    report = execute_generate(
        GenerateReport(False, (current,), repo_root / "generated"), home
    )
    assert report.ok

    entrypoint = plugin / "fzf-tab.plugin.zsh"
    entrypoint.write_text("# local edit\n")
    dirty_plan = plan_generate(repo_root, home, executable_finder=finder)
    dirty = next(
        item for item in dirty_plan.results if item.spec.name == "plugin.fzf-tab"
    )
    assert dirty.status is Status.FAILED
    assert "local changes" in (dirty.reason or "")
    dirty_report = execute_generate(
        GenerateReport(False, (dirty,), repo_root / "generated"), home
    )
    assert not dirty_report.ok
    assert entrypoint.read_text() == "# local edit\n"


@pytest.mark.parametrize("shell", ["bash", "nu"])
def test_generate_activation_uses_host_selected_mise_and_guards_missing_owner(
    tmp_path: Path,
    shell: str,
) -> None:
    shell_executable = shutil.which(shell)
    if shell_executable is None:
        pytest.skip(f"{shell} is not installed")
    repo_root = tmp_path / "dotfiles"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    policy = home / ".config/dotfiles/policy.toml"
    policy.parent.mkdir(parents=True)
    system_bin = tmp_path / "system/bin"
    system_bin.mkdir(parents=True)
    _fake_tool(
        system_bin,
        "mise",
        """if [ "$2" = nu ]; then
  printf 'export-env { $env.RUNTIME_GUARD_TEST = "loaded" }\\n'
else
  printf 'export RUNTIME_GUARD_TEST=loaded\\n'
fi
""",
    )
    canonical = system_bin / "mise"
    policy.write_text(f'mode = "managed"\nmise_path = "{canonical}"\n')
    generated = _run_runtime(repo_root, home, bin_dir, "--offline", "--apply", "--json")
    assert generated.returncode == 0, generated.stderr
    artifact = repo_root / f"generated/functions/_mise.{shell}"
    if shell == "nu":
        command = f'source "{artifact}"; $env.RUNTIME_GUARD_TEST? | default "absent"'
        invocation = [shell_executable, "--no-config-file", "-c", command]
    else:
        command = 'source "$1"; result=$?; printf "%s:%s\\n" "$result" "${RUNTIME_GUARD_TEST:-absent}"'
        invocation = [shell_executable, "-c", command, "guard-test", str(artifact)]
    environment = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    available = subprocess.run(
        invocation, env=environment, capture_output=True, text=True, check=False
    )
    assert available.returncode == 0, available.stderr
    assert available.stdout.strip() == ("loaded" if shell == "nu" else "0:loaded")

    canonical.unlink()
    missing = subprocess.run(
        invocation, env=environment, capture_output=True, text=True, check=False
    )
    assert missing.returncode == 0, missing.stderr
    assert missing.stdout.strip() == ("absent" if shell == "nu" else "1:absent")


def test_guarded_activation_drops_baked_path_and_guards_starship_binary():
    from scripts.generate_commands import guarded_activation
    from scripts.generate_models import GenerateSpec

    mise = guarded_activation(
        GenerateSpec(
            "function.mise-bash", "mise", command=("/bin/mise", "activate", "bash")
        ),
        "export __MISE_ORIG_PATH='/baked/orig'\n"
        "export PATH='/repo/.venv/bin:/old/install/bin'\n"
        'if [ -z "${__MISE_ORIG_PATH:-}" ]; then\n'
        '\texport __MISE_ORIG_PATH="$PATH"\n'
        "fi\n",
    )
    assert "/baked/orig" not in mise and "/repo/.venv" not in mise
    assert '\texport __MISE_ORIG_PATH="$PATH"\n' in mise

    nu = guarded_activation(
        GenerateSpec(
            "function.mise-nu", "mise", command=("/bin/mise", "activate", "nu")
        ),
        "def --env update-env [] {\n"
        "  $env.PATH = ($var.value | split row (char esep))\n"
        "}\n"
        "export-env {\n"
        "  $env.__MISE_ORIG_PATH = r#'/baked/orig'#\n"
        "$env.PATH = (r#'/repo/.venv/bin'# | split row (char esep))\n"
        "}\n",
    )
    assert "/baked/orig" not in nu and "/repo/.venv" not in nu
    assert "$env.PATH = ($var.value" in nu

    starship = guarded_activation(
        GenerateSpec(
            "function.starship", "starship", command=("starship", "init", "zsh")
        ),
        "PROMPT='$('/opt/starship/1.0/starship' prompt --keymap=x)'\n",
    )
    assert starship.startswith(
        "if [ ! -x /opt/starship/1.0/starship ]; then return 1; fi\n"
    )


def test_starship_continuation_prompt_is_baked_as_a_literal(tmp_path: Path) -> None:
    from scripts.generate_commands import bake_starship_continuation
    from scripts.generate_models import GenerateSpec

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_tool(
        bin_dir,
        "starship",
        '[ "$*" = "prompt --continuation" ] || exit 9\n'
        "printf '%%{\\033[90m%%}\\342\\210\\231 it'\\''s\\\\ %s' \"$TERM\"\n",
    )
    starship = bin_dir / "starship"
    spec = GenerateSpec(
        "function.starship",
        "starship",
        command=("starship", "init", "zsh"),
        environment=(("TERM", "xterm-test"),),
    )
    output = bake_starship_continuation(
        spec, f'PROMPT=x\nPROMPT2="$({starship} prompt --continuation)"\n', tmp_path
    )

    assert "--continuation" not in output
    assert output.startswith("PROMPT=x\nPROMPT2=$'")
    assert output.endswith("'\n")
    if not (zsh := shutil.which("zsh")):
        pytest.skip("zsh is unavailable to expand the literal")
    expanded = subprocess.run(
        [zsh, "-fc", f"{output.splitlines()[1]}; print -rn -- $PROMPT2"],
        capture_output=True,
        check=True,
    )
    assert expanded.stdout == "%{\x1b[90m%}∙ it's\\ xterm-test".encode()

    bash_spec = GenerateSpec(
        "function.starship-bash",
        "starship",
        command=("starship", "init", "bash"),
        environment=(("TERM", "xterm-test"),),
    )
    bash_output = bake_starship_continuation(
        bash_spec, f'PS1=x\nPS2="$({starship} prompt --continuation)"\n', tmp_path
    )
    assert "--continuation" not in bash_output
    assert bash_output.startswith("PS1=x\nPS2=$'")


def test_guarded_activation_rewrites_atuin_threads_uuid_and_zoxide_direct_bin() -> None:
    from scripts.generate_commands import guarded_activation
    from scripts.generate_models import GenerateSpec

    atuin_out = guarded_activation(
        GenerateSpec("function.atuin", "atuin", command=("atuin", "init", "zsh")),
        "ATUIN_SESSION=$(atuin uuid)\natuin history start\natuin threads open\n",
    )
    assert "$(_dotfiles_atuin uuid)" in atuin_out
    assert "_dotfiles_atuin threads open" in atuin_out
    assert "_dotfiles_atuin history start" in atuin_out
    assert '"$bin" "$@"' in atuin_out

    atuin_bash = guarded_activation(
        GenerateSpec("function.atuin-bash", "atuin", command=("atuin", "init", "bash")),
        "ATUIN_SESSION=$(atuin uuid)\n"
        "id=$(ATUIN_SHELL=bash atuin history start --hook)\n"
        "ATUIN_SHELL=bash ATUIN_QUERY=$READLINE_LINE atuin search -i\n"
        "sh -c \"PATH='$PATH' ATUIN_SESSION='$ATUIN_SESSION' atuin search -i\"\n",
    )
    assert "$(_dotfiles_atuin uuid)" in atuin_bash
    assert "_dotfiles_atuin history start" in atuin_bash
    assert "ATUIN_QUERY=$READLINE_LINE _dotfiles_atuin search -i" in atuin_bash
    assert "PATH=${(qq)PATH}" not in atuin_bash

    for name, shell in (("function.zoxide", "zsh"), ("function.zoxide-bash", "bash")):
        zoxide_out = guarded_activation(
            GenerateSpec(name, "zoxide", command=("zoxide", "init", shell)),
            '__zoxide_hook() { \\command zoxide add -- "$(pwd)"; }\n',
        )
        assert "_dotfiles_zoxide()" in zoxide_out
        assert "_dotfiles_zoxide add --" in zoxide_out
        assert "$data_dir/installs/zoxide/global/zoxide" in zoxide_out
