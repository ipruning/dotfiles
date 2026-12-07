"""Shared primitives: paths, host policy, canonical mise, and bounded subprocesses."""

import hashlib
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

REPO_ROOT = Path(__file__).resolve().parents[1]
type ExecutableFinder = Callable[[str], str | None]
# SHA-256 of macOS `/etc/zshrc` mirrored in pure Zsh inside `reference/.zshrc`.
MACOS_ETC_ZSHRC_SHA256 = (
    "4d1ab5704f9d167a042fecac0d056c8a79a8ebd71e032d3489536c8db9ffe3e0"
)
MACOS_ETC_ZSHRC_STAMP = "macos-etc-zshrc.stamp"


def format_stat_stamp(st: os.stat_result) -> str:
    """Format `dev:ino:size:mtime:ctime\\n` for `/etc/zshrc` fast-path verification."""
    return (
        f"{st.st_dev}:{st.st_ino}:{st.st_size}:{int(st.st_mtime)}:{int(st.st_ctime)}\n"
    )


def macos_etc_zshrc_stamp_value(
    path: Path = Path("/etc/zshrc"),
    *,
    expected_sha256: str = MACOS_ETC_ZSHRC_SHA256,
) -> str | None:
    """Return `format_stat_stamp` when `path` matches `expected_sha256`, else None."""
    try:
        with path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            digest = hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None
    if digest != expected_sha256:
        return None
    return format_stat_stamp(st)


class HostPolicyError(ValueError):
    """Host policy file is malformed or forbids mutation."""


class HostPolicyMutationError(HostPolicyError):
    """Host policy is audit-only and forbids mutating the host."""


@dataclass(frozen=True)
class HostPolicy:
    mode: str = "managed"
    mise_path: Path | None = None
    path: Path | None = None

    @property
    def audit_only(self) -> bool:
        return self.mode == "audit-only"


_POLICY_CACHE: dict[Path, tuple[tuple[int, int] | None, HostPolicy]] = {}
_POLICY_LOCK = threading.Lock()


def expand_home(raw: str, home: Path) -> Path:
    if raw == "~":
        return home
    if raw.startswith("~/"):
        return home / raw[2:]
    return Path(raw)


def same_file(left: Path, right: Path) -> bool:
    if left == right:
        return True
    try:
        return left.samefile(right)
    except OSError:
        return False


def validate_confined_parent(target: Path, root: Path, label: str) -> None:
    """Verify every existing ancestor of target stays within root."""
    root_resolved = root.resolve()
    parent = target.parent
    if not parent.is_relative_to(root) or ".." in parent.parts:
        raise ValueError(f"{label} parent is outside {root}: {parent}")
    for ancestor in (parent, *parent.parents):
        if ancestor == root:
            break
        if ancestor.exists() or ancestor.is_symlink():
            if not ancestor.resolve().is_relative_to(root_resolved):
                raise ValueError(f"{label} parent is outside {root}: {ancestor}")
            break


def atomic_write_bytes(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.tmp-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


def policy_path(home: Path) -> Path:
    return home / ".config/dotfiles/policy.toml"


def load_host_policy(home: Path) -> HostPolicy:
    path = policy_path(home)
    try:
        st = path.stat()
        fingerprint: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        fingerprint = None
    except OSError as error:
        raise HostPolicyError(f"cannot read host policy {path}: {error}") from error

    with _POLICY_LOCK:
        cached = _POLICY_CACHE.get(path)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]

    if fingerprint is None:
        policy = HostPolicy()
    else:
        try:
            raw = tomllib.loads(path.read_text())
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
            raise HostPolicyError(f"invalid host policy {path}: {error}") from error
        unknown = sorted(set(raw) - {"mode", "mise_path"})
        if unknown:
            raise HostPolicyError(
                f"invalid host policy {path}: unknown fields {', '.join(unknown)}"
            )
        mode = raw.get("mode", "managed")
        if mode not in {"managed", "audit-only"}:
            raise HostPolicyError(
                f"invalid host policy {path}: unsupported mode {mode!r}"
            )
        raw_mise = raw.get("mise_path")
        mise_path: Path | None = None
        if raw_mise is not None:
            if not isinstance(raw_mise, str) or not raw_mise.strip():
                raise HostPolicyError(
                    f"invalid host policy {path}: mise_path must be a non-empty string"
                )
            mise_path = expand_home(raw_mise.strip(), home)
            if not mise_path.is_absolute():
                raise HostPolicyError(
                    f"invalid host policy {path}: mise_path must be absolute"
                )
        policy = HostPolicy(mode=mode, mise_path=mise_path, path=path)

    with _POLICY_LOCK:
        _POLICY_CACHE[path] = (fingerprint, policy)
    return policy


def mutation_allowed(home: Path) -> bool:
    return not load_host_policy(home).audit_only


def require_mutation_allowed(home: Path) -> HostPolicy:
    policy = load_host_policy(home)
    if policy.audit_only:
        raise HostPolicyMutationError(
            f"host policy {policy.path} is audit-only; refusing to mutate this host"
        )
    return policy


def canonical_mise_path(home: Path) -> Path:
    policy = load_host_policy(home)
    return policy.mise_path or (home / ".local/bin/mise")


def canonical_mise_executable(home: Path) -> str | None:
    path = canonical_mise_path(home)
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if resolved.is_file() and os.access(resolved, os.X_OK):
        return str(path)
    return None


def canonical_mise_environment(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(home)
    mise_dir = str(canonical_mise_path(home).parent)
    existing = env.get("PATH", "")
    parts = [p for p in existing.split(os.pathsep) if p and p != mise_dir]
    env["PATH"] = os.pathsep.join((mise_dir, *parts))
    return env


def mise_github_environment(home: Path) -> dict[str, str]:
    """Return canonical mise env with MISE_GITHUB_TOKEN populated from env or gh."""
    env = canonical_mise_environment(home)
    if env.get("MISE_GITHUB_TOKEN"):
        return env
    if token := env.get("GH_TOKEN"):
        env["MISE_GITHUB_TOKEN"] = token
        return env
    gh = shutil.which("gh", path=env.get("PATH"))
    if gh is None:
        return env
    for args in (
        (gh, "auth", "token", "--user", "alex-jhs"),
        (gh, "auth", "token"),
    ):
        try:
            completed = subprocess.run(
                args,
                check=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )
        except OSError, subprocess.TimeoutExpired:
            continue
        if completed.returncode == 0 and (tok := completed.stdout.strip()):
            env["MISE_GITHUB_TOKEN"] = tok
            return env
    return env


def parse_tool_declaration(
    config_path: Path,
    *,
    required: bool,
    document: dict[str, object] | None = None,
) -> tuple[frozenset[str], dict[str, str]]:
    """Parse [tools] keys and [alias]/[tool_alias] backends from a mise TOML file."""
    if document is None:
        try:
            with config_path.open("rb") as handle:
                document = cast(dict[str, object], tomllib.load(handle))
        except FileNotFoundError:
            if required:
                raise ValueError(f"{config_path} is missing") from None
            return frozenset[str](), {}
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise ValueError(
                f"{config_path} cannot be read as TOML: {error}"
            ) from error
    tools = document.get("tools", {})
    if not isinstance(tools, dict):
        raise ValueError(f"{config_path} [tools] must be a table")
    aliases: dict[str, str] = {}
    for section in ("alias", "tool_alias"):
        table = document.get(section, {})
        if not isinstance(table, dict):
            raise ValueError(f"{config_path} [{section}] must be a table")
        for alias, value in table.items():
            if not isinstance(alias, str):
                raise ValueError(f"{config_path} [{section}] keys must be strings")
            aliases.pop(alias, None)
            backend = value.get("backend") if isinstance(value, dict) else value
            if backend is None:
                continue
            if not isinstance(backend, str):
                raise ValueError(f"{config_path} [{section}] backends must be strings")
            aliases[alias] = backend
    names: set[str] = set()
    for tool in tools:
        if not isinstance(tool, str):
            raise ValueError(f"{config_path} [tools] keys must be strings")
        names.add(tool)
    return frozenset(names), aliases


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError, PermissionError:
        return
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError, PermissionError:
            return
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError, PermissionError:
        return


def run_process_group(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture_output: bool = True,
    timeout_seconds: float | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command in its own process group and kill the entire group on timeout."""
    process = subprocess.Popen(
        list(command),
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture_output else None,
        stderr=subprocess.PIPE if capture_output else None,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(input=stdin_text, timeout=timeout_seconds)
    except subprocess.TimeoutExpired as error:
        _kill_process_group(process.pid)
        try:
            stdout, stderr = process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = "", ""
        raise subprocess.TimeoutExpired(
            error.cmd,
            error.timeout,
            output=stdout,
            stderr=stderr,
        ) from None
    except BaseException:
        # Kill the entire process group even if the group leader already exited
        # while grandchildren still hold stdout/stderr open.
        _kill_process_group(process.pid)
        if process.poll() is None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        raise
    return subprocess.CompletedProcess(
        list(command), process.returncode, stdout or "", stderr or ""
    )


def git_includes_private(gitconfig: Path, home: Path) -> tuple[bool, str | None]:
    """Check via `git config` whether gitconfig effectively includes ~/.private.gitconfig."""
    if not gitconfig.exists():
        return False, None
    try:
        completed = subprocess.run(
            ["git", "config", "--file", str(gitconfig), "--get-all", "include.path"],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"cannot inspect Git config {gitconfig}: {error}"
    if completed.returncode == 1:
        return False, None
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        return (
            False,
            f"invalid Git config {gitconfig}: {detail or completed.returncode}",
        )
    want = (home / ".private.gitconfig").resolve()
    base_dir = gitconfig.resolve().parent
    for raw in completed.stdout.splitlines():
        val = raw.strip()
        if not val:
            continue
        if val == "~/.private.gitconfig":
            return True, None
        candidate = (
            expand_home(val, home)
            if val == "~" or val.startswith("~/") or Path(val).is_absolute()
            else base_dir / val
        )
        if candidate.resolve(strict=False) == want:
            return True, None
    return False, None


def format_command(command: Sequence[str]) -> str:
    return shlex.join(command)


def print_status(level: str, scope: str, message: str, *, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    print(f"{level:7s} {scope}: {message}", file=stream)
