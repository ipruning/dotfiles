-- Rex configuration managed by dotfiles.
-- Split into modules beside this file; host-only overrides belong in local.lua.

require("resume")
require("actions")
require("keys")

-- Optional untracked per-host file (~/.config/rex/local.lua) for private
-- rex.host declarations or host-specific overrides.
pcall(require, "local")
