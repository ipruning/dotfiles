-- Custom resume trust rules for AI CLIs not built into Rex.
-- Claude Code, Codex, OpenCode, Pi, Crush, Gemini, Copilot, and Vibe are built in.

rex.set("resume.trust.agy", {
  command = { "agy", "--resume", rex.match.uuid },
})

rex.set("resume.trust.amp", {
  command = { "amp", "threads", "continue", rex.match.uuid { prefix = "T-" } },
})
