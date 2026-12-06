import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const description =
  "Report interactive Amp thread IDs to Rex via OSC 7577 for session restore";

type AmpPluginApi = {
  on: (
    event: "session.start" | "agent.start" | "agent.end",
    handler: (payload: unknown) => void | Promise<void>,
  ) => void;
};

const XDG_CONFIG_HOME =
  process.env.XDG_CONFIG_HOME?.trim() || path.join(os.homedir(), ".config");
const REPORTER = path.join(XDG_CONFIG_HOME, "rex", "osc7577-report.py");
const BACKOFF_MS = [5_000, 15_000, 30_000, 60_000] as const;

let lastSucceededKey: string | null = null;
let failKey: string | null = null;
let failCount = 0;
let retryAfterMs = 0;

function findThreadId(payload: unknown): string | undefined {
  if (typeof payload !== "object" || payload === null) return undefined;
  const thread = (payload as Record<string, unknown>).thread;
  if (typeof thread !== "object" || thread === null) return undefined;
  const id = (thread as Record<string, unknown>).id;
  return typeof id === "string" && id.startsWith("T-") ? id : undefined;
}

function report(payload: unknown): void {
  const token = process.env.OSC7577_TOKEN;
  if (!token) return;
  if (!fs.existsSync(REPORTER)) return;
  const threadId = findThreadId(payload);
  if (!threadId) return;

  const tokenHash = crypto
    .createHash("sha256")
    .update(token)
    .digest("hex")
    .slice(0, 16);
  const key = `${process.ppid}\t${threadId}\t${tokenHash}`;
  if (lastSucceededKey === key) return;

  const now = Date.now();
  if (failKey === key && now < retryAfterMs) return;

  let succeeded = false;
  try {
    // Omit --cwd: Amp runs plugins with cwd set to ~/.config/amp/plugins,
    // so letting Rex read the owning amp process's OS cwd gives the real dir.
    const res = spawnSync(
      "/usr/bin/python3",
      [
        REPORTER,
        "amp",
        "--strict-exit",
        "--id",
        threadId,
        "--pid",
        String(process.ppid),
      ],
      {
        stdio: "ignore",
        env: process.env,
        timeout: 2_000,
      },
    );
    succeeded = res.status === 0;
  } catch {
    succeeded = false;
  }

  if (succeeded) {
    lastSucceededKey = key;
    failKey = null;
    failCount = 0;
    retryAfterMs = 0;
  } else {
    failCount = failKey === key ? failCount + 1 : 1;
    failKey = key;
    const delay = BACKOFF_MS[Math.min(failCount - 1, BACKOFF_MS.length - 1)];
    retryAfterMs = now + delay;
  }
}

export default function (amp: AmpPluginApi) {
  amp.on("session.start", report);
  amp.on("agent.start", report);
  amp.on("agent.end", report);
}
