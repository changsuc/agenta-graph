import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdirSync, readFileSync, realpathSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { access } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, join } from "node:path";
import { promisify } from "node:util";
import { mainThread, phaseTiming, Project, Status, truncateText } from "./model";

export interface NotifyConfig {
  enabled: boolean;
  minTurnSeconds: number;
  macosEnabled: boolean;
  feishuEnabled: boolean;
  feishuConfigured: boolean;
  raw: Record<string, unknown>;
}

export interface NotifySettingsView {
  enabled: boolean;
  minTurnSeconds: number;
  macosEnabled: boolean;
  feishuEnabled: boolean;
  feishuConfigured: boolean;
}

export interface NotifyConfigPatch {
  enabled?: boolean;
  minTurnSeconds?: number;
  macosEnabled?: boolean;
  feishuEnabled?: boolean;
}

export interface SessionTransition {
  root: string;
  projectLabel: string;
  threadId: string;
  title: string;
  nextStatus: "done" | "aborted";
  durationMs: number;
  summary: string;
}

export const defaultNotifyConfigPath = join(homedir(), ".gemini", "config", "notify.json");
export const defaultNotifyScriptPath = join(homedir(), ".gemini", "config", "hooks", "notify_user.py");

const defaults = {
  enabled: true,
  min_turn_seconds: 20,
  notify_on_question: true,
  macos: { enabled: true, sound: "Glass" },
  feishu: { enabled: false, webhook_url: "", secret: "" },
};
const run = promisify(execFile);

export function unreadKey(root: string, threadId: string): string {
  return root + "\0" + threadId;
}

function readRawConfig(file: string): Record<string, unknown> {
  try {
    const parsed = JSON.parse(readFileSync(file, "utf8"));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("notify.json must contain a JSON object.");
    }
    return parsed;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    return structuredClone(defaults);
  }
}

function objectRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function normalized(raw: Record<string, unknown>): NotifyConfig {
  const seconds = raw.min_turn_seconds;
  const macos = objectRecord(raw.macos);
  const feishu = objectRecord(raw.feishu);
  return {
    enabled: typeof raw.enabled === "boolean" ? raw.enabled : defaults.enabled,
    minTurnSeconds: typeof seconds === "number" && Number.isFinite(seconds) && seconds >= 0 ? seconds : defaults.min_turn_seconds,
    macosEnabled: typeof macos.enabled === "boolean" ? macos.enabled : defaults.macos.enabled,
    feishuEnabled: typeof feishu.enabled === "boolean" ? feishu.enabled : defaults.feishu.enabled,
    feishuConfigured: typeof feishu.webhook_url === "string" && feishu.webhook_url.trim().length > 0,
    raw,
  };
}

export function notifySettingsView(config: NotifyConfig): NotifySettingsView {
  return {
    enabled: config.enabled,
    minTurnSeconds: config.minTurnSeconds,
    macosEnabled: config.macosEnabled,
    feishuEnabled: config.feishuEnabled,
    feishuConfigured: config.feishuConfigured,
  };
}

export function readNotifyConfig(file = defaultNotifyConfigPath): NotifyConfig {
  try {
    return normalized(readRawConfig(file));
  } catch {
    return normalized(structuredClone(defaults));
  }
}

export function updateNotifyConfig(patch: NotifyConfigPatch, file = defaultNotifyConfigPath): NotifyConfig {
  let target = file;
  let mode = 0o600;
  try {
    target = realpathSync(file);
    mode = statSync(target).mode & 0o777;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
  }
  const current = readRawConfig(target);
  const next: Record<string, unknown> = { ...current };
  if (typeof patch.enabled === "boolean") {
    next.enabled = patch.enabled;
  }
  if (typeof patch.minTurnSeconds === "number" && Number.isFinite(patch.minTurnSeconds) && patch.minTurnSeconds >= 0) {
    next.min_turn_seconds = Math.round(patch.minTurnSeconds);
  }
  if (typeof patch.macosEnabled === "boolean") {
    next.macos = { ...defaults.macos, ...objectRecord(current.macos), enabled: patch.macosEnabled };
  }
  if (typeof patch.feishuEnabled === "boolean") {
    next.feishu = { ...defaults.feishu, ...objectRecord(current.feishu), enabled: patch.feishuEnabled };
  }
  mkdirSync(dirname(target), { recursive: true });
  const temp = join(dirname(target), "." + basename(target) + "." + randomUUID() + ".tmp");
  try {
    writeFileSync(temp, JSON.stringify(next, null, 2) + "\n", { encoding: "utf8", flag: "wx", mode });
    renameSync(temp, target);
  } finally {
    rmSync(temp, { force: true });
  }
  return normalized(next);
}

export function setNotifyEnabled(enabled: boolean, file = defaultNotifyConfigPath): NotifyConfig {
  return updateNotifyConfig({ enabled }, file);
}

function* observedSessions(projects: readonly Project[]) {
  for (const project of projects) {
    if (!project.writable) continue;
    for (const session of project.sessions) {
      if (session.id !== mainThread && !session.archived) {
        yield { project, session, key: unreadKey(project.root, session.id) };
      }
    }
  }
}

export function sessionStatuses(projects: readonly Project[]): Map<string, Status> {
  const statuses = new Map<string, Status>();
  for (const { session, key } of observedSessions(projects)) statuses.set(key, session.status);
  return statuses;
}

export function detectSessionTransitions(
  previous: ReadonlyMap<string, Status>,
  projects: readonly Project[],
  minTurnSeconds = defaults.min_turn_seconds,
): SessionTransition[] {
  const events: SessionTransition[] = [];
  if (!previous.size) return events;
  for (const { project, session, key } of observedSessions(projects)) {
    if (previous.get(key) !== "running" || (session.status !== "done" && session.status !== "aborted")) continue;
    const latest = session.phases.at(-1);
    const durationMs = latest ? phaseTiming(latest).activeMs : 0;
    if (session.status === "done" && (!latest || durationMs < minTurnSeconds * 1000)) continue;
    events.push({
      root: project.root,
      projectLabel: /[/\\]/.test(project.label) ? basename(project.root) || project.label : project.label,
      threadId: session.id,
      title: session.title,
      nextStatus: session.status,
      durationMs,
      summary: latest?.reply || session.summary || (session.status === "aborted" ? "Codex turn interrupted." : "Codex turn completed."),
    });
  }
  return events;
}

export async function deliverExternalNotification(event: SessionTransition, scriptPath = defaultNotifyScriptPath): Promise<void> {
  const title = (event.nextStatus === "aborted" ? "Codex interrupted · " : "Codex completed · ") + event.projectLabel;
  const secs = Math.round(event.durationMs / 1000);
  const subtitle = event.title + (secs >= 1 ? " (" + (secs >= 60 ? Math.floor(secs / 60) + "m" : secs + "s") + ")" : "");
  const body = truncateText(event.summary.replace(/\s+/g, " ").trim(), 140);
  const arg = (flag: string, value: string) => {
    const text = value.replaceAll("\0", "");
    return text.startsWith("-") ? [flag + "=" + text] : [flag, text];
  };
  try {
    await access(scriptPath);
    await run("python3", [scriptPath, "--deliver", ...arg("--title", title), ...arg("--subtitle", subtitle), ...arg("--body", body)],
      { timeout: 10_000 });
  } catch {
    // The external hook is optional and its failure must not interrupt the graph.
  }
}
