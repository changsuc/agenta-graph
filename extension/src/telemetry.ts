import { createReadStream } from "node:fs";
import { createInterface } from "node:readline";
import { isAbsolute, resolve } from "node:path";
import * as zlib from "node:zlib";
import { firstSentence, Phase, timestamp } from "./model";

export interface Telemetry {
  phases: Phase[];
  messageCount: number;
  summary?: string;
  firstPrompt?: string;
  files: string[];
  model?: string;
}

type JsonObject = Record<string, unknown>;

export function object(value: unknown): JsonObject {
  return value && typeof value === "object" && !Array.isArray(value) ? value as JsonObject : {};
}

export function string(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value : undefined;
}

export function json(line: string): JsonObject {
  try {
    return object(JSON.parse(line));
  } catch {
    return {};
  }
}

export function summarize(text: string): string {
  const limit = 500;
  const compact = text.trim().replace(/\s+/g, " ");
  return compact.length > limit ? compact.slice(0, limit - 1) + "…" : compact;
}

function messageText(content: unknown, clean?: (value: string) => string | undefined): string | undefined {
  const parts = Array.isArray(content) ? content.map(part => object(part).text) : [content];
  return string(parts.map(part => {
    const text = string(part);
    return text && (clean ? clean(text) : text);
  }).filter(Boolean).join("\n"));
}

function addPatchPaths(payload: JsonObject, cwd: string, files: Set<string>): void {
  const raw = payload.input ?? payload.arguments;
  const args = typeof raw === "string" ? json(raw) : object(raw);
  const patch = string(args.patch) ?? string(args.input) ?? string(raw);
  for (const match of patch?.matchAll(/^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$/gm) ?? []) {
    files.add(resolve(cwd, match[1].trimEnd()));
  }
}

function addRecordedChanges(changes: unknown, cwd: string, files: Set<string>): void {
  if (Array.isArray(changes)) {
    for (const change of changes) {
      const path = string(object(change).path);
      if (path) {
        files.add(resolve(cwd, path));
      }
    }
  } else {
    for (const path of Object.keys(object(changes))) {
      files.add(resolve(cwd, path));
    }
  }
}

interface Turn extends Omit<Phase, "files" | "commandCount"> {
  turnId?: string;
  started: boolean;
  paths: Set<string>;
  recordedCommands: Set<string>;
  commandCalls: Set<string>;
  completedReply?: string;
}

const commandTools = new Set(["exec_command", "shell", "shell_command", "local_shell_call", "run_command", "exec_command_end"]);

function commandText(value: unknown): string | undefined {
  return Array.isArray(value) ? string(value.filter(part => typeof part === "string").join(" ")) : string(value);
}

function messageExcerpt(value: string): string {
  const text = value.trim();
  return text.length > 1_500 ? text.slice(0, 1_499) + "…" : text;
}

export function userInstruction(value: string): string | undefined {
  const text = value
    .replace(/<\/?codex_delegation>|<\/?input>|<source_thread_id>[\s\S]*?<\/source_thread_id>/gi, "")
    .trim();
  if (/^(?:# AGENTS\.md instructions\b|<(?:environment_context|permissions instructions|collaboration_mode|INSTRUCTIONS)(?:\s|>))/i.test(text)) {
    return undefined;
  }
  return string(text.replace(/<environment_context>[\s\S]*?<\/environment_context>/gi, "").trim());
}

export async function readRollout(file: string, initialCwd: string): Promise<Telemetry> {
  const turns: Turn[] = [];
  const byTurnId = new Map<string, Turn>();
  const counts = { user: [0, 0, 0], assistant: [0, 0, 0] };
  let active: Turn | undefined;
  let firstPrompt: string | undefined;
  let cwd = initialCwd;

  function newTurn(turnId?: string): Turn {
    const turn: Turn = {
      id: "phase:" + (turns.length + 1), turnId, started: false, startedAt: 0, updatedAt: 0,
      status: "running", paths: new Set(), recordedCommands: new Set(), commandCalls: new Set(),
    };
    turns.push(turn);
    if (turnId) {
      byTurnId.set(turnId, turn);
    }
    return turn;
  }

  function touch(turn: Turn, time: number): Turn {
    if (Number.isFinite(time)) {
      turn.startedAt = turn.startedAt ? Math.min(turn.startedAt, time) : time;
      turn.updatedAt = Math.max(turn.updatedAt, time);
    }
    return turn;
  }

  function forContent(turnId: string | undefined, time: number, user = false): Turn {
    const known = turnId ? byTurnId.get(turnId) : undefined;
    if (known) {
      return touch(known, time);
    }
    if (!active || (turnId && active.turnId && active.turnId !== turnId) ||
        (user && (active.status !== "running" || (!active.started && active.reply)))) {
      active = newTurn(turnId);
    } else if (turnId && !active.turnId) {
      active.turnId = turnId;
      byTurnId.set(turnId, active);
    }
    return touch(active, time);
  }

  function readMessage(
    role: "user" | "assistant", content: unknown, phase: unknown, turnId: string | undefined,
    time: number, source: 0 | 1 | 2,
  ): void {
    counts[role][source]++;
    const excerpt = messageText(content, role === "user" ? userInstruction : undefined);
    if (!excerpt) {
      return;
    }
    const turn = forContent(turnId, time, role === "user");
    if (role === "user") {
      firstPrompt ??= excerpt;
      turn.instruction ??= messageExcerpt(excerpt);
    } else {
      turn.assistantOpening ??= firstSentence(excerpt);
      if (phase !== "commentary") {
        turn.reply = excerpt.trim();
      }
    }
  }

  const decompressor = file.endsWith(".zst") ? zlib.createZstdDecompress?.() : undefined;
  if (file.endsWith(".zst") && !decompressor) {
    throw new Error("This VS Code version cannot read Zstandard rollouts");
  }
  const source = createReadStream(file);
  const input = decompressor ? source.pipe(decompressor) : source;
  if (decompressor) {
    source.on("error", error => decompressor.destroy(error));
  }
  const lines = createInterface({ input, crlfDelay: Infinity });
  try {
    for await (const line of lines) {
      if (!/"(?:session_meta|turn_context|message|user_message|agent_message|UserMessage|AgentMessage|task_started|task_complete|turn_aborted|function_call|custom_tool_call|local_shell_call|patch_apply_end|fileChange|file_change|FileChange|CommandExecution|exec_command_end)"/.test(line)) {
        continue;
      }
      const record = json(line);
      const payload = object(record.payload);
      const kind = payload.type;
      const turnId = string(payload.turn_id) ?? string(record.turn_id);
      const time = timestamp(record.timestamp ?? payload.completed_at ?? payload.started_at);
      if (record.type === "session_meta" || record.type === "turn_context") {
        const root = string(payload.cwd);
        if (root && isAbsolute(root)) {
          cwd = root;
        }
      } else if (record.type === "response_item") {
        if (kind === "message" && (payload.role === "user" || payload.role === "assistant")) {
          readMessage(payload.role, payload.content, payload.phase, turnId, time, 0);
        } else if (kind === "custom_tool_call" || kind === "function_call" || kind === "local_shell_call") {
          const name = string(payload.name) ?? "local_shell_call";
          const turn = forContent(turnId, time);
          const args = typeof payload.arguments === "string" ? json(payload.arguments) : object(payload.arguments);
          const command = commandTools.has(name) && commandText(args.cmd ?? args.command ?? object(payload.action).command);
          turn.toolSummary ??= command ? firstSentence(command) : "Tool call · " + name;
          if (commandTools.has(name)) {
            turn.commandCalls.add(string(payload.call_id) ?? string(payload.id) ?? String(turn.commandCalls.size));
          }
          if (name === "apply_patch") {
            addPatchPaths(payload, cwd, turn.paths);
          }
        }
      } else if (record.type === "event_msg") {
        if (kind === "user_message" || kind === "agent_message") {
          readMessage(kind === "user_message" ? "user" : "assistant", payload.message, payload.phase, turnId, time, 1);
        } else if (kind === "task_started") {
          const known = turnId ? byTurnId.get(turnId) : undefined;
          const provisional = active && !active.started && active.status === "running" &&
            (!active.turnId || active.turnId === turnId) ? active : undefined;
          const turn = touch(known ?? provisional ?? newTurn(turnId), time);
          if (turnId && !turn.turnId) {
            turn.turnId = turnId;
            byTurnId.set(turnId, turn);
          }
          if (!turn.started) {
            turn.started = true;
            active = turn;
          }
        } else if (kind === "task_complete" || kind === "turn_aborted") {
          const turn = forContent(turnId, time);
          turn.status = kind === "task_complete" ? "done" : "aborted";
          const reply = string(payload.last_agent_message);
          if (reply) {
            turn.completedReply = reply.trim();
            turn.assistantOpening ??= firstSentence(reply);
          }
        } else if (kind === "patch_apply_end" && payload.success !== false) {
          addRecordedChanges(payload.changes, cwd, forContent(turnId, time).paths);
        } else if (kind === "exec_command_end") {
          const turn = forContent(turnId, time);
          turn.recordedCommands.add(string(payload.call_id) ?? String(turn.recordedCommands.size));
          turn.toolSummary ??= firstSentence(commandText(payload.command) ?? "Shell command");
        } else if (kind === "item_completed") {
          const item = object(payload.item);
          if (item.type === "UserMessage" || item.type === "AgentMessage") {
            readMessage(item.type === "UserMessage" ? "user" : "assistant", item.content, item.phase, turnId, time, 2);
          } else if (["fileChange", "file_change", "FileChange"].includes(String(item.type)) && item.status !== "failed") {
            addRecordedChanges(item.changes, cwd, forContent(turnId, time).paths);
          } else if (item.type === "CommandExecution" || item.type === "commandExecution") {
            const turn = forContent(turnId, time);
            turn.recordedCommands.add(string(item.id) ?? String(turn.recordedCommands.size));
            const command = commandText(item.command);
            if (command && (!turn.toolSummary || turn.toolSummary.startsWith("Tool call · "))) {
              turn.toolSummary = firstSentence(command);
            }
          }
        }
      }
    }
  } finally {
    lines.close();
    source.destroy();
    decompressor?.destroy();
  }

  const phases: Phase[] = turns.map(turn => ({
    id: turn.id, startedAt: turn.startedAt, updatedAt: turn.updatedAt,
    status: turn.status !== "running" ? turn.status
      : !turn.started && turn.reply ? "done" : turn === active ? "running" : "aborted",
    instruction: turn.instruction, assistantOpening: turn.assistantOpening,
    reply: turn.completedReply ?? turn.reply, toolSummary: turn.toolSummary,
    files: [...turn.paths].sort(),
    commandCount: Math.max(turn.recordedCommands.size, turn.commandCalls.size),
  }));
  return {
    phases,
    firstPrompt,
    summary: phases.findLast(phase => phase.reply)?.reply,
    files: [...new Set(phases.flatMap(phase => phase.files))].sort(),
    messageCount: (counts.user.find(Boolean) ?? 0) + (counts.assistant.find(Boolean) ?? 0),
  };
}

function agyUserInstruction(value: string): string | undefined {
  const req = /<USER_REQUEST>\s*([\s\S]*?)\s*<\/USER_REQUEST>/i.exec(value);
  const raw = req ? req[1] : value
    .replace(/<CONTEXT_SUMMARY>[\s\S]*?<\/CONTEXT_SUMMARY>/gi, "")
    .replace(/<ADDITIONAL_METADATA>[\s\S]*?<\/ADDITIONAL_METADATA>/gi, "")
    .replace(/<USER_SETTINGS_CHANGE>[\s\S]*?<\/USER_SETTINGS_CHANGE>/gi, "");
  return string(raw.trim());
}

const agyFileTools = new Set(["write_file", "edit_file", "multi_replace_file_content", "replace_file_content"]);

function agyArgString(value: unknown): string | undefined {
  const raw = string(value);
  if (!raw) return undefined;
  const trimmed = raw.trim();
  if (trimmed.length >= 2 && trimmed.startsWith('"') && trimmed.endsWith('"')) {
    try {
      const parsed = JSON.parse(trimmed);
      if (typeof parsed === "string") return string(parsed);
    } catch {
      // Fall back to raw text.
    }
  }
  return trimmed;
}

export async function readAgyTranscript(file: string, initialCwd: string): Promise<Telemetry> {
  const turns: Turn[] = [];
  let active: Turn | undefined;
  let firstPrompt: string | undefined;
  let latestModel: string | undefined;
  let userCount = 0;
  let assistantCount = 0;

  function startTurn(time: number): Turn {
    if (active && active.status === "running") {
      active.status = active.reply ? "done" : "aborted";
    }
    const turn: Turn = {
      id: "phase:" + (turns.length + 1),
      started: true,
      startedAt: Number.isFinite(time) ? time : 0,
      updatedAt: Number.isFinite(time) ? time : 0,
      status: "running",
      paths: new Set(),
      recordedCommands: new Set(),
      commandCalls: new Set(),
    };
    turns.push(turn);
    active = turn;
    return turn;
  }

  function touchTurn(time: number): Turn {
    const turn = active ?? startTurn(time);
    if (Number.isFinite(time)) {
      turn.startedAt = turn.startedAt ? Math.min(turn.startedAt, time) : time;
      turn.updatedAt = Math.max(turn.updatedAt, time);
    }
    return turn;
  }

  const source = createReadStream(file);
  const lines = createInterface({ input: source, crlfDelay: Infinity });
  try {
    for await (const line of lines) {
      if (!line.trim()) continue;
      const record = json(line);
      const type = String(record.type ?? "").toUpperCase();
      const status = String(record.status ?? "").toUpperCase();
      const time = timestamp(record.created_at ?? record.updated_at ?? record.timestamp);

      if (type === "USER_INPUT") {
        userCount++;
        const turn = startTurn(time);
        const text = string(record.content);
        const cleaned = text ? agyUserInstruction(text) : undefined;
        if (cleaned) {
          firstPrompt ??= cleaned;
          turn.instruction ??= messageExcerpt(cleaned);
        }
      } else if (type === "PLANNER_RESPONSE") {
        const turn = touchTurn(time);
        const model = string(record.model);
        if (model) latestModel = model;
        const calls = Array.isArray(record.tool_calls) ? record.tool_calls : [];
        for (const rawCall of calls) {
          const call = object(rawCall);
          const name = string(call.name) ?? "tool";
          const args = typeof call.args === "string" ? json(call.args)
            : typeof call.arguments === "string" ? json(call.arguments)
              : object(call.args ?? call.arguments);
          const cmd = commandTools.has(name) && agyArgString(commandText(args.CommandLine ?? args.cmd ?? args.command));
          turn.toolSummary ??= cmd ? firstSentence(cmd) : "Tool call · " + name;
          if (commandTools.has(name)) {
            turn.commandCalls.add(string(call.id) ?? String(turn.commandCalls.size));
          }
          if (agyFileTools.has(name)) {
            const p = agyArgString(args.Path ?? args.TargetFile ?? args.path);
            if (p) turn.paths.add(resolve(initialCwd, p));
          }
        }
        const reply = string(record.content) ?? string(record.response);
        if (reply) {
          assistantCount++;
          turn.assistantOpening ??= firstSentence(reply);
          turn.reply = reply.trim();
        }
        if (status === "RUNNING") {
          turn.status = "running";
        } else if (status === "ERROR") {
          turn.status = "aborted";
        } else if (reply && !calls.length) {
          turn.status = "done";
          turn.completedReply = reply.trim();
        }
      } else if (type === "GENERIC" || type === "ERROR_MESSAGE") {
        if (active) touchTurn(time);
      }
    }
  } finally {
    lines.close();
    source.destroy();
  }

  const phases: Phase[] = turns.map(turn => ({
    id: turn.id,
    startedAt: turn.startedAt,
    updatedAt: turn.updatedAt,
    status: turn.status !== "running" ? turn.status : turn.reply ? "done" : turn === active ? "running" : "aborted",
    instruction: turn.instruction,
    assistantOpening: turn.assistantOpening,
    reply: turn.completedReply ?? turn.reply,
    toolSummary: turn.toolSummary,
    files: [...turn.paths].sort(),
    commandCount: Math.max(turn.recordedCommands.size, turn.commandCalls.size),
  }));
  return {
    phases,
    firstPrompt,
    summary: phases.findLast(phase => phase.reply)?.reply,
    files: [...new Set(phases.flatMap(phase => phase.files))].sort(),
    messageCount: userCount + assistantCount,
    ...(latestModel ? { model: latestModel } : {}),
  };
}
