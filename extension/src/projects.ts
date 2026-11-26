import { resolve } from "node:path";

export interface ManagedProjectsState {
  pinned: string[];
  hidden: string[];
  aliases: Record<string, string>;
}

export function normalizeManagedProjects(raw: unknown): ManagedProjectsState {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { pinned: [], hidden: [], aliases: {} };
  }
  const obj = raw as Record<string, unknown>;
  const cleanList = (value: unknown): string[] => {
    if (!Array.isArray(value)) return [];
    const seen = new Set<string>();
    const out: string[] = [];
    for (const item of value) {
      if (typeof item !== "string" || !item.trim()) continue;
      const abs = resolve(item.trim());
      if (!seen.has(abs)) {
        seen.add(abs);
        out.push(abs);
      }
    }
    return out;
  };
  const aliases: Record<string, string> = {};
  if (obj.aliases && typeof obj.aliases === "object" && !Array.isArray(obj.aliases)) {
    for (const [k, v] of Object.entries(obj.aliases as Record<string, unknown>)) {
      if (typeof v === "string" && v.trim()) {
        aliases[resolve(k)] = v.trim();
      }
    }
  }
  return {
    pinned: cleanList(obj.pinned),
    hidden: cleanList(obj.hidden),
    aliases,
  };
}

export function resolveActiveRoots(workspaceRoots: readonly string[], state: ManagedProjectsState): string[] {
  const hidden = new Set(state.hidden.map(root => resolve(root)));
  const seen = new Set<string>();
  const active: string[] = [];
  for (const root of workspaceRoots) {
    const abs = resolve(root);
    if (!hidden.has(abs) && !seen.has(abs)) {
      seen.add(abs);
      active.push(abs);
    }
  }
  for (const root of state.pinned) {
    const abs = resolve(root);
    if (!seen.has(abs)) {
      seen.add(abs);
      active.push(abs);
    }
  }
  return active;
}

export function openManagedProject(state: ManagedProjectsState, root: string): ManagedProjectsState {
  const abs = resolve(root);
  const hidden = state.hidden.filter(item => resolve(item) !== abs);
  const pinned = state.pinned.some(item => resolve(item) === abs)
    ? state.pinned.slice()
    : [...state.pinned, abs];
  return { pinned, hidden, aliases: { ...state.aliases } };
}

export function closeManagedProject(
  state: ManagedProjectsState,
  root: string,
  workspaceRoots: readonly string[],
): ManagedProjectsState {
  const abs = resolve(root);
  const pinned = state.pinned.filter(item => resolve(item) !== abs);
  const inWorkspace = workspaceRoots.some(item => resolve(item) === abs);
  const hidden = inWorkspace && !state.hidden.some(item => resolve(item) === abs)
    ? [...state.hidden, abs]
    : state.hidden.slice();
  return { pinned, hidden, aliases: { ...state.aliases } };
}

export function renameManagedProject(
  state: ManagedProjectsState,
  root: string,
  alias: string,
): ManagedProjectsState {
  const abs = resolve(root);
  const aliases = { ...state.aliases };
  const trimmed = alias.trim();
  if (trimmed) {
    aliases[abs] = trimmed;
  } else {
    delete aliases[abs];
  }
  return { pinned: state.pinned.slice(), hidden: state.hidden.slice(), aliases };
}
