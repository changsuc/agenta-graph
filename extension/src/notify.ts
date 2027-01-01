import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdirSync, readFileSync, realpathSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { access } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, join } from "node:path";
import { promisify } from "node:util";
import { mainThread, phaseTiming, Project, Status, truncateText } from "./model";

export interface NotifyConfig {
  enabled: boolean;
  minTurnSeconds: number;
  raw: Record<string, unknown>;
}

export interface FeishuBinding {
  enabled: boolean;
  chatId: string;
  label: string;
}

export interface FeishuNotifyEvents {
  question: boolean;
  error: boolean;
  turnDone: boolean;
  codexWorker: boolean;
}

export type FeishuDeliveryMode = "thread" | "card_only" | "stream";

export interface CommanderFeishuState {
  scopeKey: string;
  ownBinding?: FeishuBinding;
  projectBinding?: FeishuBinding;
  effectiveEnabled: boolean;
  effectiveChatId: string;
  source: "commander" | "project" | "global" | "muted" | "unconfigured";
}

export interface NotifySettingsView {
  enabled: boolean;
  minTurnSeconds: number;
  macosEnabled: boolean;
  feishuEnabled: boolean;
  feishuConfigured: boolean;
  feishuMode: "app" | "webhook";
  feishuDeliveryMode: FeishuDeliveryMode;
  feishuDomain: "feishu" | "lark";
  feishuAppId: string;
  feishuHasAppSecret: boolean;
  feishuDefaultChatId: string;
  feishuAllowedOpenIds: string[];
  feishuAutoStartBridge: boolean;
  feishuNotifyEvents: FeishuNotifyEvents;
  feishuWebhookConfigured: boolean;
  feishuHasWebhookSecret: boolean;
  feishuBindings: Record<string, FeishuBinding>;
}

export interface NotifyConfigPatch {
  enabled?: boolean;
  minTurnSeconds?: number;
  macosEnabled?: boolean;
  feishuEnabled?: boolean;
  feishuMode?: "app" | "webhook";
  feishuDeliveryMode?: FeishuDeliveryMode;
  feishuDomain?: "feishu" | "lark";
  feishuAppId?: string;
  feishuAppSecret?: string;
  feishuClearAppSecret?: boolean;
  feishuDefaultChatId?: string;
  feishuAllowedOpenIds?: string[];
  feishuAutoStartBridge?: boolean;
  feishuNotifyEvents?: Partial<FeishuNotifyEvents>;
  feishuWebhookUrl?: string;
  feishuWebhookSecret?: string;
  feishuClearWebhookSecret?: boolean;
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
  macos: { enabled: true, sound: "Glass", activate_bundle_id: "com.microsoft.VSCode" },
  feishu: {
    enabled: false,
    mode: "app",
    delivery_mode: "thread",
    domain: "feishu",
    app_id: "",
    app_secret: "",
    default_chat_id: "",
    allowed_open_ids: [],
    auto_start_bridge: true,
    notify_events: { question: true, error: true, turn_done: true, codex_worker: false },
    bindings: {},
    webhook_url: "",
    secret: "",
  },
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
  return {
    enabled: typeof raw.enabled === "boolean" ? raw.enabled : defaults.enabled,
    minTurnSeconds: typeof seconds === "number" && Number.isFinite(seconds) && seconds >= 0 ? seconds : defaults.min_turn_seconds,
    raw,
  };
}

function trimmedString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function booleanOr(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
}

function openIds(value: unknown): string[] {
  return Array.isArray(value) ? [...new Set(value.map(trimmedString).filter(Boolean))] : [];
}

function feishuMode(feishu: Record<string, unknown>): "app" | "webhook" {
  if (feishu.mode === "app" || feishu.mode === "webhook") return feishu.mode;
  // Existing webhook-only configurations predate the mode field.
  return trimmedString(feishu.webhook_url) && !trimmedString(feishu.app_id) ? "webhook" : "app";
}

function normalizeFeishuDeliveryMode(value: unknown): FeishuDeliveryMode {
  return value === "card_only" || value === "stream" ? value : "thread";
}

function bindingView(value: unknown): FeishuBinding {
  const binding = objectRecord(value);
  return {
    enabled: booleanOr(binding.enabled, true),
    chatId: trimmedString(binding.chat_id),
    label: trimmedString(binding.label),
  };
}

function validScopeKey(key: string): boolean {
  return /^(conversation|project):.+$/s.test(key) && !key.includes("\0");
}

export function notifySettingsView(config: NotifyConfig): NotifySettingsView {
  const macos = objectRecord(config.raw.macos);
  const feishu = objectRecord(config.raw.feishu);
  const events = objectRecord(feishu.notify_events);
  const mode = feishuMode(feishu);
  const appId = trimmedString(feishu.app_id);
  const hasAppSecret = Boolean(trimmedString(feishu.app_secret));
  const defaultChatId = trimmedString(feishu.default_chat_id);
  const webhookConfigured = Boolean(trimmedString(feishu.webhook_url));
  return {
    enabled: config.enabled,
    minTurnSeconds: config.minTurnSeconds,
    macosEnabled: booleanOr(macos.enabled, defaults.macos.enabled),
    feishuEnabled: booleanOr(feishu.enabled, defaults.feishu.enabled),
    feishuConfigured: mode === "app" ? Boolean(appId && hasAppSecret && defaultChatId) : webhookConfigured,
    feishuMode: mode,
    feishuDeliveryMode: normalizeFeishuDeliveryMode(feishu.delivery_mode),
    feishuDomain: feishu.domain === "lark" ? "lark" : "feishu",
    feishuAppId: appId,
    feishuHasAppSecret: hasAppSecret,
    feishuDefaultChatId: defaultChatId,
    feishuAllowedOpenIds: openIds(feishu.allowed_open_ids),
    feishuAutoStartBridge: booleanOr(feishu.auto_start_bridge, defaults.feishu.auto_start_bridge),
    feishuNotifyEvents: {
      question: booleanOr(events.question, defaults.feishu.notify_events.question),
      error: booleanOr(events.error, defaults.feishu.notify_events.error),
      turnDone: booleanOr(events.turn_done, defaults.feishu.notify_events.turn_done),
      codexWorker: booleanOr(events.codex_worker, defaults.feishu.notify_events.codex_worker),
    },
    feishuWebhookConfigured: webhookConfigured,
    feishuHasWebhookSecret: Boolean(trimmedString(feishu.secret)),
    feishuBindings: Object.fromEntries(Object.entries(objectRecord(feishu.bindings))
      .filter(([key, value]) => validScopeKey(key) && value && typeof value === "object" && !Array.isArray(value))
      .map(([key, value]) => [key, bindingView(value)])),
  };
}

export function resolveCommanderFeishuState(
  config: NotifyConfig, projectRoot: string, conversationId: string,
): CommanderFeishuState {
  const view = notifySettingsView(config);
  const scopeKey = "conversation:" + conversationId;
  const ownBinding = view.feishuBindings[scopeKey];
  const projectBinding = view.feishuBindings["project:" + projectRoot];
  // Match the hook's route traversal: an empty enabled binding inherits the next scope.
  let effectiveChatId = view.feishuDefaultChatId;
  let routeSource: "commander" | "project" | "global" = "global";
  let scopeMuted = false;
  for (const [binding, source] of [[ownBinding, "commander"], [projectBinding, "project"]] as const) {
    if (!binding) continue;
    if (!binding.enabled) {
      effectiveChatId = "";
      scopeMuted = true;
      break;
    }
    if (binding.chatId) {
      effectiveChatId = binding.chatId;
      routeSource = source;
      break;
    }
  }
  const configured = view.feishuMode === "app"
    ? Boolean(view.feishuAppId && view.feishuHasAppSecret && effectiveChatId)
    : view.feishuWebhookConfigured;
  const muted = scopeMuted || !view.enabled || !view.feishuEnabled;
  const source = scopeMuted ? "muted" : !configured ? "unconfigured" : muted ? "muted" : routeSource;
  return { scopeKey, ownBinding, projectBinding, effectiveEnabled: !muted && configured, effectiveChatId, source };
}

export function readNotifyConfig(file = defaultNotifyConfigPath): NotifyConfig {
  try {
    return normalized(readRawConfig(file));
  } catch {
    return normalized(structuredClone(defaults));
  }
}

function mutateNotifyConfig(file: string, mutate: (current: Record<string, unknown>) => void): NotifyConfig {
  let target = file;
  try {
    target = realpathSync(file);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
  }
  const next = readRawConfig(target);
  mutate(next);
  mkdirSync(dirname(target), { recursive: true });
  const temp = join(dirname(target), "." + basename(target) + "." + randomUUID() + ".tmp");
  try {
    writeFileSync(temp, JSON.stringify(next, null, 2) + "\n", { encoding: "utf8", flag: "wx", mode: 0o600 });
    renameSync(temp, target);
  } finally {
    rmSync(temp, { force: true });
  }
  return normalized(next);
}

export function updateNotifyConfig(patch: NotifyConfigPatch, file = defaultNotifyConfigPath): NotifyConfig {
  return mutateNotifyConfig(file, next => {
    if (typeof patch.enabled === "boolean") next.enabled = patch.enabled;
    if (typeof patch.minTurnSeconds === "number" && Number.isFinite(patch.minTurnSeconds) && patch.minTurnSeconds >= 0) {
      next.min_turn_seconds = Math.round(patch.minTurnSeconds);
    }
    if (typeof patch.macosEnabled === "boolean") {
      next.macos = { ...defaults.macos, ...objectRecord(next.macos), enabled: patch.macosEnabled };
    }
    if (!Object.keys(patch).some(key => key.startsWith("feishu"))) return;
    const current = objectRecord(next.feishu);
    const feishu = { ...defaults.feishu, ...current, mode: feishuMode(current),
      delivery_mode: normalizeFeishuDeliveryMode(current.delivery_mode) } as Record<string, unknown>;
    if (typeof patch.feishuEnabled === "boolean") feishu.enabled = patch.feishuEnabled;
    if (patch.feishuMode === "app" || patch.feishuMode === "webhook") feishu.mode = patch.feishuMode;
    if (patch.feishuDeliveryMode !== undefined) feishu.delivery_mode = normalizeFeishuDeliveryMode(patch.feishuDeliveryMode);
    if (patch.feishuDomain === "feishu" || patch.feishuDomain === "lark") feishu.domain = patch.feishuDomain;
    if (typeof patch.feishuAppId === "string") feishu.app_id = patch.feishuAppId.trim();
    if (typeof patch.feishuDefaultChatId === "string") feishu.default_chat_id = patch.feishuDefaultChatId.trim();
    if (Array.isArray(patch.feishuAllowedOpenIds)) feishu.allowed_open_ids = openIds(patch.feishuAllowedOpenIds);
    if (typeof patch.feishuAutoStartBridge === "boolean") feishu.auto_start_bridge = patch.feishuAutoStartBridge;
    if (typeof patch.feishuWebhookUrl === "string") feishu.webhook_url = patch.feishuWebhookUrl.trim();
    if (patch.feishuClearAppSecret === true) feishu.app_secret = "";
    else if (trimmedString(patch.feishuAppSecret)) feishu.app_secret = trimmedString(patch.feishuAppSecret);
    if (patch.feishuClearWebhookSecret === true) feishu.secret = "";
    else if (trimmedString(patch.feishuWebhookSecret)) feishu.secret = trimmedString(patch.feishuWebhookSecret);
    if (patch.feishuNotifyEvents && typeof patch.feishuNotifyEvents === "object") {
      const events = { ...defaults.feishu.notify_events, ...objectRecord(current.notify_events) };
      const changes = patch.feishuNotifyEvents;
      if (typeof changes.question === "boolean") events.question = changes.question;
      if (typeof changes.error === "boolean") events.error = changes.error;
      if (typeof changes.turnDone === "boolean") events.turn_done = changes.turnDone;
      if (typeof changes.codexWorker === "boolean") events.codex_worker = changes.codexWorker;
      feishu.notify_events = events;
    }
    next.feishu = feishu;
  });
}

export function updateFeishuBinding(scopeKey: string, patch: Partial<FeishuBinding> | null, file = defaultNotifyConfigPath): NotifyConfig {
  if (!validScopeKey(scopeKey)) throw new Error("Invalid Feishu binding scope.");
  return mutateNotifyConfig(file, next => {
    const current = objectRecord(next.feishu);
    const bindings = { ...objectRecord(current.bindings) };
    if (patch === null) {
      delete bindings[scopeKey];
    } else {
      const existing = objectRecord(bindings[scopeKey]);
      const binding = bindingView(existing);
      bindings[scopeKey] = {
        ...existing,
        enabled: booleanOr(patch.enabled, binding.enabled),
        chat_id: typeof patch.chatId === "string" ? patch.chatId.trim() : binding.chatId,
        label: typeof patch.label === "string" ? patch.label.trim() : binding.label,
      };
    }
    next.feishu = { ...defaults.feishu, ...current, mode: feishuMode(current),
      delivery_mode: normalizeFeishuDeliveryMode(current.delivery_mode), bindings };
  });
}

/** Hook errors and bridge status can include credentials in upstream diagnostics. */
export function redactNotifyText(text: string, config = readNotifyConfig()): string {
  const feishu = objectRecord(config.raw.feishu);
  const secrets = [feishu.app_secret, feishu.secret, feishu.webhook_url].map(trimmedString).filter(Boolean);
  for (const secret of secrets.sort((a, b) => b.length - a.length)) {
    text = text.split(secret).join("[redacted]");
  }
  return text;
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
  try {
    await access(scriptPath);
    await run("python3", [scriptPath, "--deliver", ...literalArg("--title", title), ...literalArg("--subtitle", subtitle), ...literalArg("--body", body),
      "--event-type", event.nextStatus === "aborted" ? "error" : "codex_worker",
      ...literalArg("--project", event.root), ...literalArg("--conversation-id", event.threadId)],
      { timeout: 10_000 });
  } catch {
    // The external hook is optional and its failure must not interrupt the graph.
  }
}

function literalArg(flag: string, value: string): string[] {
  const text = value.replaceAll("\0", "");
  return text.startsWith("-") ? [flag + "=" + text] : [flag, text];
}

export interface FeishuTestResult {
  ok: boolean;
  messageId?: string;
  error?: string;
}

export async function sendFeishuTestNotification(
  options: { projectRoot?: string; conversationId?: string; chatId?: string } = {},
  scriptPath = defaultNotifyScriptPath,
): Promise<FeishuTestResult> {
  const args = [scriptPath, "--test-feishu"];
  if (options.projectRoot) args.push(...literalArg("--project", options.projectRoot));
  if (options.conversationId) args.push(...literalArg("--conversation-id", options.conversationId));
  if (options.chatId) args.push(...literalArg("--chat-id", options.chatId));
  const parse = (stdout: string): FeishuTestResult => {
    const result = objectRecord(JSON.parse(stdout));
    if (result.ok === true) return { ok: true, messageId: typeof result.message_id === "string" ? redactNotifyText(result.message_id) : undefined };
    return { ok: false, error: redactNotifyText(trimmedString(result.error) || "Feishu test failed.") };
  };
  try {
    const { stdout } = await run("python3", args, { timeout: 30_000 });
    return parse(stdout);
  } catch (error) {
    const failure = error as { stdout?: string; code?: string; killed?: boolean };
    // The hook may exit nonzero while still returning its structured failure.
    if (typeof failure.stdout === "string" && failure.stdout.trim()) {
      try { return parse(failure.stdout); } catch { /* Invalid hook response. */ }
    }
    return { ok: false, error: failure.killed ? "Feishu test timed out." : "Could not run the Feishu test or read its JSON response." };
  }
}
