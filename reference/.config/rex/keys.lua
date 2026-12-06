-- Keybindings and exclusive Resize key mode.
-- All top-level alt+cmd chords avoid default Rex Mac bindings.

rex.bind("alt+cmd+p", "open_project")
rex.bind("alt+cmd+a", "spawn_agent")
rex.bind("alt+cmd+l", "label_from_cwd")

-- Exclusive pane resize mode: alt+cmd+r to enter, Esc / Enter / q to exit.
rex.mode("resize", { exclusive = true })
rex.bind("alt+cmd+r", "client.mode.enter", { name = "resize" })

local resize_dirs = {
  { "left", "h", "left" },
  { "right", "l", "right" },
  { "up", "k", "up" },
  { "down", "j", "down" },
}

for _, spec in ipairs(resize_dirs) do
  local arrow, vim_key, dir = spec[1], spec[2], spec[3]
  rex.bind("resize/" .. arrow, "pane.resize", { direction = dir, amount = 5 })
  rex.bind("resize/" .. vim_key, "pane.resize", { direction = dir, amount = 5 })
  rex.bind("resize/shift+" .. arrow, "pane.resize", { direction = dir, amount = 15 })
  rex.bind("resize/shift+" .. vim_key, "pane.resize", { direction = dir, amount = 15 })
end

rex.bind("resize/z", "pane.zoom")
rex.bind("resize/enter", "client.mode.exit")
rex.bind("resize/q", "client.mode.exit")
