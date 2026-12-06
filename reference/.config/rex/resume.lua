-- Program Resume trust rules (OSC 7577 + detect rules).
-- Built-in rules kept in force: claude, codex, crush, pi.

-- Disable unused built-in rules to keep the trust surface minimal.
for _, unused in ipairs({ "copilot", "gemini", "opencode", "vibe" }) do
  rex.set("resume.trust." .. unused, false)
end

-- Restore Claude Code with permission checks re-enabled after a restart.
rex.set("resume.trust.claude.flags.--dangerously-skip-permissions", "drop")

-- Extend built-in Codex rule (keeping its built-in CODEX_HOME env) so
-- interactive flags like --no-alt-screen survive restarts while non-interactive
-- subcommands and bypass flags do not.
rex.set("resume.trust.codex.except", {
  "a",
  "app",
  "app-server",
  "apply",
  "archive",
  "cloud",
  "completion",
  "debug",
  "delete",
  "doctor",
  "e",
  "exec",
  "exec-server",
  "features",
  "help",
  "login",
  "logout",
  "mcp",
  "mcp-server",
  "migrate-nfs-db",
  "migrate-rollouts",
  "plugin",
  "queue",
  "remote-control",
  "review",
  "sandbox",
  "unarchive",
  "update",
})

local CODEX_FLAGS = {
  ["-a"] = { "keep", values = 1 },
  ["--ask-for-approval"] = { "keep", values = 1 },
  ["--add-dir"] = { "keep", values = 1 },
  ["--all"] = "drop",
  ["--approve-for-me"] = "keep",
  ["-c"] = { "keep", values = 1 },
  ["--config"] = { "keep", values = 1 },
  ["-C"] = { "drop", values = 1 },
  ["--cd"] = { "drop", values = 1 },
  ["--cloud"] = "keep",
  ["--dangerously-bypass-approvals-and-sandbox"] = "drop",
  ["--dangerously-bypass-hook-trust"] = "drop",
  ["--disable"] = { "keep", values = 1 },
  ["--enable"] = { "keep", values = 1 },
  ["--env"] = { "keep", values = 1 },
  ["--full-auto"] = "keep",
  ["-i"] = { "drop", values = "many" },
  ["--image"] = { "drop", values = "many" },
  ["--include-non-interactive"] = "drop",
  ["--last"] = "drop",
  ["--local-provider"] = { "keep", values = 1 },
  ["-m"] = { "keep", values = 1 },
  ["--model"] = { "keep", values = 1 },
  ["--no-alt-screen"] = "keep",
  ["--no-daemon"] = "keep",
  ["--oss"] = "keep",
  ["-p"] = { "keep", values = 1 },
  ["--profile"] = { "keep", values = 1 },
  ["--remote"] = { "keep", values = 1 },
  ["--remote-auth-token-env"] = { "keep", values = 1 },
  ["-s"] = { "keep", values = 1 },
  ["--sandbox"] = { "keep", values = 1 },
  ["--search"] = "keep",
  ["--strict-config"] = "keep",
  ["--worktree"] = "drop",
}
for flag, spec in pairs(CODEX_FLAGS) do
  rex.set("resume.trust.codex.flags." .. flag, spec)
end

-- Antigravity CLI (reported via ~/.gemini/antigravity-cli/statusline.py).
-- Print/non-interactive flags (-p, --print, --prompt, --output-format, etc.)
-- are intentionally omitted so Rex refuses to resume print-mode runs.
rex.set("resume.trust.agy", {
  command = { "agy", "--resume", rex.match.uuid },
  except = {
    "acp",
    "agent",
    "agents",
    "changelog",
    "conversations",
    "help",
    "install",
    "mcp",
    "mic-serve",
    "models",
    "plugin",
    "plugins",
    "remote-control",
    "update",
    "usage",
  },
  flags = {
    ["--add-dir"] = { "keep", values = 1 },
    ["--agent"] = { "keep", values = 1 },
    ["-c"] = "drop",
    ["--continue"] = "drop",
    ["--conversation"] = { "drop", values = "optional" },
    ["--dangerously-skip-permissions"] = "drop",
    ["--effort"] = { "keep", values = 1 },
    ["-i"] = { "drop", values = 1 },
    ["--log-file"] = { "keep", values = 1 },
    ["--mode"] = { "keep", values = 1 },
    ["--model"] = { "keep", values = 1 },
    ["--new-project"] = "drop",
    ["--project"] = { "keep", values = 1 },
    ["--prompt-interactive"] = { "drop", values = 1 },
    ["-r"] = { "drop", values = "optional" },
    ["--remote-agent"] = "keep",
    ["--remote-control"] = "keep",
    ["--resume"] = { "drop", values = "optional" },
    ["--sandbox"] = "keep",
    ["--settings"] = { "keep", values = 1 },
  },
})

-- Amp CLI (reported via ~/.config/amp/plugins/rex-resume.ts).
rex.set("resume.trust.amp", {
  command = { "amp", "threads", "continue", rex.match.uuid({ prefix = "T-" }) },
})

-- Non-AI interactive tools resumed by foreground process detection.
rex.set("resume.trust.ssh", {
  command = { "ssh", rex.match.any },
  flags = {
    ["-4"] = "keep",
    ["-6"] = "keep",
    ["-A"] = "keep",
    ["-C"] = "keep",
    ["-D"] = { "keep", values = 1 },
    ["-F"] = { "keep", values = 1 },
    ["-J"] = { "keep", values = 1 },
    ["-L"] = { "keep", values = 1 },
    ["-N"] = "keep",
    ["-R"] = { "keep", values = 1 },
    ["-T"] = "keep",
    ["-i"] = { "keep", values = 1 },
    ["-l"] = { "keep", values = 1 },
    ["-o"] = { "keep", values = 1 },
    ["-p"] = { "keep", values = 1 },
    ["-t"] = "keep",
    ["-v"] = "keep",
  },
  detect = true,
})

-- Drop the ephemeral --cwd-file passed by the `y` shell wrapper so yazi
-- resumes cleanly in its saved working directory.
rex.set("resume.trust.yazi", {
  command = { "yazi" },
  flags = {
    ["--cwd-file"] = { "drop", values = 1 },
  },
  detect = true,
})

rex.set("resume.trust.pueue-follow", {
  command = { "pueue", "follow" },
  flags = {
    ["-l"] = { "keep", values = 1 },
    ["--lines"] = { "keep", values = 1 },
  },
  detect = true,
})

rex.set("resume.trust.pueue-follow-id", {
  command = { "pueue", "follow", rex.match.id },
  flags = {
    ["-l"] = { "keep", values = 1 },
    ["--lines"] = { "keep", values = 1 },
  },
  detect = true,
})

rex.set("resume.trust.lazygit", {
  command = { "lazygit" },
  detect = true,
})

rex.set("resume.trust.btop", {
  command = { "btop" },
  detect = true,
})
