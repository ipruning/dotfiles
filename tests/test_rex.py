"""Behavioral tests for Rex wrappers, statusline cache, watch.lua, and actions.lua."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts.common import REPO_ROOT

LUA_BIN = shutil.which("luajit") or shutil.which("lua")
WRAP_PATH = REPO_ROOT / "reference/.config/rex/osc7501-wrap.py"
REPORT_PATH = REPO_ROOT / "reference/.config/rex/osc7577-report.py"
STATUSLINE_PATH = REPO_ROOT / "reference/.gemini/antigravity-cli/statusline.py"
ACTIONS_PATH = REPO_ROOT / "reference/.config/rex/actions.lua"
WATCH_PATH = REPO_ROOT / "reference/.config/rex/watch.lua"
RXS_BIN = REPO_ROOT / "reference/.local/bin/rxs"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=path, check=True
    )
    (path / "README.md").write_text("hi\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)


def test_osc7501_wrap_ascii_safe_app_and_no_argv_leak(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_module("osc7501_wrap_test", WRAP_PATH)
    assert mod._safe_app("构建") == "cmd"
    assert mod._safe_app("部署-v2") == "-v2"
    assert mod._safe_app("/usr/bin/pytest") == "pytest"

    emitted: list[tuple[str, str, str, str | None]] = []
    monkeypatch.setattr(
        mod,
        "_emit",
        lambda state, app, msg, title=None: emitted.append((state, app, msg, title)),
    )
    monkeypatch.setattr(
        mod.sys,
        "argv",
        ["rxs", "--app", "构建", "/bin/echo", "--token", "super-secret-value"],
    )
    assert mod.main() == 0
    assert emitted[0][0] == "working"
    assert emitted[0][1] == "cmd"
    assert emitted[0][2] == "echo"
    assert all("super-secret-value" not in item[2] for item in emitted)

    # Verify non-interactive `sh -c` invocation through reference/.local/bin/rxs with XDG_CONFIG_HOME.
    xdg_cfg = tmp_path / "xdg-config"
    (xdg_cfg / "rex").mkdir(parents=True)
    (xdg_cfg / "rex/osc7501-wrap.py").symlink_to(WRAP_PATH)
    env = {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(xdg_cfg),
        "PATH": f"{RXS_BIN.parent}:/usr/bin:/bin",
    }
    proc = subprocess.run(
        ["/bin/sh", "-c", "rxs --app 构建 -- /bin/echo OK_RXS"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK_RXS"


def test_osc7577_strict_exit_and_statusline_xdg_cache(tmp_path: Path) -> None:
    # Without OSC7577_TOKEN: default exits 0 (hook-safe), --strict-exit exits 1.
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    r_default = subprocess.run(
        [
            "/usr/bin/python3",
            str(REPORT_PATH),
            "agy",
            "--quiet",
            "--id",
            "00000000-0000-0000-0000-000000000001",
        ],
        env=env,
        check=False,
        capture_output=True,
    )
    assert r_default.returncode == 0
    r_strict = subprocess.run(
        [
            "/usr/bin/python3",
            str(REPORT_PATH),
            "agy",
            "--quiet",
            "--strict-exit",
            "--id",
            "00000000-0000-0000-0000-000000000001",
        ],
        env=env,
        check=False,
        capture_output=True,
    )
    assert r_strict.returncode == 1

    # Statusline uses XDG_CONFIG_HOME + XDG_CACHE_HOME and only caches when reporter exits 0.
    xdg_cfg = tmp_path / "cfg"
    xdg_cache = tmp_path / "cache"
    (xdg_cfg / "rex").mkdir(parents=True)
    log_file = tmp_path / "calls.log"
    fake_reporter = xdg_cfg / "rex/osc7577-report.py"
    fake_reporter.write_text(
        f"import os, sys\n"
        f"with open({str(log_file)!r}, 'a') as f: f.write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.exit(int(os.environ.get('FAKE_RC', '0')))\n"
    )
    payload = json.dumps({
        "conversation_id": "11111111-1111-1111-1111-111111111111",
        "cwd": str(tmp_path),
    })
    base_env = {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(xdg_cfg),
        "XDG_CACHE_HOME": str(xdg_cache),
        "OSC7577_TOKEN": "tok",
        "PATH": "/usr/bin:/bin",
    }

    # Failing emission must NOT cache.
    r1 = subprocess.run(
        ["/usr/bin/python3", str(STATUSLINE_PATH)],
        input=payload,
        env={**base_env, "FAKE_RC": "1"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, r1.stderr
    assert (
        not list((xdg_cache / "rex-osc7577").glob("*.state"))
        if (xdg_cache / "rex-osc7577").exists()
        else True
    )

    # Successful emission writes cache inside XDG_CACHE_HOME and passes --strict-exit.
    r2 = subprocess.run(
        ["/usr/bin/python3", str(STATUSLINE_PATH)],
        input=payload,
        env={**base_env, "FAKE_RC": "0"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, r2.stderr
    assert len(list((xdg_cache / "rex-osc7577").glob("agy-*.state"))) == 1
    assert "--strict-exit" in log_file.read_text()


def test_actions_create_worktree_validates_branch_and_repo(tmp_path: Path) -> None:
    lua_src = ACTIONS_PATH.read_text()
    match = re.search(
        r"local CREATE_WORKTREE_PY = \[\[\n(.*?)\n\]\]", lua_src, re.DOTALL
    )
    assert match is not None
    script = match.group(1)

    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()
    _init_repo(repo_a)
    _init_repo(repo_b)
    wt_dir = tmp_path / "repo-a-worktrees"

    def run_create(repo: Path, branch: str) -> dict[str, Any]:
        proc = subprocess.run(
            ["/usr/bin/python3", "-c", script, str(repo), str(wt_dir), branch],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(proc.stdout)

    # Create feat/api -> slug feat-api
    res1 = run_create(repo_a, "feat/api")
    assert (
        res1["ok"] is True and res1["reused"] is False and res1["branch"] == "feat/api"
    )

    # Re-opening exact same branch reuses cleanly
    res2 = run_create(repo_a, "feat/api")
    assert (
        res2["ok"] is True and res2["reused"] is True and res2["branch"] == "feat/api"
    )

    # Slug collision with different branch (feat-api vs feat/api) must fail!
    res3 = run_create(repo_a, "feat-api")
    assert res3["ok"] is False and "feat/api" in res3["error"]

    # Path belonging to another repo must fail!
    res4 = run_create(repo_b, "feat/api")
    assert res4["ok"] is False and "another repository" in res4["error"]


@pytest.mark.skipif(LUA_BIN is None, reason="lua/luajit not installed")
def test_watch_lua_notifies_child_blocked_record(tmp_path: Path) -> None:
    assert LUA_BIN is not None
    fake_brrr = tmp_path / "send-brrr"
    fake_brrr.write_text("#!/bin/sh\nexit 0\n")
    fake_brrr.chmod(0o755)
    harness = tmp_path / "watch_harness.lua"
    harness.write_text(
        r"""
local script_path, brrr_bin = arg[1], arg[2]
local handlers, timers, started = {}, {}, {}
local live_records = {}
rex = {
  args = { notify = true, brrr_bin = brrr_bin, debounce = 2 },
  exec = setmetatable({
    start = function(argv) table.insert(started, argv); return { pid = 1 }, nil end,
  }, { __call = function() return { ok = true, stdout = "host\n" }, nil end }),
  log = function() end,
  call = function() return { sessions = {} }, nil end,
  after = function(sec, fn)
    local t = { sec = sec, fn = fn, cancelled = false }
    function t:cancel() self.cancelled = true end
    table.insert(timers, t)
    return t
  end,
  on = function(ev, fn) handlers[ev] = fn end,
  session = {
    view = function() return { windows = {} }, nil end,
    describe_block = function() return {}, nil end,
    set_block_label = function() return {}, nil end,
  },
  block = {
    call = function(_, method)
      if method == "program_status" then return { records = live_records }, nil end
      return {}, nil
    end,
  },
}
assert(loadfile(script_path))()

-- Root is working, child tool/1 becomes blocked.
live_records = {
  { id = "", state = "working", app = "codex" },
  { id = "tool/1", state = "blocked", kind = "permission", app = "codex" },
}
handlers["terminal.program_status_changed"](
  { session_id = "s1", block_id = "b1" },
  { id = "tool/1", record = live_records[2] }
)
-- Root keeps emitting working; child blocked timer must NOT be cancelled.
handlers["terminal.program_status_changed"](
  { session_id = "s1", block_id = "b1" },
  { id = "", record = live_records[1] }
)
for _, t in ipairs(timers) do
  if not t.cancelled and t.sec == 2 then t.fn() end
end
assert(#started == 1, "expected 1 brrr notification for child blocked, got " .. tostring(#started))
print("WATCH_OK")
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [LUA_BIN, str(harness), str(WATCH_PATH), str(fake_brrr)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "WATCH_OK" in proc.stdout


@pytest.mark.skipif(LUA_BIN is None, reason="lua/luajit not installed")
def test_actions_open_port_dedups_by_address_and_formats_ipv6(tmp_path: Path) -> None:
    assert LUA_BIN is not None
    harness = tmp_path / "ports_harness.lua"
    harness.write_text(
        r"""
local script_path = arg[1]
local actions = {}
local picked_items = nil
local started = {}
rex = {
  action = function(def) actions[def.name] = def end,
  ui = {
    pick = function(opts)
      picked_items = opts.items
      return "[::1]:8080"
    end,
  },
  exec = {
    start = function(argv) table.insert(started, argv); return { pid = 99 }, nil end,
  },
  session = {
    view = function()
      return {
        windows = {
          {
            layers = {
              {
                blocks = {
                  { block_id = "b1", label = "dev", creator_name = "com.superlogical.terminal" },
                },
              },
            },
          },
        },
      }, nil
    end,
  },
  block = {
    call = function(_, method)
      if method == "ports" then
        return {
          ports = {
            { protocol = "tcp", port = 8080, address = "127.0.0.1", pid = 10 },
            { protocol = "tcp", port = 8080, address = "::1", pid = 11 },
          },
          processes = {
            { pid = 10, name = "api-v4" },
            { pid = 11, name = "api-v6" },
          },
        }, nil
      end
      return {}, nil
    end,
  },
}
assert(loadfile(script_path))()
local res = actions.open_port.run({ session_id = "s1" })
assert(#picked_items == 2, "expected 2 address+port choices, got " .. tostring(#picked_items))
assert(started[1][2] == "http://[::1]:8080", "unexpected url: " .. tostring(started[1][2]))
assert(res.address == "::1" and res.port == 8080)
print("PORTS_OK")
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [LUA_BIN, str(harness), str(ACTIONS_PATH)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "PORTS_OK" in proc.stdout
