import { firstSentence, mainThread, Milestone, Outcome, phaseTiming, PhaseStatus, Project, Session, sessionTiming, Status } from "./model";

const laneWidth = 24;
const gutter = 28;
const heights = { session: 56, phase: 66, milestone: 46 };

type RowEntry = {
  id: string;
  threadId: string;
  time: number;
  primary?: string;
  conclusion?: string;
} & (
  | { kind: "session"; status: Status; outcome?: Outcome; expanded: boolean }
  | { kind: "phase"; status: PhaseStatus; phaseNumber: number }
  | { kind: "milestone"; result: Milestone["result"] }
);

type Row = RowEntry & {
  lane: number;
  x: number;
  y: number;
  height: number;
};

interface Edge {
  kind: "main" | "lane" | "spawn" | "merge";
  threadId: string;
  path: string;
  anchor?: { x: number; y: number };
}

function matches(project: Project, session: Session, terms: string[]): boolean {
  const search = [
    project.label, project.root, session.id, session.title, session.branch, session.gitBranch,
    session.gitHead, session.status, session.outcome, session.outcome?.replace("_", "-"), session.summary,
    ...session.phases.flatMap(phase => [phase.instruction, phase.reply, phase.toolSummary, phase.status]),
    ...session.milestones.flatMap(milestone => [milestone.kind, milestone.result, milestone.summary]),
  ].join(" ").toLowerCase();
  return terms.every(term => search.includes(term));
}

function line(x: number, top: number, bottom: number): string {
  return ["M", x, top, "V", bottom].join(" ");
}

function curve(x1: number, y1: number, x2: number, y2: number): string {
  const midpoint = (y1 + y2) / 2;
  return ["M", x1, y1, "C", x1, midpoint, x2, midpoint, x2, y2].join(" ");
}

export function sessionForView({ rolloutPath, ...session }: Session) {
  return { ...session, ...sessionTiming(session), phases: session.phases.map(phase => ({ ...phase, ...phaseTiming(phase) })) };
}

export function layoutProject(project: Project, query = "", expanded: ReadonlySet<string> = new Set(), showArchived = false) {
  const terms = query.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const allSessions = new Map(project.sessions.map(session => [session.id, session]));
  const eligible = project.sessions.filter(session => showArchived || !session.archived);
  const sessions = new Map(eligible.map(session => [session.id, session]));
  function parentOf(session: Session): Session | undefined {
    const seen = new Set([session.id]);
    let parentId = session.parentId;
    while (parentId && !seen.has(parentId)) {
      if (sessions.has(parentId)) {
        return sessions.get(parentId);
      }
      seen.add(parentId);
      parentId = allSessions.get(parentId)?.parentId;
    }
    return undefined;
  }
  const visible = new Set<string>();
  for (const session of eligible) {
    if (!terms.length || matches(project, session, terms)) {
      let ancestor: Session | undefined = session;
      while (ancestor && !visible.has(ancestor.id)) {
        visible.add(ancestor.id);
        ancestor = parentOf(ancestor);
      }
    }
  }
  if (!visible.size) {
    return undefined;
  }
  const main = sessions.get(mainThread);
  if (main) {
    visible.add(mainThread);
  }

  const ordered = [...visible].map(id => sessions.get(id)!)
    .sort((a, b) => b.updatedAt - a.updatedAt || a.id.localeCompare(b.id));
  const children = new Map<string, Session[]>();
  for (const session of ordered) {
    if (session.id === mainThread) {
      continue;
    }
    const parent = parentOf(session);
    const parentId = parent && visible.has(parent.id) ? parent.id : mainThread;
    const siblings = children.get(parentId) ?? [];
    siblings.push(session);
    children.set(parentId, siblings);
  }

  const rows: Row[] = [];
  const edges: Edge[] = [];
  const rendered = new Set<string>();
  const x = (lane: number) => gutter + laneWidth * lane;
  let height = 0;
  let maxLane = 0;
  function addRow(lane: number, entry: RowEntry): Row {
    const rowHeight = heights[entry.kind];
    const row = { ...entry, lane, x: x(lane), y: height + rowHeight / 2, height: rowHeight };
    rows.push(row);
    height += rowHeight;
    maxLane = Math.max(maxLane, lane);
    return row;
  }

  function renderSession(session: Session, lane: number, parentLane?: number): Row {
    rendered.add(session.id);
    const isExpanded = expanded.has(session.id) && session.phases.length + session.milestones.length > 0;
    const node = addRow(lane, {
      kind: "session", id: "session", threadId: session.id, status: session.status, outcome: session.outcome,
      time: session.updatedAt, expanded: isExpanded,
    });
    if (parentLane !== undefined) {
      const entry = node.y - 23;
      edges.push({ kind: "spawn", threadId: session.id, path: curve(x(parentLane), entry, node.x, node.y) });
      if (session.outcome === "merged") {
        const anchor = { x: x(0), y: node.y + 23 };
        edges.push({ kind: "merge", threadId: session.id, path: curve(node.x, node.y, anchor.x, anchor.y), anchor });
      }
    }

    let end = node.y;
    if (isExpanded) {
      const details: Array<{ at: number; entry: RowEntry }> = [
        ...session.phases.map((phase, index) => {
          const conclusion = phase.reply && firstSentence(phase.reply);
          const instruction = phase.instruction && firstSentence(phase.instruction);
          const primary = instruction || phase.assistantOpening || phase.toolSummary || conclusion || "No instruction recorded";
          return {
            at: phase.startedAt || phase.updatedAt,
            entry: {
              kind: "phase" as const, id: phase.id, threadId: session.id, status: phase.status,
              time: phase.updatedAt, phaseNumber: index + 1, primary,
              conclusion: conclusion !== primary ? conclusion : undefined,
            },
          };
        }),
        ...session.milestones.map(milestone => ({
          at: milestone.time,
          entry: {
            kind: "milestone" as const, id: milestone.id, threadId: session.id, result: milestone.result,
            time: milestone.time, primary: milestone.summary && firstSentence(milestone.summary),
          },
        })),
      ];
      details.sort((a, b) => a.at - b.at);
      for (const detail of details) {
        end = addRow(lane, detail.entry).y;
      }
    }

    for (const child of children.get(session.id) ?? []) {
      if (!rendered.has(child.id)) {
        const childNode = renderSession(child, lane + 1, lane);
        end = childNode.y - 23;
      }
    }
    if (lane > 0 && end > node.y) {
      edges.unshift({ kind: "lane", threadId: session.id, path: line(node.x, node.y, end) });
    }
    return node;
  }

  if (main) {
    renderSession(main, 0);
  }
  for (const session of ordered) {
    if (!rendered.has(session.id)) {
      renderSession(session, 1, 0);
    }
  }
  edges.unshift({ kind: "main", threadId: mainThread, path: line(x(0), rows[0].y, height) });
  return {
    root: project.root, label: project.label, writable: project.writable,
    rows, edges, height, width: x(maxLane) + gutter,
    latest: ordered[0]?.updatedAt ?? 0,
    sessions: eligible.map(sessionForView),
    workflowSessionIds: [...new Set(project.workflow?.nodes.flatMap(node => node.sessionId ? [node.sessionId] : []))],
  };
}
