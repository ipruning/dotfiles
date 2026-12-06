"""Repository static gates: repo lint, shell syntax/ShellCheck, and tracked secrets."""

import argparse
import concurrent.futures
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .common import (
    REPO_ROOT,
    ExecutableFinder,
    canonical_mise_executable,
    parse_tool_declaration,
)
from .sync import ManifestError, load_manifest

PATH_RE = re.compile(
    r"(?P<path>"
    r"/Applications/[^\"'<>),;\]]+?\.app(?:/(?:\\ |[^\s\"'<>),;:\]\}\\])*)?"
    r"|/(?:Users|home)/[A-Za-z0-9._-]+(?:/(?:\\ |[^\s\"'<>),;:\]\}\\])*)?"
    r"|/root(?:/(?:\\ |[^\s\"'<>),;:\]\}\\])*)?"
    r"|/opt/homebrew(?:/(?:\\ |[^\s\"'<>),;:\]\}\\])*)?"
    r"|/usr/local(?:/(?:\\ |[^\s\"'<>),;:\]\}\\])*)?"
    r"|(?:~|\$HOME|\$\{HOME\})/(?:\\ |[^\s\"'<>),;:\]\}\\])+"
    r")"
)
URL_RE = re.compile(r"https?://\S+")
SKIP_PARTS = frozenset({
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "tests",
})
SKIP_SUFFIXES = frozenset({
    ".md",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".pdf",
    ".wasm",
    ".pyc",
})
SKIP_PREFIXES = ("generated/", "inventory/")
OPTIONAL_PATHS = frozenset({
    ("reference/.zshenv", "/usr/local/sbin"),
    ("reference/.zshrc", "/usr/local/Homebrew"),
    ("reference/.zshrc", "/usr/local/Cellar"),
    ("reference/.zshrc", "/usr/local/share/zsh/site-functions"),
    ("reference/.zshrc", "/usr/local/share/info"),
    ("reference/.config/rex/actions.lua", "/usr/local/bin/rex"),
    ("reference/.config/rex/actions.lua", "/usr/local/bin/zed"),
    ("reference/.config/rex/watch.lua", "/usr/local/bin/send-brrr"),
})
HOST_BOUND_KINDS = frozenset({
    "dotfiles_root",
    "personal_workspace",
    "toolchain",
    "application",
})
SHELL_STARTUP_NAMES = frozenset({
    ".zshrc",
    ".zshenv",
    ".zprofile",
    ".bashrc",
    ".bash_profile",
})


@dataclass(frozen=True)
class HostBoundPath:
    kind: str
    source: Path
    line: int | None
    raw: str


def _tracked_files(repo_root: Path) -> list[Path]:
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        check=False,
        capture_output=True,
    )
    if completed.returncode != 0:
        return sorted(
            p
            for p in repo_root.rglob("*")
            if not any(part in SKIP_PARTS for part in p.relative_to(repo_root).parts)
        )
    return [
        repo_root / Path(os.fsdecode(raw))
        for raw in completed.stdout.split(b"\0")
        if raw
    ]


def _is_binary(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return b"\0" in stream.read(4096)
    except OSError:
        return True


def _path_kind(relative: str, raw: str) -> str:
    if (relative, raw) in OPTIONAL_PATHS:
        return "optional"
    if raw.startswith(("/Users/", "/home/", "/root/")):
        return "absolute_home"
    if raw.startswith(("~/dotfiles", "$HOME/dotfiles", "${HOME}/dotfiles")):
        return "dotfiles_root"
    if raw.startswith((
        "~/Developer/",
        "$HOME/Developer/",
        "${HOME}/Developer/",
        "~/work/",
        "$HOME/work/",
        "${HOME}/work/",
    )):
        return (
            "home_relative"
            if "{" in raw.removeprefix("${HOME}/")
            else "personal_workspace"
        )
    if raw.startswith(("/opt/homebrew", "/usr/local")):
        return "toolchain"
    if raw.startswith("/Applications/"):
        return (
            "application_pattern"
            if ("\\" in raw or "{" in raw or raw.endswith("$"))
            else "application"
        )
    return "home_relative"


def _path_tokens(line: str) -> Iterator[str]:
    urls = [m.span() for m in URL_RE.finditer(line)]
    for match in PATH_RE.finditer(line):
        if not any(a <= match.start("path") < b for a, b in urls):
            token = match.group("path")
            if isinstance(token, str):
                yield token.rstrip(".,:")


def _toml_strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _toml_strings(k)
            yield from _toml_strings(v)
    elif isinstance(value, list):
        for item in value:
            yield from _toml_strings(item)


def host_bound_paths(
    repo_root: Path, *, reference_only: bool = False
) -> list[HostBoundPath]:
    """Return host-bound path references found in tracked files."""
    found: list[HostBoundPath] = []
    self_path = Path(__file__).resolve()
    for path in _tracked_files(repo_root):
        rel = path.relative_to(repo_root)
        rel_posix = rel.as_posix()
        if reference_only and not rel_posix.startswith("reference/"):
            continue
        if (
            any(part in SKIP_PARTS for part in rel.parts)
            or rel_posix.startswith(SKIP_PREFIXES)
            or path.suffix.lower() in SKIP_SUFFIXES
            or path.is_symlink()
            or not path.is_file()
            or path.resolve() == self_path
            or _is_binary(path)
        ):
            continue
        if path.suffix.lower() == ".toml":
            try:
                doc = tomllib.loads(path.read_text())
            except OSError, UnicodeError, tomllib.TOMLDecodeError:
                continue
            for text in _toml_strings(doc):
                for raw in _path_tokens(text):
                    kind = _path_kind(rel_posix, raw)
                    if kind in HOST_BOUND_KINDS:
                        found.append(HostBoundPath(kind, path, None, raw))
            continue
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for raw in _path_tokens(line):
                kind = _path_kind(rel_posix, raw)
                if kind in HOST_BOUND_KINDS:
                    found.append(HostBoundPath(kind, path, lineno, raw))
    return found


def lint_repo(repo_root: Path) -> list[str]:
    """Return repository lint errors (empty list means clean)."""
    errors: list[str] = []
    self_path = Path(__file__).resolve()
    tracked = _tracked_files(repo_root)

    for path in tracked:
        rel = path.relative_to(repo_root)
        rel_posix = rel.as_posix()
        if any(part in SKIP_PARTS for part in rel.parts):
            continue
        if "private" in path.name.lower() and ".tpl." not in path.name.lower():
            errors.append(f"{rel_posix}: materialized private file must not be tracked")
        if path.is_symlink():
            if not path.exists():
                errors.append(f"{rel_posix}: broken symlink")
            continue
        if (
            rel_posix.startswith(SKIP_PREFIXES)
            or path.suffix.lower() in SKIP_SUFFIXES
            or not path.is_file()
            or path.resolve() == self_path
            or _is_binary(path)
        ):
            continue
        try:
            text = path.read_text(errors="replace")
        except OSError as error:
            errors.append(f"{rel_posix}: unreadable ({error})")
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for raw in _path_tokens(line):
                if _path_kind(rel_posix, raw) == "absolute_home":
                    errors.append(
                        f"{rel_posix}:{lineno}: forbidden absolute home path ({raw})"
                    )

    # Validate manifest.toml (every mapped entry must be Git-tracked AND exist in working tree)
    tracked_rel = {p.relative_to(repo_root).as_posix() for p in tracked}
    try:
        mappings = load_manifest(repo_root)
        for mapping in mappings.values():
            for rel_home in mapping.home_paths:
                expected = f"reference/{rel_home.as_posix()}"
                prefix = f"{expected}/"
                expected_path = repo_root / expected
                in_tree = expected_path.exists() or expected_path.is_symlink()
                tracked_exact = expected in tracked_rel and in_tree
                tracked_dir = any(
                    t.startswith(prefix)
                    and ((repo_root / t).exists() or (repo_root / t).is_symlink())
                    for t in tracked_rel
                )
                if not (tracked_exact or tracked_dir):
                    errors.append(
                        f"manifest.toml [apps.{mapping.name}]: missing tracked reference path {expected}"
                    )
            for rel_xdg in mapping.xdg_paths:
                expected = f"reference/.config/{rel_xdg.as_posix()}"
                prefix = f"{expected}/"
                expected_path = repo_root / expected
                in_tree = expected_path.exists() or expected_path.is_symlink()
                tracked_exact = expected in tracked_rel and in_tree
                tracked_dir = any(
                    t.startswith(prefix)
                    and ((repo_root / t).exists() or (repo_root / t).is_symlink())
                    for t in tracked_rel
                )
                if not (tracked_exact or tracked_dir):
                    errors.append(
                        f"manifest.toml [apps.{mapping.name}]: missing tracked reference path {expected}"
                    )
    except ManifestError as error:
        errors.append(str(error))

    # Validate global mise config has no duplicate backend identities
    mise_cfg = repo_root / "reference/.config/mise/config.toml"
    if mise_cfg.is_file():
        try:
            tools, aliases = parse_tool_declaration(mise_cfg, required=True)
            seen_backends: dict[str, str] = {}
            for alias, backend in aliases.items():
                if prev := seen_backends.get(backend):
                    errors.append(
                        f"reference/.config/mise/config.toml: duplicate backend {backend} ({prev}, {alias})"
                    )
                seen_backends[backend] = alias
            for tool in tools:
                if (alias := seen_backends.get(tool)) and alias in tools:
                    errors.append(
                        f"reference/.config/mise/config.toml: both alias {alias} and backend {tool} declared"
                    )
        except ValueError as error:
            errors.append(str(error))
    return errors


def shell_dialect(path: Path, first_two_lines: str) -> str | None:
    suffix = path.suffix.lower()
    if suffix == ".zsh" or path.name in {".zshrc", ".zshenv", ".zprofile"}:
        return "zsh"
    if suffix in {".bash", ".sh"} or path.name in {".bashrc", ".bash_profile"}:
        return "bash"
    lines = first_two_lines.splitlines()
    first = lines[0] if lines else ""
    if not first.startswith("#!"):
        return None
    if len(lines) >= 2 and lines[1].lstrip().startswith(('""":', "''':")):
        return None
    if "python" in first or "uv " in first:
        return None
    if "zsh" in first:
        return "zsh"
    if "bash" in first:
        return "bash"
    if first.endswith("/sh") or " sh" in first:
        return "sh"
    return None


def _check_one_shell(
    path: Path, dialect: str, zsh: str | None, bash: str | None, shellcheck: str | None
) -> list[str]:
    issues: list[str] = []
    if dialect == "zsh":
        if zsh:
            r = subprocess.run(
                [zsh, "-n", str(path)], check=False, capture_output=True, text=True
            )
            if r.returncode != 0:
                issues.append(f"zsh -n {path}: {(r.stderr or r.stdout).strip()}")
        return issues
    if bash and dialect in {"bash", "sh"}:
        r = subprocess.run(
            [bash, "-n", str(path)], check=False, capture_output=True, text=True
        )
        if r.returncode != 0:
            issues.append(f"bash -n {path}: {(r.stderr or r.stdout).strip()}")
    if shellcheck:
        r = subprocess.run(
            [shellcheck, "-s", dialect, "-S", "warning", str(path)],
            check=False,
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            issues.append(f"shellcheck {path}:\n{(r.stdout or r.stderr).strip()}")
    return issues


def python_files(repo_root: Path) -> list[Path]:
    """Return all tracked Python files, including extensionless scripts and polyglots."""
    skip_dirs = SKIP_PARTS - {"tests"}
    targets: list[Path] = []
    for path in _tracked_files(repo_root):
        rel = path.relative_to(repo_root)
        rel_posix = rel.as_posix()
        if (
            any(part in skip_dirs for part in rel.parts)
            or rel_posix.startswith(SKIP_PREFIXES)
            or rel_posix.startswith("services/macos-session-health/")
            or path.is_symlink()
            or not path.is_file()
        ):
            continue
        if path.suffix.lower() == ".py":
            targets.append(path)
            continue
        if path.suffix:
            continue
        try:
            with path.open(errors="replace") as handle:
                first = handle.readline()
                second = handle.readline()
        except OSError:
            continue
        if not first.startswith("#!"):
            continue
        if (
            "python" in first
            or "uv run" in first
            or second.lstrip().startswith(('""":', "''':"))
        ):
            targets.append(path)
    return sorted(targets)


def lint_python(repo_root: Path) -> int:
    """Run read-only Ruff lint and format checks over every tracked Python file."""
    targets = [str(p.relative_to(repo_root)) for p in python_files(repo_root)]
    if not targets:
        return 0
    for cmd in (
        ["ruff", "check", "--force-exclude", "pyproject.toml", *targets],
        ["ruff", "format", "--check", "--force-exclude", *targets],
    ):
        r = subprocess.run(cmd, cwd=repo_root, check=False)
        if r.returncode != 0:
            return r.returncode
    return 0


def lint_shell(
    repo_root: Path, *, executable_finder: ExecutableFinder = shutil.which
) -> list[str]:
    """Run zsh -n, bash -n, and shellcheck across all tracked shell files."""
    bash = executable_finder("bash")
    zsh = executable_finder("zsh")
    shellcheck = executable_finder("shellcheck")
    if bash is None or shellcheck is None:
        missing = [
            n for n, v in (("bash", bash), ("shellcheck", shellcheck)) if v is None
        ]
        raise RuntimeError(f"missing required shell lint tool(s): {', '.join(missing)}")

    targets: list[tuple[Path, str]] = []
    for path in _tracked_files(repo_root):
        rel = path.relative_to(repo_root)
        if (
            any(part in SKIP_PARTS for part in rel.parts)
            or rel.as_posix().startswith(SKIP_PREFIXES)
            or path.is_symlink()
            or not path.is_file()
        ):
            continue
        try:
            with path.open(errors="replace") as handle:
                head = handle.readline() + handle.readline()
        except OSError:
            continue
        if dialect := shell_dialect(path, head):
            targets.append((path, dialect))

    skipped_zsh = sum(1 for _, d in targets if d == "zsh") if zsh is None else 0
    if skipped_zsh:
        print(
            f"SKIPPED zsh -n for {skipped_zsh} Zsh file(s): zsh is not installed",
            file=sys.stderr,
        )

    errors: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for issues in pool.map(
            lambda item: _check_one_shell(item[0], item[1], zsh, bash, shellcheck),
            targets,
        ):
            errors.extend(issues)
    return errors


def _resolve_gitleaks() -> str:
    mise = canonical_mise_executable(Path.home()) or shutil.which("mise")
    if mise is None:
        raise RuntimeError("mise is required to resolve gitleaks")
    try:
        r = subprocess.run(
            [mise, "which", "gitleaks"],
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"failed to resolve gitleaks via mise: {error}") from error
    if r.returncode == 0 and (path := r.stdout.strip()):
        return path
    raise RuntimeError(
        f"gitleaks is not installed via mise ({(r.stderr or r.stdout).strip()})"
    )


def _safe_tracked_regular_files(repo_root: Path) -> list[Path]:
    """List git-tracked files whose ancestors are real dirs and leaf is a real file."""
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        check=True,
        capture_output=True,
    )
    valid: list[Path] = []
    for raw in completed.stdout.split(b"\0"):
        if not raw:
            continue
        rel = Path(os.fsdecode(raw))
        if rel.is_absolute() or ".." in rel.parts:
            continue
        current = repo_root
        ok = True
        parts = rel.parts
        for idx, part in enumerate(parts):
            current /= part
            try:
                st = current.lstat()
            except FileNotFoundError, NotADirectoryError:
                ok = False
                break
            is_leaf = idx == len(parts) - 1
            if is_leaf:
                if not stat.S_ISREG(st.st_mode):
                    ok = False
                    break
            elif not stat.S_ISDIR(st.st_mode):
                ok = False
                break
        if ok:
            valid.append(rel)
    return valid


def scan_secrets(repo_root: Path) -> tuple[int, str]:
    """Scan all tracked working-tree files with gitleaks dir in an isolated temp dir."""
    gitleaks = _resolve_gitleaks()
    tracked = _safe_tracked_regular_files(repo_root)
    with tempfile.TemporaryDirectory(prefix="dotfiles-secrets-") as temp_dir:
        temp_root = Path(temp_dir)
        for rel in tracked:
            src = repo_root / rel
            dst = temp_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        cmd = [gitleaks, "dir", "--no-banner", "--redact", "--verbose", "."]
        config = repo_root / ".gitleaks.toml"
        if config.is_file():
            cmd.extend(["--config", str(config)])
        completed = subprocess.run(
            cmd,
            cwd=temp_dir,
            check=False,
            capture_output=True,
            text=True,
        )
        output = (completed.stdout + completed.stderr).strip()
        return completed.returncode, output


ZERO_SHA = "0" * 40


def _commit_reachable(repo_root: Path, rev: str) -> bool:
    if not rev or set(rev) == {"0"}:
        return False
    r = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "-e", f"{rev}^{{commit}}"],
        check=False,
        capture_output=True,
    )
    return r.returncode == 0


def scan_push_secrets(
    repo_root: Path,
    *,
    from_ref: str | None = None,
    to_ref: str | None = None,
    remote_name: str | None = None,
) -> tuple[int, str]:
    """Scan commits about to be pushed using prek PRE_COMMIT_*_REF semantics."""
    if to_ref is None:
        to_ref = os.environ.get("PRE_COMMIT_TO_REF", "").strip()
    if from_ref is None:
        from_ref = os.environ.get("PRE_COMMIT_FROM_REF", "").strip()
    if remote_name is None:
        remote_name = os.environ.get("PRE_COMMIT_REMOTE_NAME", "").strip()

    # Manual/unscoped invocation falls back to full tracked working-tree scan.
    if not to_ref:
        return scan_secrets(repo_root)
    # Branch deletion pushes no commits.
    if to_ref == ZERO_SHA or set(to_ref) == {"0"}:
        return 0, ""

    if _commit_reachable(repo_root, from_ref):
        rev_range = f"{from_ref}..{to_ref}"
    elif remote_name:
        probe = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "rev-list",
                "--max-count=1",
                to_ref,
                "--not",
                f"--remotes={remote_name}",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0 and not probe.stdout.strip():
            return 0, ""
        rev_range = f"{to_ref} --not --remotes={remote_name}"
    else:
        rev_range = to_ref

    gitleaks = _resolve_gitleaks()
    cmd = [
        gitleaks,
        "git",
        "--no-banner",
        "--redact",
        "--verbose",
        f"--log-opts={rev_range} --diff-merges=first-parent",
    ]
    config = repo_root / ".gitleaks.toml"
    if config.is_file():
        cmd.extend(["--config", str(config)])
    completed = subprocess.run(
        cmd,
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    output = (completed.stdout + completed.stderr).strip()
    return completed.returncode, output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Repository lint, shell, and secret gates."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "repo", help="Check paths, private files, symlinks, manifest, and mise aliases."
    )
    sub.add_parser(
        "python",
        help="Check all tracked Python files (including extensionless scripts) with Ruff.",
    )
    sub.add_parser(
        "shell", help="Check shell scripts with zsh -n, bash -n, and shellcheck."
    )
    sub.add_parser("secrets", help="Scan tracked working-tree files with gitleaks.")
    sub.add_parser(
        "secrets-push",
        help="Scan pre-push commit range with gitleaks (uses PRE_COMMIT_*_REF).",
    )
    args = parser.parse_args(argv)

    try:
        if args.command == "repo":
            errors = lint_repo(REPO_ROOT)
            for msg in errors:
                print(f"ERROR   {msg}", file=sys.stderr)
            return 1 if errors else 0
        if args.command == "python":
            return lint_python(REPO_ROOT)
        if args.command == "shell":
            errors = lint_shell(REPO_ROOT)
            for msg in errors:
                print(f"ERROR   {msg}", file=sys.stderr)
            return 1 if errors else 0
        if args.command == "secrets-push":
            rc, output = scan_push_secrets(Path.cwd())
        else:
            rc, output = scan_secrets(REPO_ROOT)
        if output:
            print(output, file=sys.stderr if rc != 0 else sys.stdout)
        return rc
    except RuntimeError as error:
        print(f"ERROR   {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
