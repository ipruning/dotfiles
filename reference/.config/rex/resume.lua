-- Program Resume trust rules (OSC 7577 + detect rules).
-- Built-in rules already cover claude, codex, copilot, crush, gemini,
-- opencode, pi, and vibe.

rex.set("resume.trust.agy", {
  command = { "agy", "--resume", rex.match.uuid },
})

rex.set("resume.trust.amp", {
  command = { "amp", "threads", "continue", rex.match.uuid { prefix = "T-" } },
})

-- Non-AI interactive tools resumed by foreground process detection.
rex.set("resume.trust.ssh", {
  command = { "ssh", rex.match.name },
  flags = {
    ["-A"] = "keep",
    ["-t"] = "keep",
    ["-p"] = { "keep", values = 1 },
    ["-i"] = { "keep", values = 1 },
    ["-L"] = { "keep", values = 1 },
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
