import { readFile, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, join, resolve } from "node:path";
import { ActiveTiming, displayTitle, firstSentence, mainThread, Outcome, outcomes, phaseTotals, Project, Session, SessionAgent, sessionAgents, timestamp } from "./model";

const nodeKinds = ["plan", "session", "merge", "milestone", "ops"] as const;
const edgeKinds = ["flow", "fork", "merge", "ref", "ops"] as const;
const commanderRoles = ["main", "sub"] as const;
const commanderStatuses = ["active", "retired"] as const;
const reviewVerdicts = ["pass", "caution", "rework", "override"] as const;

export type WorkflowOrder = "chronological" | "newest";
export type CommanderRole = typeof commanderRoles[number];
export type CommanderStatus = typeof commanderStatuses[number];
export type ReviewVerdict = typeof reviewVerdicts[number];
export type PhaseRange = readonly [start: number, end: number];
export type GraphFocus =
  | { mode: "session"; root: string; threadId: string; workflowNodeId?: string }
  | { mode: "workflow"; root: string; nodeId: string };

export interface WorkflowReview {
  id: string;
  verdict: ReviewVerdict;
  reviewer?: string;
  model?: string;
  sessionId?: string;
  summary: string;
  updatedAt?: number;
}

export interface WorkflowCommander {
  id: string;
  title: string;
  conversationId?: string;
  role: CommanderRole;
  status: CommanderStatus;
  parentId?: string;
  manages: string[];
  summary?: string;
  updatedAt?: number;
  turnCount?: number;
}

export interface WorkflowSpinoff {
  project: string;
  label: string;
  targetNodeId?: string;
  summary?: string;
}

export interface WorkflowOrigin {
  project: string;
  nodeId: string;
  label: string;
}

export interface WorkflowNode extends Partial<ActiveTiming> {
  id: string;
  kind: typeof nodeKinds[number];
  title: string;
  agent?: SessionAgent;
  model?: string;
  stage?: string;
  sessionId?: string;
  phases?: PhaseRange;
  summary?: string;
  status?: string;
  outcome?: Outcome;
  reviews?: WorkflowReview[];
  spinoffs?: WorkflowSpinoff[];
  archived?: boolean;
  phaseCount?: number;
  updatedAt?: number;
}

export interface WorkflowEdge {
  from: string;
  to: string;
  kind: typeof edgeKinds[number];
  label?: string;
}

export interface Workflow {
  source: "explicit" | "inferred";
  updatedAt?: number;
  origin?: WorkflowOrigin;
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
  commanders?: WorkflowCommander[];
}

export function findWorkflowNodeLine(source: string, nodeId: string): number | undefined {
  let depth = 0;
  let inNodes = false;
  let property: RegExpMatchArray | undefined;
  // Read strings as tokens so IDs inside summaries and nested objects are ignored.
  const tokens = source.matchAll(/("(?:\\.|[^"\\])*")(\s*:)?|[[\]{}]/g);
  for (const token of tokens) {
    const [text, quoted, colon] = token;
    if (colon) {
      property = token;
      continue;
    }
    if (text === "[" && depth === 1) inNodes = property !== undefined && JSON.parse(property[1]) === "nodes";
    if (text === "]" && depth === 2) inNodes = false;
    if (inNodes && depth === 3 && property && quoted && JSON.parse(property[1]) === "id" && JSON.parse(quoted).trim() === nodeId) {
      return source.slice(0, property.index).split(/\r\n|\r|\n/).length - 1;
    }
    if (text === "[" || text === "{") depth++;
    if (text === "]" || text === "}") depth--;
    property = undefined;
  }
  return undefined;
}

export function resolveGraphFocus(project: Project, threadId: string, mode: GraphFocus["mode"], preferredNodeId?: string): GraphFocus | undefined {
  if (!project.sessions.some(session => session.id === threadId)) return undefined;
  const matches = project.workflow?.nodes.filter(node => node.sessionId === threadId) ?? [];
  const preferred = matches.find(node => node.id === preferredNodeId);
  if (mode === "session") return { mode, root: project.root, threadId, workflowNodeId: preferred?.id };
  let target = preferred ?? matches[0];
  if (!preferred && matches.length > 1 && project.workflow) {
    target = layoutWorkflow(project.workflow).rows.find(node => node.sessionId === threadId) ?? target;
  }
  return target && { mode, root: project.root, nodeId: target.id };
}

export function isActiveWorkflowNode(node: WorkflowNode, hasOutgoing: boolean): boolean {
  if (node.status === "running" || node.outcome === "in_progress" || node.outcome === "rework") return true;
  return !hasOutgoing && node.kind !== "merge" && node.kind !== "plan" &&
    node.outcome !== "abandoned" && node.outcome !== "parked" && node.outcome !== "merged";
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function nonempty(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

function parsePhaseRange(value: unknown): PhaseRange | undefined {
  if (!Array.isArray(value) || (value.length !== 1 && value.length !== 2)) {
    return undefined;
  }
  const [start, end = start] = value;
  if (typeof start !== "number" || typeof end !== "number" ||
      !Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 1 || end < start) {
    return undefined;
  }
  return [start, end];
}

export async function readWorkflow(root: string, warnings: string[]): Promise<Workflow | undefined> {
  const file = join(root, ".agy-codex", "workflow.json");
  try {
    const data = record(JSON.parse(await readFile(file, "utf8")));
    if (data.version !== 1 || !Array.isArray(data.nodes) || !Array.isArray(data.edges)) {
      throw new Error("expected version 1 with nodes and edges arrays");
    }
    const ids = new Set<string>();
    const nodes = data.nodes.map((value): WorkflowNode => {
      const node = record(value);
      const id = nonempty(node.id);
      const title = nonempty(node.title);
      const kind = node.kind as WorkflowNode["kind"];
      if (!id || ids.has(id) || !title || !nodeKinds.includes(kind)) {
        throw new Error("invalid or duplicate node " + (id ?? "(missing id)"));
      }
      ids.add(id);
      const phases = parsePhaseRange(node.phases);
      if (node.phases !== undefined && !phases) {
        warnings.push(file + ": ignored invalid phases interval for " + id);
      }
      const outcome = outcomes.find(value => value === node.outcome);
      if (node.outcome !== undefined && !outcome) {
        warnings.push(file + ": ignored invalid outcome for " + id);
      }
      const agent = sessionAgents.find(value => value === node.agent);
      if (node.agent !== undefined && !agent) {
        warnings.push(file + ": ignored invalid agent for " + id);
      }
      const reviews: WorkflowReview[] = [];
      if (Array.isArray(node.reviews)) {
        for (let idx = 0; idx < node.reviews.length; idx++) {
          const item = record(node.reviews[idx]);
          const verdict = reviewVerdicts.find(v => v === item.verdict);
          const summary = nonempty(item.summary);
          if (!verdict || !summary) {
            warnings.push(file + ": ignored invalid review entry on " + id);
            continue;
          }
          const updatedAt = timestamp(item.updated_at ?? item.updatedAt);
          reviews.push({
            id: nonempty(item.id) ?? ("rev-" + (idx + 1)),
            verdict,
            reviewer: nonempty(item.reviewer),
            model: nonempty(item.model),
            sessionId: nonempty(item.session_id ?? item.sessionId),
            summary,
            ...(Number.isFinite(updatedAt) ? { updatedAt } : {}),
          });
        }
      }
      const spinoffs: WorkflowSpinoff[] = [];
      if (Array.isArray(node.spinoffs)) {
        for (const rawSpinoff of node.spinoffs) {
          const item = record(rawSpinoff);
          const rawProject = nonempty(item.project);
          if (!rawProject) {
            warnings.push(file + ": ignored invalid spinoff entry on " + id);
            continue;
          }
          const resolvedProject = resolve(root, rawProject);
          spinoffs.push({
            project: resolvedProject,
            label: nonempty(item.label) ?? basename(resolvedProject),
            targetNodeId: nonempty(item.target_node_id ?? item.targetNodeId),
            summary: nonempty(item.summary),
          });
        }
      }
      return {
        id, title: displayTitle(title) || id, kind, ...(agent ? { agent } : {}),
        ...(nonempty(node.model) ? { model: nonempty(node.model) } : {}),
        stage: nonempty(node.stage),
        sessionId: nonempty(node.session_id), phases, status: nonempty(node.status), outcome,
        ...(reviews.length ? { reviews } : {}),
        ...(spinoffs.length ? { spinoffs } : {}),
        summary: typeof node.summary === "string" && node.summary.trim() ? node.summary : undefined,
      };
    });
    const edges = data.edges.map((value): WorkflowEdge => {
      const edge = record(value);
      const from = nonempty(edge.from);
      const to = nonempty(edge.to);
      const kind = edge.kind as WorkflowEdge["kind"];
      if (!from || !to || !ids.has(from) || !ids.has(to) || !edgeKinds.includes(kind)) {
        throw new Error("invalid edge " + (from ?? "?") + " → " + (to ?? "?"));
      }
      return { from, to, kind, label: nonempty(edge.label) };
    });
    const commanders: WorkflowCommander[] = [];
    if (Array.isArray(data.commanders)) {
      const seenCmd = new Set<string>();
      for (const value of data.commanders) {
        const entry = record(value);
        const id = nonempty(entry.id);
        const title = nonempty(entry.title);
        if (!id || !title || seenCmd.has(id)) continue;
        seenCmd.add(id);
        const role = commanderRoles.includes(entry.role as CommanderRole) ? (entry.role as CommanderRole) : "main";
        const status = commanderStatuses.includes(entry.status as CommanderStatus) ? (entry.status as CommanderStatus) : "active";
        const manages = Array.isArray(entry.manages)
          ? [...new Set(entry.manages.filter((item): item is string => typeof item === "string" && item.trim().length > 0).map(item => item.trim()))]
          : [];
        commanders.push({
          id,
          title: displayTitle(title) || id,
          conversationId: nonempty(entry.conversation_id ?? entry.conversationId),
          role,
          status,
          parentId: nonempty(entry.parent_id ?? entry.parentId),
          manages,
          summary: typeof entry.summary === "string" && entry.summary.trim() ? entry.summary.trim() : undefined,
        });
      }
    }
    let origin: WorkflowOrigin | undefined;
    if (data.origin !== undefined) {
      const rawOrigin = record(data.origin);
      const rawProject = nonempty(rawOrigin.project);
      const nodeId = nonempty(rawOrigin.node_id ?? rawOrigin.nodeId);
      if (rawProject && nodeId) {
        const resolvedProject = resolve(root, rawProject);
        origin = {
          project: resolvedProject,
          nodeId,
          label: nonempty(rawOrigin.label) ?? basename(resolvedProject),
        };
      } else {
        warnings.push(file + ": ignored invalid origin metadata");
      }
    }
    const updatedAt = timestamp(data.updated_at);
    return {
      source: "explicit",
      ...(origin ? { origin } : {}),
      nodes,
      edges,
      ...(commanders.length ? { commanders } : {}),
      updatedAt: Number.isFinite(updatedAt) ? updatedAt : undefined,
    };
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      warnings.push(file + ": " + (error instanceof Error ? error.message : String(error)));
    }
    return undefined;
  }
}

export async function enrichCommanders(
  workflow: Workflow,
  agyBrainRoot = join(homedir(), ".gemini", "antigravity-cli", "brain"),
): Promise<Workflow> {
  if (!workflow.commanders?.length) {
    return workflow;
  }
  const enriched = await Promise.all(workflow.commanders.map(async commander => {
    if (!commander.conversationId) {
      return commander;
    }
    const transcript = join(agyBrainRoot, commander.conversationId, ".system_generated", "logs", "transcript.jsonl");
    try {
      const info = await stat(transcript);
      if (!info.isFile()) return commander;
      let turnCount: number | undefined;
      try {
        const text = await readFile(transcript, "utf8");
        const matches = text.match(/"type"\s*:\s*"user_input"|"role"\s*:\s*"user"/gi);
        turnCount = matches ? matches.length : undefined;
      } catch {
        // Ignore read errors; mtime still useful.
      }
      return { ...commander, updatedAt: info.mtimeMs, ...(turnCount ? { turnCount } : {}) };
    } catch {
      return commander;
    }
  }));
  return { ...workflow, commanders: enriched };
}

const stagePrefix = /^s(\d+)[.-]\d+\b/i;
const opsTitle = /\b(ops|debug|troubleshoot(?:ing)?|connectivity|smoke test|health check|probe)\b|排障|排查|故障|连通性|冒烟测试/i;

export function inferWorkflow(sessions: Session[]): Workflow {
  const nodes: WorkflowNode[] = [];
  const edges: WorkflowEdge[] = [];
  const byStage = new Map<number, WorkflowNode[]>();
  const chronological = sessions.filter(session => session.id !== mainThread)
    .sort((a, b) => (a.startedAt || a.updatedAt) - (b.startedAt || b.updatedAt) || a.id.localeCompare(b.id));
  const times = new Map<string, number>();
  for (const session of chronological) {
    const prefix = stagePrefix.exec(session.title) ?? stagePrefix.exec(session.branch ?? "");
    const stageNumber = prefix ? Number(prefix[1]) : undefined;
    const ops = stageNumber === undefined && session.phases.length <= 2 && opsTitle.test(session.title);
    const plan = stageNumber === undefined && !ops && nodes.length === 0 && /^(?:plan\b|design\b|规划|方案|设计)/i.test(session.title);
    const node: WorkflowNode = {
      id: "session:" + session.id, sessionId: session.id, title: session.title,
      kind: ops ? "ops" : plan ? "plan" : "session",
      stage: stageNumber === undefined ? ops ? "Ops" : plan ? "Plan" : undefined : "S" + stageNumber,
    };
    nodes.push(node);
    times.set(node.id, session.startedAt || session.updatedAt);
    if (stageNumber !== undefined) {
      const peers = byStage.get(stageNumber) ?? [];
      peers.push(node);
      byStage.set(stageNumber, peers);
    }
  }

  const groups = [...byStage].sort(([a], [b]) => a - b);
  const grouped = new Set(groups.flatMap(([, members]) => members.map(member => member.id)));
  const merged: Array<{ entry: WorkflowNode[]; exit: WorkflowNode; at: number }> = [];
  let groupAt = -Infinity;
  for (const [stage, members] of groups) {
    groupAt = Math.max(groupAt, times.get(members[0].id)!);
    const exit: WorkflowNode = {
      id: "merge-s" + stage, kind: "merge", title: "Merge S" + stage, stage: "Merge",
      summary: "Bring the S" + stage + " branches together.",
    };
    nodes.push(exit);
    for (const member of members) {
      edges.push({ from: member.id, to: exit.id, kind: "merge" });
    }
    merged.push({ entry: members, exit, at: groupAt });
  }
  const spine = nodes.filter(node => !grouped.has(node.id) && node.kind !== "ops" && node.kind !== "merge")
    .map(node => ({ entry: [node], exit: node, at: times.get(node.id)! }))
    .concat(merged).sort((a, b) => a.at - b.at);
  for (let index = 1; index < spine.length; index++) {
    const block = spine[index];
    for (const node of block.entry) {
      edges.push({ from: spine[index - 1].exit.id, to: node.id, kind: grouped.has(node.id) ? "fork" : "flow" });
    }
  }
  for (const node of nodes.filter(node => node.kind === "ops")) {
    const anchor = spine.findLast(block => block.at <= times.get(node.id)!) ?? spine[0];
    if (anchor) {
      const from = anchor.entry.findLast(member => times.get(member.id)! <= times.get(node.id)!) ?? anchor.entry[0];
      edges.push({ from: from.id, to: node.id, kind: "ops" });
    }
  }
  return { source: "inferred", nodes, edges };
}

function workflowSummary(reply: string): string {
  // The session summary may have collapsed the table and its header onto one line.
  const prose = reply.replace(/(?:\s*\|[^\r\n]*\|)?\s*\|\s*:?-{3,}:?\s*\|[\s\S]*$/, "")
    .replace(/^[ \t]*(?:#{1,6}[ \t]+|>[ \t]*)+/gm, "")
    .replace(/(\*{2,3}|_{2,3})(?=\S)(.+?)\1/g, "$2")
    .trimStart().replace(/^[*_]{2,3}[ \t]*/, "");
  return firstSentence(prose);
}

export function bindWorkflow(workflow: Workflow, sessions: Session[]): Workflow {
  const byId = new Map(sessions.map(session => [session.id, session]));
  return {
    ...workflow,
    nodes: workflow.nodes.map(node => {
      const session = node.sessionId ? byId.get(node.sessionId) : undefined;
      if (!session) {
        return node.sessionId ? { ...node, status: undefined } : node;
      }
      const phases = node.phases ? session.phases.slice(node.phases[0] - 1, node.phases[1]) : session.phases;
      const { activeMs, runningSince } = phaseTotals(phases);
      return {
        ...node, agent: node.agent ?? session.agent,
        model: session.model ?? node.model,
        summary: node.summary ?? (workflowSummary(session.summary ?? "") || (session.firstPrompt && firstSentence(session.firstPrompt))),
        status: session.status, outcome: session.outcome ?? node.outcome,
        archived: session.archived, phaseCount: session.phases.length, updatedAt: session.updatedAt,
        activeMs, runningSince,
      };
    }),
  };
}

const workflowRowHeight = 38;
const laneWidth = 20;
const gutter = 20;

interface WorkflowTrack {
  lane: number;
  wave?: number;
  shade?: number;
}

interface BranchStats {
  terminated: boolean;
  size: number;
}

function branchStatsFor(
  startId: string,
  nodeById: Map<string, WorkflowNode>,
  outgoing: Map<string, WorkflowEdge[]>,
  incoming: Map<string, WorkflowEdge[]>,
): BranchStats {
  const reachable = new Set<string>();
  const stack = [startId];
  while (stack.length) {
    const id = stack.pop()!;
    if (reachable.has(id)) continue;
    reachable.add(id);
    for (const edge of outgoing.get(id) ?? []) {
      if (!reachable.has(edge.to)) stack.push(edge.to);
    }
  }
  let externalMerge = false;
  let hasActiveWork = false;
  let leafCount = 0;
  let allLeavesClosed = true;
  for (const id of reachable) {
    const node = nodeById.get(id);
    if (!node) continue;
    if (id !== startId) {
      for (const edge of incoming.get(id) ?? []) {
        if (!reachable.has(edge.from)) {
          externalMerge = true;
          break;
        }
      }
    }
    if (node.status === "running" || node.outcome === "in_progress" || node.outcome === "rework") {
      hasActiveWork = true;
    }
    const next = (outgoing.get(id) ?? []).filter(edge => edge.to !== id);
    if (!next.length) {
      leafCount++;
      if (node.outcome !== "parked" && node.outcome !== "abandoned") {
        allLeavesClosed = false;
      }
    }
  }
  return {
    terminated: !externalMerge && !hasActiveWork && leafCount > 0 && allLeavesClosed,
    size: reachable.size,
  };
}

function structuralOrder(
  nodes: WorkflowNode[], outgoing: Map<string, WorkflowEdge[]>, incoming: Map<string, WorkflowEdge[]>,
): WorkflowNode[] {
  const nodeById = new Map(nodes.map(node => [node.id, node]));
  const declIndex = new Map(nodes.map((node, i) => [node.id, i]));
  const pending = new Set(nodes.map(node => node.id));
  const counts = new Map(nodes.map(node => [node.id, incoming.get(node.id)?.length ?? 0]));
  const statsCache = new Map<string, BranchStats>();
  const stats = (id: string) => {
    let cached = statsCache.get(id);
    if (!cached) {
      cached = branchStatsFor(id, nodeById, outgoing, incoming);
      statsCache.set(id, cached);
    }
    return cached;
  };
  const compareForkTargets = (a: WorkflowNode, b: WorkflowNode) => {
    const sa = stats(a.id);
    const sb = stats(b.id);
    if (sa.terminated !== sb.terminated) return Number(sb.terminated) - Number(sa.terminated);
    if (sa.terminated && sa.size !== sb.size) return sa.size - sb.size;
    return declIndex.get(a.id)! - declIndex.get(b.id)!;
  };

  // Only prioritize kind === "plan" among initial roots (in-degree 0); mid-branch plans follow their branch.
  const initialRoots = nodes
    .filter(node => counts.get(node.id) === 0)
    .sort((a, b) => Number(b.kind === "plan") - Number(a.kind === "plan") || declIndex.get(a.id)! - declIndex.get(b.id)!);
  const stack: WorkflowNode[] = initialRoots.slice().reverse();
  const ordered: WorkflowNode[] = [];

  while (pending.size) {
    let node: WorkflowNode | undefined;
    while (stack.length) {
      const candidate = stack.pop()!;
      if (pending.has(candidate.id) && counts.get(candidate.id) === 0) {
        node = candidate;
        break;
      }
    }
    if (!node) {
      // Fallback for any disconnected/hand-edited cycle: prefer ready nodes, else earliest pending.
      node = nodes.find(item => pending.has(item.id) && counts.get(item.id) === 0)
        ?? nodes.find(item => pending.has(item.id))!;
    }
    pending.delete(node.id);
    ordered.push(node);

    const unlocked: WorkflowNode[] = [];
    for (const edge of outgoing.get(node.id) ?? []) {
      if (pending.has(edge.to)) {
        const nextCount = counts.get(edge.to)! - 1;
        counts.set(edge.to, nextCount);
        if (nextCount === 0) {
          const target = nodeById.get(edge.to);
          if (target) unlocked.push(target);
        }
      }
    }
    if (unlocked.length > 1) {
      unlocked.sort(compareForkTargets);
    }
    for (let i = unlocked.length - 1; i >= 0; i--) {
      stack.push(unlocked[i]);
    }
  }
  return ordered;
}

function edgePath(fromX: number, fromY: number, trackX: number, toX: number, toY: number): string {
  if (fromX === trackX && trackX === toX) {
    return "M " + fromX + " " + fromY + " V " + toY;
  }
  const span = toY - fromY;
  const turn = Math.sign(span) * Math.min(workflowRowHeight / 2, Math.abs(span) / 2);
  const parts: Array<string | number> = ["M", fromX, fromY];
  if (fromX !== trackX) {
    parts.push("C", fromX, fromY + turn / 2, trackX, fromY + turn / 2, trackX, fromY + turn);
  }
  if (trackX !== toX) {
    parts.push("V", toY - turn, "C", trackX, toY - turn / 2, toX, toY - turn / 2, toX, toY);
  } else {
    parts.push("V", toY);
  }
  return parts.join(" ");
}

export function layoutWorkflow(workflow: Workflow, order: WorkflowOrder = "chronological") {
  const nodes = workflow.nodes.filter(node => node.kind !== "ops");
  const visible = new Set(nodes.map(node => node.id));
  const continuing = new Set(workflow.edges.filter(edge => edge.kind !== "ref" && edge.kind !== "ops").map(edge => edge.from));
  const outgoing = new Map<string, WorkflowEdge[]>();
  const incoming = new Map<string, WorkflowEdge[]>();
  const refs = new Map<string, Set<string>>();
  const opsParents = new Map<string, Set<string>>();
  const drawEdges: WorkflowEdge[] = [];
  const seenEdges = new Map<string, Set<string>>();
  for (const edge of workflow.edges) {
    if (edge.kind === "ops" && visible.has(edge.from)) {
      const parents = opsParents.get(edge.to) ?? new Set();
      parents.add(edge.from);
      opsParents.set(edge.to, parents);
    }
    if (!visible.has(edge.from) || !visible.has(edge.to) || edge.kind === "ops" || edge.from === edge.to) {
      continue;
    }
    if (edge.kind === "ref") {
      for (const [from, to] of [[edge.from, edge.to], [edge.to, edge.from]]) {
        const related = refs.get(from) ?? new Set();
        related.add(to);
        refs.set(from, related);
      }
      continue;
    }
    const targets = seenEdges.get(edge.from) ?? new Set();
    if (targets.has(edge.to)) {
      continue;
    }
    targets.add(edge.to);
    seenEdges.set(edge.from, targets);
    const followers = outgoing.get(edge.from) ?? [];
    const predecessors = incoming.get(edge.to) ?? [];
    followers.push(edge);
    predecessors.push(edge);
    outgoing.set(edge.from, followers);
    incoming.set(edge.to, predecessors);
    drawEdges.push(edge);
  }

  const ordered = structuralOrder(nodes, outgoing, incoming);
  const index = new Map(ordered.map((node, position) => [node.id, position]));
  const tracks = new Map<WorkflowEdge, WorkflowTrack>();
  const reservations = new Map<number, number>();
  const nodeTracks = new Map<string, WorkflowTrack>();
  const mainTrack: WorkflowTrack = { lane: 0 };
  const seenSessions = new Set<string>();
  const revisits = new Set<string>();
  let maxLane = 0;
  let nextWave = 0;
  for (const [position, node] of ordered.entries()) {
    if (node.sessionId) {
      if (seenSessions.has(node.sessionId)) revisits.add(node.id);
      else seenSessions.add(node.sessionId);
    }
    const arrivals = (incoming.get(node.id) ?? []).flatMap(edge => tracks.get(edge) ?? []);
    for (const { lane } of arrivals) {
      const remaining = reservations.get(lane)! - 1;
      if (remaining === 0) reservations.delete(lane);
      else reservations.set(lane, remaining);
    }

    const sortedArrivals = arrivals.slice().sort((a, b) => a.lane - b.lane);
    const inEdges = incoming.get(node.id) ?? [];
    const isRoot = sortedArrivals.length === 0;
    const isMultiMerge = node.kind === "merge"
      || sortedArrivals.length > 1
      || inEdges.some(edge => edge.kind === "merge");
    const desiredTrack = isRoot || isMultiMerge ? mainTrack : sortedArrivals[0];
    let nodeTrack = desiredTrack;
    if (reservations.has(nodeTrack.lane)) {
      let lane = nodeTrack.lane;
      while (reservations.has(lane)) lane++;
      nodeTrack = { ...nodeTrack, lane };
    }
    nodeTracks.set(node.id, nodeTrack);
    maxLane = Math.max(maxLane, nodeTrack.lane);
    const followers = (outgoing.get(node.id) ?? []).filter(edge => index.get(edge.to)! > position)
      .sort((a, b) => index.get(a.to)! - index.get(b.to)!);
    const wave = followers.length > 1 || followers.some(edge => edge.kind === "fork") ? nextWave++ : undefined;
    for (const [shade, edge] of followers.entries()) {
      let track = nodeTrack;
      if (wave !== undefined) {
        let lane = 1;
        while (reservations.has(lane)) lane++;
        track = { lane, wave, shade };
      }
      tracks.set(edge, track);
      reservations.set(track.lane, (reservations.get(track.lane) ?? 0) + 1);
      maxLane = Math.max(maxLane, track.lane);
    }
  }

  const opsByOwner = new Map<string, string[]>();
  const unattachedOps: string[] = [];
  const fallback = ordered.find(node => node.kind === "plan") ?? ordered.find(node => nodeTracks.get(node.id)?.lane === 0);
  for (const node of workflow.nodes) {
    if (node.kind !== "ops") continue;
    const parents = opsParents.get(node.id);
    const owners = parents?.size ? [...parents] : fallback ? [fallback.id] : [];
    if (!owners.length) unattachedOps.push(node.id);
    for (const owner of owners) {
      const ids = opsByOwner.get(owner) ?? [];
      ids.push(node.id);
      opsByOwner.set(owner, ids);
    }
  }

  const displayed = order === "newest" ? ordered.slice().reverse() : ordered;
  const leftGutter = gutter + (revisits.size ? 6 : 0);
  const x = (lane: number) => leftGutter + lane * laneWidth;
  const rows = displayed.map((node, row) => {
    const track = nodeTracks.get(node.id)!;
    return { ...node, ...track, x: x(track.lane), y: (row + .5) * workflowRowHeight, revisit: revisits.has(node.id),
      active: isActiveWorkflowNode(node, continuing.has(node.id)),
      opsIds: opsByOwner.get(node.id) ?? [], refIds: [...(refs.get(node.id) ?? [])] };
  });
  const positions = new Map(rows.map(row => [row.id, row]));
  const lines = drawEdges.map(edge => {
    const from = positions.get(edge.from)!;
    const to = positions.get(edge.to)!;
    const track = tracks.get(edge) ?? nodeTracks.get(edge.from)!;
    return { ...edge, ...track, path: edgePath(from.x, from.y, x(track.lane), to.x, to.y) };
  });
  const hasSpinoffs = rows.some(row => (row.spinoffs?.length ?? 0) > 0);
  const rightGutter = gutter + (hasSpinoffs ? 10 : 0);
  return { rows, lines, width: x(maxLane) + rightGutter, height: rows.length * workflowRowHeight, rowHeight: workflowRowHeight, unattachedOps };
}
