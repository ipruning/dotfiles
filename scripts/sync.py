"""Configuration sync: manifest.toml loading, diff, restore, and adopt."""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .common import (
    REPO_ROOT,
    HostPolicyError,
    require_mutation_allowed,
    validate_confined_parent,
)


class ManifestError(ValueError):
    """manifest.toml is missing, malformed, or references an invalid path."""


@dataclass(frozen=True)
class AppMapping:
    name: str
    home_paths: tuple[Path, ...]
    xdg_paths: tuple[Path, ...]
    linux_lite: bool = False


@dataclass(frozen=True)
class Drift:
    app: str
    reference: Path
    live: Path
    kind: str  # only-reference | only-live | modified | type-changed | unreadable
    detail: str | None = None


def _validate_relative(raw: object, field: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ManifestError(f"{field}: path must be a non-empty string")
    path = Path(raw)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or raw.startswith("~")
    ):
        raise ManifestError(
            f"{field}: path must be non-empty relative without '..': {raw}"
        )
    return path


def load_manifest(repo_root: Path) -> dict[str, AppMapping]:
    path = repo_root / "manifest.toml"
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ManifestError(f"cannot read {path}: {error}") from error
    apps_table = raw.get("apps")
    if not isinstance(apps_table, dict) or not apps_table:
        raise ManifestError(f"{path} must define a non-empty [apps] table")
    mappings: dict[str, AppMapping] = {}
    for name, entry in apps_table.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            raise ManifestError(f"{path}: invalid app entry {name!r}")
        unknown = sorted(
            str(k) for k in entry if k not in {"home", "xdg", "linux_lite"}
        )
        if unknown:
            raise ManifestError(
                f"{path} [apps.{name}]: unknown keys {', '.join(unknown)}"
            )
        home_raw = entry.get("home", [])
        xdg_raw = entry.get("xdg", [])
        linux_lite = entry.get("linux_lite", False)
        if not isinstance(home_raw, list) or not isinstance(xdg_raw, list):
            raise ManifestError(f"{path} [apps.{name}]: home/xdg must be lists")
        if not isinstance(linux_lite, bool):
            raise ManifestError(f"{path} [apps.{name}]: linux_lite must be a boolean")
        home_paths = tuple(
            _validate_relative(item, f"[apps.{name}].home") for item in home_raw
        )
        xdg_paths = tuple(
            _validate_relative(item, f"[apps.{name}].xdg") for item in xdg_raw
        )
        if not home_paths and not xdg_paths:
            raise ManifestError(f"{path} [apps.{name}]: must declare at least one path")
        mappings[name] = AppMapping(name, home_paths, xdg_paths, linux_lite)
    return mappings


def _xdg_root(home: Path) -> Path:
    raw = (
        os.environ.get("XDG_CONFIG_HOME", "").strip()
        if home.resolve() == Path.home().resolve()
        else ""
    )
    xdg = Path(raw).expanduser() if raw else home / ".config"
    if not xdg.is_relative_to(home) or ".." in xdg.parts:
        raise ManifestError(f"XDG_CONFIG_HOME must be within {home}: {xdg}")
    return xdg


def app_pairs(
    repo_root: Path, home: Path, mapping: AppMapping
) -> list[tuple[Path, Path]]:
    references = repo_root / "reference"
    pairs: set[tuple[Path, Path]] = {
        (references / rel, home / rel) for rel in mapping.home_paths
    }
    if mapping.xdg_paths:
        xdg = _xdg_root(home)
        pairs.update(
            (references / ".config" / rel, xdg / rel) for rel in mapping.xdg_paths
        )
    return sorted(pairs, key=lambda pair: (str(pair[0]), str(pair[1])))


def _file_kind(path: Path) -> str | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "dir"
    return "other"


def _live_resolves_to_reference(live: Path, reference: Path) -> bool:
    """True only when live (via leaf or parent symlink) resolves to reference's path (not hardlinks)."""
    try:
        return live.resolve(strict=True) == reference.resolve(strict=True)
    except OSError:
        return False


def _compare(
    app: str, reference: Path, live: Path, *, require_links: bool
) -> Iterator[Drift]:
    try:
        ref_kind = _file_kind(reference)
        live_kind = _file_kind(live)
        # Treat direct leaf symlinks and files reached through a parent symlink
        # to reference/ as converged, while keeping regular hardlinks visible.
        if (
            ref_kind in {"file", "dir"}
            and live_kind is not None
            and _live_resolves_to_reference(live, reference)
        ):
            return
        if ref_kind != live_kind:
            if ref_kind is None:
                yield Drift(app, reference, live, "only-live")
            elif live_kind is None:
                yield Drift(app, reference, live, "only-reference")
            else:
                yield Drift(app, reference, live, "type-changed")
            return
        if ref_kind == "dir":
            names = {p.name for p in reference.iterdir()} | {
                p.name for p in live.iterdir()
            }
            for name in sorted(names):
                yield from _compare(
                    app, reference / name, live / name, require_links=require_links
                )
            return
        if (
            ref_kind == "file"
            and (require_links or reference.read_bytes() != live.read_bytes())
        ) or (ref_kind == "link" and reference.readlink() != live.readlink()):
            yield Drift(app, reference, live, "modified")
    except OSError as error:
        yield Drift(app, reference, live, "unreadable", str(error))


def inspect_drift(
    repo_root: Path,
    home: Path,
    app: str | None = None,
    *,
    linux_lite: bool | None = None,
    require_links: bool = False,
) -> list[Drift]:
    """Compare mapped reference/ paths against live $HOME paths."""
    mappings = load_manifest(repo_root)
    if not (repo_root / "reference").is_dir():
        raise ManifestError(f"reference directory missing: {repo_root / 'reference'}")
    if app is not None:
        if app not in mappings:
            raise ManifestError(f"unknown application: {app}")
        selected = [mappings[app]]
    else:
        use_lite = platform.system() == "Linux" if linux_lite is None else linux_lite
        selected = [
            mappings[name]
            for name in sorted(mappings)
            if not use_lite or mappings[name].linux_lite
        ]
    drifts: list[Drift] = []
    for mapping in selected:
        for reference, live in app_pairs(repo_root, home, mapping):
            drifts.extend(
                _compare(mapping.name, reference, live, require_links=require_links)
            )
    return drifts


def _backup_live(home: Path, live: Path, backup_root: Path) -> Path:
    relative = live.relative_to(home) if live.is_relative_to(home) else Path(live.name)
    destination = backup_root / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    if live.is_symlink():
        destination.symlink_to(live.readlink())
        live.unlink()
    else:
        shutil.move(str(live), str(destination))
    return destination


def _restore_from_backup(backup: Path, live: Path) -> None:
    if live.is_symlink():
        live.unlink()
    if backup.is_symlink():
        live.symlink_to(backup.readlink())
        backup.unlink()
    else:
        shutil.move(str(backup), str(live))


def restore_app(
    repo_root: Path,
    home: Path,
    app: str,
    *,
    apply: bool = False,
) -> tuple[int, list[str]]:
    """Preview or link one application's reference files into $HOME."""
    if apply:
        require_mutation_allowed(home)
    drifts = [
        d
        for d in inspect_drift(repo_root, home, app, require_links=True)
        if d.kind != "only-live"
    ]
    if not drifts:
        return 0, [f"OK      restore {app}: already converged"]

    messages: list[str] = []
    failed = False
    backup_root: Path | None = None

    def _get_backup_root() -> Path:
        nonlocal backup_root
        if backup_root is None:
            parent = home / ".local/state/dotfiles/restore-backups"
            parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            backup_root = Path(tempfile.mkdtemp(dir=parent, prefix=f"{stamp}-"))
        return backup_root

    for drift in drifts:
        if drift.kind == "unreadable":
            messages.append(f"ERROR   {drift.live}: {drift.detail}")
            failed = True
            continue
        if not apply:
            messages.append(f"PLANNED link {drift.live} -> {drift.reference}")
            continue
        backup: Path | None = None
        try:
            validate_confined_parent(drift.live, home, "live")
            if _live_resolves_to_reference(drift.live, drift.reference):
                messages.append(f"OK      {drift.live}: already points to reference")
                continue
            drift.live.parent.mkdir(parents=True, exist_ok=True)
            if drift.live.exists() or drift.live.is_symlink():
                backup = _backup_live(home, drift.live, _get_backup_root())
            if drift.reference.is_symlink():
                drift.live.symlink_to(drift.reference.readlink())
            else:
                drift.live.symlink_to(
                    drift.reference, target_is_directory=drift.reference.is_dir()
                )
            note = f" (backup: {backup})" if backup else ""
            messages.append(f"LINKED  {drift.live} -> {drift.reference}{note}")
        except (OSError, ValueError) as error:
            rollback_note = ""
            if backup is not None and (backup.exists() or backup.is_symlink()):
                try:
                    _restore_from_backup(backup, drift.live)
                    rollback_note = " (restored original live path)"
                except OSError as rb_error:
                    rollback_note = f" (rollback failed: {rb_error}; original preserved at {backup})"
            messages.append(f"ERROR   {drift.live}: {error}{rollback_note}")
            failed = True
    return (1 if failed else 0), messages


def _check_git_clean_batch(repo_root: Path, targets: list[Path]) -> list[str]:
    """Fail-closed Git cleanliness check (including ignored files) without index locks."""
    if not targets:
        return []
    no_lock_env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    probe = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(repo_root),
            "rev-parse",
            "--is-inside-work-tree",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=no_lock_env,
    )
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return [f"ERROR   {repo_root} is not a verified Git worktree; refusing adopt"]
    relatives = sorted({t.relative_to(repo_root).as_posix() for t in targets})
    completed = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(repo_root),
            "status",
            "--porcelain=v1",
            "--ignored",
            "--",
            *relatives,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=no_lock_env,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        return [f"ERROR   git status check failed: {detail or completed.returncode}"]
    dirty_lines = [line for line in completed.stdout.splitlines() if line.strip()]
    if not dirty_lines:
        return []
    return [
        f"ERROR   {line[3:]}: uncommitted or ignored Git state ({line[:2].strip()}); commit, revert, or clean first"
        for line in dirty_lines
    ]


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _stage_and_swap_adopt(live: Path, reference: Path) -> None:
    """Copy live into a sibling temp path first, then swap onto reference with rollback."""
    reference.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(
        tempfile.mkdtemp(dir=reference.parent, prefix=f".{reference.name}.stage-")
    )
    staged = stage_dir / reference.name
    old_stash: Path | None = None
    try:
        if live.is_symlink():
            staged.symlink_to(live.readlink())
        elif live.is_dir():
            shutil.copytree(live, staged, symlinks=True)
        else:
            shutil.copy2(live, staged)

        if reference.exists() or reference.is_symlink():
            old_stash = stage_dir / f"old.{reference.name}"
            reference.rename(old_stash)
        try:
            staged.rename(reference)
        except OSError:
            if old_stash is not None and (old_stash.exists() or old_stash.is_symlink()):
                old_stash.rename(reference)
            raise
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def adopt_app(
    repo_root: Path,
    home: Path,
    app: str,
    *,
    apply: bool = False,
) -> tuple[int, list[str]]:
    """Preview or copy live files back into reference/ (and remove deleted live paths)."""
    if apply:
        require_mutation_allowed(home)
    drifts = inspect_drift(repo_root, home, app, require_links=False)
    if not drifts:
        return 0, [f"OK      adopt {app}: no live differences"]

    mappings = load_manifest(repo_root)
    top_level_refs = {ref for ref, _ in app_pairs(repo_root, home, mappings[app])}
    ref_root = repo_root / "reference"
    pre_errors: list[str] = []
    for drift in drifts:
        if drift.kind == "unreadable":
            pre_errors.append(f"ERROR   {drift.live}: {drift.detail}")
            continue
        try:
            validate_confined_parent(drift.reference, ref_root, "reference")
            validate_confined_parent(drift.live, home, "live")
            if drift.live.is_symlink() and not drift.live.resolve(
                strict=False
            ).is_relative_to(home.resolve()):
                raise ValueError(f"live symlink target is outside {home}: {drift.live}")
            if drift.kind == "only-reference":
                for anc in (drift.live.parent, *drift.live.parent.parents):
                    if anc == home:
                        break
                    if anc.is_symlink() and not anc.exists():
                        raise ValueError(f"live parent is a broken symlink: {anc}")
                if drift.reference in top_level_refs:
                    pre_errors.append(
                        f"ERROR   {drift.reference}: top-level manifest.toml entry deleted in live; update manifest.toml instead of deleting via adopt"
                    )
        except ValueError as error:
            pre_errors.append(f"ERROR   {drift.live}: {error}")

    pre_errors.extend(
        _check_git_clean_batch(
            repo_root, [d.reference for d in drifts if d.kind != "unreadable"]
        )
    )
    if pre_errors:
        return 1, pre_errors

    if not apply:
        return 0, [
            (
                f"PLANNED remove {d.reference} (deleted in live)"
                if d.kind == "only-reference"
                else f"PLANNED adopt {d.live} -> {d.reference}"
            )
            for d in drifts
        ]

    messages: list[str] = []
    failed = False
    for drift in drifts:
        try:
            if drift.kind == "only-reference":
                _remove_path(drift.reference)
                messages.append(f"REMOVED {drift.reference}")
            else:
                _stage_and_swap_adopt(drift.live, drift.reference)
                messages.append(f"ADOPTED {drift.live} -> {drift.reference}")
        except (OSError, ValueError) as error:
            messages.append(f"ERROR   {drift.live}: {error}")
            failed = True
    return (1 if failed else 0), messages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Diff, restore, or adopt dotfiles.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_diff = sub.add_parser("diff", help="Show drift between reference/ and $HOME.")
    p_diff.add_argument("app", nargs="?", help="Limit to one app from manifest.toml.")
    p_diff.add_argument("--all", action="store_true", help="Include all apps on Linux.")
    p_diff.add_argument(
        "--require-links",
        action="store_true",
        help="Report regular live files as modified even when bytes match reference.",
    )

    p_restore = sub.add_parser("restore", help="Preview or link one app into $HOME.")
    p_restore.add_argument("app", help="App name from manifest.toml.")
    p_restore.add_argument("--apply", action="store_true", help="Write symlinks.")

    p_adopt = sub.add_parser(
        "adopt", help="Preview or copy live files into reference/."
    )
    p_adopt.add_argument("app", help="App name from manifest.toml.")
    p_adopt.add_argument("--apply", action="store_true", help="Write into reference/.")

    args = parser.parse_args(argv)
    home = Path.home()
    try:
        if args.command == "diff":
            drifts = inspect_drift(
                REPO_ROOT,
                home,
                args.app,
                linux_lite=False if args.all else None,
                require_links=args.require_links,
            )
            if not drifts:
                print("No drift.")
                return 0
            for d in drifts:
                extra = f" ({d.detail})" if d.detail else ""
                print(f"{d.kind:14s} [{d.app}] {d.live}{extra}")
            return 1 if any(d.kind == "unreadable" for d in drifts) else 0
        if args.command == "restore":
            rc, lines = restore_app(REPO_ROOT, home, args.app, apply=args.apply)
            for line in lines:
                print(line, file=sys.stderr if line.startswith("ERROR") else sys.stdout)
            return rc
        rc, lines = adopt_app(REPO_ROOT, home, args.app, apply=args.apply)
        for line in lines:
            print(line, file=sys.stderr if line.startswith("ERROR") else sys.stdout)
        return rc
    except (HostPolicyError, ManifestError) as error:
        print(f"ERROR   {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
