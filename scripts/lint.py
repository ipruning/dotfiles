"""Repository static gates: repo lint, shell syntax/ShellCheck, secrets, and service tests."""

import argparse
import concurrent.futures
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .common import REPO_ROOT, ExecutableFinder, parse_tool_declaration
from .sync import ManifestError, load_manifest

ABSOLUTE_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9._-])"
    r"(?:/(?:Users|home)/[A-Za-z0-9._-]+|/root)"
    r"(?:/(?:\\ |[^\s\"'<>),;:\]\}\\])*)?"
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
SERVICE_TEST_SUITES = (
    "services/macos-session-health/macos-session-health-notification-test.py",
    "services/macos-session-health/macos-session-health-test",
    "services/macos-maxfiles/macos-maxfiles-test",
    "services/macos-net-tuning/macos-net-tuning-test",
    "services/cursoruiviewservice-watchdog/cursoruiviewservice-watchdog-test",
)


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


def _absolute_home_tokens(line: str) -> list[str]:
    urls = [m.span() for m in URL_RE.finditer(line)]
    return [
        match.group(0).rstrip(".,:")
        for match in ABSOLUTE_HOME_RE.finditer(line)
        if not any(a <= match.start() < b for a, b in urls)
    ]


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
            for raw in _absolute_home_tokens(line):
                errors.append(
                    f"{rel_posix}:{lineno}: forbidden absolute home path ({raw})"
                )

    tracked_rel = {p.relative_to(repo_root).as_posix() for p in tracked}
    try:
        mappings = load_manifest(repo_root)
        for mapping in mappings.values():
            expected_paths = (
                *(f"reference/{p.as_posix()}" for p in mapping.home_paths),
                *(f"reference/.config/{p.as_posix()}" for p in mapping.xdg_paths),
            )
            for expected in expected_paths:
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
    if suffix == ".bash" or path.name in {".bashrc", ".bash_profile"}:
        return "bash"
    if suffix == ".sh":
        return "sh"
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
    path: Path,
    dialect: str,
    zsh: str | None,
    bash: str | None,
    sh: str | None,
    shellcheck: str | None,
) -> list[str]:
    issues: list[str] = []
    syntax_bin = {"zsh": zsh, "bash": bash, "sh": sh}.get(dialect)
    if syntax_bin:
        r = subprocess.run(
            [syntax_bin, "-n", str(path)], check=False, capture_output=True, text=True
        )
        if r.returncode != 0:
            issues.append(f"{dialect} -n {path}: {(r.stderr or r.stdout).strip()}")
    if dialect in {"bash", "sh"} and shellcheck:
        r = subprocess.run(
            [shellcheck, "-s", dialect, "-S", "warning", str(path)],
            check=False,
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            issues.append(f"shellcheck {path}:\n{(r.stdout or r.stderr).strip()}")
    return issues


def lint_shell(
    repo_root: Path, *, executable_finder: ExecutableFinder = shutil.which
) -> list[str]:
    """Run zsh -n, bash -n, sh -n, and shellcheck across all tracked shell files."""
    bash = executable_finder("bash")
    sh = executable_finder("sh")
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
            lambda item: _check_one_shell(item[0], item[1], zsh, bash, sh, shellcheck),
            targets,
        ):
            errors.extend(issues)
    return errors


def _require_gitleaks() -> str:
    if path := shutil.which("gitleaks"):
        return path
    raise RuntimeError("gitleaks is not installed on PATH")


def _safe_tracked_regular_files(repo_root: Path) -> list[Path]:
    """List git-tracked regular files confined within repo_root."""
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        check=False,
        capture_output=True,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"git ls-files failed: {completed.stderr.decode(errors='replace').strip()}"
        )
    repo_real = repo_root.resolve()
    valid: list[Path] = []
    for raw in completed.stdout.split(b"\0"):
        if not raw:
            continue
        rel = Path(os.fsdecode(raw))
        full = repo_root / rel
        if full.is_symlink() or not full.is_file():
            continue
        try:
            if full.resolve().is_relative_to(repo_real):
                valid.append(rel)
        except OSError:
            continue
    return valid


def _gitleaks_config_args(repo_root: Path) -> list[str]:
    config = repo_root / ".gitleaks.toml"
    return ["--config", str(config)] if config.is_file() else []


def scan_secrets(repo_root: Path) -> tuple[int, str]:
    """Scan all tracked working-tree files with gitleaks dir in an isolated temp dir."""
    gitleaks = _require_gitleaks()
    tracked = _safe_tracked_regular_files(repo_root)
    with tempfile.TemporaryDirectory(prefix="dotfiles-secrets-") as temp_dir:
        temp_root = Path(temp_dir)
        for rel in tracked:
            dst = temp_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo_root / rel, dst)
        cmd = [
            gitleaks,
            "dir",
            "--no-banner",
            "--redact",
            "--verbose",
            ".",
            *_gitleaks_config_args(repo_root),
        ]
        completed = subprocess.run(
            cmd, cwd=temp_dir, check=False, capture_output=True, text=True
        )
        return completed.returncode, (completed.stdout + completed.stderr).strip()


def _is_zero_sha(rev: str) -> bool:
    return bool(rev) and set(rev) == {"0"}


def _commit_reachable(repo_root: Path, rev: str) -> bool:
    if not rev or _is_zero_sha(rev):
        return False
    r = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "-e", f"{rev}^{{commit}}"],
        check=False,
        capture_output=True,
    )
    return r.returncode == 0


def _is_ancestor(repo_root: Path, ancestor: str, desc: str) -> bool:
    r = subprocess.run(
        ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", ancestor, desc],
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
    floor_sha: str | None = None,
    fetch_missing_from: bool = False,
) -> tuple[int, str]:
    """Scan a commit range with gitleaks (used by pre-push hooks and GitHub Actions)."""
    if to_ref is None:
        to_ref = os.environ.get("PRE_COMMIT_TO_REF", "").strip()
    if from_ref is None:
        from_ref = os.environ.get("PRE_COMMIT_FROM_REF", "").strip()
    if remote_name is None:
        remote_name = os.environ.get("PRE_COMMIT_REMOTE_NAME", "").strip()

    if not to_ref:
        return scan_secrets(repo_root)
    if _is_zero_sha(to_ref):
        return 0, ""

    if (
        fetch_missing_from
        and from_ref
        and not _is_zero_sha(from_ref)
        and not _commit_reachable(repo_root, from_ref)
    ):
        subprocess.run(
            ["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", from_ref],
            check=False,
            capture_output=True,
        )

    if _commit_reachable(repo_root, from_ref):
        rev_range = f"{from_ref}..{to_ref}"
    elif floor_sha:
        if not _is_ancestor(repo_root, floor_sha, to_ref):
            raise RuntimeError(
                "cannot establish a trusted base commit for secret range scan"
            )
        rev_range = f"{floor_sha}..{to_ref}"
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

    gitleaks = _require_gitleaks()
    cmd = [
        gitleaks,
        "git",
        "--no-banner",
        "--redact",
        "--verbose",
        f"--log-opts={rev_range} --diff-merges=first-parent",
        *_gitleaks_config_args(repo_root),
    ]
    completed = subprocess.run(
        cmd, cwd=repo_root, check=False, capture_output=True, text=True
    )
    return completed.returncode, (completed.stdout + completed.stderr).strip()


def run_service_tests(repo_root: Path) -> int:
    """Run all macOS service test suites concurrently."""
    if platform.system() != "Darwin":
        print("skipped: service suites are macOS-only")
        return 0

    def _run(suite: str) -> tuple[str, subprocess.CompletedProcess[str]]:
        return suite, subprocess.run(
            [sys.executable, "-B", str(repo_root / suite)],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
        )

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(SERVICE_TEST_SUITES)
    ) as pool:
        results = list(pool.map(_run, SERVICE_TEST_SUITES))

    exit_code = 0
    for suite, res in results:
        if res.stdout:
            sys.stdout.write(res.stdout)
        if res.stderr:
            sys.stderr.write(res.stderr)
        if res.returncode != 0:
            detail = (
                f"signal {-res.returncode}"
                if res.returncode < 0
                else f"exit {res.returncode}"
            )
            print(f"FAILED {suite} ({detail})", file=sys.stderr)
            exit_code = (
                128 + (-res.returncode) if res.returncode < 0 else res.returncode
            )
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Repository lint, shell, secret, and service-test gates."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "repo", help="Check paths, private files, symlinks, manifest, and mise aliases."
    )
    sub.add_parser(
        "shell", help="Check shell scripts with zsh -n, bash -n, sh -n, and shellcheck."
    )
    sub.add_parser("secrets", help="Scan tracked working-tree files with gitleaks.")
    push_p = sub.add_parser(
        "secrets-push",
        help="Scan a commit range with gitleaks (pre-push hook or CI).",
    )
    push_p.add_argument("--from-ref", default=None)
    push_p.add_argument("--to-ref", default=None)
    push_p.add_argument("--remote", default=None)
    push_p.add_argument("--floor-sha", default=None)
    push_p.add_argument("--fetch-missing-from", action="store_true")
    sub.add_parser("services", help="Run macOS service test suites concurrently.")
    args = parser.parse_args(argv)

    try:
        if args.command == "repo":
            errors = lint_repo(REPO_ROOT)
            for msg in errors:
                print(f"ERROR   {msg}", file=sys.stderr)
            return 1 if errors else 0
        if args.command == "shell":
            errors = lint_shell(REPO_ROOT)
            for msg in errors:
                print(f"ERROR   {msg}", file=sys.stderr)
            return 1 if errors else 0
        if args.command == "services":
            return run_service_tests(REPO_ROOT)
        if args.command == "secrets-push":
            rc, output = scan_push_secrets(
                Path.cwd(),
                from_ref=args.from_ref,
                to_ref=args.to_ref,
                remote_name=args.remote,
                floor_sha=args.floor_sha,
                fetch_missing_from=args.fetch_missing_from,
            )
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
