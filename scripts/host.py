"""Host utilities: Linux Lite bootstrap and per-host software inventory snapshots."""

from __future__ import annotations

import argparse
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .common import (
    REPO_ROOT,
    HostPolicyError,
    atomic_write_bytes,
    require_mutation_allowed,
)

BASH_START = "# >>> dotfiles linux-lite >>>"
BASH_END = "# <<< dotfiles linux-lite <<<"
_EARLY_RETURN_RE = re.compile(
    r"(?m)^[ \t]*(?:case[ \t]+\$-[ \t]+in|\[[ \t]+-z[ \t]+\"\$PS1\"[ \t]+\]|\[\[[ \t]+\$-[ \t]+!=[ \t]+\*i\*[ \t]+\]\])"
)
_GH_EXT_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def _upsert_managed_block(existing: str, block: str) -> str:
    pattern = re.compile(
        rf"{re.escape(BASH_START)}.*?{re.escape(BASH_END)}\n*",
        re.DOTALL,
    )
    cleaned = pattern.sub("", existing)

    # Place before distro non-interactive early-return guards so non-interactive
    # Bash shells still get ~/.local/bin and mise shims.
    if guard := _EARLY_RETURN_RE.search(cleaned):
        before = cleaned[: guard.start()]
        after = cleaned[guard.start() :]
        if before and not before.endswith("\n"):
            before += "\n"
        sep = "\n" if after and not after.startswith("\n") else ""
        return f"{before}{block}{sep}{after}"

    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    prefix = "\n" if cleaned and not cleaned.endswith("\n\n") else ""
    return f"{cleaned}{prefix}{block}"


def _git_includes_private(gitconfig: Path) -> tuple[bool, str | None]:
    if not gitconfig.exists():
        return False, None
    completed = subprocess.run(
        [
            "git",
            "config",
            "--file",
            str(gitconfig),
            "--get-all",
            "include.path",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode == 1:
        return False, None
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        return (
            False,
            f"invalid Git config {gitconfig}: {detail or completed.returncode}",
        )
    values = {line.strip() for line in completed.stdout.splitlines() if line.strip()}
    return "~/.private.gitconfig" in values, None


def setup_linux_lite(
    repo_root: Path, home: Path, *, apply: bool = False
) -> tuple[int, list[str]]:
    """Preview or configure ~/.bashrc and ~/.gitconfig for Linux Lite hosts."""
    if apply:
        require_mutation_allowed(home)
    init_script = repo_root / "shell/bash/init.bash"
    if not init_script.is_file():
        return 1, [f"ERROR   missing {init_script}"]

    bashrc = home / ".bashrc"
    gitconfig = home / ".gitconfig"
    messages: list[str] = []

    desired_block = (
        f'{BASH_START}\n[ -r "{init_script}" ] && . "{init_script}"\n{BASH_END}\n'
    )
    existing_bash = bashrc.read_text() if bashrc.is_file() else ""
    updated_bash = _upsert_managed_block(existing_bash, desired_block)
    need_bash_write = updated_bash != existing_bash

    has_include, git_error = _git_includes_private(gitconfig)
    if git_error:
        return 1, [f"ERROR   {git_error}"]
    need_git_write = not has_include

    if need_bash_write and bashrc.is_symlink():
        return 1, [
            f"ERROR   refusing to replace symlinked {bashrc} (-> {bashrc.readlink()})"
        ]
    if need_git_write and gitconfig.is_symlink():
        return 1, [
            f"ERROR   refusing to replace symlinked {gitconfig} (-> {gitconfig.readlink()})"
        ]

    if need_bash_write:
        if apply:
            atomic_write_bytes(bashrc, updated_bash.encode())
            messages.append(f"UPDATED {bashrc}")
        else:
            messages.append(f"PLANNED update {bashrc}")
    else:
        messages.append(f"OK      {bashrc}")

    if need_git_write:
        existing_git = gitconfig.read_text() if gitconfig.is_file() else ""
        addition = "\n[include]\n\tpath = ~/.private.gitconfig\n"
        updated_git = (
            existing_git.rstrip("\n")
            + ("\n" if existing_git else "")
            + addition.lstrip("\n")
        )
        if apply:
            atomic_write_bytes(gitconfig, updated_git.encode())
            messages.append(f"UPDATED {gitconfig}")
        else:
            messages.append(f"PLANNED update {gitconfig}")
    else:
        messages.append(f"OK      {gitconfig}")
    return 0, messages


def sanitize_host(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name.split(".", 1)[0]).strip("-")
    if not cleaned:
        raise ValueError(f"cannot derive host name from {name!r}")
    return cleaned


def _collect_applications(apps_root: Path) -> tuple[str | None, str | None]:
    if not apps_root.is_dir():
        return None, None
    apps = sorted(p.stem for p in apps_root.iterdir() if p.suffix == ".app")
    apps_text = ("\n".join(apps) + "\n") if apps else ""
    setapp_dir = apps_root / "Setapp"
    setapp_text: str | None = None
    if setapp_dir.is_dir():
        setapps = sorted(p.stem for p in setapp_dir.iterdir() if p.suffix == ".app")
        setapp_text = ("\n".join(setapps) + "\n") if setapps else ""
    return apps_text, setapp_text


def _parse_gh_extensions(stdout: str) -> tuple[str | None, str | None]:
    non_empty = [line for line in stdout.splitlines() if line.strip()]
    if not non_empty:
        return "", None
    parsed: list[str] = []
    for line in non_empty:
        parts = line.split("\t")
        if len(parts) < 2 or not _GH_EXT_SLUG_RE.match(parts[1].strip()):
            return None, f"unrecognized gh extension list line: {line!r}"
        parsed.append(parts[1].strip())
    return "\n".join(sorted(parsed)) + "\n", None


def snapshot_inventory(
    repo_root: Path,
    home: Path,
    *,
    host: str | None = None,
    apply: bool = False,
    apps_root: Path = Path("/Applications"),
) -> tuple[int, list[str]]:
    """Preview or write Brewfile, applications.txt, setapp.txt, and gh_extensions.txt."""
    if apply:
        require_mutation_allowed(home)
    host_name = sanitize_host(host or platform.node())
    out_dir = repo_root / "inventory" / host_name
    outputs: dict[Path, str] = {}
    messages: list[str] = []

    if brew := shutil.which("brew"):
        if apply:
            r = subprocess.run(
                [brew, "bundle", "dump", "--file=-", "--force"],
                cwd=home,
                check=False,
                capture_output=True,
                text=True,
            )
            if r.returncode != 0:
                return 1, [f"ERROR   brew bundle dump failed: {r.stderr.strip()}"]
            if not r.stdout.strip():
                return 1, ["ERROR   brew bundle dump produced empty output"]
            outputs[out_dir / "Brewfile"] = r.stdout
        else:
            messages.append(f"PLANNED {out_dir / 'Brewfile'} (brew bundle dump)")

    apps_text, setapp_text = _collect_applications(apps_root)
    if apps_text is not None:
        if apply:
            if not apps_text.strip():
                return 1, [f"ERROR   no .app bundles found under {apps_root}"]
            outputs[out_dir / "applications.txt"] = apps_text
        else:
            messages.append(f"PLANNED {out_dir / 'applications.txt'}")
    if setapp_text is not None:
        if apply:
            outputs[out_dir / "setapp.txt"] = setapp_text
        else:
            messages.append(f"PLANNED {out_dir / 'setapp.txt'}")

    if gh := shutil.which("gh"):
        if apply:
            r = subprocess.run(
                [gh, "extension", "list"],
                cwd=home,
                check=False,
                capture_output=True,
                text=True,
            )
            if r.returncode != 0:
                return 1, [f"ERROR   gh extension list failed: {r.stderr.strip()}"]
            parsed, err = _parse_gh_extensions(r.stdout)
            if err is not None or parsed is None:
                return 1, [f"ERROR   {err}"]
            outputs[out_dir / "gh_extensions.txt"] = parsed
        else:
            messages.append(
                f"PLANNED {out_dir / 'gh_extensions.txt'} (gh extension list)"
            )

    if not apply:
        return 0, messages or [
            f"OK      no inventory collectors available for {host_name}"
        ]

    for target, content in sorted(outputs.items()):
        payload = content.encode()
        if target.is_file() and target.read_bytes() == payload:
            messages.append(f"UNCHANGED {target}")
        else:
            atomic_write_bytes(target, payload)
            messages.append(f"WRITTEN {target}")
    return 0, messages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Host bootstrap and inventory snapshots."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_lite = sub.add_parser(
        "setup-linux-lite", help="Configure Linux Lite bash/git includes."
    )
    p_lite.add_argument("--apply", action="store_true", help="Write changes to $HOME.")

    p_inv = sub.add_parser(
        "inventory", help="Snapshot installed software into inventory/<host>/."
    )
    p_inv.add_argument("--host", help="Override host snapshot directory name.")
    p_inv.add_argument("--apply", action="store_true", help="Write snapshot files.")

    args = parser.parse_args(argv)
    home = Path.home()
    try:
        if args.command == "setup-linux-lite":
            rc, lines = setup_linux_lite(REPO_ROOT, home, apply=args.apply)
        else:
            rc, lines = snapshot_inventory(
                REPO_ROOT, home, host=args.host, apply=args.apply
            )
        for line in lines:
            print(line, file=sys.stderr if line.startswith("ERROR") else sys.stdout)
        return rc
    except (HostPolicyError, ValueError) as error:
        print(f"ERROR   {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
