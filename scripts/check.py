"""Read-only host inspection (`check`), diagnostics (`doctor`), and audits (`audit`)."""

import argparse
import concurrent.futures
import filecmp
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from .common import (
    REPO_ROOT,
    ExecutableFinder,
    HostPolicyError,
    canonical_mise_executable,
    canonical_mise_path,
    expand_home,
    git_includes_private,
    load_host_policy,
    xdg_config_home,
)
from .lint import lint_repo
from .sync import ManifestError, inspect_drift

type Issue = tuple[str, str]

_GH_TOKEN_GUARD_RE = re.compile(r"get_env\s*\([^)]*['\"]GH_TOKEN['\"]")
_SERVICE_LOG_WARN_BYTES = 10 * 1024**2


def _resolve_git_include(raw: str, base_dir: Path, home: Path) -> Path:
    if raw == "~" or raw.startswith("~/") or Path(raw).is_absolute():
        return expand_home(raw, home)
    return base_dir / raw


def _check_git_private(home: Path) -> list[Issue]:
    issues: list[Issue] = []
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

    includes = sorted({
        _resolve_git_include(v.strip(), private.parent, home)
        for k, v in entries
        if k.lower().startswith("includeif.")
        and k.lower().endswith(".path")
        and v.strip()
    })
    for inc in includes:
        if not inc.is_file():
            issues.append(("WARN", f"git.private: missing include {inc}"))
            continue
        try:
            ri = subprocess.run(
                ["git", "config", "--file", str(inc), "--list", "-z"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            issues.append(("WARN", f"git.private: probe failed for {inc} ({error})"))
            continue
        if ri.returncode != 0:
            issues.append((
                "WARN",
                f"git.private: unreadable include {inc} ({ri.stderr.strip()})",
            ))
            continue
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


def _check_mise(home: Path) -> list[Issue]:
    canonical = canonical_mise_path(home)
    if canonical_mise_executable(home) is None:
        return [("ERROR", f"mise.canonical: missing or broken {canonical}")]
    data_raw = (
        os.environ.get("MISE_DATA_DIR", "").strip()
        if home.resolve() == Path.home().resolve()
        else ""
    )
    shims_dir = (
        expand_home(data_raw, home) if data_raw else home / ".local/share/mise"
    ) / "shims"
    if not shims_dir.is_dir():
        return []
    canonical_real = canonical.resolve()
    try:
        entries = list(shims_dir.iterdir())
    except OSError as error:
        return [("WARN", f"mise.shims: cannot read {shims_dir} ({error})")]
    for entry in entries:
        if entry.is_symlink():
            try:
                if entry.resolve(strict=True) != canonical_real:
                    return [("WARN", f"mise.shims: stale shim target {entry}")]
            except OSError:
                return [("WARN", f"mise.shims: broken shim {entry}")]
    return []


def _read_skillshare_skills_dir(home: Path) -> tuple[Path | None, list[Issue]]:
    cfg = xdg_config_home(home) / "skillshare/config.yaml"
    if not cfg.is_file():
        return None, []
    try:
        data = YAML(typ="safe").load(cfg.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, YAMLError) as error:
        return None, [("WARN", f"skillshare: invalid YAML in {cfg} ({error})")]
    if not isinstance(data, dict):
        return None, [("WARN", f"skillshare: invalid config structure in {cfg}")]
    src = (
        (data.get("sources") or {}).get("skills")
        if isinstance(data.get("sources"), dict)
        else data.get("source")
    )
    if isinstance(src, str) and src:
        return expand_home(src, home), []
    return None, []


def _check_mise_gh_token_guards(repo_root: Path, home: Path) -> list[Issue]:
    candidates = [
        repo_root / "mise.local.toml",
        xdg_config_home(home) / "skillshare/skills/mise.local.toml",
        home / "Developer/ipruning/mise.toml",
        home / "Developer/ipruning/mise.local.toml",
        home / "Developer/jihuanshe/mise.toml",
        home / "Developer/jihuanshe/mise.local.toml",
    ]
    skills_dir, _ = _read_skillshare_skills_dir(home)
    if skills_dir is not None:
        candidates.extend((skills_dir / "mise.toml", skills_dir / "mise.local.toml"))
    skills_dir = skills_dir or xdg_config_home(home) / "skillshare/skills"
    candidates.extend(skills_dir.glob("_*/mise.local.toml"))
    seen: set[Path] = set()
    issues: list[Issue] = []
    for path in candidates:
        if not path.is_file():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
            issues.append((
                "WARN",
                f"mise.gh_token: unreadable {path} ({type(error).__name__})",
            ))
            continue
        env = data.get("env")
        if not isinstance(env, dict) or "GH_TOKEN" not in env:
            continue
        val = env["GH_TOKEN"]
        if isinstance(val, str) and _GH_TOKEN_GUARD_RE.search(val):
            continue
        issues.append((
            "WARN",
            f"mise.gh_token: {path} overrides caller GH_TOKEN without get_env guard (match reference/Developer/ipruning/mise.toml)",
        ))
    return issues


def _check_optional_tools(
    system_name: str, executable_finder: ExecutableFinder
) -> list[Issue]:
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
    return [
        ("WARN", f"optional.{tool}: missing ({hint})")
        for tool, hint in optional
        if executable_finder(tool) is None
    ]


def _scan_dangling_dir(
    directory: Path, repo_real: Path, *, max_depth: int
) -> list[Issue]:
    issues: list[Issue] = []
    if not directory.is_dir() or directory.is_symlink():
        return issues
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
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
) -> list[Issue]:
    repo_real = repo_root.resolve()
    xdg = xdg_config_home(home)
    issues = _scan_dangling_dir(home, repo_real, max_depth=1)
    issues.extend(_scan_dangling_dir(xdg, repo_real, max_depth=2))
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


def _check_skillshare(home: Path) -> list[Issue]:
    skills_dir, issues = _read_skillshare_skills_dir(home)
    if issues:
        return issues
    if skills_dir is not None and not skills_dir.is_dir():
        return [("WARN", f"skillshare: active source missing ({skills_dir})")]
    return []


def _query_service_json(
    label: str, cmd: tuple[str, ...]
) -> tuple[object | None, Issue | None]:
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, ("WARN", f"{label}: status failed ({error})")
    if r.returncode != 0:
        return None, ("WARN", f"{label}: status failed ({r.stderr.strip()})")
    try:
        return json.loads(r.stdout), None
    except json.JSONDecodeError:
        return None, ("WARN", f"{label}: invalid JSON from status")


def _check_service_runtime_and_logs(
    label: str,
    repo_root: Path,
    home: Path,
    service_name: str,
    runtime_raw: object,
) -> list[Issue]:
    issues: list[Issue] = []
    repo_src = repo_root / "services" / service_name / service_name
    if isinstance(runtime_raw, str) and runtime_raw and repo_src.is_file():
        runtime_path = Path(runtime_raw)
        try:
            if runtime_path.is_file() and not filecmp.cmp(
                repo_src, runtime_path, shallow=False
            ):
                issues.append((
                    "WARN",
                    (
                        f"{label}: installed runtime differs from repo "
                        f"(reinstall services/{service_name}/{service_name})"
                    ),
                ))
        except OSError:
            pass
    log_dir = home / "Library/Logs" / service_name
    for log_name in ("agent.out.log", "agent.err.log"):
        log_path = log_dir / log_name
        try:
            size = log_path.stat().st_size
        except OSError:
            continue
        if size > _SERVICE_LOG_WARN_BYTES:
            issues.append((
                "WARN",
                (
                    f"{label}: {log_name} is {size // (1024**2)} MiB "
                    f"(exceeds {_SERVICE_LOG_WARN_BYTES // (1024**2)} MiB)"
                ),
            ))
    return issues


def _check_macos_services(
    repo_root: Path,
    home: Path,
    executable_finder: ExecutableFinder,
) -> list[Issue]:
    issues: list[Issue] = []
    if maxfiles := executable_finder("macos-maxfiles"):
        rec, err = _query_service_json("maxfiles", (maxfiles, "status", "--json"))
        if err:
            issues.append(err)
        elif not isinstance(rec, dict) or not rec.get("loaded"):
            issues.append(("WARN", "maxfiles: LaunchDaemon not loaded"))
        elif not rec.get("limits_satisfied"):
            issues.append((
                "WARN",
                f"maxfiles: limit drift ({rec.get('soft_limit')}/{rec.get('hard_limit')})",
            ))

    if net_tuning := executable_finder("macos-net-tuning"):
        rec, err = _query_service_json("net_tuning", (net_tuning, "status", "--json"))
        if err:
            issues.append(err)
        elif not isinstance(rec, dict) or not rec.get("loaded"):
            issues.append(("WARN", "net_tuning: LaunchDaemon not loaded"))
        elif not rec.get("values_satisfied"):
            issues.append(("WARN", f"net_tuning: sysctl drift ({rec.get('values')})"))

    if health := executable_finder("macos-session-health"):
        recs, err = _query_service_json(
            "session_health", (health, "status", "--format", "json")
        )
        if err:
            issues.append(err)
        else:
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
                    issues.append(("WARN", "session_health: no snapshot recorded yet"))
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
                issues.extend(
                    _check_service_runtime_and_logs(
                        "session_health",
                        repo_root,
                        home,
                        "macos-session-health",
                        rec.get("runtime"),
                    )
                )

    if watchdog := executable_finder("cursoruiviewservice-watchdog"):
        rec, err = _query_service_json(
            "cursoruiview_watchdog", (watchdog, "status", "--json")
        )
        if err:
            issues.append(err)
        elif not isinstance(rec, dict) or not rec.get("loaded"):
            issues.append(("WARN", "cursoruiview_watchdog: LaunchAgent not loaded"))
        else:
            if last_err := rec.get("last_error"):
                issues.append((
                    "WARN",
                    f"cursoruiview_watchdog: last error ({last_err})",
                ))
            issues.extend(
                _check_service_runtime_and_logs(
                    "cursoruiview_watchdog",
                    repo_root,
                    home,
                    "cursoruiviewservice-watchdog",
                    rec.get("runtime"),
                )
            )
    return issues


def _check_rex_config(home: Path, rex_exe: str) -> list[Issue]:
    cfg = xdg_config_home(home) / "rex/init.lua"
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

    issues: list[Issue] = []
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


def _check_mise_audit(repo_root: Path, mise_exe: str) -> list[Issue]:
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
            issues: list[Issue] = []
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
            if issues or r.returncode == 0:
                return issues
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        first = detail[0] if detail else f"exited {r.returncode}"
        return [("WARN", f"mise.audit: {first}")]
    return []


def _check_uv_audit(repo_root: Path, uv_exe: str) -> list[Issue]:
    """Query uv's experimental locked dependency audit as non-blocking warnings."""
    try:
        r = subprocess.run(
            (
                uv_exe,
                "audit",
                "--locked",
                "--no-cache",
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
            issues: list[Issue] = []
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


def _run_external_doctor(name: str, cmd: tuple[str, ...]) -> list[Issue]:
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        return [("ERROR", f"{name}: failed ({error})")]
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        first = detail[0] if detail else f"exited {r.returncode}"
        return [("ERROR", f"{name}: {first}")]
    return []


def _run_tasks(tasks: list[tuple[str, Callable[[], list[Issue]]]]) -> list[Issue]:
    def _isolated(item: tuple[str, Callable[[], list[Issue]]]) -> list[Issue]:
        name, fn = item
        try:
            return fn()
        except Exception as error:  # ruff: ignore[blind-except] — isolate concurrent health checks
            return [("ERROR", f"{name}: unexpected error ({error})")]

    issues: list[Issue] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for batch in pool.map(_isolated, tasks):
            issues.extend(batch)
    return issues


def run_audit(
    repo_root: Path, *, executable_finder: ExecutableFinder = shutil.which
) -> tuple[int, list[Issue]]:
    """Run non-blocking online vulnerability audits (`mise audit` and `uv audit`)."""
    tasks: list[tuple[str, Callable[[], list[Issue]]]] = []
    if mise_exe := executable_finder("mise"):
        tasks.append(("mise.audit", lambda e=mise_exe: _check_mise_audit(repo_root, e)))
    if uv_exe := executable_finder("uv"):
        tasks.append(("uv.audit", lambda e=uv_exe: _check_uv_audit(repo_root, e)))
    issues = _run_tasks(tasks) if tasks else []
    has_error = any(level == "ERROR" for level, _ in issues)
    return (1 if has_error else 0), issues


def run_check(
    repo_root: Path,
    home: Path,
    *,
    include_doctor: bool = False,
    system_name: str | None = None,
    executable_finder: ExecutableFinder = shutil.which,
) -> tuple[int, list[Issue]]:
    """Run read-only host checks (and optional doctor checks) concurrently."""
    sys_name = system_name or platform.system()
    try:
        policy = load_host_policy(home)
    except HostPolicyError as error:
        return 1, [("ERROR", f"host_policy: {error}")]

    issues: list[Issue] = [
        ("ERROR", f"executable.{tool}: missing on PATH")
        for tool in ("git", "mise", "uv", "python")
        if executable_finder(tool) is None
    ]

    tasks: list[tuple[str, Callable[[], list[Issue]]]] = [
        ("mise", lambda: _check_mise(home)),
        ("mise.gh_token", lambda: _check_mise_gh_token_guards(repo_root, home)),
        ("git.private", lambda: _check_git_private(home)),
        (
            "dangling_link",
            lambda: _check_dangling_repo_links(repo_root, home, sys_name),
        ),
        ("skillshare", lambda: _check_skillshare(home)),
    ]
    if sys_name == "Darwin":
        tasks.append((
            "macos_services",
            lambda: _check_macos_services(repo_root, home, executable_finder),
        ))
    if not policy.audit_only:
        tasks.append((
            "optional",
            lambda: _check_optional_tools(sys_name, executable_finder),
        ))
        gen_dir = repo_root / "generated/functions"
        if not gen_dir.is_dir():
            issues.append((
                "WARN",
                f"generated: missing {gen_dir} (run mise run generate -- --apply)",
            ))

    if include_doctor:

        def _lint_task() -> list[Issue]:
            return [("ERROR", f"lint: {e}") for e in lint_repo(repo_root)]

        def _diff_task() -> list[Issue]:
            try:
                drifts = inspect_drift(
                    repo_root, home, linux_lite=(sys_name == "Linux")
                )
            except ManifestError as error:
                return [("ERROR", f"diff: {error}")]
            out: list[Issue] = []
            unreadable = [d for d in drifts if d.kind == "unreadable"]
            normal = [d for d in drifts if d.kind != "unreadable"]
            for d in unreadable:
                out.append(("ERROR", f"diff: unreadable {d.live} ({d.detail})"))
            if normal:
                out.append(("WARN", f"diff: {len(normal)} drift item(s)"))
            return out

        tasks.extend((("lint", _lint_task), ("diff", _diff_task)))
        if rex_exe := executable_finder("rex"):
            tasks.append(("rex.config", lambda e=rex_exe: _check_rex_config(home, e)))
        for name, tool, args in (
            ("mise.doctor", "mise", ("doctor",)),
            ("brew.doctor", "brew", ("doctor",)),
            ("gh.auth", "gh", ("auth", "status")),
        ):
            if exe := executable_finder(tool):
                tasks.append((
                    name,
                    lambda n=name, c=(exe, *args): _run_external_doctor(n, c),
                ))

    issues.extend(_run_tasks(tasks))
    has_error = any(level == "ERROR" for level, _ in issues)
    return (1 if has_error else 0), issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect host health, run diagnostics, or query vulnerability audits."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--all",
        action="store_true",
        help="Include doctor checks (lint, diff, rex, mise/brew/gh).",
    )
    group.add_argument(
        "--audit",
        action="store_true",
        help="Run online vulnerability audits (mise audit, uv audit).",
    )
    args = parser.parse_args(argv)
    if args.audit:
        rc, issues = run_audit(REPO_ROOT)
    else:
        rc, issues = run_check(REPO_ROOT, Path.home(), include_doctor=args.all)
    if not issues:
        print("OK      all checks passed")
        return 0
    for level, msg in issues:
        print(f"{level:7s} {msg}", file=sys.stderr if level == "ERROR" else sys.stdout)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
