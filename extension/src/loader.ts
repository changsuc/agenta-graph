import { execFile } from "node:child_process";
import { mkdir, open, readFile, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { promisify } from "node:util";
import { Disposition, GraphData, LedgerEvent, LedgerKind, Milestone, Outcome, Phase, Project, Session, SessionAgent, displayTitle, dispositionEvents, ledgerKinds, mainThread, timestamp, truncateText } from "./model";
import { json, readAgyTranscript, readRollout, string, summarize, Telemetry, userInstruction } from "./telemetry";
import { readTodos } from "./todo";
import { bindWorkflow, enrichCommanders, inferWorkflow, readWorkflow } from "./workflow";

interface StateThread {
  id: string;
  source: string;
  cwd: string | null;
  title: string | null;
  first_user_message: string | null;
  archived: number | boolean | null;
  archived_at: number | string | null;
  rollout_path: string | null;
  created_at: number | null;
  created_at_ms: number | null;
  updated_at: number | null;
  updated_at_ms: number | null;
  parent_thread_id: string | null;
  git_branch: string | null;
  git_sha: string | null;
  project_id: string | null;
  agent_nickname: string | null;
}

interface StateProject {
  id: string;
  path: string;
  name: string | null;
}

interface Catalog {
  threads: StateThread[];
  projects: StateProject[];
  threadNames: Record<string, string>;
  warnings: string[];
}

interface LoadOptions {
  workspaceRoots: readonly string[];
  allProjects?: boolean;
}

interface Group {
  project: Project;
  events: Map<string, LedgerEvent[]>;
  ids: Set<string>;
  agyMeta: Map<string, { title?: string; model?: string }>;
}

const exec = promisify(execFile);

function contains(root: string, path: string): boolean {
  const remainder = relative(root, path);
  return remainder !== ".." && !remainder.startsWith(".." + sep) && !isAbsolute(remainder);
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function missing(error: unknown): boolean {
  return (error as NodeJS.ErrnoException).code === "ENOENT";
}

export function ledgerPath(root: string): string {
  return join(root, ".agy-codex", "graph.jsonl");
}

async function readLedger(root: string, warnings: string[]): Promise<Map<string, LedgerEvent[]>> {
  const events = new Map<string, LedgerEvent[]>();
  try {
    const lines = (await readFile(ledgerPath(root), "utf8")).split(/\r?\n/);
    let invalid = 0;
    for (const line of lines) {
      if (!line.trim()) {
        continue;
      }
      const record = json(line);
      const id = string(record.thread_id);
      if (!id || !ledgerKinds.includes(record.event as LedgerKind) || !Number.isFinite(timestamp(record.ts))) {
        invalid++;
        continue;
      }
      const threadEvents = events.get(id) ?? [];
      threadEvents.push(record as unknown as LedgerEvent);
      events.set(id, threadEvents);
    }
    if (invalid) {
      warnings.push(ledgerPath(root) + ": skipped " + invalid + " invalid line(s)");
    }
    for (const threadEvents of events.values()) {
      threadEvents.sort((a, b) => timestamp(a.ts) - timestamp(b.ts));
    }
  } catch (error) {
    if (!missing(error)) {
      warnings.push(ledgerPath(root) + ": " + errorMessage(error));
    }
  }
  return events;
}

function ledgerOutcome(events: readonly LedgerEvent[]): Outcome | undefined {
  for (let index = events.length - 1; index >= 0; index--) {
    const { event, status } = events[index];
    switch (event) {
      case "in_progress": return "in_progress";
      case "merge": return "merged";
      case "park": return "parked";
      case "abandon": return "abandoned";
      case "audit":
        if (status === "rework") return "rework";
        break;
      case "reset":
      case "done":
        return undefined;
    }
  }
  return undefined;
}

function isAgyEvent(event: LedgerEvent): boolean {
  return event.agent === "agy"
    || (typeof event.rollout_path === "string" && /transcript\.jsonl$/i.test(event.rollout_path));
}

function buildSession(
  id: string,
  events: LedgerEvent[],
  row: StateThread | undefined,
  threadName: string | undefined,
  agyInfo: { title?: string; model?: string } | undefined,
  agyBrainRoot: string,
): Session {
  const fallback = truncateText(displayTitle(row?.title ?? ""), 90);
  const archivedAt = timestamp(row?.archived_at);
  const isAgy = !row && (Boolean(agyInfo) || events.some(isAgyEvent));
  const agent: SessionAgent | undefined = isAgy ? "agy" : undefined;
  const session: Session = {
    id,
    ...(agent ? { agent } : {}),
    ...(agyInfo?.model ? { model: agyInfo.model } : {}),
    parentId: string(row?.parent_thread_id),
    title: id === mainThread
      ? mainThread
      : displayTitle(threadName ?? "") || fallback || displayTitle(agyInfo?.title ?? "") || string(row?.agent_nickname) || id,
    gitBranch: string(row?.git_branch),
    gitHead: string(row?.git_sha),
    rolloutPath: string(row?.rollout_path) ?? (isAgy ? join(agyBrainRoot, id, ".system_generated", "logs", "transcript.jsonl") : undefined),
    archived: row?.archived == null ? undefined : row.archived === true || row.archived === 1,
    archivedAt: Number.isFinite(archivedAt) ? archivedAt : undefined,
    status: "idle",
    messageCount: 0,
    files: [],
    startedAt: 0,
    updatedAt: 0,
    phases: [],
    milestones: [],
  };
  for (const event of events) {
    const title = string(event.title);
    if (title) {
      session.title = displayTitle(title) || session.title;
    }
    if (event.agent === "agy") {
      session.agent = "agy";
    }
    const eventModel = string(event.model);
    if (eventModel) {
      session.model = eventModel;
    }
    session.branch = string(event.branch) ?? session.branch;
    session.parentId = string(event.parent_id) ?? session.parentId;
    session.gitBranch = string(event.git_branch) ?? session.gitBranch;
    session.gitHead = string(event.git_head) ?? session.gitHead;
    session.rolloutPath = string(event.rollout_path) ?? session.rolloutPath;
  }
  return session;
}

function ledgerPhases(events: LedgerEvent[]): Phase[] {
  const phases: Phase[] = [];
  let pending: Phase | undefined;
  for (const event of events) {
    if (event.event !== "turn_sent" && event.event !== "turn_done") {
      continue;
    }
    const time = timestamp(event.ts);
    const summary = string(event.summary);
    if (event.event === "turn_sent" || !pending) {
      if (pending) {
        pending.status = "aborted";
      }
      pending = {
        id: "ledger-phase:" + (phases.length + 1), startedAt: time, updatedAt: time,
        files: [], commandCount: 0, status: "running",
      };
      phases.push(pending);
    }
    if (event.event === "turn_sent") {
      pending.instruction = summary && summarize(summary);
    } else {
      pending.status = event.status === "aborted" ? "aborted" : "done";
      pending.updatedAt = time;
      pending.reply = summary && summarize(summary);
      pending = undefined;
    }
  }
  return phases;
}

function completeSession(session: Session, events: LedgerEvent[], row?: StateThread, telemetry?: Telemetry): void {
  session.codexThread = session.id !== mainThread && session.agent !== "agy" && Boolean(row || telemetry);
  if (row?.source) {
    session.codexSource = row.source;
  }
  session.status = telemetry?.phases.at(-1)?.status ?? "idle";
  session.outcome = ledgerOutcome(events);
  session.phases = telemetry?.phases.length ? telemetry.phases : ledgerPhases(events);
  session.milestones = events.flatMap((event, index): Milestone[] => {
    if (event.event !== "audit" && event.event !== "merge" && event.event !== "abandon") {
      return [];
    }
    const summary = string(event.summary);
    return [{
      id: "milestone:" + event.event + ":" + timestamp(event.ts) + ":" + index,
      kind: event.event, time: timestamp(event.ts),
      result: event.event === "merge" ? "merged" : event.event === "abandon" ? "abandoned" : event.status === "rework" ? "rework" : "pass",
      summary: summary && summarize(summary),
    }];
  });
  if (telemetry) {
    session.files = telemetry.files;
    session.messageCount = telemetry.messageCount;
    if (telemetry.model) {
      session.model = telemetry.model;
    }
  }
  session.firstPrompt = telemetry?.firstPrompt ?? userInstruction(row?.first_user_message ?? "");
  const latestSummary = string(events.findLast(event => string(event.summary))?.summary);
  const reply = telemetry?.summary ?? session.phases.findLast(phase => phase.reply)?.reply;
  session.summary = reply ? summarize(reply) : latestSummary && summarize(latestSummary);
  const createdAt = timestamp(row?.created_at_ms ?? row?.created_at);
  const updatedAt = timestamp(row?.updated_at_ms ?? row?.updated_at);
  const starts = [createdAt, ...session.phases.map(phase => phase.startedAt), ...events.map(event => timestamp(event.ts))]
    .filter(time => Number.isFinite(time) && time !== 0);
  session.startedAt = starts.length ? Math.min(...starts) : Number.isFinite(updatedAt) ? updatedAt : 0;
  session.updatedAt = Math.max(
    session.startedAt, Number.isFinite(updatedAt) ? updatedAt : 0,
    ...session.phases.map(phase => phase.updatedAt), ...events.map(event => timestamp(event.ts)),
  );
}

export class GraphLoader {
  private readonly rollouts = new Map<string, { stamp: string; data: Promise<Telemetry> }>();

  constructor(
    private readonly script: string,
    private readonly codexHome = process.env.CODEX_HOME || join(homedir(), ".codex"),
    private readonly environment = process.env,
    private readonly agyBrainRoot = join(homedir(), ".gemini", "antigravity-cli", "brain"),
  ) {}

  private async catalog(warnings: string[]): Promise<Catalog> {
    try {
      const { stdout } = await exec("python3", [this.script, "--codex-home", this.codexHome], {
        env: this.environment, encoding: "utf8", timeout: 30_000, maxBuffer: 32 * 1024 * 1024, windowsHide: true,
      });
      const data = JSON.parse(stdout) as Catalog;
      warnings.push(...data.warnings);
      return data;
    } catch (error) {
      const reason = (error as NodeJS.ErrnoException).code;
      warnings.push(reason === "ENOENT"
        ? "Python 3 was not found on the VS Code extension host PATH"
        : "Could not read Codex SQLite metadata (" + (reason ?? "invalid script output") + ")");
      return { threads: [], projects: [], threadNames: {}, warnings: [] };
    }
  }

  private async rollout(session: Session, cwd: string, warnings: string[]): Promise<Telemetry | undefined> {
    const file = session.rolloutPath;
    if (!file) {
      return undefined;
    }
    const path = resolve(cwd, file);
    let entry: { stamp: string; data: Promise<Telemetry> } | undefined;
    try {
      const info = await stat(path);
      if (!info.isFile()) {
        return undefined;
      }
      const key = path + "\0" + cwd + "\0" + (session.agent ?? "codex");
      const stamp = [info.ino, info.size, info.mtimeMs, info.ctimeMs].join(":");
      entry = this.rollouts.get(key);
      if (entry?.stamp !== stamp) {
        const reader = session.agent === "agy" || /transcript\.jsonl$/i.test(path) ? readAgyTranscript : readRollout;
        entry = { stamp, data: reader(path, cwd) };
        this.rollouts.set(key, entry);
      }
      try {
        return await entry.data;
      } catch (error) {
        if (this.rollouts.get(key) === entry) {
          this.rollouts.delete(key);
        }
        throw error;
      }
    } catch (error) {
      if (!missing(error)) {
        warnings.push(basename(path) + ": " + errorMessage(error));
      }
      return undefined;
    }
  }

  async load(options: LoadOptions): Promise<GraphData> {
    const warnings: string[] = [];
    const catalog = await this.catalog(warnings);
    const workspace = [...new Set(options.workspaceRoots.map(root => resolve(root)))]
      .sort((a, b) => b.length - a.length);
    const named = catalog.projects.filter(project => project.path && isAbsolute(project.path));
    const roots = [...new Set([...workspace, ...named.map(project => resolve(project.path))])]
      .sort((a, b) => b.length - a.length);
    const rows = new Map(catalog.threads.map(row => [row.id, row]));
    const threadNames = new Map(Object.entries(catalog.threadNames));
    const inferredRoot = new Map<string, string>();
    const lineages = new Map<string, Set<string>>();
    for (const row of rows.values()) {
      let ancestor = row;
      const visited = new Set([row.id]);
      while (ancestor.parent_thread_id && !visited.has(ancestor.parent_thread_id)) {
        const next = rows.get(ancestor.parent_thread_id);
        if (!next) {
          break;
        }
        visited.add(next.id);
        ancestor = next;
      }
      lineages.set(row.id, visited);
      const cwd = string(ancestor.cwd) ?? string(row.cwd);
      const projectRoot = named.find(project => project.id === ancestor.project_id)?.path;
      const root = cwd && isAbsolute(cwd)
        ? workspace.find(path => contains(path, cwd))
          ?? roots.find(path => contains(path, cwd)) ?? projectRoot ?? cwd
        : projectRoot;
      if (root) {
        inferredRoot.set(row.id, resolve(root));
      }
    }
    const included = new Set(workspace);
    if (options.allProjects) {
      for (const root of [...inferredRoot.values(), ...named.map(project => resolve(project.path))]) {
        included.add(root);
      }
    }
    const groups = new Map<string, Group>();
    await Promise.all([...included].map(async root => {
      const [events, workflow, todos] = await Promise.all([readLedger(root, warnings), readWorkflow(root, warnings), readTodos(root, warnings)]);
      const rawProjectName = [...events.values()].flat().map(event => string(event.project)).find(Boolean);
      const projectName = rawProjectName && !rawProjectName.includes("/") && !rawProjectName.includes("\\") ? rawProjectName : undefined;
      const label = projectName ?? string(named.find(project => resolve(project.path) === root)?.name) ?? (basename(root) || root);
      const agyMeta = new Map<string, { title?: string; model?: string }>();
      const ids = new Set(events.keys());
      for (const node of workflow?.nodes ?? []) {
        if (!node.sessionId) continue;
        if (node.agent === "agy") {
          ids.add(node.sessionId);
          if (!agyMeta.has(node.sessionId)) {
            agyMeta.set(node.sessionId, { title: node.title, model: node.model });
          }
        } else if (rows.get(node.sessionId)?.source === "exec") {
          ids.add(node.sessionId);
        }
      }
      groups.set(root, { project: { root, label, writable: workspace.includes(root), sessions: [], workflow, todos }, events, ids, agyMeta });
    }));

    const explicitRoots = new Map<string, string>();
    for (const root of included) {
      const group = groups.get(root)!;
      for (const id of group.ids) {
        if (id !== mainThread && (!explicitRoots.has(id) || inferredRoot.get(id) === root)) {
          explicitRoots.set(id, root);
        }
      }
    }
    for (const row of rows.values()) {
      const ledgerRoot = [...lineages.get(row.id)!].map(id => explicitRoots.get(id)).find(Boolean);
      if (row.source === "exec" && !row.parent_thread_id && !ledgerRoot) {
        continue;
      }
      const root = ledgerRoot ?? inferredRoot.get(row.id);
      if (root) {
        groups.get(root)?.ids.add(row.id);
      }
    }

    const jobs: Array<{ group: Group; session: Session; events: LedgerEvent[]; row?: StateThread }> = [];
    for (const group of groups.values()) {
      if (!group.ids.size) {
        continue;
      }
      group.ids.add(mainThread);
      for (const id of group.ids) {
        const row = rows.get(id);
        const events = group.events.get(id) ?? [];
        const session = buildSession(id, events, row, threadNames.get(id), group.agyMeta.get(id), this.agyBrainRoot);
        group.project.sessions.push(session);
        jobs.push({ group, session, events, row });
      }
    }
    let cursor = 0;
    await Promise.all(Array.from({ length: Math.min(6, jobs.length) }, async () => {
      while (cursor < jobs.length) {
        const { group, session, events, row } = jobs[cursor++];
        const cwd = row?.cwd && isAbsolute(row.cwd) ? row.cwd : group.project.root;
        const telemetry = await this.rollout(session, cwd, warnings);
        completeSession(session, events, row, telemetry);
      }
    }));
    const projects = [...groups.values()].map(group => group.project)
      .filter(project => project.writable || project.sessions.length || project.workflow || project.todos?.length);
    for (const project of projects) {
      project.workflow = await enrichCommanders(
        bindWorkflow(project.workflow ?? inferWorkflow(project.sessions), project.sessions),
        this.agyBrainRoot,
      );
    }
    return { projects, warnings: [...new Set(warnings)].sort() };
  }
}

export async function appendDisposition(project: Project, session: Session, action: Disposition): Promise<void> {
  if (!project.writable || session.id === mainThread || !project.sessions.includes(session)) {
    throw new Error("Select a session from an open workspace folder");
  }
  const file = ledgerPath(project.root);
  const event: LedgerEvent = {
    ts: new Date().toISOString(),
    ...dispositionEvents[action],
    project: project.label,
    thread_id: session.id,
    parent_id: session.parentId ?? null,
    branch: session.branch ?? null,
    title: null,
    summary: null,
    rollout_path: session.rolloutPath ?? null,
    git_branch: session.gitBranch ?? null,
    git_head: session.gitHead ?? null,
  };
  await mkdir(dirname(file), { recursive: true });
  const handle = await open(file, "a+");
  try {
    const { size } = await handle.stat();
    const last = Buffer.alloc(1, 10);
    if (size) {
      await handle.read(last, 0, 1, size - 1);
    }
    await handle.appendFile((last[0] === 10 ? "" : "\n") + JSON.stringify(event) + "\n");
  } finally {
    await handle.close();
  }
}
