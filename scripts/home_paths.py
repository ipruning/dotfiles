"""Path confinement, expansion, and atomic writes shared across tasks."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def path_exists(path: Path) -> bool:
    """Treat a dangling symlink as an existing path."""
    return path.exists() or path.is_symlink()


def expand_home(value: str, home: Path) -> Path:
    """Expand a leading ~ against an explicit home directory."""
    if value == "~":
        return home
    if value.startswith("~/"):
        return home / value[2:]
    return Path(value)


def same_file(left: Path, right: Path) -> bool:
    """Compare two paths by inode when both exist, returning False on OSError."""
    if left == right:
        return True
    try:
        return left.samefile(right)
    except OSError:
        return False


def relative_path(path: Path, root: Path, label: str, error: type[Exception]) -> Path:
    try:
        relative = path.absolute().relative_to(root.absolute())
    except ValueError as cause:
        raise error(f"{label} is outside {root}: {path}") from cause
    if ".." in relative.parts:
        raise error(f"{label} traverses outside {root}: {path}")
    return relative


def validate_confined_parent(
    path: Path, root: Path, label: str, error: type[Exception]
) -> None:
    """Confine the nearest existing ancestor inside root before mkdir can follow symlinks."""
    existing = path.parent
    while not path_exists(existing):
        if existing == existing.parent:
            raise error(f"{label} has no existing ancestor: {path}")
        existing = existing.parent
    relative_path(existing.resolve(), root.resolve(), label, error)


def validate_live_parent(live_path: Path, home: Path, error: type[Exception]) -> None:
    """Refuse live paths whose parent chain escapes home through a symlink."""
    validate_confined_parent(live_path, home, "live parent", error)


def atomic_write_bytes(
    path: Path,
    content: bytes,
    *,
    mode: int | None = None,
    fsync: bool = False,
    prefix: str | None = None,
) -> None:
    """Atomically replace path with content using a same-directory temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=prefix or f".{path.name}.tmp-",
    )
    temporary = Path(temporary_name)
    try:
        if mode is not None:
            os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            if fsync:
                stream.flush()
                os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
