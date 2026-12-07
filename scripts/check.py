"""Read-only host inspection (`check`) and aggregated health check (`doctor`)."""

import argparse
import ast
import concurrent.futures
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from .common import (
    MACOS_ETC_ZSHRC_SHA256,
    MACOS_ETC_ZSHRC_STAMP,
    REPO_ROOT,
    ExecutableFinder,
    HostPolicyError,
    canonical_mise_executable,
    canonical_mise_path,
    expand_home,
    git_includes_private,
    load_host_policy,
)
from .lint import host_bound_paths, lint_repo
from .sync import inspect_drift

HOME_LINK_SKIP_DIRS = frozenset({
    "Applications",
    "Desktop",
    "Documents",
    "Downloads",
    "Library",
    "Movies",
    "Music",
    "Pictures",
    "Public",
    "Developer",
    ".Trash",
    ".cache",
    ".npm",
    ".bun",
    ".cargo",
    ".rustup",
    ".local",
    ".orbstack",
    ".docker",
    ".git",
    ".vscode",
    ".cursor",
})
MACOS_ONLY_PREFIXES = ("/Applications/", "/opt/homebrew")


def check_macos_global_zshrc(
    path: Path = Path("/etc/zshrc"),
    *,
    expected_sha256: str = MACOS_ETC_ZSHRC_SHA256,
    stamp_path: Path | None = None,
) -> list[tuple[str, str]]:
    """Warn if macOS `/etc/zshrc` diverges from reference/.zshrc or its stamp is stale."""
    if not path.exists():
        return [
            (
                "WARN",
                f"zsh.global_zshrc: missing {path} (review mirror in reference/.zshrc)",
            )
        ]
    try:
        with path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            digest = hashlib.sha256(fh.read()).hexdigest()
    except OSError as error:
        return [("WARN", f"zsh.global_zshrc: unreadable {path} ({error})")]
    if digest != expected_sha256:
        msg = (
            f"zsh.global_zshrc: {path} changed "
            f"(sha256={digest[:12]}, mirrored={expected_sha256[:12]}); "
            "native /etc/zshrc fallback is active; review mirror in reference/.zshrc "
            "and update MACOS_ETC_ZSHRC_SHA256"
        )
        return [("WARN", msg)]
    if stamp_path is not None:
        expected_stamp = f"{st.st_dev}:{st.st_ino}:{st.st_size}:{int(st.st_mtime)}\n"
        try:
            current = (
                None
                if stamp_path.is_symlink() or not stamp_path.is_file()
                else stamp_path.read_text()
            )
        except OSError:
            current = None
        if current != expected_stamp:
            msg = (
                f"zsh.global_zshrc: missing or stale stamp {stamp_path} "
                "(run mise run generate -- --offline --apply)"
            )
            return [("WARN", msg)]
    return []


def _check_generated_zwc(gen_dir: Path) -> list[tuple[str, str]]:
    stale: list[str] = []
    for source in sorted(gen_dir.glob("*.zsh")):
        if not source.is_file():
            continue
        zwc = source.with_name(f"{source.name}.zwc")
        try:
            if (
                zwc.is_symlink()
                or not zwc.is_file()
                or zwc.stat().st_mtime_ns < source.stat().st_mtime_ns
            ):
                stale.append(source.name)
        except OSError:
            stale.append(source.name)
    if stale:
        msg = (
            f"generated.zwc: missing or stale bytecode for {', '.join(stale)} "
            "(run mise run generate -- --offline --apply)"
        )
        return [("WARN", msg)]
    return []


def _check_git_private(home: Path) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    private = home / ".private.gitconfig"
    if not private.is_file():
        return [("WARN", f"git.private: missing {private}")]

    try:
        mode = private.stat().st_mode
        if mode & 0o022:
            issues.append((
                "WARN",
                f"git.private: {private} is group/world-writable ({oct(mode & 0o777)}); run chmod 600",
            ))
    except OSError as error:
        issues.append(("WARN", f"git.private: cannot stat {private} ({error})"))

    gitconfig = home / ".gitconfig"
    if not gitconfig.is_file():
        issues.append((
            "WARN",
            f"git.private: {gitconfig} missing (~/.private.gitconfig not included)",
        ))
    else:
        included, inc_err = git_includes_private(gitconfig, home)
        if inc_err:
            issues.append(("WARN", f"git.private: {inc_err}"))
        elif not included:
            issues.append((
                "WARN",
                f"git.private: {gitconfig} does not include ~/.private.gitconfig",
            ))

    try:
        r = subprocess.run(
            ["git", "config", "--file", str(private), "--list", "-z"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        issues.append(("WARN", f"git.private: probe failed ({error})"))
        return issues
    if r.returncode != 0:
        issues.append(("WARN", f"git.private: unreadable ({r.stderr.strip()})"))
        return issues

    entries = [e.split("\n", 1) for e in r.stdout.split("\0") if "\n" in e]
    non_empty_keys = {k.lower() for k, v in entries if v.strip()}
    if {"user.name", "user.email"} <= non_empty_keys:
        return issues

    # Check conditional includes for non-empty user.name + user.email.
    includes = sorted({
        expand_home(v, home)
        for k, v in entries
        if k.lower().startswith("includeif.")
        and k.lower().endswith(".path")
        and v.strip()
    })
    for inc in includes:
        if not inc.is_file():
            issues.append(("WARN", f"git.private: missing include {inc}"))
            continue
        ri = subprocess.run(
            ["git", "config", "--file", str(inc), "--list", "-z"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        ik = {
            e.split("\n", 1)[0].lower()
            for e in ri.stdout.split("\0")
            if "\n" in e and e.split("\n", 1)[1].strip()
        }
        if not ({"user.name", "user.email"} <= ik):
            issues.append(("WARN", f"git.private: incomplete user.name/email in {inc}"))
    if not includes:
        issues.append(("WARN", f"git.private: missing user.name/email in {private}"))
    return issues


def _check_mise(home: Path) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    canonical = canonical_mise_path(home)
    if canonical_mise_executable(home) is None:
        return [("ERROR", f"mise.canonical: missing or broken {canonical}")]
    shims_dir = (
        Path(os.environ.get("MISE_DATA_DIR") or home / ".local/share/mise") / "shims"
    )
    if shims_dir.is_dir():
        canonical_real = canonical.resolve()
        for entry in shims_dir.iterdir():
            if entry.is_symlink():
                try:
                    if entry.resolve(strict=True) != canonical_real:
                        issues.append((
                            "WARN",
                            f"mise.shims: stale shim target {entry}",
                        ))
                        break
                except OSError:
                    issues.append(("WARN", f"mise.shims: broken shim {entry}"))
                    break
    return issues


def _check_optional_tools(
    system_name: str, executable_finder: ExecutableFinder
) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    optional: list[tuple[str, str]] = [
        ("starship", "mise run mise-sync -- --apply"),
        ("atuin", "mise run mise-sync -- --apply"),
        ("zoxide", "mise run mise-sync -- --apply"),
        (
            "btop",
            "brew install btop"
            if system_name == "Darwin"
            else "mise run mise-sync -- --apply",
        ),
    ]
    if system_name == "Darwin":
        optional.extend((
            ("tv", "brew install television"),
            ("fzf", "brew install fzf"),
        ))
    for tool, hint in optional:
        if executable_finder(tool) is None:
            issues.append(("WARN", f"optional.{tool}: missing ({hint})"))
    return issues


def _check_host_paths(
    repo_root: Path, home: Path, system_name: str
) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    ref_root = repo_root / "reference"
    xdg_raw = (
        os.environ.get("XDG_CONFIG_HOME", "").strip()
        if home.resolve() == Path.home().resolve()
        else ""
    )
    xdg = Path(xdg_raw).expanduser() if xdg_raw else home / ".config"
    for bound in host_bound_paths(repo_root, reference_only=True):
        if bound.kind == "dotfiles_root":
            continue
        if system_name != "Darwin" and bound.raw.startswith(MACOS_ONLY_PREFIXES):
            continue
        try:
            rel = bound.source.relative_to(ref_root)
        except ValueError:
            continue
        live = (
            xdg.joinpath(*rel.parts[1:])
            if rel.parts and rel.parts[0] == ".config"
            else home / rel
        )
        if not (live.exists() or live.is_symlink()):
            continue
        raw = bound.raw.replace("\\ ", " ")
        if raw.startswith("/Applications/") and ".app/" in raw:
            raw = raw[: raw.index(".app/") + len(".app")]
        for prefix in ("$HOME/", "${HOME}/"):
            if raw.startswith(prefix):
                target = home / raw[len(prefix) :]
                break
        else:
            target = expand_home(raw, home)
        if not target.exists():
            loc = f"{live}:{bound.line}" if bound.line else str(live)
            issues.append(("WARN", f"host_paths: {loc} -> missing {bound.raw}"))
    return issues


def _scan_dangling_dir(
    directory: Path,
    repo_real: Path,
    *,
    max_depth: int,
    skip_names: frozenset[str] = frozenset(),
) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    if not directory.is_dir() or directory.is_symlink():
        return issues
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name in skip_names:
                    continue
                path = Path(entry.path)
                if entry.is_symlink():
                    try:
                        target = path.readlink()
                        resolved = (
                            target if target.is_absolute() else (path.parent / target)
                        )
                        if (
                            resolved.resolve(strict=False).is_relative_to(repo_real)
                            and not path.exists()
                        ):
                            issues.append((
                                "WARN",
                                f"dangling_link: {path} -> {target}",
                            ))
                    except OSError:
                        continue
                elif max_depth > 1 and entry.is_dir(follow_symlinks=False):
                    issues.extend(
                        _scan_dangling_dir(path, repo_real, max_depth=max_depth - 1)
                    )
    except OSError:
        return issues
    return issues


def _check_dangling_repo_links(
    repo_root: Path, home: Path, system_name: str
) -> list[tuple[str, str]]:
    repo_real = repo_root.resolve()
    issues = _scan_dangling_dir(
        home, repo_real, max_depth=1, skip_names=HOME_LINK_SKIP_DIRS
    )
    issues.extend(_scan_dangling_dir(home / ".config", repo_real, max_depth=2))
    issues.extend(
        _scan_dangling_dir(home / ".gemini/antigravity-cli", repo_real, max_depth=1)
    )
    if system_name == "Darwin":
        for sub in (
            "Library/Application Support/Code/User",
            "Library/Application Support/Cursor/User",
        ):
            issues.extend(_scan_dangling_dir(home / sub, repo_real, max_depth=1))
    return issues


def _check_skillshare(home: Path) -> list[tuple[str, str]]:
    cfg = home / ".config/skillshare/config.yaml"
    if not cfg.is_file():
        return []
    try:
        data = YAML(typ="safe").load(cfg.read_text())
    except (OSError, UnicodeError, YAMLError) as error:
        return [("WARN", f"skillshare: invalid YAML in {cfg} ({error})")]
    if not isinstance(data, dict):
        return [("WARN", f"skillshare: invalid config structure in {cfg}")]
    src = (
        (data.get("sources") or {}).get("skills")
        if isinstance(data.get("sources"), dict)
        else data.get("source")
    )
    if isinstance(src, str) and src and not expand_home(src, home).is_dir():
        return [("WARN", f"skillshare: active source missing ({src})")]
    return []


def _python_constant(source: Path, name: str) -> str | None:
    try:
        tree = ast.parse(source.read_text())
    except OSError, UnicodeError, SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == name
                    and isinstance(node.value, ast.Constant)
                ):
                    return str(node.value.value)
    return None


def _check_macos_services(
    repo_root: Path, executable_finder: ExecutableFinder
) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    if maxfiles := executable_finder("macos-maxfiles"):
        r = subprocess.run(
            [maxfiles, "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            issues.append(("WARN", f"maxfiles: status failed ({r.stderr.strip()})"))
        else:
            try:
                rec = json.loads(r.stdout)
                if not rec.get("loaded"):
                    issues.append(("WARN", "maxfiles: LaunchDaemon not loaded"))
                else:
                    satisfied = rec.get("limits_satisfied")
                    if isinstance(satisfied, bool):
                        if not satisfied:
                            issues.append((
                                "WARN",
                                f"maxfiles: limit drift ({rec.get('soft_limit')}/{rec.get('hard_limit')})",
                            ))
                    else:
                        src = repo_root / "services/macos-maxfiles/macos-maxfiles"
                        want_soft = _python_constant(src, "SOFT_LIMIT")
                        if want_soft and str(rec.get("soft_limit")) != want_soft:
                            issues.append((
                                "WARN",
                                f"maxfiles: soft limit {rec.get('soft_limit')} != {want_soft}",
                            ))
            except json.JSONDecodeError:
                issues.append(("WARN", "maxfiles: invalid JSON from status"))

    if health := executable_finder("macos-session-health"):
        r = subprocess.run(
            [health, "status", "--format", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            issues.append((
                "WARN",
                f"session_health: status failed ({r.stderr.strip()})",
            ))
        else:
            try:
                recs = json.loads(r.stdout)
                rec = recs[0] if isinstance(recs, list) and recs else recs
                if not isinstance(rec, dict) or not rec.get("loaded"):
                    issues.append(("WARN", "session_health: LaunchAgent not loaded"))
                else:
                    snap_status = rec.get("last_snapshot_status")
                    if snap_status and snap_status != "ok":
                        issues.append((
                            "WARN",
                            f"session_health: last snapshot status={snap_status}",
                        ))
                    if not rec.get("last_snapshot_at"):
                        issues.append((
                            "WARN",
                            "session_health: no snapshot recorded yet",
                        ))
                    if delivery_err := rec.get("last_delivery_error"):
                        issues.append((
                            "WARN",
                            f"session_health: last notification delivery error ({delivery_err})",
                        ))
                    if firing := rec.get("firing"):
                        issues.append((
                            "WARN",
                            f"session_health: active alerts firing ({firing})",
                        ))
            except json.JSONDecodeError:
                issues.append(("WARN", "session_health: invalid JSON from status"))

    if watchdog := executable_finder("cursoruiviewservice-watchdog"):
        r = subprocess.run(
            [watchdog, "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            issues.append((
                "WARN",
                f"cursoruiview_watchdog: status failed ({r.stderr.strip()})",
            ))
        else:
            try:
                rec = json.loads(r.stdout)
                if not isinstance(rec, dict) or not rec.get("loaded"):
                    issues.append((
                        "WARN",
                        "cursoruiview_watchdog: LaunchAgent not loaded",
                    ))
            except json.JSONDecodeError:
                issues.append((
                    "WARN",
                    "cursoruiview_watchdog: invalid JSON from status",
                ))
    return issues


def _check_rex_config(home: Path, rex_exe: str) -> list[tuple[str, str]]:
    xdg_raw = (
        os.environ.get("XDG_CONFIG_HOME", "").strip()
        if home.resolve() == Path.home().resolve()
        else ""
    )
    xdg = Path(xdg_raw).expanduser() if xdg_raw else home / ".config"
    cfg = xdg / "rex/init.lua"
    if not cfg.is_file():
        return []
    try:
        r = subprocess.run(
            [rex_exe, "config", "check", str(cfg), "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return [("ERROR", f"rex.config: failed ({error})")]

    issues: list[tuple[str, str]] = []
    try:
        data = json.loads(r.stdout) if r.stdout.strip() else None
    except json.JSONDecodeError:
        data = None

    if not isinstance(data, dict):
        if r.returncode != 0:
            detail = (r.stderr or r.stdout).strip().splitlines()
            first = detail[0] if detail else f"exited {r.returncode}"
            return [("ERROR", f"rex.config: {first}")]
        return [("WARN", "rex.config: invalid JSON from config check")]

    if data.get("settings_incomplete"):
        issues.append((
            "ERROR",
            "rex.config: init.lua stopped before completing (Program Resume disabled)",
        ))

    for diag in data.get("diagnostics") or []:
        if not isinstance(diag, dict):
            continue
        severity = str(diag.get("severity") or "warning").lower()
        level = "ERROR" if severity == "error" else "WARN"
        src = str(diag.get("source") or cfg)
        msg = str(diag.get("message") or "diagnostic")
        issues.append((level, f"rex.config: {src}: {msg}"))

    for omitted in data.get("resume_rules_omitted") or []:
        if not isinstance(omitted, dict):
            continue
        reason = str(omitted.get("reason") or "")
        if reason in {"removed", "off"}:
            continue
        name = str(omitted.get("name") or "unknown")
        issues.append(("WARN", f"rex.config: resume rule '{name}' omitted ({reason})"))

    if r.returncode != 0 and not any(lvl == "ERROR" for lvl, _ in issues):
        detail = (r.stderr or r.stdout).strip().splitlines()
        first = detail[0] if detail else f"exited {r.returncode}"
        issues.append(("ERROR", f"rex.config: {first}"))

    return issues


def _check_mise_audit(repo_root: Path, mise_exe: str) -> list[tuple[str, str]]:
    """Query mise's built-in OSV vulnerability audit as non-blocking warnings."""
    try:
        r = subprocess.run(
            (mise_exe, "audit", "--json"),
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return [("WARN", f"mise.audit: probe failed ({error})")]
    raw = r.stdout.strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            issues: list[tuple[str, str]] = []
            for vuln in data.get("vulnerabilities") or []:
                if not isinstance(vuln, dict):
                    continue
                tool = str(vuln.get("tool") or "?")
                version = str(vuln.get("version") or "?")
                vid = str(vuln.get("id") or "?")
                severity = str(vuln.get("severity") or "unknown")
                fixed_raw = vuln.get("fixed")
                fixed = (
                    ",".join(str(v) for v in fixed_raw if v)
                    if isinstance(fixed_raw, list) and fixed_raw
                    else "none"
                )
                summary = str(vuln.get("summary") or "").strip()
                detail = f": {summary}" if summary else ""
                issues.append((
                    "WARN",
                    f"mise.audit: {tool}@{version} {vid} ({severity}, fixed={fixed}){detail}",
                ))
            return issues
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        first = detail[0] if detail else f"exited {r.returncode}"
        return [("WARN", f"mise.audit: {first}")]
    return []


def _check_uv_audit(repo_root: Path, uv_exe: str) -> list[tuple[str, str]]:
    """Query uv's experimental locked dependency audit as non-blocking warnings."""
    try:
        r = subprocess.run(
            (
                uv_exe,
                "audit",
                "--locked",
                "--preview-features",
                "audit-command",
                "--preview-features",
                "json-output",
                "--output-format",
                "json",
            ),
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return [("WARN", f"uv.audit: probe failed ({error})")]
    raw = r.stdout.strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            issues: list[tuple[str, str]] = []
            for vuln in data.get("vulnerabilities") or []:
                if not isinstance(vuln, dict):
                    continue
                pkg = str(vuln.get("name") or vuln.get("package") or "?")
                ver = str(vuln.get("version") or "?")
                vid = str(vuln.get("id") or "?")
                issues.append(("WARN", f"uv.audit: {pkg}@{ver} {vid}"))
            for adv in data.get("adverse_statuses") or []:
                if not isinstance(adv, dict):
                    continue
                pkg = str(adv.get("name") or adv.get("package") or "?")
                ver = str(adv.get("version") or "?")
                status = str(adv.get("status") or adv.get("reason") or "adverse")
                issues.append(("WARN", f"uv.audit: {pkg}@{ver} ({status})"))
            if issues or r.returncode == 0:
                return issues
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        first = detail[0] if detail else f"exited {r.returncode}"
        return [("WARN", f"uv.audit: {first}")]
    return []


def _run_external_doctor(name: str, cmd: tuple[str, ...]) -> tuple[str, str] | None:
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        return ("ERROR", f"{name}: failed ({error})")
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        first = detail[0] if detail else f"exited {r.returncode}"
        return ("ERROR", f"{name}: {first}")
    return None


def run_check(
    repo_root: Path,
    home: Path,
    *,
    include_doctor: bool = False,
    system_name: str | None = None,
    executable_finder: ExecutableFinder = shutil.which,
) -> tuple[int, list[tuple[str, str]]]:
    """Run read-only host checks (and optional aggregated doctor checks) concurrently."""
    sys_name = system_name or platform.system()
    try:
        policy = load_host_policy(home)
    except HostPolicyError as error:
        return 1, [("ERROR", f"host_policy: {error}")]

    issues: list[tuple[str, str]] = []
    for tool in ("git", "mise", "uv", "python"):
        if executable_finder(tool) is None:
            issues.append(("ERROR", f"executable.{tool}: missing on PATH"))

    tasks = [
        lambda: _check_mise(home),
        lambda: _check_git_private(home),
        lambda: _check_host_paths(repo_root, home, sys_name),
        lambda: _check_dangling_repo_links(repo_root, home, sys_name),
        lambda: _check_skillshare(home),
    ]
    if sys_name == "Darwin":
        stamp_path = (
            None
            if policy.audit_only
            else repo_root / "generated" / MACOS_ETC_ZSHRC_STAMP
        )
        tasks.extend((
            lambda: _check_macos_services(repo_root, executable_finder),
            lambda sp=stamp_path: check_macos_global_zshrc(stamp_path=sp),
        ))
    if not policy.audit_only:
        tasks.append(lambda: _check_optional_tools(sys_name, executable_finder))
        gen_dir = repo_root / "generated/functions"
        if not gen_dir.is_dir():
            issues.append((
                "WARN",
                f"generated: missing {gen_dir} (run mise run generate -- --apply)",
            ))
        elif executable_finder("zsh") is not None:
            tasks.append(lambda d=gen_dir: _check_generated_zwc(d))
    if include_doctor:

        def _lint_task() -> list[tuple[str, str]]:
            return [("ERROR", f"lint: {e}") for e in lint_repo(repo_root)]

        def _diff_task() -> list[tuple[str, str]]:
            drifts = inspect_drift(repo_root, home)
            out: list[tuple[str, str]] = []
            unreadable = [d for d in drifts if d.kind == "unreadable"]
            normal = [d for d in drifts if d.kind != "unreadable"]
            for d in unreadable:
                out.append(("ERROR", f"diff: unreadable {d.live} ({d.detail})"))
            if normal:
                out.append(("WARN", f"diff: {len(normal)} drift item(s)"))
            return out

        tasks.extend((_lint_task, _diff_task))
        if rex_exe := executable_finder("rex"):
            tasks.append(lambda e=rex_exe: _check_rex_config(home, e))
        if mise_exe := executable_finder("mise"):
            tasks.append(lambda e=mise_exe: _check_mise_audit(repo_root, e))
        if uv_exe := executable_finder("uv"):
            tasks.append(lambda e=uv_exe: _check_uv_audit(repo_root, e))
        for name, tool, args in (
            ("mise.doctor", "mise", ("doctor",)),
            ("brew.doctor", "brew", ("doctor",)),
            ("gh.auth", "gh", ("auth", "status")),
        ):
            if exe := executable_finder(tool):
                tasks.append(
                    lambda n=name, c=(exe, *args): (
                        [res] if (res := _run_external_doctor(n, c)) else []
                    )
                )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for batch in pool.map(lambda fn: fn(), tasks):
            issues.extend(batch)

    has_error = any(level == "ERROR" for level, _ in issues)
    return (1 if has_error else 0), issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect host health and repository readiness."
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Include doctor checks (lint, diff, mise/brew/gh).",
    )
    args = parser.parse_args(argv)
    rc, issues = run_check(REPO_ROOT, Path.home(), include_doctor=args.all)
    if not issues:
        print("OK      all checks passed")
        return 0
    for level, msg in issues:
        print(f"{level:7s} {msg}", file=sys.stderr if level == "ERROR" else sys.stdout)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
