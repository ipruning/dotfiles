-- Long-lived Rex event watcher:
--   rex do ~/.config/rex/watch.lua --all [notify=true] [notify_done=true] [min_seconds=300] [debounce=2]
--
-- 1. Auto-labels panes as <app>@<dir> or <dir> without overwriting manual labels.
-- 2. Optional brrr.now notifications (off by default; pass notify=true to enable
--    blocked/error alerts, and notify_done=true or min_seconds=<N> for long completions).

local TERMINAL = "com.superlogical.terminal"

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

local BLOCKED_KIND_ZH = {
  permission = "等待权限审批",
  question = "等待你的回答",
  auth = "等待登录或鉴权",
}

local function is_truthy(v)
  return v == true or v == 1 or v == "true" or v == "1"
end

local args = rex.args or {}
local NOTIFY_ENABLED = is_truthy(args.notify)
local NOTIFY_DONE = is_truthy(args.notify_done) or args.min_seconds ~= nil
local MIN_DONE_SECONDS = tonumber(args.min_seconds) or 300
local MIN_ERROR_SECONDS = tonumber(args.min_error_seconds) or 5
local BLOCKED_DEBOUNCE = tonumber(args.debounce) or 2

local function detect_hostname()
  local r = rex.exec({ "hostname", "-s" }, { timeout = 2 })
  if r and r.ok and r.stdout then
    local name = r.stdout:gsub("%s+", "")
    if name ~= "" then
      return name
    end
  end
  return "rex"
end

local function file_exists(path)
  local fh = io.open(path, "r")
  if fh then
    fh:close()
    return true
  end
  return false
end

local function find_brrr_bin()
  if args.brrr_bin and args.brrr_bin ~= "" then
    return file_exists(args.brrr_bin) and args.brrr_bin or nil
  end
  local home = os.getenv("HOME") or ""
  local candidates = {
    home .. "/.local/bin/send-brrr",
    "/usr/local/libexec/send-brrr",
  }
  for _, p in ipairs(candidates) do
    if file_exists(p) then
      return p
    end
  end
  return nil
end

local HOSTNAME = detect_hostname()
local BRRR_BIN = NOTIFY_ENABLED and find_brrr_bin() or nil

local session_labels = {}
local block_session = {}
local known_block_labels = {}
local auto_labels = {}
local block_cwd = {}
local block_app = {}

local working_since = {}
local last_state = {}
local blocked_timers = {}
local pending_blocked_id = {}
local notified_blocked = {}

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

local function short_dir_name(dir)
  if type(dir) ~= "string" or dir == "" then
    return nil
  end
  local home = os.getenv("HOME")
  if home and dir == home then
    return "~"
  end
  local trimmed = dir:gsub("/+$", "")
  return trimmed:match("([^/]+)$") or "/"
end

local function is_default_or_auto_label(block_id, current)
  if not current or current == "" or current == "shell" then
    return true
  end
  if current:match("^Block ") then
    return true
  end
  if auto_labels[block_id] and current == auto_labels[block_id] then
    return true
  end
  return false
end

local function maybe_update_label(session_id, block_id, known_label)
  block_session[block_id] = session_id
  local dir = short_dir_name(block_cwd[block_id])
  if not dir then
    return
  end
  local app = block_app[block_id]
  local desired = (app and LABELED_APPS[app]) and (app .. "@" .. dir) or dir

  if known_label == nil and auto_labels[block_id] == desired then
    return
  end

  local current = known_label
  if current == nil then
    -- Read the live label only before an actual change so manual renames stay intact.
    local desc = rex.session.describe_block{
      session_id = session_id,
      block_id = block_id,
    }
    current = desc and desc.block and desc.block.label or known_block_labels[block_id]
  end
  known_block_labels[block_id] = current

  if not is_default_or_auto_label(block_id, current) then
    return
  end
  if desired == current then
    auto_labels[block_id] = desired
    return
  end

  local _, err = rex.session.set_block_label{
    session_id = session_id,
    block_id = block_id,
    label = desired,
  }
  if not err then
    auto_labels[block_id] = desired
    known_block_labels[block_id] = desired
  end
end

local function format_duration_zh(seconds)
  if seconds < 60 then
    return string.format("%d 秒", seconds)
  end
  local mins = math.floor(seconds / 60)
  local rem = seconds % 60
  if mins < 60 then
    return rem > 0 and string.format("%d 分 %d 秒", mins, rem) or string.format("%d 分钟", mins)
  end
  local hours = math.floor(mins / 60)
  local rem_mins = mins % 60
  return rem_mins > 0 and string.format("%d 小时 %d 分", hours, rem_mins) or string.format("%d 小时", hours)
end

local function short_block_id(block_id)
  if type(block_id) ~= "string" then
    return "unknown"
  end
  return block_id:match("([0-9a-f]+)$") or block_id:sub(-8)
end

local function send_brrr(title, subtitle, message, thread_id)
  if not BRRR_BIN then
    return
  end
  local argv = {
    BRRR_BIN,
    "--title", title,
    "--subtitle", subtitle,
    "--message", message,
    "--thread-id", thread_id,
  }
  local _, err = rex.exec.start(argv, {
    detach = true,
    stdout = false,
    stderr = false,
  })
  if err then
    rex.log("warn", "send-brrr failed to start: " .. tostring(err))
  end
end

local function cancel_blocked_timer(block_id)
  local t = blocked_timers[block_id]
  if t then
    t:cancel()
    blocked_timers[block_id] = nil
  end
  pending_blocked_id[block_id] = nil
end

local function find_live_blocked(session_id, block_id)
  local res, err = rex.block.call(TERMINAL, "program_status", {
    session_id = session_id,
    block_id = block_id,
  })
  if err ~= nil or not res then
    return nil
  end
  for _, rec in ipairs(res.records or {}) do
    if rec.state == "blocked" then
      return rec
    end
  end
  return nil
end

local function build_context_labels(session_id, block_id, record)
  local s_label = session_labels[session_id] or "Rex"
  local app = (record and (record.effective_app or record.app)) or block_app[block_id] or "终端"
  local dir = short_dir_name(block_cwd[block_id])
  local subtitle = dir and (app .. " · " .. dir) or app
  local thread_id = "rex-" .. HOSTNAME .. "-" .. short_block_id(block_id)
  return s_label, subtitle, thread_id
end

local function seed_existing_state()
  local listed = rex.call("session.list")
  if not listed or not listed.sessions then
    return
  end
  for _, s in ipairs(listed.sessions) do
    session_labels[s.session_id] = s.label
    local view = rex.session.view{ session_id = s.session_id }
    if view and view.windows then
      for _, win in ipairs(view.windows) do
        for _, layer in ipairs(win.layers or {}) do
          for _, blk in ipairs(layer.blocks or {}) do
            known_block_labels[blk.block_id] = blk.label
            if blk.creator_name == TERMINAL then
              local proc = rex.block.call(TERMINAL, "process", {
                session_id = s.session_id,
                block_id = blk.block_id,
              })
              if proc and proc.foreground then
                if proc.foreground.cwd and proc.foreground.cwd ~= "" then
                  block_cwd[blk.block_id] = proc.foreground.cwd
                end
                if proc.foreground.name and proc.foreground.name ~= "" then
                  block_app[blk.block_id] = proc.foreground.name
                end
              end
              maybe_update_label(s.session_id, blk.block_id, blk.label)
            end
          end
        end
      end
    end
  end
end

rex.on("session_created", function(_, ev)
  if ev.session and ev.session.session_id then
    session_labels[ev.session.session_id] = ev.session.label
  end
end)

rex.on("session_label_changed", function(ctx, ev)
  if ctx.session_id and ev.label then
    session_labels[ctx.session_id] = ev.label
  end
end)

local function clear_block_state(bid)
  cancel_blocked_timer(bid)
  block_session[bid] = nil
  known_block_labels[bid] = nil
  auto_labels[bid] = nil
  block_cwd[bid] = nil
  block_app[bid] = nil
  working_since[bid] = nil
  last_state[bid] = nil
  notified_blocked[bid] = nil
end

rex.on("session_destroyed", function(_, ev)
  local sid = ev.session_id
  if not sid then
    return
  end
  session_labels[sid] = nil
  local stale = {}
  for bid, owner_sid in pairs(block_session) do
    if owner_sid == sid then
      stale[#stale + 1] = bid
    end
  end
  for _, bid in ipairs(stale) do
    clear_block_state(bid)
  end
end)

rex.on("block_closed", function(_, ev)
  if ev.block_id then
    clear_block_state(ev.block_id)
  end
end)

rex.on("terminal.pwd_changed", function(ctx, ev)
  local path = parse_pwd(ev.pwd)
  if path then
    block_cwd[ctx.block_id] = path
    maybe_update_label(ctx.session_id, ctx.block_id)
  end
end)

rex.on("terminal.process_changed", function(ctx, ev)
  local fg = ev.foreground
  if fg then
    if fg.cwd and fg.cwd ~= "" then
      block_cwd[ctx.block_id] = fg.cwd
    end
    if fg.name and fg.name ~= "" then
      block_app[ctx.block_id] = fg.name
    end
    maybe_update_label(ctx.session_id, ctx.block_id)
  end
end)

if BRRR_BIN then
  rex.on("terminal.program_status_removed", function(ctx, ev)
    local bid = ctx.block_id
    for _, id in ipairs(ev.ids or {}) do
      if id == "" then
        working_since[bid] = nil
        last_state[bid] = nil
      end
      if pending_blocked_id[bid] ~= nil and (id == "" or pending_blocked_id[bid] == id) then
        cancel_blocked_timer(bid)
      end
      if notified_blocked[bid] ~= nil and (id == "" or notified_blocked[bid] == id) then
        notified_blocked[bid] = nil
      end
    end
  end)

  rex.on("terminal.program_status_changed", function(ctx, ev)
    if not ev.record then
      return
    end
    local bid = ctx.block_id
    local sid = ctx.session_id
    local ev_id = ev.id or ""
    block_session[bid] = sid
    local rec = ev.record
    local state = rec.state

    if state == "blocked" then
      if ev_id == "" then
        last_state[bid] = state
      end
      if notified_blocked[bid] or blocked_timers[bid] then
        return
      end
      pending_blocked_id[bid] = ev_id
      local snap_rec = rec
      blocked_timers[bid] = rex.after(BLOCKED_DEBOUNCE, function()
        blocked_timers[bid] = nil
        pending_blocked_id[bid] = nil
        local live = find_live_blocked(sid, bid)
        if not live then
          return
        end
        local kind_text = BLOCKED_KIND_ZH[live.kind or snap_rec.kind] or "等待确认"
        notified_blocked[bid] = live.id or ev_id
        local s_label, subtitle, thread_id = build_context_labels(sid, bid, live)
        send_brrr(
          HOSTNAME .. " · " .. s_label .. "：" .. kind_text,
          subtitle,
          "当前任务停在人工确认环节，回 Rex 处理后继续。",
          thread_id
        )
      end)
      return
    end

    if ev_id ~= "" then
      if pending_blocked_id[bid] == ev_id then
        cancel_blocked_timer(bid)
      end
      if notified_blocked[bid] == ev_id then
        notified_blocked[bid] = nil
      end
      return
    end

    local prev = last_state[bid]
    last_state[bid] = state

    if state == "working" then
      if pending_blocked_id[bid] == "" then
        cancel_blocked_timer(bid)
      end
      if notified_blocked[bid] == "" then
        notified_blocked[bid] = nil
      end
      if not working_since[bid] then
        working_since[bid] = os.time()
      end
      return
    end

    cancel_blocked_timer(bid)
    notified_blocked[bid] = nil

    local started = working_since[bid]
    working_since[bid] = nil
    local elapsed = started and (os.time() - started) or 0

    if NOTIFY_DONE and state == "done" and prev == "working" and elapsed >= MIN_DONE_SECONDS then
      local s_label, subtitle, thread_id = build_context_labels(sid, bid, rec)
      send_brrr(
        HOSTNAME .. " · " .. s_label .. "：任务已完成",
        subtitle,
        "耗时 " .. format_duration_zh(elapsed) .. "，可以回 Rex 验收结果。",
        thread_id
      )
    elseif state == "error" and elapsed >= MIN_ERROR_SECONDS then
      local s_label, subtitle, thread_id = build_context_labels(sid, bid, rec)
      local duration_note = elapsed > 0 and ("运行 " .. format_duration_zh(elapsed) .. "后失败，") or ""
      send_brrr(
        HOSTNAME .. " · " .. s_label .. "：任务出错",
        subtitle,
        duration_note .. "请到 " .. HOSTNAME .. " 的 Rex 窗格查看输出。",
        thread_id
      )
    end
  end)
end

-- Defer initial seeding until rex do --all attaches to existing sessions.
rex.after(0.2, seed_existing_state)
rex.log(
  "info",
  "rex watch ready on " .. HOSTNAME .. " (brrr=" .. (BRRR_BIN or "disabled") .. ", min_seconds=" .. tostring(MIN_DONE_SECONDS) .. ")"
)
