"""Configuration sync: manifest.toml loading, diff, restore, and adopt."""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import stat
import subprocess
import sys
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
    if path.is_absolute() or ".." in path.parts or raw.startswith("~"):
        raise ManifestError(f"{field}: path must be relative without '..': {raw}")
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


def _compare(
    app: str, reference: Path, live: Path, *, require_links: bool
) -> Iterator[Drift]:
    try:
        ref_kind = _file_kind(reference)
        live_kind = _file_kind(live)
        if ref_kind in {"file", "dir"} and live_kind == "link":
            try:
                if live.samefile(reference):
                    return
            except FileNotFoundError:
                pass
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


def _backup_live(home: Path, live: Path, stamp: str) -> Path:
    backup_root = home / ".local/state/dotfiles/restore-backups" / stamp
    relative = live.relative_to(home) if live.is_relative_to(home) else Path(live.name)
    destination = backup_root / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    if live.is_symlink():
        destination.symlink_to(live.readlink())
        live.unlink()
    elif live.is_dir():
        shutil.move(str(live), str(destination))
    else:
        shutil.move(str(live), str(destination))
    return destination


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
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    messages: list[str] = []
    failed = False
    for drift in drifts:
        if drift.kind == "unreadable":
            messages.append(f"ERROR   {drift.live}: {drift.detail}")
            failed = True
            continue
        if not apply:
            messages.append(f"PLANNED link {drift.live} -> {drift.reference}")
            continue
        try:
            validate_confined_parent(drift.live, home, "live")
            drift.live.parent.mkdir(parents=True, exist_ok=True)
            backup: Path | None = None
            if drift.live.exists() or drift.live.is_symlink():
                backup = _backup_live(home, drift.live, stamp)
            if drift.reference.is_symlink():
                drift.live.symlink_to(drift.reference.readlink())
            else:
                drift.live.symlink_to(
                    drift.reference, target_is_directory=drift.reference.is_dir()
                )
            note = f" (backup: {backup})" if backup else ""
            messages.append(f"LINKED  {drift.live} -> {drift.reference}{note}")
        except (OSError, ValueError) as error:
            messages.append(f"ERROR   {drift.live}: {error}")
            failed = True
    return (1 if failed else 0), messages


def _git_path_dirty(repo_root: Path, target: Path) -> bool:
    if not (repo_root / ".git").exists():
        return False
    relative = target.relative_to(repo_root).as_posix()
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain=v1", "--", relative],
        check=False,
        capture_output=True,
        text=True,
    )
    return completed.returncode == 0 and bool(completed.stdout.strip())


def adopt_app(
    repo_root: Path,
    home: Path,
    app: str,
    *,
    apply: bool = False,
) -> tuple[int, list[str]]:
    """Preview or copy live files back into reference/ for one application."""
    if apply:
        require_mutation_allowed(home)
    drifts = [
        d
        for d in inspect_drift(repo_root, home, app, require_links=False)
        if d.kind != "only-reference"
    ]
    if not drifts:
        return 0, [f"OK      adopt {app}: no live differences"]
    messages: list[str] = []
    failed = False
    ref_root = repo_root / "reference"
    for drift in drifts:
        if drift.kind == "unreadable":
            messages.append(f"ERROR   {drift.live}: {drift.detail}")
            failed = True
            continue
        if _git_path_dirty(repo_root, drift.reference):
            messages.append(
                f"ERROR   {drift.reference}: has uncommitted Git changes; commit or revert first"
            )
            failed = True
            continue
        if not apply:
            messages.append(f"PLANNED adopt {drift.live} -> {drift.reference}")
            continue
        try:
            validate_confined_parent(drift.reference, ref_root, "reference")
            drift.reference.parent.mkdir(parents=True, exist_ok=True)
            if drift.reference.is_symlink() or drift.reference.is_file():
                drift.reference.unlink()
            elif drift.reference.is_dir():
                shutil.rmtree(drift.reference)
            if drift.live.is_symlink():
                drift.reference.symlink_to(drift.live.readlink())
            elif drift.live.is_dir():
                shutil.copytree(drift.live, drift.reference, symlinks=True)
            else:
                shutil.copy2(drift.live, drift.reference)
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
