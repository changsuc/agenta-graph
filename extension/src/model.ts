import type { TodoItem } from "./todo";
import type { Workflow } from "./workflow";

const { decodeHTMLStrict } = require("./entities/decode.js") as typeof import("entities/decode");

export const mainThread = "agy-main";

export const ledgerKinds = ["spawn", "turn_sent", "turn_done", "audit", "merge", "park", "abandon", "in_progress", "done", "reset"] as const;
export type LedgerKind = typeof ledgerKinds[number];
export const dispositionEvents = {
  in_progress: { event: "in_progress", status: "in_progress" },
  merge: { event: "merge", status: "merged" },
  rework: { event: "audit", status: "rework" },
  park: { event: "park", status: "parked" },
  abandon: { event: "abandon", status: "abandoned" },
  reset: { event: "reset", status: "clear" },
} as const;
export type Disposition = keyof typeof dispositionEvents;

export function isDisposition(value: unknown): value is Disposition {
  return typeof value === "string" && Object.hasOwn(dispositionEvents, value);
}
export type Status = "idle" | PhaseStatus;
export type PhaseStatus = "running" | "done" | "aborted";
export const sessionAgents = ["codex", "agy"] as const;
export type SessionAgent = typeof sessionAgents[number];
export const outcomes = ["in_progress", "merged", "rework", "parked", "abandoned"] as const;
export type Outcome = typeof outcomes[number];
export type MilestoneKind = "audit" | "merge" | "abandon";

export interface LedgerEvent {
  ts: string | number;
  event: LedgerKind;
  project?: string | null;
  thread_id: string;
  agent?: string | null;
  model?: string | null;
  parent_id?: string | null;
  branch?: string | null;
  title?: string | null;
  status?: string | null;
  summary?: string | null;
  rollout_path?: string | null;
  git_branch?: string | null;
  git_head?: string | null;
}

export interface Phase {
  id: string;
  startedAt: number;
  updatedAt: number;
  status: PhaseStatus;
  instruction?: string;
  assistantOpening?: string;
  reply?: string;
  toolSummary?: string;
  files: string[];
  commandCount: number;
}

export interface Milestone {
  id: string;
  kind: MilestoneKind;
  time: number;
  result: "pass" | "merged" | "rework" | "abandoned";
  summary?: string;
}

export interface Session {
  id: string;
  agent?: SessionAgent;
  model?: string;
  parentId?: string;
  title: string;
  branch?: string;
  gitBranch?: string;
  gitHead?: string;
  rolloutPath?: string;
  codexThread?: boolean;
  codexSource?: string;
  status: Status;
  outcome?: Outcome;
  summary?: string;
  firstPrompt?: string;
  archived?: boolean;
  archivedAt?: number;
  messageCount: number;
  files: string[];
  startedAt: number;
  updatedAt: number;
  phases: Phase[];
  milestones: Milestone[];
}

export interface ActiveTiming {
  activeMs: number;
  runningSince?: number;
}

function elapsedBetween(startedAt: number, updatedAt: number): number {
  return Number.isFinite(startedAt) && Number.isFinite(updatedAt) ? Math.max(0, updatedAt - startedAt) : 0;
}

export function phaseTiming(phase: Phase): ActiveTiming {
  if (phase.status === "running") {
    // Rollouts without a usable timestamp leave startedAt at zero.
    return { activeMs: 0, runningSince: Number.isFinite(phase.startedAt) && phase.startedAt !== 0 ? phase.startedAt : undefined };
  }
  return { activeMs: elapsedBetween(phase.startedAt, phase.updatedAt) };
}

export function phaseTotals(phases: readonly Phase[]): ActiveTiming & { abortedMs: number } {
  let activeMs = 0;
  let abortedMs = 0;
  let runningSince: number | undefined;
  for (const phase of phases) {
    const timing = phaseTiming(phase);
    activeMs += timing.activeMs;
    if (phase.status === "aborted") abortedMs += timing.activeMs;
    if (timing.runningSince !== undefined) {
      runningSince = Math.min(runningSince ?? Infinity, timing.runningSince);
    }
  }
  return { activeMs, abortedMs, runningSince };
}

export function sessionTiming(session: Pick<Session, "startedAt" | "updatedAt" | "phases">) {
  return { ...phaseTotals(session.phases), spanMs: elapsedBetween(session.startedAt, session.updatedAt) };
}

export interface Project {
  root: string;
  label: string;
  writable: boolean;
  sessions: Session[];
  workflow?: Workflow;
  todos?: TodoItem[];
}

export interface GraphData {
  projects: Project[];
  warnings: string[];
}

export function displayTitle(value: string): string {
  return decodeHTMLStrict(value)
    .replace(/([A-Za-z]:\\[^\s]+)|\\+(?:r\\+n|[rn]|\r?\n)/g, (_, windowsPath?: string) => windowsPath ?? " ")
    .replace(/\\([\s\\'"&#<>])/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

export function firstSentence(value: string): string {
  const [line = "", next = ""] = value
    .replace(/\r\n?/g, "\n")
    .replace(/\\[ \t]*$/gm, "")
    .replace(/\\([\u0021-\u002f\u003a-\u0040\u005b-\u0060\u007b-\u007e])/g, "$1")
    .split("\n").map(part => part.trim()).filter(Boolean);
  const marker = line.match(/^(?:(?:\d+|[一二三四五六七八九十百]+)[.)](?=\s|$)|(?:\d+|[一二三四五六七八九十百]+)[、．）]|[-+*](?=\s|$))/u)?.[0];
  const text = marker ? line.slice(marker.length).trim() || next : line;
  const first = text.split(/(?<=[。！？])|(?<=[.!?])\s+/u)[0];
  return first ? truncateText((marker ? marker + " " : "") + first.replace(/\s+/g, " "), 155) : "";
}

export function truncateText(value: string, limit: number): string {
  if (value.length <= limit) {
    return value;
  }
  const characters = Array.from(value);
  return characters.length <= limit ? value : characters.slice(0, limit - 1).join("").trimEnd() + "…";
}

export function timestamp(value: unknown): number {
  if (typeof value === "string" && value.trim() && !Number.isFinite(Number(value))) {
    return Date.parse(value);
  }
  if ((typeof value !== "number" && typeof value !== "string") || !String(value).trim()) {
    return NaN;
  }
  const epoch = Number(value);
  return Math.abs(epoch) < 100_000_000_000 ? epoch * 1000 : epoch;
}
