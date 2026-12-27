"""Behavioral tests for Rex wrappers, statusline cache, watch.lua, and actions.lua."""

import importlib.util
import json
import os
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
TITLE_PATH = REPO_ROOT / "reference/.gemini/antigravity-cli/title.py"
AMP_PLUGIN_PATH = REPO_ROOT / "reference/.config/amp/plugins/rex-resume.ts"
ACTIONS_PATH = REPO_ROOT / "reference/.config/rex/actions.lua"
RESUME_PATH = REPO_ROOT / "reference/.config/rex/resume.lua"
INIT_PATH = REPO_ROOT / "reference/.config/rex/init.lua"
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


def _require_lua() -> str:
    if LUA_BIN is None:
        if os.environ.get("CI"):
            pytest.fail("lua/luajit is required in CI for Rex Lua behavioral tests")
        pytest.skip("lua/luajit not installed")
    return LUA_BIN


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


def test_osc7577_short_write_loop_and_strict_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_module("osc7577_report_test", REPORT_PATH)

    chunks: list[bytes] = []

    def _short_write(_fd: int, data: memoryview) -> int:
        piece = bytes(data[:11])
        chunks.append(piece)
        return len(piece)

    with monkeypatch.context() as mp:
        mp.setattr(mod.os, "open", lambda _p, _f: 99)
        mp.setattr(mod.os, "close", lambda _fd: None)
        mp.setattr(mod.os, "write", _short_write)
        assert (
            mod._emit_osc7577("/dev/null", 1234, ["agy", "--resume", "id"], "tok")
            is True
        )
    assert len(chunks) > 1
    assert b"".join(chunks).startswith(b"\x1b]7577;")
    assert b"".join(chunks).endswith(b"\x1b\\")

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


def test_statusline_xdg_cache_token_digest_and_failure_backoff(tmp_path: Path) -> None:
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
        "OSC7577_TOKEN": "tok-alpha",
        "PATH": "/usr/bin:/bin",
    }

    def run_sl(extra_env: dict[str, str], conv_id: str | None = None) -> None:
        body = (
            payload
            if conv_id is None
            else json.dumps({"conversation_id": conv_id, "cwd": str(tmp_path)})
        )
        r = subprocess.run(
            ["/usr/bin/python3", str(STATUSLINE_PATH)],
            input=body,
            env={**base_env, **extra_env},
            check=False,
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr

    # 1) Failing emission must NOT write .state, and triggers failure backoff on immediate retry.
    run_sl({"FAKE_RC": "1"})
    assert len(log_file.read_text().splitlines()) == 1
    assert not list((xdg_cache / "rex-osc7577").glob("*.state"))
    run_sl({"FAKE_RC": "0"})
    # Immediate retry with identical key is suppressed by backoff (still 1 call).
    assert len(log_file.read_text().splitlines()) == 1

    # 2) Changing OSC7577_TOKEN immediately bypasses backoff, invokes reporter, and caches success.
    run_sl({"FAKE_RC": "0", "OSC7577_TOKEN": "tok-beta"})
    assert len(log_file.read_text().splitlines()) == 2
    state_files = list((xdg_cache / "rex-osc7577").glob("agy-*.state"))
    assert len(state_files) == 1
    assert "tok-beta" not in state_files[0].read_text()
    assert "--strict-exit" in log_file.read_text()

    # 3) Same key hits cache (still 2 calls); rotated token invalidates cache (3rd call)
    # and prunes stale cache files older than TTL while keeping fresh ones and symlinks.
    cache_dir = xdg_cache / "rex-osc7577"
    stale_file = cache_dir / "agy-99999.state"
    fresh_file = cache_dir / "agy-99998.state"
    outside_target = tmp_path / "outside.txt"
    outside_target.write_text("keep")
    stale_link = cache_dir / "agy-99997.state"
    stale_file.write_text("old")
    fresh_file.write_text("recent")
    stale_link.symlink_to(outside_target)
    old_ts = 1_000_000_000
    os.utime(stale_file, (old_ts, old_ts))

    run_sl({"FAKE_RC": "0", "OSC7577_TOKEN": "tok-beta"})
    assert len(log_file.read_text().splitlines()) == 2
    run_sl({"FAKE_RC": "0", "OSC7577_TOKEN": "tok-gamma"})
    assert len(log_file.read_text().splitlines()) == 3
    assert not stale_file.exists()
    assert fresh_file.exists()
    assert stale_link.is_symlink() and outside_target.exists()


def test_antigravity_title_formats_and_falls_back(tmp_path: Path) -> None:
    home = str(tmp_path)
    env = {"HOME": home, "PATH": "/usr/bin:/bin"}

    def run_title(raw: str) -> str:
        proc = subprocess.run(
            ["/usr/bin/python3", str(TITLE_PATH)],
            input=raw,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    assert (
        run_title(json.dumps({"conversation_title": "Rex title demo", "cwd": home}))
        == "Rex title demo\n"
    )
    assert (
        run_title(json.dumps({"conversation_title": "line1\n  line2\t!"}))
        == "line1 line2 !\n"
    )
    assert (
        run_title(json.dumps({"conversation_title": "   ", "cwd": f"{home}/repo/"}))
        == "agy@repo\n"
    )
    assert (
        run_title(json.dumps({"workspace": {"current_dir": f"{home}/"}})) == "agy@~\n"
    )
    assert run_title(json.dumps({"cwd": "/"})) == "agy@/\n"
    assert run_title(json.dumps({})) == "agy\n"
    assert run_title("{invalid") == ""


def test_amp_plugin_caches_success_and_backs_off_failures(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")

    xdg_cfg = tmp_path / "cfg"
    (xdg_cfg / "rex").mkdir(parents=True)
    log_file = tmp_path / "amp_calls.log"
    (xdg_cfg / "rex/osc7577-report.py").write_text(
        f"import os, sys\n"
        f"with open({str(log_file)!r}, 'a') as f: f.write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.exit(int(os.environ.get('FAKE_RC', '0')))\n"
    )
    driver = tmp_path / "driver.mjs"
    driver.write_text(
        f"""
import plugin, {{ description }} from {json.dumps(str(AMP_PLUGIN_PATH))};
if (typeof description !== "string" || description.length === 0 || description.length > 300) {{
  throw new Error("invalid plugin description");
}}
const handlers = {{}};
plugin({{ on: (ev, fn) => {{ handlers[ev] = fn; }} }});
const payload1 = {{ thread: {{ id: "T-11111111-1111-1111-1111-111111111111" }} }};
const payload2 = {{ thread: {{ id: "T-22222222-2222-2222-2222-222222222222" }} }};
handlers["session.start"](payload1);
for (let i = 0; i < 5; i++) {{
  handlers["agent.start"](payload1);
  handlers["agent.end"](payload1);
}}
// Switching to another thread fires session.start and emits immediately.
handlers["session.start"](payload2);
handlers["agent.start"](payload2);
process.env.OSC7577_TOKEN = "tok-2";
handlers["session.start"](payload2);
handlers["agent.end"](payload2);
"""
    )
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(xdg_cfg),
        "OSC7577_TOKEN": "tok-1",
        "FAKE_RC": "0",
    }
    proc = subprocess.run(
        [node, str(driver)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    lines = log_file.read_text().splitlines()
    # thread1 on tok-1 (1) + thread2 on tok-1 (1) + thread2 on tok-2 (1) = 3 spawns.
    assert len(lines) == 3, lines
    assert all("--strict-exit" in line for line in lines)


def test_actions_create_worktree_validates_branch_repo_and_main_symlink(
    tmp_path: Path,
) -> None:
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
    assert res4["ok"] is False and "not a registered linked worktree" in res4["error"]

    # Symlink aliasing the main checkout (same repo, same branch `main`) must be refused!
    (wt_dir / "main").symlink_to(repo_a)
    res5 = run_create(repo_a, "main")
    assert res5["ok"] is False


def test_rex_lua_behavioral_replays_single_process(tmp_path: Path) -> None:
    lua_bin = _require_lua()
    fake_brrr = tmp_path / "brrr-send"
    fake_brrr.write_text("#!/bin/sh\nexit 0\n")
    fake_brrr.chmod(0o755)
    harness = tmp_path / "rex_batch_harness.lua"
    harness.write_text(
        r"""
local watch_path, actions_path, resume_path, brrr_bin = arg[1], arg[2], arg[3], arg[4]

local function run_watch_case(name, fn)
  local handlers, timers, started = {}, {}, {}
  local live_records, seeded_sessions = {}, {}
  rex = {
    args = { notify = true, brrr_bin = brrr_bin, debounce = 2 },
    exec = setmetatable({
      start = function(argv) table.insert(started, argv); return { pid = 1 }, nil end,
    }, { __call = function() return { ok = true, stdout = "host\n" }, nil end }),
    log = function() end,
    call = function(m)
      if m == "session.list" then return { sessions = seeded_sessions }, nil end
      return {}, nil
    end,
    after = function(sec, cb)
      local t = { sec = sec, fn = cb, cancelled = false }
      function t:cancel() self.cancelled = true end
      table.insert(timers, t)
      return t
    end,
    on = function(ev, cb) handlers[ev] = cb end,
    session = {
      view = function()
        return {
          windows = {
            {
              layers = {
                { blocks = { { block_id = "b1", label = "dev", creator_name = "com.superlogical.terminal" } } },
              },
            },
          },
        }, nil
      end,
      describe_block = function() return {}, nil end,
      set_block_label = function() return {}, nil end,
    },
    block = {
      call = function(_, method)
        if method == "program_status" then return { records = live_records }, nil end
        if method == "process" then return { foreground = { name = "codex", cwd = "/tmp" } }, nil end
        return {}, nil
      end,
    },
  }
  assert(loadfile(watch_path))()
  fn({
    handlers = handlers,
    timers = timers,
    started = started,
    set_live = function(recs) live_records = recs end,
    set_sessions = function(s) seeded_sessions = s end,
    fire_timers = function(sec)
      local snapshot = {}
      for i, t in ipairs(timers) do snapshot[i] = t end
      for _, t in ipairs(snapshot) do
        if not t.cancelled and t.sec == sec then
          t.cancelled = true
          t.fn()
        end
      end
    end,
  })
end

-- Case 1: Child tool/1 blocked while root stays working still notifies.
run_watch_case("child_blocked", function(ctx)
  local recs = {
    { id = "", state = "working", app = "codex" },
    { id = "tool/1", state = "blocked", kind = "permission", app = "codex" },
  }
  ctx.set_live(recs)
  ctx.handlers["terminal.program_status_changed"]({ session_id = "s1", block_id = "b1" }, { id = "tool/1", record = recs[2] })
  ctx.handlers["terminal.program_status_changed"]({ session_id = "s1", block_id = "b1" }, { id = "", record = recs[1] })
  ctx.fire_timers(2)
  assert(#ctx.started == 1, "child_blocked: expected 1 notification, got " .. tostring(#ctx.started))
  -- brrr-send owns the host: argv carries source/thread suffix, never --host or --thread-id.
  local argv = ctx.started[1]
  local opts = {}
  for i = 2, #argv, 2 do opts[argv[i]] = argv[i + 1] end
  assert(argv[1] == brrr_bin, "unexpected sender: " .. tostring(argv[1]))
  assert(opts["--source"] == "rex", "missing --source rex")
  assert(opts["--thread-suffix"] == "b1", "unexpected --thread-suffix: " .. tostring(opts["--thread-suffix"]))
  assert(opts["--thread"] == nil, "brrr-send has no --thread option")
  assert(opts["--host"] == nil and opts["--thread-id"] == nil, "legacy host/thread-id flags")
  local title = opts["--title"] or ""
  assert(title:sub(1, 3) == "Rex" and title:find("等待权限审批", 1, true), "unexpected title: " .. title)
end)

-- Case 2: Concurrent child approvals A & B; A clears before debounce, B MUST still notify!
run_watch_case("concurrent_blocked_A_clears_B_notifies", function(ctx)
  local rec_a = { id = "tool/A", state = "blocked", kind = "permission", app = "codex" }
  local rec_b = { id = "tool/B", state = "blocked", kind = "question", app = "codex" }
  ctx.set_live({ { id = "", state = "working", app = "codex" }, rec_a, rec_b })
  ctx.handlers["terminal.program_status_changed"]({ session_id = "s1", block_id = "b1" }, { id = "tool/A", record = rec_a })
  ctx.handlers["terminal.program_status_changed"]({ session_id = "s1", block_id = "b1" }, { id = "tool/B", record = rec_b })
  -- A is removed during debounce while B remains live.
  ctx.set_live({ { id = "", state = "working", app = "codex" }, rec_b })
  ctx.handlers["terminal.program_status_removed"]({ session_id = "s1", block_id = "b1" }, { ids = { "tool/A" } })
  ctx.fire_timers(2)
  assert(#ctx.started == 1, "concurrent_blocked: expected 1 notification for B, got " .. tostring(#ctx.started))
end)

-- Case 3: Startup seed picks up an already-blocked pane.
run_watch_case("startup_seed_blocked", function(ctx)
  ctx.set_sessions({ { session_id = "s1", label = "Work" } })
  ctx.set_live({ { id = "", state = "blocked", kind = "auth", app = "agy" } })
  ctx.fire_timers(0.2)
  ctx.fire_timers(2)
  assert(#ctx.started == 1, "startup_seed_blocked: expected 1 notification, got " .. tostring(#ctx.started))
end)

-- Case 4: actions.lua open_port dedups by address+port and formats IPv6 brackets.
do
  local actions, picked_items, started = {}, nil, {}
  rex = {
    action = function(def) actions[def.name] = def end,
    ui = { pick = function(opts) picked_items = opts.items; return "[::1]:8080" end },
    exec = { start = function(argv) table.insert(started, argv); return { pid = 99 }, nil end },
    session = {
      view = function()
        return {
          windows = {
            {
              layers = {
                { blocks = { { block_id = "b1", label = "dev", creator_name = "com.superlogical.terminal" } } },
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
              { protocol = "tcp", port = 8080, address = "[::1]", pid = 12 },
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
  assert(loadfile(actions_path))()
  local res = actions.open_port.run({ session_id = "s1" })
  assert(#picked_items == 2, "expected 2 address+port choices, got " .. tostring(#picked_items))
  assert(picked_items[2].title:find("api-v6", 1, true), "first matching listener must win")
  assert(started[1][2] == "http://[::1]:8080", "unexpected url: " .. tostring(started[1][2]))
  assert(res.address == "::1" and res.port == 8080)
end

-- Case 5: resume.lua registers expected trust and detect rules cleanly.
do
  local settings = {}
  rex = {
    set = function(k, v) settings[k] = v end,
    match = {
      uuid = setmetatable({}, { __call = function(_, opts) return { match = "uuid", opts = opts } end }),
      id = { match = "id" },
      name = { match = "name" },
      any = { match = "any" },
    },
  }
  assert(loadfile(resume_path))()
  assert(settings["resume.trust.copilot"] == false)
  assert(settings["resume.trust.claude.flags.--dangerously-skip-permissions"] == "drop")
  assert(settings["resume.trust.codex.flags.--no-alt-screen"] == "keep")
  assert(settings["resume.trust.agy"].flags["--model"][1] == "keep")
  assert(settings["resume.trust.agy"].flags["-p"] == nil)
  assert(settings["resume.trust.yazi"].flags["--cwd-file"][1] == "drop")
  assert(settings["resume.trust.pueue-follow"].detect == true)
  assert(settings["resume.trust.pueue-follow-id"].detect == true)
end

print("REX_BATCH_OK")
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            lua_bin,
            str(harness),
            str(WATCH_PATH),
            str(ACTIONS_PATH),
            str(RESUME_PATH),
            str(fake_brrr),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "REX_BATCH_OK" in proc.stdout


def test_rex_config_check_repo_reference() -> None:
    rex_bin = shutil.which("rex")
    if rex_bin is None:
        pytest.skip("rex not installed")

    proc = subprocess.run(
        [rex_bin, "config", "check", str(INIT_PATH), "--json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["exists"] is True
    assert data["settings_incomplete"] is False
    assert data["diagnostics"] == []

    omitted = {item["name"]: item["reason"] for item in data["resume_rules_omitted"]}
    assert omitted == {
        "copilot": "removed",
        "gemini": "removed",
        "opencode": "removed",
        "vibe": "removed",
    }

    rules = {item["name"]: item for item in data["resume_rules"]}
    assert {
        "agy",
        "amp",
        "btop",
        "claude",
        "codex",
        "crush",
        "lazygit",
        "pi",
        "pueue-follow",
        "pueue-follow-id",
        "ssh",
        "yazi",
    } <= set(rules)

    assert rules["claude"]["rule"]["flags"]["--dangerously-skip-permissions"] == "drop"
    assert "CODEX_HOME" in rules["codex"].get("kept_env", [])
    assert rules["codex"]["rule"]["flags"]["--no-alt-screen"] == "keep"
    assert (
        rules["codex"]["rule"]["flags"]["--dangerously-bypass-approvals-and-sandbox"]
        == "drop"
    )
    assert "exec" in rules["codex"]["rule"]["except"]
    assert rules["agy"]["rule"]["flags"]["--dangerously-skip-permissions"] == "drop"
    assert "-p" not in rules["agy"]["rule"]["flags"]
    assert "acp" in rules["agy"]["rule"]["except"]
    assert rules["yazi"]["rule"]["detect"] is True
    assert rules["yazi"]["rule"]["flags"]["--cwd-file"]["1"] == "drop"
