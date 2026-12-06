-- Custom Actions and Command Palette UI for AI workspaces and pane management.

local TERMINAL = "com.superlogical.terminal"
local SHELL_FLAVOR = "com.superlogical.terminal.shell"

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

local function list_projects(ctx)
  local r, err
  if rex.exec.session then
    r, err = rex.exec.session({ "/usr/bin/python3", "-c", SCAN_PROJECTS_PY }, { timeout = 3 })
  end
  local is_remote = ctx ~= nil and ctx.server ~= nil
  if not r and not is_remote then
    r, err = rex.exec({ "/usr/bin/python3", "-c", SCAN_PROJECTS_PY }, { timeout = 3 })
  end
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
  { id = "agy", title = "Antigravity + Shell", subtitle = "Left agy (55%) · Right shell", icon = "code", cmd = "agy\r" },
  { id = "claude", title = "Claude Code + Shell", subtitle = "Left claude (55%) · Right shell", icon = "code", cmd = "claude\r" },
  { id = "codex", title = "Codex + Shell", subtitle = "Left codex --no-alt-screen (55%) · Right shell", icon = "code", cmd = "codex --no-alt-screen\r" },
  { id = "amp", title = "Amp + Shell", subtitle = "Left amp (55%) · Right shell", icon = "code", cmd = "amp\r" },
  { id = "pi", title = "Pi + Shell", subtitle = "Left pi (55%) · Right shell", icon = "code", cmd = "pi\r" },
  { id = "lazygit", title = "Shell + Lazygit", subtitle = "Left shell (55%) · Right lazygit", icon = "branch", right_cmd = "lazygit\r" },
  { id = "shell", title = "Shell Only", subtitle = "Single terminal in project directory", icon = "terminal" },
}

local AGENT_CHOICES = {
  { id = "agy", title = "Antigravity (agy)", subtitle = "Interactive agy beside current pane", icon = "code", cmd = "agy\r" },
  { id = "claude", title = "Claude Code", subtitle = "Interactive claude beside current pane", icon = "code", cmd = "claude\r" },
  { id = "codex", title = "Codex", subtitle = "codex --no-alt-screen beside current pane", icon = "code", cmd = "codex --no-alt-screen\r" },
  { id = "amp", title = "Amp", subtitle = "Interactive amp beside current pane", icon = "code", cmd = "amp\r" },
  { id = "pi", title = "Pi", subtitle = "Interactive pi beside current pane", icon = "code", cmd = "pi\r" },
  { id = "lazygit", title = "Lazygit", subtitle = "Git TUI in current directory", icon = "branch", cmd = "lazygit\r" },
  { id = "btop", title = "btop", subtitle = "System monitor", icon = "server", cmd = "btop\r" },
  { id = "shell", title = "Shell", subtitle = "Plain shell in current directory", icon = "terminal" },
}

rex.action{
  name = "open_project",
  title = "Project: Open Workspace…",
  description = "Pick a repository or worktree and open an AI workspace tab",
  category = "Workspace",
  keywords = "project repo worktree agent agy claude codex amp pi",
  run = function(ctx)
    local is_remote = ctx ~= nil and ctx.server ~= nil
    local projects, session_home = list_projects(ctx)
    local picked = rex.ui.pick{
      title = "Open project",
      placeholder = "Filter repos or worktrees (or type a path)…",
      allow_other = true,
      items = projects,
    }
    if picked == nil then
      return
    end

    local dir = type(picked) == "table" and expand_tilde(picked.text, session_home, is_remote) or picked
    local title = short_dir_name(dir, session_home) or "workspace"

    local preset_items = {}
    local by_id = {}
    for _, p in ipairs(WORKSPACE_PRESETS) do
      by_id[p.id] = p
      preset_items[#preset_items + 1] = {
        id = p.id,
        title = p.title,
        subtitle = p.subtitle,
        icon = p.icon,
      }
    end

    local choice = rex.ui.pick{
      title = "Layout for " .. title,
      placeholder = "Choose agent or layout…",
      items = preset_items,
    }
    if choice == nil then
      return
    end

    local preset = by_id[choice]
    local layout
    if preset.id == "shell" then
      layout = rex.layout.block{
        flavor = SHELL_FLAVOR,
        options = { cwd = dir },
      }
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
        rex.layout.block{ flavor = SHELL_FLAVOR, options = left_opts },
        rex.layout.block{ flavor = SHELL_FLAVOR, options = right_opts }
      )
    end

    local win, err = rex.session.new_window{
      window_label = title,
      focus = true,
      layout = layout,
    }
    if err ~= nil then
      error(err, 0)
    end
    if ctx and ctx.client_id and ctx.session_id and win and win.window_id then
      pcall(rex.client.queue, "session.select", {
        session_id = ctx.session_id,
        window_id = win.window_id,
      })
    end
    return { window_id = win.window_id, dir = dir, preset = choice }
  end,
}

rex.action{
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

    local items = {}
    local by_id = {}
    for _, a in ipairs(AGENT_CHOICES) do
      by_id[a.id] = a
      items[#items + 1] = {
        id = a.id,
        title = a.title,
        subtitle = a.subtitle,
        icon = a.icon,
      }
    end

    local choice = rex.ui.pick{
      title = "Split beside (" .. (cwd and (short_dir_name(cwd) or cwd) or "~") .. ")",
      placeholder = "Choose agent or tool…",
      items = items,
    }
    if choice == nil then
      return
    end

    local agent = by_id[choice]
    local opts = {}
    if cwd then
      opts.cwd = cwd
    end
    if agent.cmd then
      opts.initial_input = agent.cmd
    end

    local res, err = rex.session.new_split{
      anchor_id = ctx.block_id,
      direction = "horizontal",
      side = "after",
      ratio = 0.52,
      focus = true,
      layout = rex.layout.block{
        flavor = SHELL_FLAVOR,
        options = opts,
      },
    }
    if err ~= nil then
      error(err, 0)
    end
    return { block_ids = res.block_ids, cwd = cwd, agent = choice }
  end,
}

rex.action{
  name = "label_from_cwd",
  title = "Pane: Label All From Directory",
  description = "Rename every pane in the current session to <app>@<dir> or <dir>",
  category = "Workspace",
  keywords = "label rename pane directory cwd",
  run = function()
    local view, err = rex.session.view{}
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
              rex.session.set_block_label{
                block_id = blk.block_id,
                label = label,
              }
              updated = updated + 1
            end
          end
        end
      end
    end
    return { updated = updated }
  end,
}
