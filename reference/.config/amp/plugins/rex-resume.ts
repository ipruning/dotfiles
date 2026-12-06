import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

type AmpPluginApi = {
  on: (
    event: "agent.start" | "agent.end",
    handler: (payload: unknown) => void | Promise<void>,
  ) => void;
};

const XDG_CONFIG_HOME =
  process.env.XDG_CONFIG_HOME?.trim() || path.join(os.homedir(), ".config");
const REPORTER = path.join(XDG_CONFIG_HOME, "rex", "osc7577-report.py");

function findThreadId(payload: unknown): string | undefined {
  if (typeof payload !== "object" || payload === null) return undefined;
  const thread = (payload as Record<string, unknown>).thread;
  if (typeof thread !== "object" || thread === null) return undefined;
  const id = (thread as Record<string, unknown>).id;
  return typeof id === "string" && id.startsWith("T-") ? id : undefined;
}

function report(payload: unknown): void {
  if (!process.env.OSC7577_TOKEN) return;
  if (!fs.existsSync(REPORTER)) return;
  const threadId = findThreadId(payload);
  if (!threadId) return;
  try {
    // Omit --cwd: Amp runs plugins with cwd set to ~/.config/amp/plugins,
    // so letting Rex read the owning amp process's OS cwd gives the real dir.
    spawnSync(
      "/usr/bin/python3",
      [REPORTER, "amp", "--id", threadId, "--pid", String(process.ppid)],
      {
        stdio: "ignore",
        env: process.env,
        timeout: 2_000,
      },
    );
  } catch {
    // Never interrupt Amp execution.
  }
}

export default function (amp: AmpPluginApi) {
  amp.on("agent.start", report);
  amp.on("agent.end", report);
}
