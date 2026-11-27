import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { dirname, join } from "node:path";

export const todoStatuses = ["todo", "doing", "blocked", "done"] as const;
export type TodoStatus = typeof todoStatuses[number];

export const todoPriorities = ["P0", "P1", "P2"] as const;
export type TodoPriority = typeof todoPriorities[number];

export interface TodoItem {
  id: string;
  title: string;
  status: TodoStatus;
  priority: TodoPriority;
  workflowNodeId?: string;
  sessionId?: string;
  note?: string;
  createdAt?: string;
  updatedAt?: string;
  /** Preserved unknown JSON fields so external extensions round-trip safely. */
  extra?: Record<string, unknown>;
}

export interface TodoInput {
  title: string;
  priority?: TodoPriority;
  status?: TodoStatus;
  workflowNodeId?: string;
  sessionId?: string;
  note?: string;
}

export interface TodoPatch {
  title?: string;
  priority?: TodoPriority;
  status?: TodoStatus;
  workflowNodeId?: string | null;
  sessionId?: string | null;
  note?: string | null;
}

interface TodoDocument {
  version: number;
  items: TodoItem[];
  extra: Record<string, unknown>;
}

const knownItemKeys = new Set([
  "id",
  "title",
  "status",
  "priority",
  "workflow_node_id",
  "workflowNodeId",
  "session_id",
  "sessionId",
  "note",
  "created_at",
  "createdAt",
  "updated_at",
  "updatedAt",
]);

const knownTopKeys = new Set(["version", "project", "updated_at", "items"]);

export function todoPath(root: string): string {
  return join(root, ".agy-codex", "todo.json");
}

function nonempty(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

export function isTodoStatus(value: unknown): value is TodoStatus {
  return typeof value === "string" && todoStatuses.includes(value as TodoStatus);
}

export function isTodoPriority(value: unknown): value is TodoPriority {
  return typeof value === "string" && todoPriorities.includes(value as TodoPriority);
}

function parseTodoDocument(rawText: string): TodoDocument {
  const parsed = JSON.parse(rawText);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed) || !Array.isArray(parsed.items)) {
    throw new Error("expected object with items array");
  }
  const top = parsed as Record<string, unknown>;
  const topExtra: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(top)) {
    if (!knownTopKeys.has(k)) {
      topExtra[k] = v;
    }
  }
  const version = typeof top.version === "number" && Number.isFinite(top.version) ? top.version : 1;
  const items: TodoItem[] = [];
  const seen = new Set<string>();
  for (const raw of parsed.items) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
      continue;
    }
    const entry = raw as Record<string, unknown>;
    const id = nonempty(entry.id);
    const title = nonempty(entry.title);
    if (!id || !title || seen.has(id)) {
      continue;
    }
    seen.add(id);
    const extra: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(entry)) {
      if (!knownItemKeys.has(k)) {
        extra[k] = v;
      }
    }
    items.push({
      id,
      title,
      status: isTodoStatus(entry.status) ? entry.status : "todo",
      priority: isTodoPriority(entry.priority) ? entry.priority : "P1",
      workflowNodeId: nonempty(entry.workflow_node_id ?? entry.workflowNodeId),
      sessionId: nonempty(entry.session_id ?? entry.sessionId),
      note: nonempty(entry.note),
      createdAt: nonempty(entry.created_at ?? entry.createdAt),
      updatedAt: nonempty(entry.updated_at ?? entry.updatedAt),
      ...(Object.keys(extra).length > 0 ? { extra } : {}),
    });
  }
  return { version, items, extra: topExtra };
}

async function readTodoDocumentStrict(root: string): Promise<TodoDocument> {
  const file = todoPath(root);
  try {
    return parseTodoDocument(await readFile(file, "utf8"));
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") {
      return { version: 1, items: [], extra: {} };
    }
    const detail = error instanceof Error ? error.message : String(error);
    throw new Error(`Refusing to overwrite malformed ${file}: ${detail}`);
  }
}

export async function readTodos(root: string, warnings: string[]): Promise<TodoItem[]> {
  const file = todoPath(root);
  try {
    return parseTodoDocument(await readFile(file, "utf8")).items;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      warnings.push(file + ": " + (error instanceof Error ? error.message : String(error)));
    }
    return [];
  }
}

export async function writeTodos(
  root: string,
  items: TodoItem[],
  options?: { version?: number; extra?: Record<string, unknown> },
): Promise<void> {
  const file = todoPath(root);
  const now = new Date().toISOString();
  const payload = {
    ...(options?.extra ?? {}),
    version: options?.version ?? 1,
    project: root,
    updated_at: now,
    items: items.map(item => ({
      ...(item.extra ?? {}),
      id: item.id,
      title: item.title,
      status: item.status,
      priority: item.priority,
      ...(item.workflowNodeId ? { workflow_node_id: item.workflowNodeId } : {}),
      ...(item.sessionId ? { session_id: item.sessionId } : {}),
      ...(item.note ? { note: item.note } : {}),
      ...(item.createdAt ? { created_at: item.createdAt } : {}),
      ...(item.updatedAt ? { updated_at: item.updatedAt } : {}),
    })),
  };
  await mkdir(dirname(file), { recursive: true });
  const temp = file + ".tmp." + process.pid;
  await writeFile(temp, JSON.stringify(payload, null, 2) + "\n", "utf8");
  await rename(temp, file);
}

export async function addTodo(root: string, input: TodoInput): Promise<TodoItem> {
  const title = input.title.trim();
  if (!title) {
    throw new Error("Todo title cannot be empty");
  }
  const doc = await readTodoDocumentStrict(root);
  const items = doc.items;
  const ids = new Set(items.map(item => item.id));
  let index = items.length + 1;
  while (ids.has("todo-" + index)) {
    index++;
  }
  const now = new Date().toISOString();
  const item: TodoItem = {
    id: "todo-" + index,
    title,
    status: input.status && isTodoStatus(input.status) ? input.status : "todo",
    priority: input.priority && isTodoPriority(input.priority) ? input.priority : "P1",
    workflowNodeId: nonempty(input.workflowNodeId),
    sessionId: nonempty(input.sessionId),
    note: nonempty(input.note),
    createdAt: now,
    updatedAt: now,
  };
  items.push(item);
  await writeTodos(root, items, { version: doc.version, extra: doc.extra });
  return item;
}

export async function updateTodo(root: string, id: string, patch: TodoPatch): Promise<TodoItem> {
  const doc = await readTodoDocumentStrict(root);
  const items = doc.items;
  const item = items.find(entry => entry.id === id);
  if (!item) {
    throw new Error("Todo not found: " + id);
  }
  if (patch.title !== undefined) {
    const title = patch.title.trim();
    if (!title) {
      throw new Error("Todo title cannot be empty");
    }
    item.title = title;
  }
  if (patch.status !== undefined && isTodoStatus(patch.status)) {
    item.status = patch.status;
  }
  if (patch.priority !== undefined && isTodoPriority(patch.priority)) {
    item.priority = patch.priority;
  }
  if (patch.workflowNodeId !== undefined) {
    item.workflowNodeId = patch.workflowNodeId ? nonempty(patch.workflowNodeId) : undefined;
  }
  if (patch.sessionId !== undefined) {
    item.sessionId = patch.sessionId ? nonempty(patch.sessionId) : undefined;
  }
  if (patch.note !== undefined) {
    item.note = patch.note ? nonempty(patch.note) : undefined;
  }
  item.updatedAt = new Date().toISOString();
  await writeTodos(root, items, { version: doc.version, extra: doc.extra });
  return item;
}

export async function toggleTodoDone(root: string, id: string): Promise<TodoItem> {
  const doc = await readTodoDocumentStrict(root);
  const items = doc.items;
  const item = items.find(entry => entry.id === id);
  if (!item) {
    throw new Error("Todo not found: " + id);
  }
  item.status = item.status === "done" ? "todo" : "done";
  item.updatedAt = new Date().toISOString();
  await writeTodos(root, items, { version: doc.version, extra: doc.extra });
  return item;
}

export async function deleteTodo(root: string, id: string): Promise<void> {
  const doc = await readTodoDocumentStrict(root);
  const items = doc.items;
  const next = items.filter(entry => entry.id !== id);
  if (next.length === items.length) {
    return;
  }
  await writeTodos(root, next, { version: doc.version, extra: doc.extra });
}

const statusRank: Record<TodoStatus, number> = { doing: 0, todo: 1, blocked: 2, done: 3 };
const priorityRank: Record<TodoPriority, number> = { P0: 0, P1: 1, P2: 2 };

export function sortTodos(items: TodoItem[]): TodoItem[] {
  return items.slice().sort((a, b) =>
    statusRank[a.status] - statusRank[b.status]
    || priorityRank[a.priority] - priorityRank[b.priority]
    || (a.createdAt ?? "").localeCompare(b.createdAt ?? "")
    || a.id.localeCompare(b.id));
}
