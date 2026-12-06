"""Bounded commands, atomic files, and pinned plugin verification."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from .generate_models import AtomicWriter, GenerateSpec
from .process import run_process_group

_BAKED_MISE_PATH = re.compile(
    r"(export (PATH|__MISE_ORIG_PATH)='|\s*\$env\.(PATH|__MISE_ORIG_PATH) = \(?r#')"
)
_STARSHIP_BINARY = re.compile(r"(/[^\s'\"()]+/starship)'? (?:prompt|time)\b")
_STARSHIP_CONTINUATION = re.compile(
    r'^(?P<var>PROMPT2|PS2)="\$\(\'?(?P<bin>/[^\s\'"()]+/starship)\'? prompt --continuation\)"$',
    re.MULTILINE,
)


def _zsh_literal(value: str) -> str:
    """Quote a value as a zsh $'...' literal, escaping control characters."""
    escaped = "".join(
        "\\\\"
        if char == "\\"
        else "\\'"
        if char == "'"
        else f"\\x{ord(char):02x}"
        if ord(char) < 0x20 or ord(char) == 0x7F
        else char
        for char in value
    )
    return f"$'{escaped}'"


def bake_starship_continuation(spec: GenerateSpec, output: str, home: Path) -> str:
    """Replace the per-start `starship prompt --continuation` with its output."""
    if spec.name not in {"function.starship", "function.starship-bash"} or not (
        match := _STARSHIP_CONTINUATION.search(output)
    ):
        return output
    environment = dict(spec.environment)
    if os.environ.get("TERM", "dumb") == "dumb" and "TERM" not in environment:
        # Starship prints a "disabled" banner instead of a prompt under TERM=dumb,
        # which is what agents and CI usually inherit.
        environment["TERM"] = "xterm-256color"
    continuation_spec = replace(
        spec,
        command=(match.group("bin"), "prompt", "--continuation"),
        environment=tuple(environment.items()),
    )
    completed = run_command(continuation_spec, home, capture_output=True)
    if completed.returncode != 0:
        raise RuntimeError(command_failure_reason(completed))
    return (
        output[: match.start()]
        + f"{match.group('var')}={_zsh_literal(completed.stdout)}"
        + output[match.end() :]
    )


def guarded_activation(spec: GenerateSpec, output: str) -> str:
    """Bind generated shell integrations to their tool owners."""
    if (
        spec.name in {"function.atuin", "function.atuin-bash"}
        and "atuin history " in output
    ):
        # The tmux popup runs in a separate shell. Pass its selected PATH
        # explicitly, as Atuin does for the regular shell PATH.
        output = output.replace(
            "__atuin_search_cmd() {\n",
            '__atuin_search_cmd() {\n    local PATH="$PATH"\n    _dotfiles_atuin_path\n',
        )
        rewritten = (
            output
            .replace("atuin history ", "_dotfiles_atuin history ")
            .replace("atuin search --cmd-only ", "_dotfiles_atuin search --cmd-only ")
            .replace("atuin __internal ", "_dotfiles_atuin __internal ")
            .replace("atuin threads ", "_dotfiles_atuin threads ")
            .replace("$(atuin uuid)", "$(_dotfiles_atuin uuid)")
        )
        if spec.name == "function.atuin":
            rewritten = rewritten.replace(
                "PATH='$PATH' ATUIN_SESSION=", "PATH=${(qq)PATH} ATUIN_SESSION="
            )
        else:
            rewritten = rewritten.replace(
                "ATUIN_QUERY=$READLINE_LINE atuin search ",
                "ATUIN_QUERY=$READLINE_LINE _dotfiles_atuin search ",
            )
        return (
            """\
_dotfiles_atuin_path() {
  local data_dir=${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}
  local bin="$data_dir/installs/cargo-https-github-com-ipruning-atuin/global/bin"
  if [[ ${DOTFILES_ATUIN_USE_SHIM:-0} != 1 && $bin == /* && -x $bin/atuin ]]; then
    PATH="$bin:$PATH"
  fi
}
_dotfiles_atuin() {
  local data_dir=${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}
  local bin="$data_dir/installs/cargo-https-github-com-ipruning-atuin/global/bin/atuin"
  if [[ ${DOTFILES_ATUIN_USE_SHIM:-0} != 1 && $bin == /* && -x $bin ]]; then
    "$bin" "$@"
    return
  fi
  command atuin "$@"
}
"""
            + rewritten
        )
    if (
        spec.name in {"function.zoxide", "function.zoxide-bash"}
        and "\\command zoxide " in output
    ):
        return """\
_dotfiles_zoxide() {
  local data_dir=${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}
  local bin="$data_dir/installs/zoxide/global/zoxide"
  if [[ ${DOTFILES_ZOXIDE_USE_SHIM:-0} != 1 && $bin == /* && -x $bin ]]; then
    "$bin" "$@"
    return
  fi
  \\command zoxide "$@"
}
""" + output.replace("\\command zoxide ", "_dotfiles_zoxide ")
    if spec.tool == "starship" and (binary := _STARSHIP_BINARY.search(output)):
        # The prompt calls this versioned path directly to avoid a mise shim
        # on every prompt; fail the source when an upgrade has removed it so
        # the shell falls back to a live `starship init`.
        return f"if [ ! -x {shlex.quote(binary[1])} ]; then return 1; fi\n" + output
    if spec.tool != "mise" or not spec.name.startswith("function."):
        return output
    executable = spec.command[0]
    # `mise activate` snapshots the generating process's PATH. Sourcing that
    # snapshot would seed every shell with this repository's virtualenv and
    # stale install directories; the activation hook recomputes PATH at load.
    output = "".join(
        line
        for line in output.splitlines(keepends=True)
        if not _BAKED_MISE_PATH.match(line)
    )
    if spec.name == "function.mise-nu":
        # mise's Nushell template has no load-time PATH capture, so supply the
        # one the Bash/Zsh templates perform when sourced.
        guard = (
            f"if not ({json.dumps(executable, ensure_ascii=False)} | path exists) {{ return }}\n"
            'if "__MISE_ORIG_PATH" not-in $env { '
            "$env.__MISE_ORIG_PATH = ($env.PATH | str join (char esep)) }\n"
        )
    else:
        guard = f"if [ ! -x {shlex.quote(executable)} ]; then return 1; fi\n"
    return guard + output


def inspect_plugin(spec: GenerateSpec, home: Path) -> bool:
    """Inspect tracked state; never discard local edits to a generated clone."""
    assert spec.target is not None
    status_spec = replace(
        spec,
        command=(
            "git",
            "-C",
            str(spec.target),
            "status",
            "--porcelain=v1",
            "--untracked-files=no",
        ),
        environment=(*spec.environment, ("GIT_OPTIONAL_LOCKS", "0")),
    )
    status = run_command(status_spec, home, capture_output=True)
    if status.returncode != 0:
        raise RuntimeError(command_failure_reason(status))
    if status.stdout.strip():
        raise RuntimeError(
            f"plugin tracked files have local changes: {spec.target}; inspect them before refreshing"
        )
    return (
        read_revision(spec, spec.target, home) == spec.revision
        and spec.entrypoint is not None
        and (spec.target / spec.entrypoint).is_file()
    )


def atomic_install(target: Path, writer: AtomicWriter) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.tmp-",
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        writer(temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def _command_environment(spec: GenerateSpec, home: Path) -> dict[str, str]:
    environment = os.environ.copy()
    environment["HOME"] = str(home)
    environment.update(dict(spec.environment))
    if spec.tool == "mise" and spec.name.startswith("function."):
        for name in (
            "__MISE_DIFF",
            "__MISE_SESSION",
            "__MISE_ORIG_PATH",
            "MISE_SHELL",
            "__MISE_ZSH_PRECMD_RUN",
        ):
            environment.pop(name, None)
        # Presence suppresses mise's generation-time PATH snapshot, which would
        # otherwise bake the generating process's PATH (for example a project's
        # tools under `mise run`) into every consuming shell. Each shell
        # captures PATH when sourced instead; see guarded_activation for Nu.
        environment["__MISE_ORIG_PATH"] = ""
    return environment


def run_command(
    spec: GenerateSpec,
    home: Path,
    *,
    capture_output: bool,
) -> subprocess.CompletedProcess[str]:
    generator = spec.name.startswith(("function.", "completion."))
    return run_process_group(
        spec.command,
        cwd=home,
        capture_output=True,
        output_limit_chars=None if generator else 8192,
        inherit_output=not capture_output,
        timeout_seconds=spec.timeout_seconds,
        env=_command_environment(spec, home),
        on_progress=lambda elapsed: print(
            f"[{spec.name}] STILL RUNNING elapsed={int(elapsed)}s",
            file=sys.stderr,
            flush=True,
        ),
        progress_interval_seconds=30,
    )


def timeout_reason(spec: GenerateSpec, error: subprocess.TimeoutExpired) -> str:
    reason = f"timed out after {spec.timeout_seconds}s"
    detail = error.stderr
    if isinstance(detail, bytes):
        detail = detail.decode(errors="replace")
    return (
        f"{reason}: {detail[-8192:].strip()}" if detail and detail.strip() else reason
    )


def emit_command_output(spec: GenerateSpec, output: str | None) -> None:
    for line in (output or "").splitlines():
        print(f"[{spec.name}] {line}", file=sys.stderr)


def command_failure_reason(completed: subprocess.CompletedProcess[str]) -> str:
    reason = f"command exited {completed.returncode}"
    detail = (completed.stderr or "").strip()
    return f"{reason}: {detail}" if detail else reason


def read_revision(
    spec: GenerateSpec,
    directory: Path,
    home: Path,
) -> str:
    verify_spec = replace(
        spec,
        command=("git", "-C", str(directory), "rev-parse", "HEAD"),
    )
    verified = run_command(verify_spec, home, capture_output=True)
    if verified.returncode != 0:
        raise RuntimeError(command_failure_reason(verified))
    return verified.stdout.strip()


def _set_revision(
    spec: GenerateSpec,
    directory: Path,
    revision: str,
    home: Path,
    *,
    capture_output: bool,
) -> None:
    checkout_spec = replace(
        spec,
        command=("git", "-C", str(directory), "checkout", "--detach", revision),
    )
    checkout = run_command(checkout_spec, home, capture_output=capture_output)
    if capture_output:
        emit_command_output(spec, checkout.stdout)
        emit_command_output(spec, checkout.stderr)
    if checkout.returncode != 0:
        raise RuntimeError(command_failure_reason(checkout))

    actual_revision = read_revision(spec, directory, home)
    if actual_revision != revision:
        raise RuntimeError(
            f"revision mismatch: expected {revision}, received {actual_revision}",
        )


def checkout_revision(
    spec: GenerateSpec,
    directory: Path,
    home: Path,
    *,
    capture_output: bool,
) -> None:
    assert spec.revision is not None
    _set_revision(
        spec,
        directory,
        spec.revision,
        home,
        capture_output=capture_output,
    )
    if spec.entrypoint is not None and not (directory / spec.entrypoint).is_file():
        raise RuntimeError(
            f"pinned plugin entrypoint is missing: {directory / spec.entrypoint}"
        )
