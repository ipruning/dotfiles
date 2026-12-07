"""Generate shell init functions, completions, and pinned Zsh plugins into generated/."""

import argparse
import concurrent.futures
import contextlib
import fcntl
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from pathlib import Path

from .common import (
    MACOS_ETC_ZSHRC_STAMP,
    REPO_ROOT,
    ExecutableFinder,
    HostPolicyError,
    atomic_write_bytes,
    canonical_mise_executable,
    macos_etc_zshrc_stamp_value,
    require_mutation_allowed,
    run_process_group,
)


@dataclass(frozen=True)
class GenerateSpec:
    name: str
    tool: str
    command: tuple[str, ...]
    target: Path | None = None
    timeout_seconds: int = 60
    environment: tuple[tuple[str, str], ...] = ()
    revision: str | None = None
    entrypoint: str | None = None
    url: str | None = None


FUNCTION_SPECS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("function.starship", "starship", ("starship", "init", "zsh"), "_starship.zsh"),
    (
        "function.atuin",
        "atuin",
        ("atuin", "init", "zsh", "--disable-up-arrow"),
        "_atuin.zsh",
    ),
    (
        "function.zoxide",
        "zoxide",
        ("zoxide", "init", "zsh", "--cmd", "j"),
        "_zoxide.zsh",
    ),
    ("function.tv", "tv", ("tv", "init", "zsh"), "_tv.zsh"),
    ("function.try-rs", "try-rs", ("try-rs", "--setup-stdout", "zsh"), "_try-rs.zsh"),
    (
        "function.starship-bash",
        "starship",
        ("starship", "init", "bash", "--print-full-init"),
        "_starship.bash",
    ),
    (
        "function.atuin-bash",
        "atuin",
        ("atuin", "init", "bash", "--disable-up-arrow"),
        "_atuin.bash",
    ),
    (
        "function.zoxide-bash",
        "zoxide",
        ("zoxide", "init", "bash", "--cmd", "j"),
        "_zoxide.bash",
    ),
    ("function.mise-bash", "mise", ("mise", "activate", "bash"), "_mise.bash"),
    ("function.mise-nu", "mise", ("mise", "activate", "nu"), "_mise.nu"),
    ("function.zoxide-nu", "zoxide", ("zoxide", "init", "nushell"), "_zoxide.nu"),
)

COMPLETION_SPECS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("completion.codex", "codex", ("codex", "completion", "zsh"), "_codex"),
    ("completion.hunk", "hunk", ("hunk", "completion", "zsh"), "_hunk"),
    ("completion.lazygit", "lazygit", ("lazygit", "completion", "zsh"), "_lazygit"),
    ("completion.linear", "linear", ("linear", "completions", "zsh"), "_linear"),
    ("completion.mise", "mise", ("mise", "completion", "zsh"), "_mise"),
    ("completion.op", "op", ("op", "completion", "zsh"), "_op"),
    ("completion.rumdl", "rumdl", ("rumdl", "completions", "zsh"), "_rumdl"),
    ("completion.uv", "uv", ("uv", "generate-shell-completion", "zsh"), "_uv"),
)

PLUGIN_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        "fzf-tab",
        "https://github.com/Aloxaf/fzf-tab",
        "24105b15714bfec37989ed5c5b6e60f572253019",
        "fzf-tab.plugin.zsh",
    ),
    (
        "zsh-autosuggestions",
        "https://github.com/zsh-users/zsh-autosuggestions",
        "85919cd1ffa7d2d5412f6d3fe437ebdbeeec4fc5",
        "zsh-autosuggestions.zsh",
    ),
    (
        "fast-syntax-highlighting",
        "https://github.com/zdharma-continuum/fast-syntax-highlighting",
        "4672ad5dd9ad68a7effc1476d65afb7c584ce2b3",
        "fast-syntax-highlighting.plugin.zsh",
    ),
)

_BAKED_MISE_PATH = re.compile(
    r"(export (PATH|__MISE_ORIG_PATH)='|\s*\$env\.(PATH|__MISE_ORIG_PATH) = \(?r#')"
)
_STARSHIP_BINARY = re.compile(r"(/[^\s'\"()]+/starship)'? (?:prompt|time)\b")
_STARSHIP_CONTINUATION = re.compile(
    r'^(?P<var>PROMPT2|PS2)="\$\(\'?(?P<bin>/[^\s\'"()]+/starship)\'? prompt --continuation\)"$',
    re.MULTILINE,
)


def _zsh_literal(value: str) -> str:
    escaped = "".join(
        "\\\\"
        if c == "\\"
        else "\\'"
        if c == "'"
        else f"\\x{ord(c):02x}"
        if ord(c) < 0x20 or ord(c) == 0x7F
        else c
        for c in value
    )
    return f"$'{escaped}'"


def shim_aware_finder(
    executable_finder: ExecutableFinder = shutil.which, *, home: Path | None = None
) -> ExecutableFinder:
    """Resolve mise shims to their direct install binary via one `mise bin-paths` call."""
    base = Path(
        os.environ.get("MISE_DATA_DIR") or (home or Path.home()) / ".local/share/mise"
    )
    shims_dir = (base / "shims").resolve()
    bin_paths: tuple[Path, ...] | None = None
    bin_paths_ok = True
    cache: dict[str, str | None] = {}

    def _load_bin_paths() -> tuple[Path, ...]:
        nonlocal bin_paths, bin_paths_ok
        if bin_paths is not None:
            return bin_paths
        mise = executable_finder("mise")
        if mise is None:
            bin_paths = ()
            return bin_paths
        try:
            r = subprocess.run(
                [mise, "bin-paths"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if r.returncode == 0:
                bin_paths = tuple(
                    Path(ln.strip()) for ln in r.stdout.splitlines() if ln.strip()
                )
            else:
                bin_paths = ()
                bin_paths_ok = False
        except OSError, subprocess.TimeoutExpired:
            bin_paths = ()
            bin_paths_ok = False
        return bin_paths

    def find(tool: str) -> str | None:
        if tool in cache:
            return cache[tool]
        found = executable_finder(tool)
        if found is None:
            cache[tool] = None
            return None
        path = Path(found)
        try:
            in_shims = path.parent.resolve() == shims_dir
        except OSError:
            in_shims = False
        if in_shims:
            for directory in _load_bin_paths():
                candidate = directory / tool
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    cache[tool] = str(candidate)
                    return cache[tool]
            if not bin_paths_ok:
                # Could not query mise bin-paths; keep shim instead of falsely treating
                # the tool as uninstalled (which would delete existing generated files).
                cache[tool] = found
                return found
            # Stale shim without an active mise install: fall back to non-shim PATH entries.
            non_shim_dirs = [
                entry
                for entry in os.environ.get("PATH", "").split(os.pathsep)
                if entry and Path(entry).resolve() != shims_dir
            ]
            fallback = (
                shutil.which(tool, path=os.pathsep.join(non_shim_dirs))
                if non_shim_dirs
                else None
            )
            cache[tool] = fallback
            return fallback
        cache[tool] = found
        return found

    return find


def bake_starship_continuation(spec: GenerateSpec, output: str, home: Path) -> str:
    """Replace per-start `starship prompt --continuation` with its baked literal."""
    if spec.name not in {"function.starship", "function.starship-bash"} or not (
        match := _STARSHIP_CONTINUATION.search(output)
    ):
        return output
    env = os.environ.copy()
    env["HOME"] = str(home)
    env.update(dict(spec.environment))
    if env.get("TERM", "dumb") == "dumb":
        env["TERM"] = "xterm-256color"
    completed = run_process_group(
        (match.group("bin"), "prompt", "--continuation"),
        cwd=home,
        env=env,
        timeout_seconds=spec.timeout_seconds,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"starship --continuation failed: {completed.stderr.strip()}"
        )
    return (
        output[: match.start()]
        + f"{match.group('var')}={_zsh_literal(completed.stdout)}"
        + output[match.end() :]
    )


def guarded_activation(spec: GenerateSpec, output: str) -> str:
    """Rewrite generated shell integrations to bypass mise shims and stale baked PATH."""
    if (
        spec.name in {"function.atuin", "function.atuin-bash"}
        and "atuin history " in output
    ):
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
            ).replace(
                "(ATUIN_SHELL=zsh _dotfiles_atuin __internal prepare-search-index >/dev/null 2>&1 &)",
                """\
_dotfiles_atuin_prepare_search_index() {
    (ATUIN_SHELL=zsh _dotfiles_atuin __internal prepare-search-index >/dev/null 2>&1 &)
}
if [[ -o zle && -t 0 && -t 1 ]] && (( ! $+functions[_dotfiles_load_zle_plugins] )); then
    _dotfiles_atuin_prepare_search_index
fi""",
            )
        else:
            rewritten = rewritten.replace(
                "ATUIN_QUERY=$READLINE_LINE atuin search ",
                "ATUIN_QUERY=$READLINE_LINE _dotfiles_atuin search ",
            ).replace(
                "(ATUIN_SHELL=bash _dotfiles_atuin __internal prepare-search-index >/dev/null 2>&1 &)",
                """\
if [[ -t 0 && -t 1 ]]; then
    (ATUIN_SHELL=bash _dotfiles_atuin __internal prepare-search-index >/dev/null 2>&1 &)
fi""",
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
        return f"if [ ! -x {shlex.quote(binary[1])} ]; then return 1; fi\n" + output

    if spec.tool == "mise" and spec.name.startswith("function."):
        executable = spec.command[0]
        output = "".join(
            line
            for line in output.splitlines(keepends=True)
            if not _BAKED_MISE_PATH.match(line)
        )
        if spec.name == "function.mise-nu":
            guard = (
                f"if not ({json.dumps(executable, ensure_ascii=False)} | path exists) {{ return }}\n"
                'if "__MISE_ORIG_PATH" not-in $env { '
                "$env.__MISE_ORIG_PATH = ($env.PATH | str join (char esep)) }\n"
            )
        else:
            guard = f"if [ ! -x {shlex.quote(executable)} ]; then return 1; fi\n"
        return guard + output

    return output


def _command_env(spec: GenerateSpec, home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(home)
    env.update(dict(spec.environment))
    if spec.tool == "mise" and spec.name.startswith("function."):
        for var in (
            "__MISE_DIFF",
            "__MISE_SESSION",
            "__MISE_ORIG_PATH",
            "MISE_SHELL",
            "__MISE_ZSH_PRECMD_RUN",
        ):
            env.pop(var, None)
        env["__MISE_ORIG_PATH"] = ""
    return env


def _validate_managed_dirs(repo_root: Path) -> str | None:
    root_resolved = repo_root.resolve()
    gen_root = repo_root / "generated"
    for directory in (
        gen_root,
        gen_root / "functions",
        gen_root / "completions",
        gen_root / "plugins",
    ):
        if directory.is_symlink():
            return f"generated directory is a symlink: {directory}"
        if directory.exists():
            if not directory.is_dir():
                return f"generated path is not a directory: {directory}"
            if not directory.resolve().is_relative_to(root_resolved):
                return f"generated directory escapes repository: {directory}"
    return None


def _validate_plugin_dir(target: Path) -> str | None:
    if target.is_symlink():
        return f"plugin target is a symlink: {target}"
    if not target.exists():
        return None
    if not target.is_dir():
        return f"plugin target is not a directory: {target}"
    git_dir = target / ".git"
    if git_dir.is_symlink():
        return f"plugin Git metadata is a symlink: {git_dir}"
    if not git_dir.is_dir():
        return f"plugin directory is not a Git checkout: {target}"
    return None


def _sync_plugin(spec: GenerateSpec, home: Path, *, network: bool, apply: bool) -> str:
    assert (
        spec.target is not None and spec.revision is not None and spec.url is not None
    )
    if error := _validate_plugin_dir(spec.target):
        raise RuntimeError(error)
    if spec.target.exists():
        no_lock_env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        st = run_process_group(
            (
                "git",
                "--no-optional-locks",
                "-C",
                str(spec.target),
                "status",
                "--porcelain=v1",
                "--untracked-files=no",
            ),
            cwd=home,
            env=no_lock_env,
            timeout_seconds=30,
        )
        if st.returncode != 0:
            raise RuntimeError(f"git status failed: {st.stderr.strip()}")
        if st.stdout.strip():
            raise RuntimeError(f"plugin has local tracked edits: {spec.target}")
        head = run_process_group(
            (
                "git",
                "--no-optional-locks",
                "-C",
                str(spec.target),
                "rev-parse",
                "HEAD",
            ),
            cwd=home,
            env=no_lock_env,
            timeout_seconds=30,
        ).stdout.strip()
        if head == spec.revision and (
            spec.entrypoint is None or (spec.target / spec.entrypoint).is_file()
        ):
            return f"UNCHANGED {spec.name}"
        if not network:
            return f"SKIPPED {spec.name} (offline)"
        if not apply:
            return f"PLANNED update {spec.name} -> {spec.revision[:10]}"
        for cmd in (
            (
                "git",
                "-C",
                str(spec.target),
                "fetch",
                "--depth=1",
                "origin",
                spec.revision,
            ),
            ("git", "-C", str(spec.target), "checkout", "--detach", spec.revision),
        ):
            r = run_process_group(cmd, cwd=home, timeout_seconds=spec.timeout_seconds)
            if r.returncode != 0:
                raise RuntimeError(f"{' '.join(cmd)} failed: {r.stderr.strip()}")
        return f"UPDATED {spec.name} ({spec.revision[:10]})"

    if not network:
        return f"SKIPPED {spec.name} (offline)"
    if not apply:
        return f"PLANNED clone {spec.name} -> {spec.revision[:10]}"
    spec.target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(dir=spec.target.parent, prefix=f".{spec.target.name}.clone-")
    )
    staging.rmdir()
    try:
        r = run_process_group(
            ("git", "clone", "--no-checkout", spec.url, str(staging)),
            cwd=home,
            timeout_seconds=spec.timeout_seconds,
        )
        if r.returncode != 0:
            raise RuntimeError(f"git clone failed: {r.stderr.strip()}")
        r2 = run_process_group(
            ("git", "-C", str(staging), "checkout", "--detach", spec.revision),
            cwd=home,
            timeout_seconds=spec.timeout_seconds,
        )
        if r2.returncode != 0:
            raise RuntimeError(f"git checkout failed: {r2.stderr.strip()}")
        staging.rename(spec.target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return f"CLONED  {spec.name} ({spec.revision[:10]})"


def _zwc_path(target: Path) -> Path:
    return target.with_name(f"{target.name}.zwc")


def stale_zsh_bytecode(
    sources: Sequence[Path], *, zsh: str | None = None, cwd: Path | None = None
) -> tuple[list[Path], list[Path]]:
    """Return `(stale_sources, symlink_zwcs)` via metadata and optional `zcompile -t`."""
    stale: list[Path] = []
    symlinks: list[Path] = []
    candidates: list[tuple[Path, Path]] = []
    for source in sources:
        if not source.is_file():
            continue
        zwc = _zwc_path(source)
        if zwc.is_symlink():
            symlinks.append(zwc)
            continue
        try:
            if not zwc.is_file() or zwc.stat().st_mtime_ns < source.stat().st_mtime_ns:
                stale.append(source)
            else:
                candidates.append((source, zwc))
        except OSError:
            stale.append(source)
    if zsh and candidates:
        try:
            r = run_process_group(
                (
                    zsh,
                    "-fc",
                    'for f in "$@"; do zcompile -t -- "$f" >/dev/null 2>&1 || printf "%s\\0" "$f"; done',
                    "_",
                    *(str(zwc) for _, zwc in candidates),
                ),
                cwd=cwd or Path.home(),
                timeout_seconds=15,
            )
            if r.returncode != 0:
                stale.extend(source for source, _ in candidates)
            elif r.stdout:
                bad = {item for item in r.stdout.split("\0") if item}
                stale.extend(source for source, zwc in candidates if str(zwc) in bad)
        except OSError, subprocess.TimeoutExpired:
            stale.extend(source for source, _ in candidates)
    return stale, symlinks


def _compile_zsh_functions(
    zsh: str, targets: list[Path], home: Path
) -> tuple[str, bool]:
    to_compile, symlinks = stale_zsh_bytecode(targets, zsh=zsh, cwd=home)
    if symlinks:
        return f"ERROR   zcompile: refusing symlink target {symlinks[0]}", True
    if not to_compile:
        return "UNCHANGED zcompile", False
    for target in to_compile:
        _zwc_path(target).unlink(missing_ok=True)
    r = run_process_group(
        (
            zsh,
            "-fc",
            'for f in "$@"; do zcompile -- "$f" || exit 1; done',
            "_",
            *(str(p) for p in to_compile),
        ),
        cwd=home,
        timeout_seconds=30,
    )
    if r.returncode != 0:
        for target in to_compile:
            _zwc_path(target).unlink(missing_ok=True)
        return f"ERROR   zcompile: {r.stderr.strip()}", True
    return f"UPDATED zcompile ({len(to_compile)} files)", False


def _run_generator(spec: GenerateSpec, home: Path) -> tuple[str, bool]:
    assert spec.target is not None
    r = run_process_group(
        spec.command,
        cwd=home,
        env=_command_env(spec, home),
        timeout_seconds=spec.timeout_seconds,
    )
    if r.returncode != 0:
        raise RuntimeError(f"{spec.name} exited {r.returncode}: {r.stderr.strip()}")
    if not r.stdout.strip():
        raise RuntimeError(f"{spec.name} produced empty output")
    content = bake_starship_continuation(spec, r.stdout, home)
    content = guarded_activation(spec, content)
    payload = content.encode()
    if spec.target.is_file() and spec.target.read_bytes() == payload:
        return f"UNCHANGED {spec.name}", False
    if spec.target.suffix == ".zsh":
        zwc = _zwc_path(spec.target)
        if not zwc.is_symlink():
            zwc.unlink(missing_ok=True)
    atomic_write_bytes(spec.target, payload)
    return f"UPDATED {spec.name} -> {spec.target}", True


@contextlib.contextmanager
def _generation_lock(gen_root: Path) -> Generator[None]:
    gen_root.mkdir(parents=True, exist_ok=True)
    lock_path = gen_root / ".generate.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _sync_macos_etc_zshrc_stamp(
    gen_root: Path, *, apply: bool, etc_zshrc: Path = Path("/etc/zshrc")
) -> tuple[str | None, bool]:
    stamp_path = gen_root / MACOS_ETC_ZSHRC_STAMP
    if stamp_path.is_symlink():
        return (
            f"ERROR   zsh.global_zshrc_stamp: refusing symlink target {stamp_path}",
            True,
        )
    stamp_val = macos_etc_zshrc_stamp_value(etc_zshrc)
    if not apply:
        if stamp_val is not None:
            return f"PLANNED zsh.global_zshrc_stamp -> {stamp_path}", False
        if stamp_path.exists():
            return (
                f"PLANNED remove zsh.global_zshrc_stamp ({stamp_path}, {etc_zshrc} mismatch)",
                False,
            )
        return None, False
    if stamp_val is None:
        if stamp_path.exists():
            stamp_path.unlink(missing_ok=True)
            return (
                f"REMOVED zsh.global_zshrc_stamp ({stamp_path}, {etc_zshrc} changed)",
                False,
            )
        return (
            f"SKIPPED zsh.global_zshrc_stamp ({etc_zshrc} mismatch; native fallback active)",
            False,
        )
    payload = stamp_val.encode()
    if stamp_path.is_file() and stamp_path.read_bytes() == payload:
        return "UNCHANGED zsh.global_zshrc_stamp", False
    atomic_write_bytes(stamp_path, payload)
    return f"UPDATED zsh.global_zshrc_stamp -> {stamp_path}", False


def run_generate(
    repo_root: Path,
    home: Path,
    *,
    apply: bool = False,
    network: bool = True,
    executable_finder: ExecutableFinder = shutil.which,
    system_name: str | None = None,
    etc_zshrc: Path = Path("/etc/zshrc"),
) -> tuple[int, list[str]]:
    """Preview or regenerate generated/ functions, completions, plugins, and caches."""
    if apply:
        require_mutation_allowed(home)
    sys_name = system_name or platform.system()
    finder = (
        shim_aware_finder(executable_finder, home=home)
        if executable_finder is shutil.which
        else executable_finder
    )
    gen_root = repo_root / "generated"
    if dir_error := _validate_managed_dirs(repo_root):
        return 1, [f"ERROR   {dir_error}"]
    with contextlib.ExitStack() as stack:
        if apply:
            try:
                stack.enter_context(_generation_lock(gen_root))
            except OSError as error:
                return 1, [f"ERROR   generate lock failed: {error}"]
        return _run_generate_locked(
            gen_root,
            home,
            apply=apply,
            network=network,
            finder=finder,
            sys_name=sys_name,
            etc_zshrc=etc_zshrc,
        )


def _run_generate_locked(
    gen_root: Path,
    home: Path,
    *,
    apply: bool,
    network: bool,
    finder: ExecutableFinder,
    sys_name: str,
    etc_zshrc: Path,
) -> tuple[int, list[str]]:
    specs: list[GenerateSpec] = []
    stale_targets: list[tuple[str, Path, bool]] = []

    for name, tool, cmd, filename in FUNCTION_SPECS:
        target = gen_root / "functions" / filename
        exe = canonical_mise_executable(home) if tool == "mise" else finder(tool)
        if exe:
            specs.append(GenerateSpec(name, tool, (exe, *cmd[1:]), target))
        elif target.exists() or target.is_symlink():
            stale_targets.append((name, target, False))
    for name, tool, cmd, filename in COMPLETION_SPECS:
        target = gen_root / "completions" / filename
        exe = canonical_mise_executable(home) if tool == "mise" else finder(tool)
        if exe:
            specs.append(GenerateSpec(name, tool, (exe, *cmd[1:]), target))
        elif target.exists() or target.is_symlink():
            stale_targets.append((name, target, True))

    messages: list[str] = []
    failed = False
    completions_changed = False

    if not apply:
        for spec in specs:
            messages.append(f"PLANNED {spec.name} -> {spec.target}")
        for name, target, _is_comp in stale_targets:
            messages.append(f"PLANNED remove {name} ({target}, tool absent)")
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futures = [
                (spec, pool.submit(_run_generator, spec, home)) for spec in specs
            ]
            for spec, fut in futures:
                try:
                    msg, changed = fut.result()
                    messages.append(msg)
                    if changed and spec.name.startswith("completion."):
                        completions_changed = True
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                    messages.append(f"ERROR   {spec.name}: {error}")
                    failed = True
        for name, target, is_comp in stale_targets:
            try:
                target.unlink(missing_ok=True)
                if target.suffix == ".zsh":
                    _zwc_path(target).unlink(missing_ok=True)
                messages.append(f"REMOVED {name} ({target})")
                if is_comp:
                    completions_changed = True
            except OSError as error:
                messages.append(f"ERROR   remove {name}: {error}")
                failed = True

    zsh_func_targets = [
        spec.target
        for spec in specs
        if spec.name.startswith("function.")
        and spec.target is not None
        and spec.target.suffix == ".zsh"
    ]
    if zsh_func_targets and (zsh := finder("zsh")):
        if not apply:
            messages.append("PLANNED zcompile: generated/functions/*.zsh")
        else:
            try:
                zmsg, zfailed = _compile_zsh_functions(zsh, zsh_func_targets, home)
                messages.append(zmsg)
                failed = failed or zfailed
            except (OSError, subprocess.TimeoutExpired) as error:
                messages.append(f"ERROR   zcompile: {error}")
                failed = True

    if finder("git"):
        for pname, url, rev, entrypoint in PLUGIN_SPECS:
            pspec = GenerateSpec(
                f"plugin.{pname}",
                "git",
                ("git",),
                gen_root / "plugins" / pname,
                timeout_seconds=120,
                revision=rev,
                entrypoint=entrypoint,
                url=url,
            )
            try:
                messages.append(_sync_plugin(pspec, home, network=network, apply=apply))
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                messages.append(f"ERROR   {pspec.name}: {error}")
                failed = True

    if bat := finder("bat"):
        if not apply:
            messages.append("PLANNED bat.cache: bat cache --build")
        else:
            r = run_process_group(
                (bat, "cache", "--build"), cwd=home, timeout_seconds=60
            )
            if r.returncode != 0:
                messages.append(f"ERROR   bat.cache: {r.stderr.strip()}")
                failed = True
            else:
                messages.append("UPDATED bat.cache")

    if apply and completions_changed:
        for dump in home.glob(".zcompdump*"):
            dump.unlink(missing_ok=True)
        messages.append("CLEANED ~/.zcompdump* (completions updated)")

    if sys_name == "Darwin":
        try:
            smsg, sfailed = _sync_macos_etc_zshrc_stamp(
                gen_root, apply=apply, etc_zshrc=etc_zshrc
            )
            if smsg:
                messages.append(smsg)
            failed = failed or sfailed
        except OSError as error:
            messages.append(f"ERROR   zsh.global_zshrc_stamp: {error}")
            failed = True

    return (1 if failed else 0), messages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Preview or regenerate generated/ artifacts."
    )
    parser.add_argument("--apply", action="store_true", help="Write generated files.")
    parser.add_argument(
        "--offline", action="store_true", help="Skip plugin network fetch/clone."
    )
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    try:
        rc, lines = run_generate(
            args.repo_root, Path.home(), apply=args.apply, network=not args.offline
        )
        for line in lines:
            print(line, file=sys.stderr if line.startswith("ERROR") else sys.stdout)
        return rc
    except HostPolicyError as error:
        print(f"ERROR   {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
