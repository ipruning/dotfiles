-- Custom Actions and Command Palette UI for AI workspaces and pane management.

local TERMINAL = "com.superlogical.terminal"
local SHELL_FLAVOR = "com.superlogical.terminal.shell"
local TUNNEL = "com.superlogical.tunnel"

local LABELED_APPS = {
  agy = true,
  amp = true,
  btop = true,
  claude = true,
  codex = true,
  crush = true,
  gemini = true,
  lazygit = true,
  nvim = true,
  opencode = true,
  pi = true,
  ssh = true,
}

local function url_decode(s)
  return (s:gsub("%%(%x%x)", function(hex)
    return string.char(tonumber(hex, 16))
  end))
end

local function parse_pwd(raw)
  if type(raw) ~= "string" or raw == "" then
    return nil
  end
  local path = raw:match("^file://[^/]*(/.*)$")
  if path then
    return url_decode(path)
  end
  if raw:sub(1, 1) == "/" then
    return raw
  end
  return nil
end

local function short_dir_name(dir, home)
  if type(dir) ~= "string" or dir == "" then
    return nil
  end
  local effective_home = home or os.getenv("HOME")
  if effective_home and dir == effective_home then
    return "~"
  end
  local trimmed = dir:gsub("/+$", "")
  return trimmed:match("([^/]+)$") or "/"
end

local function resolve_block_info(block_id)
  local proc = rex.block.call(TERMINAL, "process", { block_id = block_id })
  local cwd, app
  if proc then
    if proc.foreground then
      cwd = proc.foreground.cwd
      app = proc.foreground.name
    end
    if (not cwd or cwd == "") and proc.ancestors then
      for _, anc in ipairs(proc.ancestors) do
        if anc.cwd and anc.cwd ~= "" then
          cwd = anc.cwd
          break
        end
      end
    end
  end
  if not cwd or cwd == "" then
    local p = rex.block.call(TERMINAL, "pwd", { block_id = block_id })
    if p and p.pwd then
      cwd = parse_pwd(p.pwd)
    end
  end
  return cwd, app
end

local function format_pane_label(cwd, app)
  local dir = short_dir_name(cwd)
  if not dir then
    return nil
  end
  if app and LABELED_APPS[app] then
    return app .. "@" .. dir
  end
  return dir
end

local SCAN_PROJECTS_PY = [[
import json, os

home = os.path.expanduser("~")
dev = os.path.join(home, "Developer")
items = []
seen = set()

def add(path, title, subtitle, icon, detail):
    real = os.path.realpath(path)
    if real in seen or not os.path.isdir(path):
        return
    seen.add(real)
    items.append({
        "id": path,
        "title": title,
        "subtitle": subtitle,
        "icon": icon,
        "detail": detail,
    })

dotfiles = os.path.join(home, "dotfiles")
if os.path.isdir(dotfiles):
    add(dotfiles, "dotfiles", "~/dotfiles", "gear", "personal")

if os.path.isdir(dev):
    for group in sorted(os.listdir(dev)):
        if group.startswith(".") or group == "outputs":
            continue
        gpath = os.path.join(dev, group)
        if not os.path.isdir(gpath):
            continue
        if group == "worktrees":
            for wt in sorted(os.listdir(gpath)):
                wpath = os.path.join(gpath, wt)
                if not wt.startswith(".") and os.path.isdir(wpath):
                    add(wpath, wt, f"~/Developer/worktrees/{wt}", "branch", "worktree")
            continue
        for entry in sorted(os.listdir(gpath)):
            if entry.startswith("."):
                continue
            epath = os.path.join(gpath, entry)
            if not os.path.isdir(epath):
                continue
            if entry.endswith("-worktrees"):
                for wt in sorted(os.listdir(epath)):
                    wpath = os.path.join(epath, wt)
                    if not wt.startswith(".") and os.path.isdir(wpath):
                        add(wpath, f"{entry[:-10]}/{wt}", f"~/Developer/{group}/{entry}/{wt}", "branch", group)
            else:
                add(epath, entry, f"~/Developer/{group}/{entry}", "folder", group)

print(json.dumps({"home": home, "items": items}))
]]

local function server_ref_from_ctx(ctx)
  if not ctx or ctx.server == nil then
    return nil
  end
  if type(ctx.server) == "string" then
    return ctx.server ~= "" and ctx.server or nil
  end
  if type(ctx.server) == "table" then
    return ctx.server.label or ctx.server.endpoint or ctx.server.address
  end
  return nil
end

local function exec_in_session(ctx, argv, opts)
  local r, err
  if rex.exec.session then
    r, err = rex.exec.session(argv, opts)
  end
  if not r and not server_ref_from_ctx(ctx) then
    r, err = rex.exec(argv, opts)
  end
  return r, err
end

local function file_exists(path)
  local fh = io.open(path, "r")
  if fh then
    fh:close()
    return true
  end
  return false
end

local function socket_exists(path)
  if type(path) ~= "string" or path == "" then
    return false
  end
  local r = rex.exec({ "/bin/test", "-S", path }, { timeout = 1 })
  return r ~= nil and r.ok == true
end

local function find_rex_bin()
  local home = os.getenv("HOME") or ""
  local bin_dir = os.getenv("REX_BIN_DIR")
  local candidates = {}
  if bin_dir and bin_dir ~= "" then
    candidates[#candidates + 1] = bin_dir .. "/rex"
  end
  if home ~= "" then
    candidates[#candidates + 1] = home
      .. "/Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS/rex"
    candidates[#candidates + 1] = home .. "/.local/bin/rex"
  end
  candidates[#candidates + 1] = "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"
  candidates[#candidates + 1] = "/usr/local/bin/rex"
  for _, p in ipairs(candidates) do
    if file_exists(p) then
      return p
    end
  end
  return "rex"
end

local function find_zed_bin()
  local candidates = {
    "/Applications/Zed.app/Contents/MacOS/cli",
    "/opt/homebrew/bin/zed",
    "/usr/local/bin/zed",
  }
  for _, p in ipairs(candidates) do
    if file_exists(p) then
      return p
    end
  end
  return "zed"
end

local function find_ssh_agent_sock()
  local home = os.getenv("HOME") or ""
  if home ~= "" then
    local op_sock = home .. "/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock"
    if socket_exists(op_sock) then
      return op_sock
    end
  end
  local env_sock = os.getenv("SSH_AUTH_SOCK")
  if env_sock and env_sock ~= "" and not env_sock:find("/rex/agent/", 1, true) and socket_exists(env_sock) then
    return env_sock
  end
  return nil
end

local function ssh_target_from_endpoint(endpoint)
  if type(endpoint) ~= "string" then
    return nil
  end
  local rest = endpoint:match("^ssh://(.+)$")
  if not rest then
    return nil
  end
  -- Strip optional remote socket path (ssh://user@host:port/path/to/sock)
  return rest:match("^([^/]+)")
end

local function resolve_remote_ssh_target(server_ref)
  local direct = ssh_target_from_endpoint(server_ref)
  if direct then
    return direct
  end

  local r = rex.exec({ find_rex_bin(), "hosts", "list", "--json" }, { timeout = 3 })
  if r and r.ok then
    local decoded = rex.json.decode(r.stdout or "")
    local hosts = type(decoded) == "table" and decoded.hosts or nil
    if type(hosts) == "table" then
      local lower_ref = type(server_ref) == "string" and server_ref:lower() or nil
      local remote_status = rex.call("server.status")
      local remote_host_id = remote_status and remote_status.host_id or nil

      for _, entry in ipairs(hosts) do
        local h = entry.host or entry
        local label_match = lower_ref and type(h.label) == "string" and h.label:lower() == lower_ref
        local id_match = remote_host_id and h.host_id == remote_host_id
        if label_match or id_match then
          for _, ep in ipairs(h.endpoints or {}) do
            local target = ssh_target_from_endpoint(ep)
            if target then
              return target
            end
          end
        end
      end
    end
  end

  return server_ref
end

local function list_projects(ctx)
  local r, err = exec_in_session(ctx, { "/usr/bin/python3", "-c", SCAN_PROJECTS_PY }, { timeout = 3 })
  if not r or not r.ok then
    return {}, nil, err or "failed to list projects"
  end
  local decoded, dec_err = rex.json.decode(r.output or r.stdout or "")
  if type(decoded) ~= "table" then
    return {}, nil, dec_err or "invalid project list"
  end
  if type(decoded.items) == "table" then
    return decoded.items, decoded.home, nil
  end
  return decoded, nil, nil
end

local INSPECT_GIT_PY = [[
import json, os, subprocess, sys

cwd = sys.argv[1]
def git(*args):
    p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()

rc, top, _ = git("rev-parse", "--show-toplevel")
if rc != 0 or not top:
    print(json.dumps({"ok": False, "error": "Current pane is not inside a Git repository"}))
    sys.exit(0)

rc_c, common, _ = git("rev-parse", "--git-common-dir")
if rc_c == 0 and common:
    common_abs = common if os.path.isabs(common) else os.path.abspath(os.path.join(cwd, common))
    main_root = os.path.dirname(common_abs) if os.path.basename(common_abs) == ".git" else top
else:
    main_root = top

repo_name = os.path.basename(main_root.rstrip("/"))
parent_dir = os.path.dirname(main_root.rstrip("/"))
_, branch, _ = git("rev-parse", "--abbrev-ref", "HEAD")

print(json.dumps({
    "ok": True,
    "repo_root": top,
    "main_root": main_root,
    "repo_name": repo_name,
    "worktrees_dir": os.path.join(parent_dir, f"{repo_name}-worktrees"),
    "current_branch": branch,
}))
]]

local CREATE_WORKTREE_PY = [[
import json, os, re, subprocess, sys

repo_root, worktrees_dir, raw_branch = sys.argv[1], sys.argv[2], sys.argv[3].strip()
if not raw_branch or ".." in raw_branch or raw_branch.startswith(("-", "/", ".")):
    print(json.dumps({"ok": False, "error": f"Invalid branch name: {raw_branch!r}"}))
    sys.exit(0)

slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_branch.replace("/", "-")).strip(".-")
if not slug:
    print(json.dumps({"ok": False, "error": f"Invalid branch name: {raw_branch!r}"}))
    sys.exit(0)

wt_path = os.path.join(worktrees_dir, slug)

def git(*args):
    p = subprocess.run(["git", "-C", repo_root, *args], capture_output=True, text=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()

def list_worktrees():
    p = subprocess.run(
        ["git", "-C", repo_root, "worktree", "list", "--porcelain", "-z"],
        capture_output=True,
        text=True,
    )
    if p.returncode != 0:
        return None, p.stderr.strip() or "git worktree list failed"
    entries = []
    cur = {}
    for token in p.stdout.split("\0"):
        if token == "":
            if cur:
                entries.append(cur)
                cur = {}
            continue
        key, _, val = token.partition(" ")
        cur[key] = val
    if cur:
        entries.append(cur)
    return entries, None

if os.path.exists(wt_path) or os.path.islink(wt_path):
    if os.path.islink(wt_path) or not os.path.isdir(wt_path):
        print(json.dumps({"ok": False, "error": f"Path already exists and is not a linked worktree directory: {wt_path}"}))
        sys.exit(0)
    entries, list_err = list_worktrees()
    if entries is None:
        print(json.dumps({"ok": False, "error": list_err}))
        sys.exit(0)
    wt_real = os.path.realpath(wt_path)
    matched_idx = None
    matched_entry = None
    for idx, entry in enumerate(entries):
        if os.path.realpath(entry.get("worktree", "")) == wt_real:
            matched_idx = idx
            matched_entry = entry
            break
    if matched_entry is None:
        print(json.dumps({"ok": False, "error": f"Path is not a registered linked worktree of this repository: {wt_path}"}))
        sys.exit(0)
    if matched_idx == 0:
        print(json.dumps({"ok": False, "error": f"Refusing to reuse main checkout path as a worktree: {wt_path}"}))
        sys.exit(0)
    ref = matched_entry.get("branch", "")
    wt_branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ""
    if wt_branch != raw_branch:
        print(json.dumps({
            "ok": False,
            "error": f"Worktree path {wt_path} is checked out on {wt_branch or 'detached HEAD'!r}, not {raw_branch!r}",
        }))
        sys.exit(0)
    print(json.dumps({"ok": True, "path": wt_path, "slug": slug, "branch": wt_branch, "reused": True}))
    sys.exit(0)

os.makedirs(worktrees_dir, exist_ok=True)
has_local = git("show-ref", "--verify", "--quiet", f"refs/heads/{raw_branch}")[0] == 0
has_remote = git("show-ref", "--verify", "--quiet", f"refs/remotes/origin/{raw_branch}")[0] == 0

if has_local:
    rc, _, err = git("worktree", "add", wt_path, raw_branch)
elif has_remote:
    rc, _, err = git("worktree", "add", "--track", "-b", raw_branch, wt_path, f"origin/{raw_branch}")
else:
    rc, _, err = git("worktree", "add", "-b", raw_branch, wt_path)

if rc != 0:
    print(json.dumps({"ok": False, "error": err or "git worktree add failed"}))
    sys.exit(0)

print(json.dumps({"ok": True, "path": wt_path, "slug": slug, "branch": raw_branch, "reused": False}))
]]

local function expand_tilde(path, session_home, is_remote)
  local home = session_home or (not is_remote and os.getenv("HOME") or nil)
  if not home then
    return path
  end
  if path == "~" then
    return home
  end
  if path:sub(1, 2) == "~/" then
    return home .. path:sub(2)
  end
  return path
end

local WORKSPACE_PRESETS = {
  {
    id = "agy",
    title = "Antigravity + Shell",
    subtitle = "Left agy (55%) · Right shell",
    icon = "code",
    cmd = "agy\r",
  },
  {
    id = "claude",
    title = "Claude Code + Shell",
    subtitle = "Left claude (55%) · Right shell",
    icon = "code",
    cmd = "claude\r",
  },
  {
    id = "codex",
    title = "Codex + Shell",
    subtitle = "Left codex --no-alt-screen (55%) · Right shell",
    icon = "code",
    cmd = "codex --no-alt-screen\r",
  },
  { id = "amp", title = "Amp + Shell", subtitle = "Left amp (55%) · Right shell", icon = "code", cmd = "amp\r" },
  { id = "pi", title = "Pi + Shell", subtitle = "Left pi (55%) · Right shell", icon = "code", cmd = "pi\r" },
  {
    id = "lazygit",
    title = "Shell + Lazygit",
    subtitle = "Left shell (55%) · Right lazygit",
    icon = "branch",
    right_cmd = "lazygit\r",
  },
  { id = "shell", title = "Shell Only", subtitle = "Single terminal in project directory", icon = "terminal" },
}

local AGENT_CHOICES = {
  {
    id = "agy",
    title = "Antigravity (agy)",
    subtitle = "Interactive agy beside current pane",
    icon = "code",
    cmd = "agy\r",
  },
  {
    id = "claude",
    title = "Claude Code",
    subtitle = "Interactive claude beside current pane",
    icon = "code",
    cmd = "claude\r",
  },
  {
    id = "codex",
    title = "Codex",
    subtitle = "codex --no-alt-screen beside current pane",
    icon = "code",
    cmd = "codex --no-alt-screen\r",
  },
  { id = "amp", title = "Amp", subtitle = "Interactive amp beside current pane", icon = "code", cmd = "amp\r" },
  { id = "pi", title = "Pi", subtitle = "Interactive pi beside current pane", icon = "code", cmd = "pi\r" },
  { id = "lazygit", title = "Lazygit", subtitle = "Git TUI in current directory", icon = "branch", cmd = "lazygit\r" },
  { id = "btop", title = "btop", subtitle = "System monitor", icon = "server", cmd = "btop\r" },
  { id = "shell", title = "Shell", subtitle = "Plain shell in current directory", icon = "terminal" },
}

local function index_choices(list)
  local items = {}
  local by_id = {}
  for _, entry in ipairs(list) do
    by_id[entry.id] = entry
    items[#items + 1] = {
      id = entry.id,
      title = entry.title,
      subtitle = entry.subtitle,
      icon = entry.icon,
    }
  end
  return items, by_id
end

local WORKSPACE_PRESET_ITEMS, WORKSPACE_PRESETS_BY_ID = index_choices(WORKSPACE_PRESETS)
local AGENT_CHOICE_ITEMS, AGENT_CHOICES_BY_ID = index_choices(AGENT_CHOICES)

local function pick_workspace_preset(title)
  local choice = rex.ui.pick({
    title = "Layout for " .. title,
    placeholder = "Choose agent or layout…",
    items = WORKSPACE_PRESET_ITEMS,
  })
  if choice == nil then
    return nil, nil
  end
  return choice, WORKSPACE_PRESETS_BY_ID[choice]
end

local function open_workspace_window(ctx, dir, title, preset)
  local layout
  if preset.id == "shell" then
    layout = rex.layout.block({
      flavor = SHELL_FLAVOR,
      options = { cwd = dir },
    })
  else
    local left_opts = { cwd = dir }
    local right_opts = { cwd = dir }
    if preset.cmd then
      left_opts.initial_input = preset.cmd
    end
    if preset.right_cmd then
      right_opts.initial_input = preset.right_cmd
    end
    layout = rex.layout.horizontal(
      0.55,
      rex.layout.block({ flavor = SHELL_FLAVOR, options = left_opts }),
      rex.layout.block({ flavor = SHELL_FLAVOR, options = right_opts })
    )
  end

  local win, err = rex.session.new_window({
    window_label = title,
    focus = true,
    layout = layout,
  })
  if err ~= nil then
    error(err, 0)
  end
  if ctx and ctx.client_id and ctx.session_id and win and win.window_id then
    pcall(rex.client.queue, "session.select", {
      session_id = ctx.session_id,
      window_id = win.window_id,
    })
  end
  return win
end

rex.action({
  name = "open_project",
  title = "Project: Open Workspace…",
  description = "Pick a repository or worktree and open an AI workspace tab",
  category = "Workspace",
  keywords = "project repo worktree agent agy claude codex amp pi",
  run = function(ctx)
    local is_remote = server_ref_from_ctx(ctx) ~= nil
    local projects, session_home = list_projects(ctx)
    local picked = rex.ui.pick({
      title = "Open project",
      placeholder = "Filter repos or worktrees (or type a path)…",
      allow_other = true,
      items = projects,
    })
    if picked == nil then
      return
    end

    local dir = type(picked) == "table" and expand_tilde(picked.text, session_home, is_remote) or picked
    local title = short_dir_name(dir, session_home) or "workspace"

    local choice, preset = pick_workspace_preset(title)
    if not preset then
      return
    end

    local win = open_workspace_window(ctx, dir, title, preset)
    return { window_id = win.window_id, dir = dir, preset = choice }
  end,
})

rex.action({
  name = "open_worktree",
  title = "Worktree: New Git Worktree…",
  description = "Create a Git worktree from the current repository and open an AI workspace tab",
  category = "Workspace",
  keywords = "git worktree branch workspace agent agy claude codex amp",
  run = function(ctx)
    if not ctx or not ctx.block_id then
      error("Focus a terminal pane inside a Git repository first", 0)
    end
    local cwd = resolve_block_info(ctx.block_id)
    if not cwd then
      error("Could not determine current working directory", 0)
    end

    local inspect_res, inspect_err = exec_in_session(
      ctx,
      { "/usr/bin/python3", "-c", INSPECT_GIT_PY, cwd },
      { timeout = 5 }
    )
    if not inspect_res or not inspect_res.ok then
      error(inspect_err or "Failed to inspect Git repository", 0)
    end
    local info = rex.json.decode(inspect_res.output or inspect_res.stdout or "")
    if type(info) ~= "table" or not info.ok then
      error((type(info) == "table" and info.error) or "Current pane is not inside a Git repository", 0)
    end

    local branch = rex.ui.input({
      title = "New worktree (" .. info.repo_name .. ")",
      placeholder = "Branch name (e.g. feat/my-change)…",
    })
    if not branch or branch == "" then
      return
    end

    local choice, preset = pick_workspace_preset(info.repo_name .. "/" .. branch)
    if not preset then
      return
    end

    local create_res, create_err = exec_in_session(
      ctx,
      { "/usr/bin/python3", "-c", CREATE_WORKTREE_PY, info.repo_root, info.worktrees_dir, branch },
      { timeout = 15 }
    )
    if not create_res or not create_res.ok then
      error(create_err or "Failed to create Git worktree", 0)
    end
    local created = rex.json.decode(create_res.output or create_res.stdout or "")
    if type(created) ~= "table" or not created.ok then
      error((type(created) == "table" and created.error) or "Failed to create Git worktree", 0)
    end

    local win_title = info.repo_name .. "/" .. created.slug
    local win = open_workspace_window(ctx, created.path, win_title, preset)
    return {
      window_id = win.window_id,
      dir = created.path,
      branch = created.branch,
      reused = created.reused,
      preset = choice,
    }
  end,
})

rex.action({
  name = "spawn_agent",
  title = "Agent: Split Beside Here…",
  description = "Split a pane to the right in the current directory and launch an AI CLI or TUI",
  category = "Workspace",
  keywords = "agent split agy claude codex amp pi lazygit btop",
  run = function(ctx)
    if not ctx or not ctx.block_id then
      return
    end
    local cwd = resolve_block_info(ctx.block_id)

    local choice = rex.ui.pick({
      title = "Split beside (" .. (cwd and (short_dir_name(cwd) or cwd) or "~") .. ")",
      placeholder = "Choose agent or tool…",
      items = AGENT_CHOICE_ITEMS,
    })
    if choice == nil then
      return
    end

    local agent = AGENT_CHOICES_BY_ID[choice]
    local opts = {}
    if cwd then
      opts.cwd = cwd
    end
    if agent.cmd then
      opts.initial_input = agent.cmd
    end

    local res, err = rex.session.new_split({
      anchor_id = ctx.block_id,
      direction = "horizontal",
      side = "after",
      ratio = 0.52,
      focus = true,
      layout = rex.layout.block({
        flavor = SHELL_FLAVOR,
        options = opts,
      }),
    })
    if err ~= nil then
      error(err, 0)
    end
    return { block_ids = res.block_ids, cwd = cwd, agent = choice }
  end,
})

rex.action({
  name = "label_from_cwd",
  title = "Pane: Label All From Directory",
  description = "Rename every pane in the current session to <app>@<dir> or <dir>",
  category = "Workspace",
  keywords = "label rename pane directory cwd",
  run = function()
    local view, err = rex.session.view({})
    if err ~= nil or not view then
      error(err or "failed to read session view", 0)
    end
    local updated = 0
    for _, win in ipairs(view.windows or {}) do
      for _, layer in ipairs(win.layers or {}) do
        for _, blk in ipairs(layer.blocks or {}) do
          if blk.creator_name == TERMINAL then
            local cwd, app = resolve_block_info(blk.block_id)
            local label = format_pane_label(cwd, app)
            if label and label ~= blk.label then
              rex.session.set_block_label({
                block_id = blk.block_id,
                label = label,
              })
              updated = updated + 1
            end
          end
        end
      end
    end
    return { updated = updated }
  end,
})

rex.action({
  name = "forward_ssh_agent",
  title = "SSH: Forward Local Agent to Session",
  description = "Forward this machine's SSH agent (1Password or SSH_AUTH_SOCK) into every terminal in the current session",
  category = "Remote",
  keywords = "ssh agent 1password forward git push key remote",
  run = function(ctx)
    if not ctx or not ctx.session_id then
      error("No active session to forward SSH agent into", 0)
    end
    local sock = find_ssh_agent_sock()
    if not sock then
      error("No local SSH agent socket found (1Password or SSH_AUTH_SOCK)", 0)
    end

    local server_ref = server_ref_from_ctx(ctx)
    local argv = { find_rex_bin() }
    if server_ref then
      argv[#argv + 1] = "-S"
      argv[#argv + 1] = server_ref
    end
    argv[#argv + 1] = "-s"
    argv[#argv + 1] = ctx.session_id
    argv[#argv + 1] = "forward"
    argv[#argv + 1] = "ssh-agent"
    argv[#argv + 1] = "--agent"
    argv[#argv + 1] = sock

    local handle, err = rex.exec.start(argv, {
      detach = true,
      stdout = false,
      stderr = false,
    })
    if not handle then
      error("Failed to start SSH agent forward: " .. tostring(err), 0)
    end
    return {
      session_id = ctx.session_id,
      server = server_ref or "local",
      agent = sock,
      pid = handle.pid,
    }
  end,
})

rex.action({
  name = "stop_ssh_agent",
  title = "SSH: Stop Agent Forward",
  description = "Stop the forwarded SSH agent tunnel in the current session",
  category = "Remote",
  keywords = "ssh agent stop close disconnect forward 1password",
  run = function(ctx)
    if not ctx or not ctx.session_id then
      return { closed = 0 }
    end
    local listed, err = rex.session.list_blocks({})
    if err ~= nil or not listed then
      error(err or "Failed to list session blocks", 0)
    end

    local closed = 0
    for _, blk in ipairs(listed.blocks or {}) do
      if blk.creator_name == TUNNEL then
        local info = rex.block.call(TUNNEL, "info", { block_id = blk.block_id })
        if info and info.ssh_agent then
          local _, cerr = rex.call("block.close", {
            session_id = ctx.session_id,
            block_id = blk.block_id,
          })
          if cerr == nil then
            closed = closed + 1
          end
        end
      end
    end
    return { closed = closed }
  end,
})

local function process_label_for_port(proc_by_pid, pid)
  local proc = pid and proc_by_pid[pid] or nil
  if not proc then
    return nil
  end
  local raw = proc.script or proc.argv0 or proc.name
  if type(raw) ~= "string" or raw == "" then
    return nil
  end
  return raw:match("([^/]+)$") or raw
end

rex.action({
  name = "open_port",
  title = "Port: Forward & Open in Browser…",
  description = "Pick a listening TCP port in the current session and open it in the browser",
  category = "Remote",
  keywords = "port forward browser preview localhost http dev server",
  run = function(ctx)
    local view, err = rex.session.view({})
    if err ~= nil or not view then
      error(err or "Failed to read session view", 0)
    end

    local items = {}
    local by_id = {}
    local seen = {}

    for _, win in ipairs(view.windows or {}) do
      for _, layer in ipairs(win.layers or {}) do
        for _, blk in ipairs(layer.blocks or {}) do
          if blk.creator_name == TERMINAL then
            local res = rex.block.call(TERMINAL, "ports", { block_id = blk.block_id })
            if res and type(res.ports) == "table" then
              local proc_by_pid = {}
              for _, p in ipairs(res.processes or {}) do
                if p.pid then
                  proc_by_pid[p.pid] = p
                end
              end
              for _, entry in ipairs(res.ports) do
                if entry.protocol == "tcp" and entry.port then
                  local raw_addr = (type(entry.address) == "string" and entry.address ~= "") and entry.address
                    or "127.0.0.1"
                  local bare_addr = raw_addr:gsub("^%[", ""):gsub("%]$", "")
                  local host_disp = bare_addr:find(":", 1, true) and ("[" .. bare_addr .. "]") or bare_addr
                  local port_str = tostring(entry.port)
                  local id = host_disp .. ":" .. port_str
                  if not seen[id] then
                    seen[id] = true
                    local proc_name = process_label_for_port(proc_by_pid, entry.pid)
                    local title = ":" .. port_str .. (proc_name and (" — " .. proc_name) or "")
                    local pane_name = (blk.label and blk.label ~= "") and blk.label or "terminal"
                    by_id[id] = { port = entry.port, address = bare_addr, block_id = blk.block_id }
                    items[#items + 1] = {
                      id = id,
                      title = title,
                      subtitle = id .. " · " .. pane_name,
                      icon = "globe",
                    }
                  end
                end
              end
            end
          end
        end
      end
    end

    if #items == 0 then
      error("No listening TCP ports found in this session", 0)
    end

    local choice = rex.ui.pick({
      title = "Open listening port",
      placeholder = "Choose a port to open in browser…",
      items = items,
    })
    if choice == nil then
      return
    end

    local target = by_id[choice]
    local server_ref = server_ref_from_ctx(ctx)
    local bind_addr = target.address or "127.0.0.1"
    local connect_host
    if bind_addr == "" or bind_addr == "0.0.0.0" or bind_addr == "*" then
      connect_host = "127.0.0.1"
    elseif bind_addr == "::" then
      connect_host = "[::1]"
    elseif bind_addr:find(":", 1, true) then
      connect_host = "[" .. bind_addr .. "]"
    else
      connect_host = bind_addr
    end

    local argv
    if server_ref then
      argv = { find_rex_bin(), "-S", server_ref }
      if ctx and ctx.session_id then
        argv[#argv + 1] = "-s"
        argv[#argv + 1] = ctx.session_id
      end
      local fwd_target
      if bind_addr == "" or bind_addr == "0.0.0.0" or bind_addr == "*" or bind_addr == "127.0.0.1" then
        fwd_target = tostring(target.port)
      else
        fwd_target = connect_host .. ":" .. tostring(target.port)
      end
      argv[#argv + 1] = "forward"
      argv[#argv + 1] = "open"
      argv[#argv + 1] = fwd_target
    else
      local url = "http://" .. connect_host .. ":" .. tostring(target.port)
      local opener = file_exists("/usr/bin/open") and "/usr/bin/open" or "xdg-open"
      argv = { opener, url }
    end

    local handle, serr = rex.exec.start(argv, {
      detach = true,
      stdout = false,
      stderr = false,
    })
    if not handle then
      error("Failed to open port: " .. tostring(serr), 0)
    end
    return { port = target.port, address = bind_addr, server = server_ref or "local", pid = handle.pid }
  end,
})

rex.action({
  name = "open_in_zed",
  title = "Editor: Open Current Directory in Zed",
  description = "Open the focused pane's directory in Zed (local path or ssh:// for remote sessions)",
  category = "Workspace",
  keywords = "zed editor open directory ide remote ssh",
  run = function(ctx)
    if not ctx or not ctx.block_id then
      error("Focus a terminal pane first", 0)
    end
    local cwd = resolve_block_info(ctx.block_id)
    if not cwd or cwd == "" then
      error("Could not determine current working directory", 0)
    end

    local server_ref = server_ref_from_ctx(ctx)
    local target = cwd
    if server_ref then
      local ssh_host = resolve_remote_ssh_target(server_ref)
      if not ssh_host or ssh_host == "" then
        error("Could not resolve SSH target for host: " .. tostring(server_ref), 0)
      end
      local norm_cwd = cwd:sub(1, 1) == "/" and cwd or ("/" .. cwd)
      target = "ssh://" .. ssh_host .. norm_cwd
    end

    local handle, err = rex.exec.start({ find_zed_bin(), target }, {
      detach = true,
      stdout = false,
      stderr = false,
    })
    if not handle then
      error("Failed to launch Zed: " .. tostring(err), 0)
    end
    return { target = target, pid = handle.pid }
  end,
})
