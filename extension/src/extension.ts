import { readFileSync } from "node:fs";
import { stat } from "node:fs/promises";
import { basename, relative, resolve } from "node:path";
import * as vscode from "vscode";
import { agyResumeCommand, queuePrompt, resumeCommand, sendAgyPrompt, sendExecPrompt, threadDeepLink } from "./codex";
import { appendDisposition, GraphLoader } from "./loader";
import { layoutProject, sessionForView } from "./layout";
import { GraphData, isDisposition, mainThread, Project, Session, Status } from "./model";
import { CommanderFeishuState, defaultNotifyConfigPath, deliverExternalNotification, detectSessionTransitions, NotifyConfig, NotifyConfigPatch, notifySettingsView, readNotifyConfig, redactNotifyText, resolveCommanderFeishuState, sendFeishuTestNotification, SessionTransition, sessionStatuses, setNotifyEnabled, unreadKey, updateFeishuBinding, updateNotifyConfig } from "./notify";
import { autoStartBridge, getBridgeStatus, installBridgeDeps, restartBridge, startBridge, stopBridge } from "./feishuBridge";
import { closeManagedProject, ManagedProjectsState, normalizeManagedProjects, openManagedProject, renameManagedProject, resolveActiveRoots } from "./projects";
import { defaultUiSettings, mergeUiSettings, normalizeUiSettings, UiSettings } from "./settings";
import { object } from "./telemetry";
import { startTerminalInjector } from "./terminalInjector";
import { addTodo, deleteTodo, isTodoPriority, isTodoStatus, sortTodos, TodoItem, toggleTodoDone, updateTodo } from "./todo";
import { findWorkflowNodeLine, GraphFocus, layoutWorkflow, resolveGraphFocus, WorkflowOrder } from "./workflow";

const openCommand = "agyCodexGraph.open";
const refreshCommand = "agyCodexGraph.refresh";
const openProjectCommand = "agyCodexGraph.openProject";
const closeProjectCommand = "agyCodexGraph.closeProject";
const addTodoCommand = "agyCodexGraph.addTodo";
const toggleTodoCommand = "agyCodexGraph.toggleTodo";
const drawerWidthKey = "sessionGraph.drawerWidth";
const managedProjectsKey = "sessionGraph.managedProjects";
const uiSettingsKey = "sessionGraph.uiSettings";

type SidebarNode =
  | { kind: "open" }
  | { kind: "project"; project: Project; sessions: Session[] }
  | { kind: "session"; project: Project; session: Session };

function shortProjectLabel(project: Project): string {
  return project.label.includes("/") || project.label.includes("\\")
    ? basename(project.root) || project.label
    : project.label;
}

class SessionsView implements vscode.TreeDataProvider<SidebarNode>, vscode.Disposable {
  private readonly change = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.change.event;
  private projects: Project[] = [];

  update(data: GraphData, workspaceOrder: Map<string, number>): void {
    this.projects = data.projects
      .filter(project => project.writable)
      .sort((a, b) => {
        const aIdx = workspaceOrder.get(a.root);
        const bIdx = workspaceOrder.get(b.root);
        if (aIdx !== undefined && bIdx !== undefined) {
          return aIdx - bIdx;
        }
        if (aIdx !== undefined) {
          return -1;
        }
        if (bIdx !== undefined) {
          return 1;
        }
        return shortProjectLabel(a).localeCompare(shortProjectLabel(b));
      });
    this.change.fire();
  }

  getTreeItem(item: SidebarNode): vscode.TreeItem {
    if (item.kind === "open") {
      const open = new vscode.TreeItem("Open Session Graph");
      open.iconPath = new vscode.ThemeIcon("graph");
      open.command = { command: openCommand, title: open.label as string };
      return open;
    }
    if (item.kind === "project") {
      const node = new vscode.TreeItem(shortProjectLabel(item.project), vscode.TreeItemCollapsibleState.Expanded);
      node.id = "project:" + item.project.root;
      node.contextValue = "projectItem";
      node.description = item.sessions.length + (item.sessions.length === 1 ? " session" : " sessions");
      node.tooltip = item.project.root;
      node.iconPath = new vscode.ThemeIcon("folder");
      return node;
    }
    const { project, session } = item;
    const node = new vscode.TreeItem(session.title);
    node.id = project.root + "\0" + session.id;
    node.description = [session.status, session.outcome?.replace("_", "-"), session.branch ?? session.gitBranch]
      .filter(Boolean).join(" · ");
    node.tooltip = session.title + "\n" + session.id;
    node.iconPath = new vscode.ThemeIcon(session.parentId && session.parentId !== mainThread ? "git-pull-request" : "git-branch");
    node.command = { command: openCommand, title: "Show in Session Graph", arguments: [{ root: project.root, threadId: session.id }] };
    return node;
  }

  getChildren(item?: SidebarNode): SidebarNode[] {
    if (item?.kind === "project") {
      return item.sessions.map(session => ({ kind: "session", project: item.project, session }));
    }
    if (item) {
      return [];
    }
    const groups = this.projects.map(project => ({
      project,
      sessions: project.sessions
        .filter(session => session.id !== mainThread && !session.archived)
        .sort((a, b) => b.updatedAt - a.updatedAt),
    })).filter(group => group.sessions.length > 0);
    if (groups.length > 1) {
      return [{ kind: "open" }, ...groups.map(group => ({ kind: "project" as const, ...group }))];
    }
    const only = groups[0];
    return [
      { kind: "open" },
      ...(only ? only.sessions.map(session => ({ kind: "session" as const, project: only.project, session })) : []),
    ];
  }

  dispose(): void {
    this.change.dispose();
  }
}

type TodoSidebarNode =
  | { kind: "project"; project: Project; todos: TodoItem[] }
  | { kind: "todo"; project: Project; todo: TodoItem };

class TodosView implements vscode.TreeDataProvider<TodoSidebarNode>, vscode.Disposable {
  private readonly change = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.change.event;
  private projects: Project[] = [];

  update(data: GraphData, workspaceOrder: Map<string, number>): void {
    this.projects = data.projects
      .filter(project => project.writable)
      .sort((a, b) => {
        const aIdx = workspaceOrder.get(a.root);
        const bIdx = workspaceOrder.get(b.root);
        if (aIdx !== undefined && bIdx !== undefined) return aIdx - bIdx;
        if (aIdx !== undefined) return -1;
        if (bIdx !== undefined) return 1;
        return shortProjectLabel(a).localeCompare(shortProjectLabel(b));
      });
    this.change.fire();
  }

  getTreeItem(item: TodoSidebarNode): vscode.TreeItem {
    if (item.kind === "project") {
      const openCount = item.todos.filter(todo => todo.status !== "done").length;
      const node = new vscode.TreeItem(shortProjectLabel(item.project), vscode.TreeItemCollapsibleState.Expanded);
      node.id = "todo-project:" + item.project.root;
      node.contextValue = "projectItem";
      node.description = openCount + " open · " + item.todos.length + " total";
      node.tooltip = item.project.root;
      node.iconPath = new vscode.ThemeIcon("folder");
      return node;
    }
    const { project, todo } = item;
    const node = new vscode.TreeItem(todo.title);
    node.id = "todo:" + project.root + "\0" + todo.id;
    node.contextValue = "todoItem";
    const linked = todo.workflowNodeId ? project.workflow?.nodes.find(entry => entry.id === todo.workflowNodeId)?.title ?? todo.workflowNodeId : undefined;
    node.description = [todo.priority, todo.status === "done" ? "done" : todo.status === "todo" ? undefined : todo.status, linked]
      .filter(Boolean).join(" · ");
    node.tooltip = [todo.title, todo.note, linked ? "Linked: " + linked : undefined].filter(Boolean).join("\n");
    const iconName = todo.status === "done" ? "pass-filled"
      : todo.status === "doing" ? "play-circle"
        : todo.status === "blocked" ? "warning" : "circle-large-outline";
    node.iconPath = new vscode.ThemeIcon(iconName);
    node.command = { command: openCommand, title: "Open Project Todos", arguments: [{ root: project.root, mode: "todo" }] };
    return node;
  }

  getChildren(item?: TodoSidebarNode): TodoSidebarNode[] {
    if (item?.kind === "project") {
      return item.todos.map(todo => ({ kind: "todo", project: item.project, todo }));
    }
    if (item) {
      return [];
    }
    const groups = this.projects
      .map(project => ({ project, todos: sortTodos(project.todos ?? []) }))
      .filter(group => group.todos.length > 0);
    if (groups.length > 1) {
      return groups.map(group => ({ kind: "project" as const, ...group }));
    }
    const only = groups[0];
    return only ? only.todos.map(todo => ({ kind: "todo" as const, project: only.project, todo })) : [];
  }

  dispose(): void {
    this.change.dispose();
  }
}

export function activate(context: vscode.ExtensionContext): void {
  const media = vscode.Uri.joinPath(context.extensionUri, "media");
  const template = readFileSync(vscode.Uri.joinPath(media, "graph.html").fsPath, "utf8");
  const loader = new GraphLoader(context.asAbsolutePath("scripts/dump_codex_state.py"));
  const sessions = new SessionsView();
  const todosView = new TodosView();
  const tree = vscode.window.createTreeView("agyCodexGraph.sessions", { treeDataProvider: sessions });
  const todoTree = vscode.window.createTreeView("agyCodexGraph.todos", { treeDataProvider: todosView });
  let panel: vscode.WebviewPanel | undefined;
  let ready = false;
  let allProjects = false;
  let query = "";
  let mode: "session" | "workflow" | "todo" = "workflow";
  let showArchived = false;
  let order: WorkflowOrder = "chronological";
  let focus: GraphFocus | undefined;
  let snapshot: GraphData | undefined;
  let snapshotScope = false;
  let fingerprint = "";
  let loading = false;
  let pending = false;
  let closing = false;
  let watchers: vscode.Disposable[] = [];
  let watcherTimer: ReturnType<typeof setTimeout> | undefined;
  const expanded = new Map<string, Set<string>>();
  let seenStatuses = new Map<string, Status>();
  const unreadThreads = new Set<string>();
  let notifyEnabled = readNotifyConfig().enabled;
  let notifyFingerprint = "";
  let bridgeFingerprint = "";

  let managedProjects: ManagedProjectsState = normalizeManagedProjects(context.globalState.get(managedProjectsKey));
  let uiSettings: UiSettings = normalizeUiSettings(context.globalState.get(uiSettingsKey));
  const workspaceRoots = () => (vscode.workspace.workspaceFolders ?? [])
    .filter(folder => folder.uri.scheme === "file")
    .map(folder => folder.uri.fsPath);
  const activeRoots = () => resolveActiveRoots(workspaceRoots(), managedProjects);

  async function saveManagedProjects(next: ManagedProjectsState): Promise<void> {
    managedProjects = next;
    await context.globalState.update(managedProjectsKey, managedProjects);
    watchProjectFiles();
    await refresh(true);
  }

  async function promptOpenProject(): Promise<void> {
    const current = new Set(activeRoots());
    let discovered: Array<{ root: string; label: string; latest: number }> = [];
    try {
      const allData = await loader.load({ workspaceRoots: activeRoots(), allProjects: true });
      discovered = allData.projects
        .filter(project => !current.has(project.root))
        .map(project => ({
          root: project.root,
          label: shortProjectLabel(project),
          latest: Math.max(project.workflow?.updatedAt ?? 0, ...project.sessions.map(session => session.updatedAt)),
        }))
        .sort((a, b) => b.latest - a.latest || a.label.localeCompare(b.label));
    } catch {
      // Fall back to folder browser only.
    }
    type PickItem = vscode.QuickPickItem & { root?: string; browse?: boolean };
    const picks: PickItem[] = [
      { label: "$(folder-opened) Browse folder…", description: "Choose any project directory on disk", browse: true },
      ...discovered.map(item => ({ label: item.label, description: item.root, root: item.root })),
    ];
    const picked = await vscode.window.showQuickPick(picks, {
      title: "Open Project in Agy-Codex Graph",
      placeHolder: "Select a known Codex project or browse for a folder",
    });
    if (!picked) return;
    let targetRoot = picked.root;
    if (picked.browse) {
      const selected = await vscode.window.showOpenDialog({
        canSelectFiles: false,
        canSelectFolders: true,
        canSelectMany: false,
        openLabel: "Open Project",
      });
      targetRoot = selected?.[0]?.fsPath;
    }
    if (!targetRoot) return;
    await saveManagedProjects(openManagedProject(managedProjects, targetRoot));
  }

  function post(value: unknown): void {
    if (ready && panel) {
      void panel.webview.postMessage(value);
    }
  }

  function notifyPayload(config: NotifyConfig = readNotifyConfig()) {
    notifyEnabled = config.enabled;
    const notifySettings = notifySettingsView(config);
    const commanderFeishuStates: Record<string, CommanderFeishuState> = {};
    for (const project of snapshot?.projects ?? []) {
      for (const commander of project.workflow?.commanders ?? []) {
        if (commander.conversationId) {
          commanderFeishuStates[unreadKey(project.root, commander.conversationId)] =
            resolveCommanderFeishuState(config, project.root, commander.conversationId);
        }
      }
    }
    const bridgeStatus = getBridgeStatus();
    notifyFingerprint = JSON.stringify(notifySettings);
    bridgeFingerprint = JSON.stringify(bridgeStatus);
    return { notifyEnabled, notifySettings, commanderFeishuStates, bridgeStatus };
  }

  function postNotifyState(): void {
    post({ type: "notifyState", ...notifyPayload(), unreadKeys: [...unreadThreads] });
  }

  function postSettingsState(): void {
    post({ type: "settingsState", uiSettings, ...notifyPayload() });
  }

  function postBridgeStatus(): void {
    const status = getBridgeStatus();
    const next = JSON.stringify(status);
    if (next !== bridgeFingerprint) {
      bridgeFingerprint = next;
      post({ type: "bridgeStatus", bridgeStatus: status });
    }
  }

  function startBridgeIfConfigured(): void {
    void autoStartBridge().then(() => postBridgeStatus()).catch(() => postBridgeStatus());
  }

  function markRead(root: string, threadId: string): void {
    if (unreadThreads.delete(unreadKey(root, threadId))) postNotifyState();
  }

  function setGraphFocus(target: GraphFocus, project: Project): void {
    focus = target;
    mode = target.mode;
    if (target.mode === "session") {
      query = "";
      if (project.sessions.some(session => session.id === target.threadId && session.archived)) showArchived = true;
    }
  }

  function notifyTransition(event: SessionTransition): void {
    unreadThreads.add(unreadKey(event.root, event.threadId));
    const message = (event.nextStatus === "aborted" ? "Codex aborted" : "Codex completed")
      + " (" + event.projectLabel + "): " + event.title;
    const action = event.nextStatus === "aborted"
      ? vscode.window.showWarningMessage(message, "View")
      : vscode.window.showInformationMessage(message, "View");
    void deliverExternalNotification(event);
    void action.then(choice => {
      if (choice !== "View" || closing) return;
      markRead(event.root, event.threadId);
      const project = snapshot?.projects.find(item => item.root === event.root);
      const target = project && (resolveGraphFocus(project, event.threadId, "workflow")
        ?? resolveGraphFocus(project, event.threadId, "session"));
      if (project && target) {
        setGraphFocus(target, project);
        openGraph();
      } else {
        openGraph({ root: event.root, threadId: event.threadId });
      }
    });
  }

  function showGraph(): void {
    if (!ready || !panel) {
      return;
    }
    if (!snapshot || snapshotScope !== allProjects) {
      post({ type: "loading" });
      return;
    }
    const projects = mode === "session"
      ? snapshot.projects.flatMap(project => layoutProject(project, query, expanded.get(project.root), showArchived) ?? [])
      : mode === "todo"
        ? snapshot.projects
          .filter(project => project.writable || (project.todos?.length ?? 0) > 0)
          .map(project => ({
            root: project.root,
            label: shortProjectLabel(project),
            writable: project.writable,
            latest: Math.max(project.workflow?.updatedAt ?? 0, ...project.sessions.map(session => session.updatedAt)),
            todos: sortTodos(project.todos ?? []),
            workflowNodes: (project.workflow?.nodes ?? [])
              .filter(node => node.kind !== "ops")
              .map(node => ({ id: node.id, title: node.title, stage: node.stage, kind: node.kind })),
          }))
        : snapshot.projects.flatMap(project => {
          if (!project.workflow?.nodes.length) {
            return [];
          }
          const { root, label, writable, workflow } = project;
          const latest = Math.max(workflow.updatedAt ?? 0, ...project.sessions.map(session => session.updatedAt));
          return [{
            root, label, writable, workflow, latest, layout: layoutWorkflow(workflow, order),
            todos: sortTodos(project.todos ?? []),
            sessions: project.sessions.map(sessionForView),
          }];
        });
    const workspaceOrder = new Map(activeRoots().map((root, index) => [resolve(root), index]));
    projects.sort((a, b) => {
      const aIdx = workspaceOrder.get(a.root);
      const bIdx = workspaceOrder.get(b.root);
      if (aIdx !== undefined && bIdx !== undefined) {
        return aIdx - bIdx;
      }
      if (aIdx !== undefined) {
        return -1;
      }
      if (bIdx !== undefined) {
        return 1;
      }
      return b.latest - a.latest || a.label.localeCompare(b.label);
    });
    post({
      type: "graph", projects, warnings: snapshot.warnings, focus, allProjects, query, mode, showArchived, order,
      ...notifyPayload(), uiSettings, unreadKeys: [...unreadThreads],
    });
    focus = undefined;
  }

  async function refresh(explicit = false): Promise<void> {
    if (closing || (loading && !explicit)) {
      return;
    }
    pending = true;
    if (loading) {
      return;
    }
    loading = true;
    if (explicit) {
      post({ type: "refreshing" });
    }
    try {
      while (pending && !closing) {
        pending = false;
        const scope = allProjects;
        const data = await loader.load({ workspaceRoots: activeRoots(), allProjects: scope });
        for (const project of data.projects) {
          const alias = managedProjects.aliases[resolve(project.root)];
          if (alias) project.label = alias;
        }
        if (closing || scope !== allProjects || pending) {
          continue;
        }
        const next = JSON.stringify(data);
        const updated = next !== fingerprint || scope !== snapshotScope;
        snapshot = data;
        snapshotScope = scope;
        const notifyConfig = readNotifyConfig();
        const notifyChanged = notifyFingerprint !== JSON.stringify(notifySettingsView(notifyConfig));
        notifyEnabled = notifyConfig.enabled;
        const transitions = notifyEnabled ? detectSessionTransitions(seenStatuses, data.projects, notifyConfig.minTurnSeconds) : [];
        seenStatuses = sessionStatuses(data.projects);
        for (const event of transitions) notifyTransition(event);
        if (updated) {
          fingerprint = next;
          const workspaceOrder = new Map(activeRoots().map((root, index) => [resolve(root), index]));
          sessions.update(data, workspaceOrder);
          todosView.update(data, workspaceOrder);
        }
        if (updated || explicit || focus || transitions.length) {
          showGraph();
        } else if (notifyChanged) {
          postNotifyState();
        }
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      post({ type: "error", message });
    } finally {
      loading = false;
      post({ type: "refreshed" });
    }
  }

  function watchProjectFiles(): void {
    watchers.forEach(watcher => watcher.dispose());
    watchers = [];
    for (const root of activeRoots()) {
      const debounce = () => {
        clearTimeout(watcherTimer);
        watcherTimer = setTimeout(() => void refresh(true), 180);
      };
      const base = vscode.Uri.file(root);
      for (const pattern of [".agy-codex/graph.jsonl", "**/.agy-codex/workflow.json", "**/.agy-codex/todo.json"]) {
        const watcher = vscode.workspace.createFileSystemWatcher(new vscode.RelativePattern(base, pattern));
        watchers.push(watcher, watcher.onDidCreate(debounce), watcher.onDidChange(debounce), watcher.onDidDelete(debounce));
      }
    }
  }

  function applyViewOptions(message: Record<string, unknown>): void {
    if (message.mode === "session" || message.mode === "workflow" || message.mode === "todo") {
      mode = focus?.mode ?? message.mode;
    }
    if (typeof message.showArchived === "boolean") {
      showArchived = message.showArchived;
    }
    if (message.order === "chronological" || message.order === "newest") {
      order = message.order;
    }
  }

  async function receive(raw: unknown): Promise<void> {
    const message = object(raw);
    if (message.type === "ready") {
      ready = true;
      applyViewOptions(message);
      notifyEnabled = readNotifyConfig().enabled;
      post({
        type: "preferences",
        drawerWidth: context.globalState.get<number>(drawerWidthKey),
        uiSettings,
        ...notifyPayload(),
      });
      showGraph();
      void refresh();
    } else if (message.type === "viewOptions") {
      applyViewOptions(message);
      showGraph();
    } else if (message.type === "scope" && typeof message.allProjects === "boolean") {
      allProjects = message.allProjects;
      showGraph();
      void refresh(true);
    } else if (message.type === "query" && typeof message.query === "string") {
      query = message.query.slice(0, 250);
      showGraph();
    } else if (message.type === "refresh") {
      void refresh(true);
    } else if (message.type === "navigateView" && typeof message.threadId === "string"
      && (message.mode === "session" || message.mode === "workflow")) {
      const project = snapshot?.projects.find(project => project.root === message.root);
      if (!project) return;
      const nodeId = typeof message.nodeId === "string" ? message.nodeId : undefined;
      const target = resolveGraphFocus(project, message.threadId, message.mode, nodeId);
      if (!target) return;
      if (target.mode === "session") {
        const ids = expanded.get(project.root) ?? new Set<string>();
        ids.add(target.threadId);
        expanded.set(project.root, ids);
      }
      setGraphFocus(target, project);
      showGraph();
    } else if (message.type === "openWorkflowFile" && typeof message.nodeId === "string") {
      const project = snapshot?.projects.find(project => project.root === message.root);
      if (project?.workflow?.source !== "explicit" || !project.workflow.nodes.some(node => node.id === message.nodeId)) return;
      try {
        const uri = vscode.Uri.joinPath(vscode.Uri.file(project.root), ".agy-codex", "workflow.json");
        const document = await vscode.workspace.openTextDocument(uri);
        const line = findWorkflowNodeLine(document.getText(), message.nodeId);
        const editor = await vscode.window.showTextDocument(document, { viewColumn: vscode.ViewColumn.Beside, preview: true });
        if (line !== undefined) {
          const { range, firstNonWhitespaceCharacterIndex } = document.lineAt(line);
          const position = new vscode.Position(line, firstNonWhitespaceCharacterIndex);
          editor.selection = new vscode.Selection(position, position);
          editor.revealRange(range, vscode.TextEditorRevealType.InCenter);
        } else {
          void vscode.window.showWarningMessage("The workflow node is no longer in workflow.json.");
        }
      } catch (error) {
        void vscode.window.showErrorMessage("Could not open workflow.json. " + (error instanceof Error ? error.message : String(error)));
      }
    } else if (message.type === "expansion") {
      if (message.action === "collapseAll") {
        expanded.clear();
      } else if (message.action === "expandAll" && snapshotScope === allProjects) {
        for (const project of snapshot?.projects ?? []) {
          expanded.set(project.root, new Set(project.sessions.map(session => session.id)));
        }
      } else if (message.action === "toggle" && typeof message.root === "string" && typeof message.threadId === "string"
        && snapshot?.projects.some(project => project.root === message.root && project.sessions.some(session => session.id === message.threadId))) {
        const ids = expanded.get(message.root) ?? new Set<string>();
        if (ids.has(message.threadId)) {
          ids.delete(message.threadId);
        } else {
          ids.add(message.threadId);
        }
        expanded.set(message.root, ids);
      }
      showGraph();
    } else if (message.type === "openProjectPrompt") {
      await promptOpenProject();
    } else if (message.type === "openProject" && typeof message.root === "string" && message.root) {
      await saveManagedProjects(openManagedProject(managedProjects, message.root));
    } else if (message.type === "closeProject" && typeof message.root === "string" && message.root) {
      await saveManagedProjects(closeManagedProject(managedProjects, message.root, workspaceRoots()));
    } else if (message.type === "renameProject" && typeof message.root === "string" && message.root) {
      const current = managedProjects.aliases[resolve(message.root)]
        ?? (typeof message.currentLabel === "string" ? message.currentLabel : basename(message.root));
      const next = await vscode.window.showInputBox({
        title: "Rename Project Display Title",
        prompt: "Only changes the display name in Agy-Codex Graph (files and folders on disk are untouched). Leave empty to reset.",
        value: current,
        ignoreFocusOut: true,
      });
      if (next === undefined) return;
      await saveManagedProjects(renameManagedProject(managedProjects, message.root, next));
    } else if (message.type === "revealInVSCode" && typeof message.root === "string" && message.root) {
      await vscode.commands.executeCommand("vscode.openFolder", vscode.Uri.file(message.root), { forceNewWindow: true });
    } else if (message.type === "toggleNotify") {
      try {
        notifyEnabled = setNotifyEnabled(!readNotifyConfig().enabled).enabled;
        postNotifyState();
      } catch (error) {
        void vscode.window.showErrorMessage("Could not update notification settings. " + (error instanceof Error ? error.message : String(error)));
      }
    } else if (message.type === "updateUiSettings") {
      const rawPatch = object(message.patch);
      const badges = object(rawPatch.badges);
      const workflow = object(rawPatch.workflow);
      uiSettings = mergeUiSettings(uiSettings, {
        badges: {
          openai: typeof badges.openai === "boolean" ? badges.openai : undefined,
          gemini: typeof badges.gemini === "boolean" ? badges.gemini : undefined,
          claude: typeof badges.claude === "boolean" ? badges.claude : undefined,
        },
        workflow: {
          showCommanders: typeof workflow.showCommanders === "boolean" ? workflow.showCommanders : undefined,
          showAuditBadge: typeof workflow.showAuditBadge === "boolean" ? workflow.showAuditBadge : undefined,
          showPhaseRange: typeof workflow.showPhaseRange === "boolean" ? workflow.showPhaseRange : undefined,
          showTiming: typeof workflow.showTiming === "boolean" ? workflow.showTiming : undefined,
        },
      });
      await context.globalState.update(uiSettingsKey, uiSettings);
      postSettingsState();
    } else if (message.type === "resetUiSettings") {
      uiSettings = defaultUiSettings();
      await context.globalState.update(uiSettingsKey, uiSettings);
      postSettingsState();
    } else if (message.type === "updateNotifySettings") {
      const rawPatch = object(message.patch);
      try {
        // updateNotifyConfig validates each supported value and preserves the local raw credentials.
        const before = notifySettingsView(readNotifyConfig());
        const updated = updateNotifyConfig(rawPatch as NotifyConfigPatch);
        const after = notifySettingsView(updated);
        notifyEnabled = updated.enabled;
        postNotifyState();
        post({ type: "notifySettingsResult", ok: true, feishuSave: message.feishuSave === true });
        const credsChanged = before.feishuDomain !== after.feishuDomain || before.feishuAppId !== after.feishuAppId
          || before.feishuHasAppSecret !== after.feishuHasAppSecret || (typeof rawPatch.feishuAppSecret === "string" && rawPatch.feishuAppSecret.trim().length > 0);
        if (!after.feishuEnabled || after.feishuMode !== "app") {
          void stopBridge().then(() => postBridgeStatus(), () => postBridgeStatus());
        } else if (credsChanged && getBridgeStatus().pid) {
          void restartBridge().then(() => postBridgeStatus(), () => postBridgeStatus());
        } else if (before.feishuEnabled !== after.feishuEnabled || before.feishuMode !== after.feishuMode
          || before.feishuAutoStartBridge !== after.feishuAutoStartBridge || credsChanged) {
          startBridgeIfConfigured();
        }
      } catch {
        void vscode.window.showErrorMessage("Could not update notification settings. Check notify.json and its permissions.");
        postNotifyState();
        post({ type: "notifySettingsResult", ok: false, feishuSave: message.feishuSave === true });
      }
    } else if (message.type === "updateFeishuBinding" && typeof message.scopeKey === "string") {
      try {
        if (message.binding === null) {
          updateFeishuBinding(message.scopeKey, null);
        } else {
          const binding = object(message.binding);
          if (typeof binding.enabled !== "boolean" || typeof binding.chatId !== "string" || typeof binding.label !== "string") {
            throw new Error("Invalid Feishu binding.");
          }
          updateFeishuBinding(message.scopeKey, { enabled: binding.enabled, chatId: binding.chatId, label: binding.label });
        }
        postNotifyState();
        post({ type: "feishuBindingResult", scopeKey: message.scopeKey, ok: true });
      } catch {
        void vscode.window.showErrorMessage("Could not update Feishu binding. Check notify.json and its permissions.");
        postNotifyState();
        post({ type: "feishuBindingResult", scopeKey: message.scopeKey, ok: false });
      }
    } else if (message.type === "testFeishu") {
      const projectRoot = typeof message.projectRoot === "string" ? message.projectRoot : undefined;
      const conversationId = typeof message.conversationId === "string" ? message.conversationId : undefined;
      const chatId = typeof message.chatId === "string" ? message.chatId : undefined;
      const result = await sendFeishuTestNotification({ projectRoot, conversationId, chatId });
      if (result.ok) void vscode.window.showInformationMessage("Feishu test notification sent.");
      else void vscode.window.showErrorMessage("Feishu test failed. " + (result.error ?? ""));
      post({ type: "feishuTestResult", projectRoot, conversationId, ...result });
    } else if (message.type === "feishuBridgeAction") {
      const action = message.action;
      let errorMessage: string | undefined;
      try {
        if (action === "start" || action === "restart") {
          const status = await (action === "start" ? startBridge() : restartBridge());
          if (!status.pid) throw new Error(status.lastError || "Bridge could not start (" + status.state + ").");
        } else if (action === "stop") {
          await stopBridge();
        } else if (action === "installDeps") {
          const result = await installBridgeDeps();
          if (!result.ok) throw new Error(result.output.slice(-1200) || "SDK installation failed.");
          void vscode.window.showInformationMessage("Feishu bridge SDK installed.");
          startBridgeIfConfigured();
        } else if (action !== "refreshStatus") {
          return;
        }
      } catch (error) {
        errorMessage = redactNotifyText(error instanceof Error ? error.message : String(error));
        void vscode.window.showErrorMessage("Feishu bridge: " + errorMessage);
      }
      const bridgeStatus = getBridgeStatus();
      bridgeFingerprint = JSON.stringify(bridgeStatus);
      post({ type: "bridgeStatus", action, bridgeStatus, ok: !errorMessage, error: errorMessage });
    } else if (message.type === "openNotifyConfig") {
      try {
        try {
          await stat(defaultNotifyConfigPath);
        } catch (error) {
          if ((error as NodeJS.ErrnoException).code === "ENOENT") {
            updateNotifyConfig({});
          } else {
            throw error;
          }
        }
        const document = await vscode.workspace.openTextDocument(vscode.Uri.file(defaultNotifyConfigPath));
        await vscode.window.showTextDocument(document, { viewColumn: vscode.ViewColumn.Beside, preview: false });
      } catch (error) {
        void vscode.window.showErrorMessage("Could not open notify.json. " + (error instanceof Error ? error.message : String(error)));
      }
    } else if (message.type === "markRead" && typeof message.root === "string" && typeof message.threadId === "string") {
      markRead(message.root, message.threadId);
    } else if (message.type === "todoAdd" && typeof message.root === "string" && typeof message.title === "string") {
      try {
        await addTodo(message.root, {
          title: message.title,
          priority: isTodoPriority(message.priority) ? message.priority : "P1",
          workflowNodeId: typeof message.workflowNodeId === "string" ? message.workflowNodeId : undefined,
          note: typeof message.note === "string" ? message.note : undefined,
        });
        await refresh(true);
      } catch (error) {
        void vscode.window.showErrorMessage("Could not add todo. " + (error instanceof Error ? error.message : String(error)));
      }
    } else if (message.type === "todoAddPrompt" && typeof message.root === "string") {
      const title = await vscode.window.showInputBox({
        title: "Add Todo",
        prompt: typeof message.workflowNodeTitle === "string" ? "Linked to: " + message.workflowNodeTitle : "Enter todo title",
        ignoreFocusOut: true,
        validateInput: value => value.trim() ? undefined : "Enter a todo title.",
      });
      if (!title?.trim()) return;
      try {
        await addTodo(message.root, {
          title,
          priority: "P1",
          workflowNodeId: typeof message.workflowNodeId === "string" ? message.workflowNodeId : undefined,
        });
        await refresh(true);
      } catch (error) {
        void vscode.window.showErrorMessage("Could not add todo. " + (error instanceof Error ? error.message : String(error)));
      }
    } else if (message.type === "todoToggle" && typeof message.root === "string" && typeof message.id === "string") {
      try {
        await toggleTodoDone(message.root, message.id);
        await refresh(true);
      } catch (error) {
        void vscode.window.showErrorMessage("Could not update todo. " + (error instanceof Error ? error.message : String(error)));
      }
    } else if (message.type === "todoUpdate" && typeof message.root === "string" && typeof message.id === "string") {
      const rawPatch = object(message.patch);
      try {
        await updateTodo(message.root, message.id, {
          title: typeof rawPatch.title === "string" ? rawPatch.title : undefined,
          priority: isTodoPriority(rawPatch.priority) ? rawPatch.priority : undefined,
          status: isTodoStatus(rawPatch.status) ? rawPatch.status : undefined,
          workflowNodeId: rawPatch.workflowNodeId === null ? null : typeof rawPatch.workflowNodeId === "string" ? rawPatch.workflowNodeId : undefined,
          note: rawPatch.note === null ? null : typeof rawPatch.note === "string" ? rawPatch.note : undefined,
        });
        await refresh(true);
      } catch (error) {
        void vscode.window.showErrorMessage("Could not update todo. " + (error instanceof Error ? error.message : String(error)));
      }
    } else if (message.type === "todoEdit" && typeof message.root === "string" && typeof message.id === "string") {
      const project = snapshot?.projects.find(item => item.root === message.root);
      const current = project?.todos?.find(item => item.id === message.id);
      if (!current) return;
      const title = await vscode.window.showInputBox({
        title: "Edit Todo Title",
        value: current.title,
        ignoreFocusOut: true,
        validateInput: value => value.trim() ? undefined : "Enter a todo title.",
      });
      if (title === undefined) return;
      const note = await vscode.window.showInputBox({
        title: "Edit Todo Note (optional)",
        value: current.note ?? "",
        ignoreFocusOut: true,
      });
      if (note === undefined) return;
      try {
        await updateTodo(message.root, message.id, { title, note: note.trim() || null });
        await refresh(true);
      } catch (error) {
        void vscode.window.showErrorMessage("Could not edit todo. " + (error instanceof Error ? error.message : String(error)));
      }
    } else if (message.type === "todoDelete" && typeof message.root === "string" && typeof message.id === "string") {
      try {
        await deleteTodo(message.root, message.id);
        await refresh(true);
      } catch (error) {
        void vscode.window.showErrorMessage("Could not delete todo. " + (error instanceof Error ? error.message : String(error)));
      }
    } else if (message.type === "jumpWorkflowNode" && typeof message.root === "string" && typeof message.nodeId === "string") {
      const project = snapshot?.projects.find(item => item.root === message.root);
      if (!project?.workflow?.nodes.some(node => node.id === message.nodeId)) return;
      mode = "workflow";
      focus = { mode: "workflow", root: project.root, nodeId: message.nodeId };
      showGraph();
    } else if (message.type === "jumpProjectWorkflow" && typeof message.targetRoot === "string" && message.targetRoot) {
      const targetRoot = resolve(message.targetRoot);
      try {
        const info = await stat(targetRoot);
        if (!info.isDirectory()) {
          void vscode.window.showWarningMessage("Target project path is not a directory: " + targetRoot);
          return;
        }
      } catch {
        void vscode.window.showWarningMessage("Target project directory not found: " + targetRoot);
        return;
      }
      if (!activeRoots().includes(targetRoot)) {
        await saveManagedProjects(openManagedProject(managedProjects, targetRoot));
      } else if (!snapshot?.projects.some(item => item.root === targetRoot)) {
        await refresh(true);
      }
      const project = snapshot?.projects.find(item => item.root === targetRoot);
      if (!project?.workflow?.nodes.length) {
        void vscode.window.showWarningMessage("No Workflow Map found in " + basename(targetRoot) + ".");
        return;
      }
      const requested = typeof message.nodeId === "string" ? message.nodeId : undefined;
      const matched = requested && project.workflow.nodes.some(node => node.id === requested) ? requested : undefined;
      const resolvedNodeId = matched ?? layoutWorkflow(project.workflow, order).rows[0]?.id ?? project.workflow.nodes[0].id;
      mode = "workflow";
      focus = { mode: "workflow", root: project.root, nodeId: resolvedNodeId };
      showGraph();
    } else if (message.type === "copyText" && typeof message.text === "string" && message.text) {
      await vscode.env.clipboard.writeText(message.text);
      if (message.notify) {
        vscode.window.setStatusBarMessage("Copied: " + message.text, 2500);
      }
    } else if (message.type === "drawerWidth" && typeof message.width === "number"
      && Number.isFinite(message.width) && message.width > 0) {
      await context.globalState.update(drawerWidthKey, message.width);
    } else if (["openFile", "mark", "copyThread", "copyResume", "sendPrompt"].includes(String(message.type))) {
      const project = snapshot?.projects.find(project => project.root === message.root);
      const session = project?.sessions.find(session => session.id === message.threadId);
      if (!project || !session) {
        return;
      }
      if (message.type === "copyThread") {
        await vscode.env.clipboard.writeText(session.id);
      } else if (message.type === "copyResume" && (session.codexThread || session.agent === "agy")) {
        try {
          const cmd = session.agent === "agy" ? agyResumeCommand(session.id) : resumeCommand(session.id);
          await vscode.env.clipboard.writeText(cmd);
          post({ type: "copiedResume", root: project.root, threadId: session.id });
        } catch {
          void vscode.window.showErrorMessage("Could not copy the resume command.");
        }
      } else if (message.type === "sendPrompt" && (session.codexThread || session.agent === "agy")) {
        const isAgy = session.agent === "agy";
        const prompt = await vscode.window.showInputBox({
          title: "Send prompt to " + session.title,
          prompt: isAgy ? "Send a follow-up prompt to this Agy (Gemini) session" : "Queue a prompt for this Codex session",
          ignoreFocusOut: true,
          validateInput: value => value.trim() ? undefined : "Enter a prompt.",
        });
        if (!prompt?.trim()) return;
        if (isAgy) {
          void vscode.window.withProgress(
            { location: vscode.ProgressLocation.Notification, title: "Running Agy session: " + session.title },
            async () => {
              try {
                await sendAgyPrompt(project.root, session.id, prompt);
                void vscode.window.showInformationMessage("Agy session completed: " + session.title + ".");
                await refresh(true);
              } catch (error) {
                void vscode.window.showErrorMessage("Could not send prompt to Agy session. " + (error instanceof Error ? error.message : String(error)));
              }
            },
          );
          return;
        }
        if (session.codexSource === "exec") {
          void vscode.window.withProgress(
            { location: vscode.ProgressLocation.Notification, title: "Running Codex exec session: " + session.title },
            async () => {
              try {
                await sendExecPrompt(project.root, session.id, prompt);
                void vscode.window.showInformationMessage("Codex exec session completed: " + session.title + ".");
                await refresh(true);
              } catch (error) {
                void vscode.window.showErrorMessage("Could not resume Codex exec session. " + (error instanceof Error ? error.message : String(error)));
              }
            },
          );
          return;
        }
        try {
          const { warning } = await queuePrompt(project.root, session.id, prompt);
          if (warning) {
            void vscode.window.showWarningMessage(
              "Prompt queued for " + session.title + ", but Codex could not resume it automatically: " + warning,
              "Open in Codex",
            ).then(choice => {
              if (choice === "Open in Codex") {
                void vscode.env.openExternal(vscode.Uri.parse(threadDeepLink(session.id)));
              }
            });
          } else {
            void vscode.window.showInformationMessage("Prompt queued for " + session.title + ".");
          }
          await refresh(true);
        } catch (error) {
          void vscode.window.showErrorMessage("Could not queue the Codex prompt. " + (error instanceof Error ? error.message : String(error)));
        }
      } else if (message.type === "openFile" && typeof message.path === "string" && session.files.includes(message.path)) {
        try {
          if (!(await stat(message.path)).isFile()) {
            throw new Error("Not a file");
          }
          const document = await vscode.workspace.openTextDocument(vscode.Uri.file(message.path));
          await vscode.window.showTextDocument(document, { viewColumn: vscode.ViewColumn.Beside, preview: true });
        } catch {
          void vscode.window.showErrorMessage("Could not open " + relative(project.root, message.path));
        }
      } else if (message.type === "mark" && isDisposition(message.action)) {
        try {
          if (!activeRoots().includes(project.root)) {
            throw new Error("Open this project in Agy-Codex Graph to update its ledger");
          }
          await appendDisposition(project, session, message.action);
          await refresh(true);
        } catch (error) {
          const details = error instanceof Error ? error.message : String(error);
          void vscode.window.showErrorMessage("Could not update the session ledger. " + details);
        }
      }
    }
  }

  function openGraph(selection?: { root: string; threadId?: string; mode?: "session" | "workflow" | "todo" }): void {
    if (selection?.mode === "todo") {
      allProjects = false;
      mode = "todo";
      focus = undefined;
    } else if (selection?.threadId) {
      allProjects = false;
      mode = "session";
      query = "";
      focus = { root: selection.root, threadId: selection.threadId, mode: "session" };
    }
    if (panel) {
      panel.reveal();
      showGraph();
      void refresh(true);
      return;
    }
    panel = vscode.window.createWebviewPanel("agyCodexGraph.graph", "Agy-Codex Session Graph", vscode.ViewColumn.Active, {
      enableScripts: true,
      localResourceRoots: [media],
    });
    const view = panel;
    const messages = view.webview.onDidReceiveMessage(message => void receive(message));
    const visibility = view.onDidChangeViewState(({ webviewPanel }) => {
      if (webviewPanel.visible) {
        void refresh();
      }
    });
    view.onDidDispose(() => {
      messages.dispose();
      visibility.dispose();
      panel = undefined;
      ready = false;
    });
    const asset = (name: string) => view.webview.asWebviewUri(vscode.Uri.joinPath(media, name)).toString();
    view.webview.html = template
      .replaceAll("{{csp}}", view.webview.cspSource)
      .replace("{{style}}", asset("graph.css"))
      .replace("{{script}}", asset("graph.js"));
  }

  const poll = setInterval(() => {
    if (panel?.visible) postBridgeStatus();
    if (panel?.visible || tree.visible || (workspaceRoots().length && readNotifyConfig().enabled)) {
      void refresh();
    } else {
      seenStatuses.clear();
    }
  }, 5_000);
  watchProjectFiles();
  async function promptAddTodo(): Promise<void> {
    const roots = activeRoots();
    if (!roots.length) {
      void vscode.window.showWarningMessage("Open a project first to add a project todo.");
      return;
    }
    let targetRoot = roots[0];
    if (roots.length > 1) {
      const picked = await vscode.window.showQuickPick(
        roots.map(root => ({ label: basename(root) || root, description: root, root })),
        { title: "Select project for new todo" },
      );
      if (!picked) return;
      targetRoot = picked.root;
    }
    const title = await vscode.window.showInputBox({
      title: "Add Project Todo",
      prompt: "What needs to be done next?",
      ignoreFocusOut: true,
      validateInput: value => value.trim() ? undefined : "Enter a todo title.",
    });
    if (!title?.trim()) return;
    try {
      await addTodo(targetRoot, { title, priority: "P1" });
      await refresh(true);
    } catch (error) {
      void vscode.window.showErrorMessage("Could not add todo. " + (error instanceof Error ? error.message : String(error)));
    }
  }

  context.subscriptions.push(
    sessions, todosView, tree, todoTree, startTerminalInjector(),
    vscode.commands.registerCommand(openCommand, openGraph),
    vscode.commands.registerCommand(refreshCommand, () => refresh(true)),
    vscode.commands.registerCommand(openProjectCommand, promptOpenProject),
    vscode.commands.registerCommand(closeProjectCommand, async (item?: SidebarNode | TodoSidebarNode) => {
      if (item?.kind !== "project") return;
      await saveManagedProjects(closeManagedProject(managedProjects, item.project.root, workspaceRoots()));
    }),
    vscode.commands.registerCommand(addTodoCommand, promptAddTodo),
    vscode.commands.registerCommand(toggleTodoCommand, async (item?: TodoSidebarNode) => {
      if (item?.kind !== "todo") return;
      try {
        await toggleTodoDone(item.project.root, item.todo.id);
        await refresh(true);
      } catch (error) {
        void vscode.window.showErrorMessage("Could not toggle todo. " + (error instanceof Error ? error.message : String(error)));
      }
    }),
    tree.onDidChangeVisibility(({ visible }) => { if (visible) { void refresh(); } }),
    todoTree.onDidChangeVisibility(({ visible }) => { if (visible) { void refresh(); } }),
    vscode.workspace.onDidChangeWorkspaceFolders(() => { watchProjectFiles(); void refresh(true); }),
    {
      dispose() {
        closing = true;
        clearInterval(poll);
        clearTimeout(watcherTimer);
        watchers.forEach(watcher => watcher.dispose());
        panel?.dispose();
      },
    },
  );
  startBridgeIfConfigured();
  void refresh();
}
