import { auditBadgeInfo, phaseRangeLabel, providerBadgeInfo, renderWorkflow, workflowKinds } from "./workflow.js";
import { createUnreadDot, setNotifyButton } from "./notify.js";
import { auditPhases, durationLabel as createDurationLabel, elapsedDuration, formatDuration } from "./timing.js";

const vscode = acquireVsCodeApi();
const saved = vscode.getState() ?? {};
const timeline = document.querySelector("#timeline");
const details = document.querySelector("#details");
const splitter = document.querySelector("#splitter");
const body = document.querySelector(".body");
const notice = document.querySelector("#notice");
const search = document.querySelector("#query");
const refresh = document.querySelector("#refresh");
const notifyToggle = document.querySelector("#notify-toggle");
const settingsToggle = document.querySelector("#settings-toggle");
const settingsPopover = document.querySelector("#settings-popover");
const settingsClose = document.querySelector("#settings-close");
const setBadgeOpenai = document.querySelector("#set-badge-openai");
const setBadgeGemini = document.querySelector("#set-badge-gemini");
const setBadgeClaude = document.querySelector("#set-badge-claude");
const setWfCommanders = document.querySelector("#set-wf-commanders");
const setWfAudit = document.querySelector("#set-wf-audit");
const setWfPhaseRange = document.querySelector("#set-wf-phase-range");
const setWfTiming = document.querySelector("#set-wf-timing");
const setNotifyEnabled = document.querySelector("#set-notify-enabled");
const setNotifyMinSec = document.querySelector("#set-notify-min-sec");
const setNotifyMacos = document.querySelector("#set-notify-macos");
const setNotifyFeishu = document.querySelector("#set-notify-feishu");
const setNotifyFeishuHint = document.querySelector("#set-notify-feishu-hint");
const feishuFields = document.querySelector("#feishu-config-fields");
const feishuMode = document.querySelector("#set-feishu-mode");
const feishuDeliveryMode = document.querySelector("#set-feishu-delivery-mode");
const feishuDomain = document.querySelector("#set-feishu-domain");
const feishuAppId = document.querySelector("#set-feishu-app-id");
const feishuAppSecret = document.querySelector("#set-feishu-app-secret");
const clearFeishuAppSecret = document.querySelector("#clear-feishu-app-secret");
const feishuChatId = document.querySelector("#set-feishu-chat-id");
const feishuOpenIds = document.querySelector("#set-feishu-open-ids");
const feishuAutoStart = document.querySelector("#set-feishu-auto-start");
const feishuWebhookUrl = document.querySelector("#set-feishu-webhook-url");
const clearFeishuWebhookUrl = document.querySelector("#clear-feishu-webhook-url");
const feishuWebhookSecret = document.querySelector("#set-feishu-webhook-secret");
const clearFeishuWebhookSecret = document.querySelector("#clear-feishu-webhook-secret");
const feishuEventFields = {
  question: document.querySelector("#set-feishu-event-question"),
  error: document.querySelector("#set-feishu-event-error"),
  turnDone: document.querySelector("#set-feishu-event-turn-done"),
  codexWorker: document.querySelector("#set-feishu-event-codex-worker"),
};
const feishuAppFields = document.querySelector("#feishu-app-fields");
const feishuWebhookFields = document.querySelector("#feishu-webhook-fields");
const bridgeDot = document.querySelector("#feishu-bridge-dot");
const bridgeLabel = document.querySelector("#feishu-bridge-status");
const bridgeError = document.querySelector("#feishu-bridge-error");
const bridgeToggle = document.querySelector("#feishu-bridge-toggle");
const bridgeRestart = document.querySelector("#feishu-bridge-restart");
const bridgeInstall = document.querySelector("#feishu-bridge-install");
const bridgeRefresh = document.querySelector("#feishu-bridge-refresh");
const feishuTest = document.querySelector("#feishu-test");
const feishuSave = document.querySelector("#feishu-save");
const feishuActionResult = document.querySelector("#feishu-action-result");
const settingsOpenNotify = document.querySelector("#settings-open-notify");
const settingsReset = document.querySelector("#settings-reset");
const workspace = document.querySelector("#workspace");
const all = document.querySelector("#all");
const openProjectBtn = document.querySelector("#open-project");
const expandAll = document.querySelector("#expand-all");
const collapseAll = document.querySelector("#collapse-all");
const sessionTab = document.querySelector("#session-tab");
const workflowTab = document.querySelector("#workflow-tab");
const todoTab = document.querySelector("#todo-tab");
const sessionTools = document.querySelector("#session-tools");
const workflowTools = document.querySelector("#workflow-tools");
const todoTools = document.querySelector("#todo-tools");
const todoFilterOpen = document.querySelector("#todo-filter-open");
const todoFilterAll = document.querySelector("#todo-filter-all");
const todoFilterDone = document.querySelector("#todo-filter-done");
const archiveToggle = document.querySelector("#show-archived");
const workflowActive = document.querySelector("#workflow-active");
const workflowOrder = document.querySelector("#workflow-order");
const svgNamespace = "http://www.w3.org/2000/svg";
const dateFormat = new Intl.DateTimeFormat(undefined, {
  month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
});
const milestoneNames = { audit: "Audit", merge: "Merge", abandon: "Abandon" };

let selected;
let selectedControl;
let searchTimer;
let sessionQuery = "";
let workflowQuery = "";
let todoQuery = "";
let todoFilter = ["open", "all", "done"].includes(saved.todoFilter) ? saved.todoFilter : "open";
let lastTodoProjects = [];
let lastWorkflowProjects = [];
let uiSettings = {
  badges: { openai: false, gemini: true, claude: true },
  workflow: { showCommanders: true, showAuditBadge: true, showPhaseRange: true, showTiming: true },
};
let notifySettings = {
  enabled: true,
  minTurnSeconds: 20,
  macosEnabled: true,
  feishuEnabled: false,
  feishuConfigured: false,
  feishuMode: "app",
  feishuDeliveryMode: "thread",
  feishuDomain: "feishu",
  feishuAutoStartBridge: true,
  feishuNotifyEvents: { question: true, error: true, turnDone: true, codexWorker: false },
  feishuBindings: {},
};
let bridgeStatus;
let bridgeAction;
let feishuDirty = false;
let feishuSaving = false;
let feishuTesting = false;
let commanderFeishuStates = {};
const bindingDrafts = new Map();
const bindingPending = new Set();
const commanderTests = new Map();
let activeWorkflow = saved.activeWorkflow === true;
let durationTimer;
let runningDurations = [];
let initialized = false;
let preferredWidth = saved.drawerWidth;
let drag;
const controls = new Map();
const unreadKeys = new Set();
const collapsedProjects = new Set(Array.isArray(saved.collapsedProjects) ? saved.collapsedProjects : []);
const expandedRetiredCommanders = new Set(Array.isArray(saved.expandedRetiredCommanders) ? saved.expandedRetiredCommanders : []);
let viewOptions = {
  mode: saved.mode === "session" || saved.mode === "todo" ? saved.mode : "workflow",
  showArchived: saved.showArchived === true,
  order: saved.order === "newest" ? "newest" : "chronological",
};

function element(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = String(content);
  return node;
}

function svg(tag, attributes = {}) {
  const node = document.createElementNS(svgNamespace, tag);
  for (const [name, value] of Object.entries(attributes)) {
    node.setAttribute(name, String(value));
  }
  return node;
}

function button(text, className, action) {
  const node = element("button", className, text);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

function countLabel(count, unit) {
  return count + " " + unit + (count === 1 ? "" : "s");
}

const statusHints = {
  running: "Codex 当前正在运行这一轮回复",
  done: "Codex 本轮回复已完成",
  aborted: "Codex 本轮执行被中断或取消",
  idle: "尚未开始执行或空闲待命",
  decided: "已做出逻辑收敛决策",
};

const outcomeHints = {
  in_progress: "环节进行中（如后台集群长任务在跑或多轮推进中）",
  merged: "已验收采纳并合入主线",
  rework: "审计打回，待返工修改",
  parked: "暂搁置，留待日后回顾",
  abandoned: "死路 / 方案淘汰（No-Go）",
};

function statusLabel(status) {
  const known = ["idle", "running", "done", "aborted", "pass", "rework", "merged", "abandoned"];
  const el = element("span", "badge status" + (known.includes(status) ? " " + status : ""), status);
  if (statusHints[status]) el.title = statusHints[status];
  return el;
}

function outcomeLabel(outcome) {
  const label = outcome.replace("_", "-");
  const el = element("span", "badge outcome " + label, label);
  if (outcomeHints[outcome]) el.title = outcomeHints[outcome];
  return el;
}

function date(time) {
  return time && Math.abs(time) <= 8.64e15 ? new Date(time) : undefined;
}

function timeLabel(time) {
  const value = date(time);
  if (!value) return element("span");
  const node = element("time", "row-time", dateFormat.format(value));
  node.dateTime = value.toISOString();
  node.title = value.toLocaleString();
  return node;
}

const durationLabel = createDurationLabel.bind(null, element);

function updateDurations() {
  const now = Date.now();
  for (const span of runningDurations) {
    const { baseMs, runningSince, durationFormat } = span.dataset;
    const text = formatDuration(elapsedDuration(Number(baseMs), Number(runningSince), now), durationFormat);
    if (span.textContent !== text) span.textContent = text;
  }
}

function syncDurationTimer() {
  runningDurations = document.hidden ? [] : document.querySelectorAll("[data-running-since]");
  if (runningDurations.length) {
    updateDurations();
    durationTimer ??= setInterval(updateDurations, 1000);
  } else {
    clearInterval(durationTimer);
    durationTimer = undefined;
  }
}

function laneClass(id) {
  if (id === "agy-main") return "main-line";
  let hash = 0;
  for (const character of id) {
    hash = (Math.imul(hash, 31) + character.codePointAt(0)) | 0;
  }
  return "lane-" + (Math.abs(hash) % 6);
}

function key(root, threadId, rowId) {
  return JSON.stringify([root, threadId, rowId]);
}

let closeTimer;
let lastOpenedAt = 0;

function cancelPendingClose() {
  clearTimeout(closeTimer);
  closeTimer = undefined;
}

function scheduleToggleClose() {
  if (Date.now() - lastOpenedAt < 320) return;
  if (closeTimer) {
    cancelPendingClose();
    return;
  }
  closeTimer = setTimeout(() => {
    closeTimer = undefined;
    selected = undefined;
    updateSelection();
  }, 220);
}

function removeReadDots() {
  for (const item of controls.values()) {
    const threadId = item.workflow ? item.workflowNode?.sessionId : item.session?.id;
    if (threadId && !unreadKeys.has(item.project.root + "\0" + threadId)) {
      item.row.querySelector(".unread-dot")?.remove();
    }
  }
}

function clearUnread(root, threadId) {
  if (!threadId || !unreadKeys.delete(root + "\0" + threadId)) return;
  removeReadDots();
  vscode.postMessage({ type: "markRead", root, threadId });
}

function select(project, threadId, rowId = "session", reveal = false) {
  clearUnread(project.root, threadId);
  if (!reveal && selected && selected.root === project.root && selected.threadId === threadId && selected.rowId === rowId) {
    scheduleToggleClose();
    return;
  }
  cancelPendingClose();
  lastOpenedAt = Date.now();
  const workflowNodeId = selected?.root === project.root && selected.threadId === threadId ? selected.workflowNodeId : undefined;
  selected = { root: project.root, threadId, rowId, workflowNodeId };
  updateSelection();
  if (reveal) selectedControl?.row.scrollIntoView({ block: "nearest" });
}

function applyCommanderHighlight() {
  for (const item of controls.values()) {
    item.row.classList.remove("commander-linked");
  }
  if (!selectedControl) return;
  if (selectedControl.commander) {
    const managed = new Set(selectedControl.commander.manages ?? []);
    if (!managed.size) return;
    for (const item of controls.values()) {
      if (item.workflow && item.project.root === selectedControl.project.root && item.workflowNode && managed.has(item.workflowNode.id)) {
        item.row.classList.add("commander-linked");
      }
    }
    return;
  }
  if (selectedControl.workflow && selectedControl.workflowNode) {
    const nodeId = selectedControl.workflowNode.id;
    for (const item of controls.values()) {
      if (item.commander && item.project.root === selectedControl.project.root && item.commander.manages?.includes(nodeId)) {
        item.row.classList.add("commander-linked");
      }
    }
  }
}

function updateSelection() {
  if (selectedControl) {
    selectedControl.row.classList.remove("selected");
    selectedControl.control.setAttribute("aria-pressed", "false");
    selectedControl.dot?.classList.remove("selected");
  }
  selectedControl = undefined;
  if (selected) {
    selectedControl = controls.get(key(selected.root, selected.threadId, selected.rowId))
      ?? controls.get(key(selected.root, selected.threadId, "session"));
  }
  if (selectedControl) {
    if (!selectedControl.workflow && !selectedControl.commander) selected.rowId = selectedControl.node.id;
    selectedControl.row.classList.add("selected");
    selectedControl.control.setAttribute("aria-pressed", "true");
    selectedControl.dot?.classList.add("selected");
  }
  applyCommanderHighlight();
  renderDetails();
  syncDurationTimer();
}

function renderDot(drawing, row, title, selectRow) {
  const main = row.kind === "session";
  const dot = svg("g", { class: "dot " + (row.status ?? row.result) + (main ? " major" : "") });
  const tooltip = svg("title");
  tooltip.textContent = title;
  dot.append(tooltip, svg("circle", { cx: row.x, cy: row.y, r: main ? 13 : 10, fill: "transparent" }));
  if (row.status === "running") {
    dot.append(svg("circle", { cx: row.x, cy: row.y, r: main ? 12 : 7, class: "pulse" }));
  }
  dot.append(
    svg("circle", { cx: row.x, cy: row.y, r: main ? 11.5 : 7.5, class: "ring" }),
    svg("circle", { cx: row.x, cy: row.y, r: main ? 8 : 4.5, class: "core" }),
  );
  dot.addEventListener("click", selectRow);
  drawing.append(dot);
  return dot;
}

function projectHeaderActions(project) {
  const actions = element("div", "project-header-actions");
  const rename = button("✎", "plain project-header-btn", event => {
    event.stopPropagation();
    vscode.postMessage({ type: "renameProject", root: project.root, currentLabel: project.label });
  });
  rename.title = "重命名显示标题（仅改插件别名，不动磁盘文件）";
  rename.setAttribute("aria-label", "Rename " + project.label);
  const copyPath = button("⧉", "plain project-header-btn", event => {
    event.stopPropagation();
    vscode.postMessage({ type: "copyText", text: project.root, notify: true });
  });
  copyPath.title = "复制项目完整路径";
  copyPath.setAttribute("aria-label", "Copy path for " + project.label);
  const reveal = button("↗", "plain project-header-btn", event => {
    event.stopPropagation();
    vscode.postMessage({ type: "revealInVSCode", root: project.root });
  });
  reveal.title = "在新 VS Code 窗口中打开此项目目录";
  reveal.setAttribute("aria-label", "Open " + project.label + " in VS Code");
  actions.append(rename, copyPath, reveal);
  if (project.writable) {
    const closeBtn = button("×", "plain project-header-btn project-close-btn", event => {
      event.stopPropagation();
      vscode.postMessage({ type: "closeProject", root: project.root });
    });
    closeBtn.title = "从插件中关闭/移除此项目（不删除本地文件）";
    closeBtn.setAttribute("aria-label", "Close " + project.label);
    actions.append(closeBtn);
  } else {
    const openBtn = button("+ Open", "plain project-header-btn project-open-btn", event => {
      event.stopPropagation();
      vscode.postMessage({ type: "openProject", root: project.root });
    });
    openBtn.title = "加入 Open Projects 以启用编辑、Todo 和通知";
    actions.append(openBtn);
  }
  return actions;
}

function renderProject(project) {
  const section = element("section", "project");
  const collapsed = collapsedProjects.has(project.root);
  if (collapsed) section.classList.add("collapsed");
  const byId = new Map(project.sessions.map(session => [session.id, session]));
  const childCounts = new Map();
  for (const session of project.sessions) {
    childCounts.set(session.parentId, (childCounts.get(session.parentId) ?? 0) + 1);
  }
  const heading = element("header", "project-header-bar");
  const sessionCount = project.rows.filter(row => row.kind === "session" && row.threadId !== "agy-main").length;
  const chevron = element("span", "project-chevron", collapsed ? "▸" : "▾");
  chevron.setAttribute("aria-hidden", "true");
  const topRow = element("div", "project-heading-row");
  topRow.append(chevron, element("h2", "", project.label), element("span", "project-count", countLabel(sessionCount, "session")));
  const toggle = button("", "project-toggle", () => {
    const nextCollapsed = !section.classList.contains("collapsed");
    section.classList.toggle("collapsed", nextCollapsed);
    chevron.textContent = nextCollapsed ? "▸" : "▾";
    toggle.setAttribute("aria-expanded", String(!nextCollapsed));
    if (nextCollapsed) collapsedProjects.add(project.root);
    else collapsedProjects.delete(project.root);
    saveViewOptions();
  });
  toggle.setAttribute("aria-expanded", String(!collapsed));
  toggle.append(topRow, element("div", "project-path", project.root));
  heading.append(toggle, projectHeaderActions(project));
  const graph = element("div", "project-graph");
  graph.style.minWidth = project.width + 76 + "px";
  const drawing = svg("svg", {
    class: "lanes", "aria-hidden": "true", width: project.width, height: project.height,
    viewBox: [0, 0, project.width, project.height].join(" "),
  });
  for (const edge of project.edges) {
    const color = edge.kind === "merge" ? "merged" : laneClass(edge.threadId);
    drawing.append(svg("path", { d: edge.path, class: "lane-line " + color }));
    if (edge.anchor) {
      drawing.append(svg("circle", { cx: edge.anchor.x, cy: edge.anchor.y, r: 3.5, class: "merge-anchor merged" }));
    }
  }

  const rows = element("div", "rows");
  for (const row of project.rows) {
    const session = byId.get(row.threadId);
    const phase = row.kind === "phase" ? session.phases[row.phaseNumber - 1] : undefined;
    const milestone = row.kind === "milestone" ? session.milestones.find(item => item.id === row.id) : undefined;
    const label = phase ? "Phase " + row.phaseNumber : milestone ? milestoneNames[milestone.kind] : session.title;
    const selectRow = () => select(project, session.id, row.id);
    const control = button("", "row-control", selectRow);
    control.setAttribute("aria-pressed", "false");
    const accessibleName = [label, row.primary, row.status ?? row.result, row.outcome?.replace("_", "-")].filter(Boolean).join(" · ");
    control.setAttribute("aria-label", accessibleName);
    const dot = renderDot(drawing, row, accessibleName, selectRow);
    const container = element("div", "row row-" + row.kind);
    if (session.archived) {
      container.classList.add("archived");
      dot.classList.add("archived");
    }
    container.style.height = row.height + "px";
    container.dataset.threadId = session.id;
    container.dataset.kind = row.kind;
    container.dataset.key = key(project.root, row.threadId, row.id);
    const badges = element("div", "badges");
    const text = element("div", "row-text");
    const header = element("div", "row-heading");
    if (row.kind === "session" && unreadKeys.has(project.root + "\0" + session.id)) {
      header.append(createUnreadDot(element));
    }
    const title = element("span", "row-title", label);
    title.title = label;
    header.append(title);
    if (row.kind === "session") {
      const branch = session.branch ?? session.gitBranch;
      if (branch) {
        const branchLabel = element("span", "badge branch", branch);
        branchLabel.title = branch;
        badges.append(branchLabel);
      }
      badges.append(element("span", "badge", countLabel(session.phases.length, "phase")));
      const children = childCounts.get(session.id);
      if (children) badges.append(element("span", "badge", countLabel(children, "agent")));
      badges.append(element("span", "badge", countLabel(session.files.length, "file")));
      if (session.phases.length || session.milestones.length) {
        const disclosure = button(row.expanded ? "▾" : "▸", "disclosure", () => {
          vscode.postMessage({ type: "expansion", action: "toggle", root: project.root, threadId: session.id });
        });
        disclosure.setAttribute("aria-expanded", String(row.expanded));
        disclosure.setAttribute("aria-label", (row.expanded ? "Collapse " : "Expand ") + session.title);
        container.append(disclosure);
      }
      header.append(statusLabel(row.status));
      if (row.outcome) header.append(outcomeLabel(row.outcome));
      if (session.archived) header.append(element("span", "badge archive-badge", "archived"));
      text.append(header, badges);
    } else {
      header.append(statusLabel(row.status ?? row.result));
      text.append(header);
      if (row.primary) {
        const primary = element("span", "row-excerpt", row.primary);
        primary.title = row.primary;
        text.append(primary);
      }
      if (row.conclusion) {
        const conclusion = element("span", "row-conclusion", "Reply · " + row.conclusion);
        conclusion.title = row.conclusion;
        text.append(conclusion);
      }
    }
    const metadata = element("span", "row-meta");
    const clock = element("span", "row-clock");
    const timing = phase ?? (row.kind === "session" ? session : undefined);
    if (timing) {
      const duration = durationLabel(timing);
      duration.title = phase ? "Phase duration" : "Active time";
      clock.append(duration);
    }
    clock.append(timeLabel(row.time));
    metadata.append(clock);
    if (phase) {
      const counts = element("span", "phase-counts");
      counts.append(
        element("span", "", countLabel(phase.files.length, "file")),
        element("span", "", countLabel(phase.commandCount, "command")),
      );
      metadata.append(counts);
    }
    control.append(text, metadata);
    container.append(control);
    controls.set(container.dataset.key, { node: row, row: container, control, dot, project, session, phase, milestone });
    rows.append(container);
  }
  graph.append(drawing, rows);
  section.append(heading, graph);
  return section;
}

function selectWorkflow(project, nodeId, { reveal = false, showOps = false } = {}) {
  const node = project.workflow.nodes.find(node => node.id === nodeId);
  const ops = node?.kind === "ops";
  clearUnread(project.root, node?.sessionId);
  const owner = ops ? project.layout.rows.find(row => row.opsIds.includes(nodeId))?.id ?? null : nodeId;
  if (!reveal && !showOps && !ops && selected && selected.root === project.root && selected.threadId === owner && selected.rowId === "workflow" && !selected.opsId) {
    scheduleToggleClose();
    return;
  }
  cancelPendingClose();
  lastOpenedAt = Date.now();
  selected = { root: project.root, threadId: owner, rowId: "workflow", opsId: ops ? nodeId : undefined };
  updateSelection();
  details.scrollTop = 0;
  if (reveal) selectedControl?.row.scrollIntoView({ block: "nearest", inline: "nearest" });
  if (showOps) {
    const section = details.querySelector(".workflow-ops");
    section?.focus({ preventScroll: true });
    section?.scrollIntoView({ block: "nearest" });
  }
}

function openWorkflowOps(id) {
  clearUnread(selected.root, selectedControl?.workflowNodes.get(id)?.sessionId);
  selected.opsId = id;
  updateSelection();
  details.scrollTop = 0;
  details.querySelector(".workflow-detail-header h2")?.focus({ preventScroll: true });
}

function selectCommander(project, commanderId, reveal = false) {
  if (!reveal && selected && selected.root === project.root && selected.threadId === commanderId && selected.rowId === "commander") {
    scheduleToggleClose();
    return;
  }
  cancelPendingClose();
  lastOpenedAt = Date.now();
  selected = { root: project.root, threadId: commanderId, rowId: "commander" };
  updateSelection();
  details.scrollTop = 0;
  if (reveal) selectedControl?.row.scrollIntoView({ block: "nearest", inline: "nearest" });
}

function renderWorkflowProject(project, showSource) {
  const helpers = { element, svg, button, statusLabel, outcomeLabel, timeLabel, countLabel, durationLabel, createUnreadDot };
  const list = renderWorkflow(
    project,
    helpers,
    (id, showOps) => selectWorkflow(project, id, { showOps }),
    showSource,
    {
      collapsed: collapsedProjects.has(project.root),
      unread: unreadKeys,
      settings: uiSettings,
      actions: projectHeaderActions(project),
      showRetiredCommanders: expandedRetiredCommanders.has(project.root),
      onSelectCommander: id => selectCommander(project, id),
      onToggleRetiredCommanders: expanded => {
        if (expanded) expandedRetiredCommanders.add(project.root);
        else expandedRetiredCommanders.delete(project.root);
        saveViewOptions();
      },
      onToggle: nextCollapsed => {
        if (nextCollapsed) collapsedProjects.add(project.root);
        else collapsedProjects.delete(project.root);
        saveViewOptions();
      },
      onJumpSpinoff: spinoff => vscode.postMessage({
        type: "jumpProjectWorkflow",
        targetRoot: spinoff.project,
        nodeId: spinoff.targetNodeId,
      }),
      onJumpOrigin: origin => vscode.postMessage({
        type: "jumpProjectWorkflow",
        targetRoot: origin.project,
        nodeId: origin.nodeId,
      }),
    },
  );
  const workflowNodes = new Map(project.workflow.nodes.map(node => [node.id, node]));
  const sessions = new Map(project.sessions.map(session => [session.id, session]));
  for (const { commander, row, control } of list.commanderItems ?? []) {
    const id = key(project.root, commander.id, "commander");
    row.dataset.key = id;
    const item = { commander, row, control, project, workflowNodes };
    controls.set(id, item);
    updateCommanderFeishuBadge(item);
  }
  for (const { node, row, control, dot, opsIds } of list.items) {
    const id = key(project.root, node?.id ?? null, "workflow");
    row.dataset.key = id;
    controls.set(id, { workflow: true, workflowNode: node, opsIds, row, control, dot, project, sessions, workflowNodes });
  }
  return list.section;
}

function applyWorkflowFocus() {
  const terms = workflowQuery.toLowerCase().trim().split(/\s+/).filter(Boolean);
  for (const { project, workflowNode: node, row, dot } of controls.values()) {
    if (!node) continue;
    const searchable = [project.label, node.id, node.title, node.stage, node.summary, node.status,
      node.outcome, node.outcome?.replace("_", "-"),
      ...(node.reviews ?? []).flatMap(r => [r.verdict, r.reviewer, r.summary]),
      ...(node.spinoffs ?? []).flatMap(s => [s.label, s.summary])].join(" ").toLowerCase();
    const dimmed = (activeWorkflow && !node.active) || !terms.every(term => searchable.includes(term));
    row.classList.toggle("dimmed", dimmed);
    dot.classList.toggle("dimmed", dimmed);
  }
}

function moveSelection(direction) {
  const rows = [...timeline.querySelectorAll(".project:not(.collapsed) .row[data-key]")];
  const current = rows.indexOf(selectedControl?.row);
  const hasMatch = rows.some(row => !row.classList.contains("dimmed"));
  const candidates = direction === 1 ? rows.slice(current + 1) : rows.slice(0, current < 0 ? rows.length : current).reverse();
  const target = candidates.find(row => !hasMatch || !row.classList.contains("dimmed"));
  const entry = controls.get(target?.dataset.key);
  if (!entry) return false;
  if (entry.workflow) selectWorkflow(entry.project, entry.workflowNode?.id ?? null, { reveal: true });
  else select(entry.project, entry.session.id, entry.node.id, true);
  details.scrollTop = 0;
  entry.control.focus({ preventScroll: true });
  return true;
}

function closeDetails(control) {
  selected = undefined;
  updateSelection();
  control.focus();
}

function detailSection(title, content) {
  const part = element("section", "detail-section");
  part.append(element("h3", "", title), content);
  return part;
}

function workflowContext(selection, node, isOps, hasSession) {
  const { project, workflowNodes, opsIds } = selection;
  const content = [];
  if (isOps) {
    const back = selection.workflowNode ? "Back to workflow node" : "Back to project ops";
    content.push(button(back, "link workflow-back", () => openWorkflowOps(undefined)));
  }

  if (node) {
    const badges = element("div", "detail-status");
    badges.append(element("span", "badge workflow-type", workflowKinds[node.kind]));
    const provider = providerBadgeInfo(node);
    if (provider) {
      const badge = element("span", "badge agent-badge agent-family-" + provider.family, provider.label);
      badge.title = provider.title;
      badges.append(badge);
    }
    if (node.stage) badges.append(element("span", "badge", node.stage));
    const range = phaseRangeLabel(node.phases);
    if (range) badges.append(element("span", "badge workflow-phase-range", range));
    if (node.status && !node.sessionId) badges.append(statusLabel(node.status));
    if (node.outcome && !hasSession) badges.append(outcomeLabel(node.outcome));
    const auditInfo = auditBadgeInfo(node.reviews);
    if (auditInfo) {
      const auditBadge = element("span", "badge audit-badge verdict-" + auditInfo.verdict, auditInfo.label);
      auditBadge.title = auditInfo.title;
      badges.append(auditBadge);
    }
    content.push(badges, detailSection("Summary", element("p", "", node.summary ?? "No summary recorded.")));

    if (node.reviews?.length) {
      const revList = element("ul", "workflow-links audit-review-list");
      for (const rev of node.reviews) {
        const item = element("li", "audit-review-item");
        const head = element("div", "audit-review-head");
        head.append(element("span", "badge audit-badge verdict-" + rev.verdict, rev.verdict));
        const who = [rev.reviewer, rev.model].filter(Boolean).join(" / ");
        if (who) head.append(element("span", "badge", who));
        if (rev.updatedAt) head.append(timeLabel(rev.updatedAt));
        item.append(head, element("p", "audit-review-summary", rev.summary));
        if (rev.sessionId) {
          const resumeCmd = "agy --resume " + rev.sessionId;
          const sessionRow = element("div", "audit-review-session-row");
          sessionRow.append(
            element("code", "audit-review-session", "auditor: " + rev.sessionId),
            button("Copy agy --resume", "plain audit-copy-resume", event => {
              vscode.postMessage({ type: "copyText", text: resumeCmd, notify: true });
              const btn = event.currentTarget;
              btn.textContent = "Copied";
              setTimeout(() => { btn.textContent = "Copy agy --resume"; }, 1800);
            }),
          );
          item.append(sessionRow);
        }
        revList.append(item);
      }
      content.push(detailSection("Blind Audit / Filter (" + node.reviews.length + ")", revList));
    }

    if (node.spinoffs?.length) {
      const spList = element("ul", "workflow-links spinoff-detail-list");
      for (const sp of node.spinoffs) {
        const item = element("li", "spinoff-detail-item");
        const head = element("div", "spinoff-detail-head");
        head.append(
          button("↗ " + sp.label, "link spinoff-detail-link", () => vscode.postMessage({
            type: "jumpProjectWorkflow",
            targetRoot: sp.project,
            nodeId: sp.targetNodeId,
          })),
        );
        if (sp.targetNodeId) head.append(element("span", "badge", sp.targetNodeId));
        item.append(head);
        if (sp.summary) item.append(element("p", "spinoff-detail-summary", sp.summary));
        spList.append(item);
      }
      content.push(detailSection("Spinoff sub-projects (" + node.spinoffs.length + ")", spList));
    }

    const upstream = element("ul", "workflow-links");
    const downstream = element("ul", "workflow-links");
    const references = element("ul", "workflow-links");
    for (const edge of project.workflow.edges) {
      if (edge.kind === "ops" || (edge.from !== node.id && edge.to !== node.id)) continue;
      const incoming = edge.to === node.id;
      const related = workflowNodes.get(incoming ? edge.from : edge.to);
      if (!related || related.id === node.id) continue;
      const item = element("li");
      item.append(button(related.title, "link", () => selectWorkflow(project, related.id, { reveal: true })),
        element("span", "badge", edge.label ?? edge.kind));
      (edge.kind === "ref" ? references : incoming ? upstream : downstream).append(item);
    }
    content.push(
      detailSection("Upstream inputs", upstream.childElementCount ? upstream : element("p", "", "None")),
      detailSection("Downstream branches", downstream.childElementCount ? downstream : element("p", "", "None")),
    );
    if (references.childElementCount) content.push(detailSection("References", references));

    if (node.sessionId) {
      const appearances = element("ul", "workflow-links");
      for (const other of project.layout.rows) {
        if (other.id === node.id || other.sessionId !== node.sessionId) continue;
        const item = element("li");
        item.append(button(other.title, "link", () => selectWorkflow(project, other.id, { reveal: true })));
        const range = phaseRangeLabel(other.phases);
        if (range) item.append(element("span", "badge workflow-phase-range", range));
        appearances.append(item);
      }
      if (appearances.childElementCount) content.push(detailSection("Other appearances in this session", appearances));
    }
  }

  if (!isOps && node) {
    const matchingCommanders = (project.workflow.commanders ?? []).filter(cmd => cmd.manages?.includes(node.id));
    if (matchingCommanders.length) {
      const cmdList = element("ul", "workflow-links");
      for (const cmd of matchingCommanders) {
        const item = element("li");
        item.append(
          button(cmd.title, "link", () => {
            if (cmd.status === "retired") {
              expandedRetiredCommanders.add(project.root);
              const block = selectedControl?.row.closest(".project")?.querySelector(".commander-block");
              block?.classList.add("show-retired");
            }
            selectCommander(project, cmd.id, true);
          }),
          element("span", "badge commander-status-badge status-" + cmd.status, cmd.role === "sub" ? "sub · " + cmd.status : cmd.status),
        );
        cmdList.append(item);
      }
      content.push(detailSection("Commanders", cmdList));
    }

    const linkedTodos = (project.todos ?? []).filter(todo => todo.workflowNodeId === node.id);
    const todoBox = element("div", "drawer-todos");
    if (linkedTodos.length) {
      const list = element("ul", "drawer-todo-list");
      for (const todo of linkedTodos) {
        const item = element("li", "drawer-todo-item" + (todo.status === "done" ? " done" : ""));
        const check = element("input");
        check.type = "checkbox";
        check.checked = todo.status === "done";
        check.addEventListener("change", () => vscode.postMessage({ type: "todoToggle", root: project.root, id: todo.id }));
        const text = element("span", "drawer-todo-title", todo.title);
        const pri = element("span", "badge todo-priority priority-" + todo.priority.toLowerCase(), todo.priority);
        item.append(check, pri, text);
        list.append(item);
      }
      todoBox.append(list);
    } else {
      todoBox.append(element("p", "", "No linked todos."));
    }
    if (project.writable) {
      todoBox.append(button("+ Add Todo", "plain drawer-todo-add", () =>
        vscode.postMessage({ type: "todoAddPrompt", root: project.root, workflowNodeId: node.id, workflowNodeTitle: node.title })));
    }
    content.push(detailSection("Linked Todos (" + linkedTodos.length + ")", todoBox));
  }

  if (!isOps && opsIds.length) {
    const list = element("ul", "workflow-links");
    for (const id of opsIds) {
      const ops = workflowNodes.get(id);
      if (!ops) continue;
      const item = element("li");
      item.append(button(ops.title, "link", () => openWorkflowOps(id)));
      if (ops.status) item.append(statusLabel(ops.status));
      if (ops.outcome) item.append(outcomeLabel(ops.outcome));
      list.append(item);
    }
    const section = detailSection("Auxiliary / Ops Sessions (" + opsIds.length + ")", list);
    section.classList.add("workflow-ops");
    section.tabIndex = -1;
    content.push(section);
  }
  return content;
}

const feishuSourceLabels = {
  commander: "独立绑定",
  project: "继承项目",
  global: "继承全局",
  muted: "已静音",
  unconfigured: "未配置",
};

function commanderFeishuState(project, commander) {
  return commander.conversationId && commanderFeishuStates[project.root + "\0" + commander.conversationId];
}

function updateCommanderFeishuBadge({ project, commander, control }) {
  const existing = control.querySelector(".commander-feishu-badge");
  const state = commanderFeishuState(project, commander);
  if (commander.status !== "active" || !notifySettings.feishuEnabled || !state
    || (!state.effectiveEnabled && state.source !== "muted")) {
    existing?.remove();
    return;
  }
  const badge = existing ?? element("span", "badge");
  badge.className = "badge commander-feishu-badge source-" + state.source;
  badge.textContent = state.source === "muted" ? "飞书 · 静音" : "飞书";
  badge.title = "Feishu Bot · " + feishuSourceLabels[state.source];
  if (!existing) control.append(badge);
}

function commanderFeishuSection(project, commander) {
  const state = commanderFeishuState(project, commander);
  if (!state) return undefined;
  const { scopeKey, ownBinding, projectBinding } = state;
  const form = element("div", "feishu-fields");
  const badge = element("span", "badge commander-feishu-badge source-" + state.source, feishuSourceLabels[state.source]);
  const summary = element("div", "feishu-bridge-heading");
  summary.append(badge);
  if (state.effectiveChatId) {
    const target = element("span", "settings-hint feishu-effective-chat", state.effectiveChatId);
    target.title = state.effectiveChatId;
    summary.append(target);
  }
  const draft = bindingDrafts.get(scopeKey) ?? {
    chatId: ownBinding?.chatId ?? "",
    enabled: ownBinding?.enabled ?? projectBinding?.enabled ?? true,
    label: ownBinding?.label || commander.title,
  };
  const chatLabel = element("label", "feishu-field");
  const chat = element("input");
  chat.type = "text";
  chat.autocomplete = "off";
  chat.spellcheck = false;
  chat.dataset.feishuField = "chat";
  chat.placeholder = "留空则继承全局默认";
  chat.value = draft.chatId;
  chatLabel.append(element("span", "", "Chat/Open ID"), chat);
  const enableLabel = element("label", "settings-check");
  const enabled = element("input");
  enabled.type = "checkbox";
  enabled.dataset.feishuField = "enabled";
  enabled.checked = draft.enabled;
  enableLabel.append(enabled, element("span", "", "启用飞书推送"));
  function rememberDraft() {
    bindingDrafts.set(scopeKey, { chatId: chat.value, enabled: enabled.checked, label: draft.label });
    reset.disabled = false;
  }
  chat.addEventListener("input", rememberDraft);
  enabled.addEventListener("change", rememberDraft);

  const actions = element("div", "feishu-actions");
  const busy = bindingPending.has(scopeKey);
  const testResult = commanderTests.get(scopeKey);
  const save = button("保存绑定", "feishu-primary", () => {
    rememberDraft();
    bindingPending.add(scopeKey);
    refreshCommanderFeishuSection();
    vscode.postMessage({ type: "updateFeishuBinding", scopeKey, binding: bindingDrafts.get(scopeKey) });
  });
  const reset = button("恢复默认", "secondary", () => {
    bindingPending.add(scopeKey);
    refreshCommanderFeishuSection();
    vscode.postMessage({ type: "updateFeishuBinding", scopeKey, binding: null });
  });
  const test = button(testResult?.pending ? "发送中…" : "发送测试卡片", "secondary", () => {
    commanderTests.set(scopeKey, { pending: true });
    refreshCommanderFeishuSection();
    const chatId = chat.value.trim();
    vscode.postMessage({
      type: "testFeishu", projectRoot: project.root, conversationId: commander.conversationId,
      ...(chatId ? { chatId } : {}),
    });
  });
  chat.disabled = enabled.disabled = save.disabled = busy;
  reset.disabled = busy || (!ownBinding && !bindingDrafts.has(scopeKey));
  test.disabled = busy || testResult?.pending === true;
  actions.append(save, reset, test);
  form.append(summary, chatLabel, enableLabel, actions);
  if (notifySettings.feishuMode === "webhook") {
    form.append(element("div", "settings-hint", "Webhook 模式使用全局 Webhook 接收端。"));
  }
  if (testResult && !testResult.pending) {
    form.append(element("div", "settings-hint", testResult.ok ? "测试卡片已发送。" : testResult.error || "测试失败。"));
  }
  const part = detailSection("Feishu Bot 联动", form);
  part.classList.add("commander-feishu");
  return part;
}

function refreshCommanderFeishuSection() {
  if (!selectedControl?.commander?.conversationId) return;
  const current = details.querySelector(".commander-feishu");
  const replacement = commanderFeishuSection(selectedControl.project, selectedControl.commander);
  if (current && replacement) {
    const active = document.activeElement;
    const field = current.contains(active) ? active.dataset.feishuField : undefined;
    const start = field === "chat" ? active.selectionStart : undefined;
    const end = field === "chat" ? active.selectionEnd : undefined;
    current.replaceWith(replacement);
    if (field) {
      const next = replacement.querySelector('[data-feishu-field="' + field + '"]');
      next?.focus({ preventScroll: true });
      if (field === "chat") next?.setSelectionRange(start, end);
    }
  } else if (replacement || current) {
    renderDetails();
  }
}

function acceptNotifyData(data, refreshExisting = true) {
  const oldCommanderStates = commanderFeishuStates;
  const oldEnabled = notifySettings.feishuEnabled;
  const oldMode = notifySettings.feishuMode;
  if (data.notifySettings) notifySettings = data.notifySettings;
  if (data.commanderFeishuStates) commanderFeishuStates = data.commanderFeishuStates;
  if (data.bridgeStatus) bridgeStatus = data.bridgeStatus;
  const changed = oldEnabled !== notifySettings.feishuEnabled || oldMode !== notifySettings.feishuMode
    || JSON.stringify(oldCommanderStates) !== JSON.stringify(commanderFeishuStates);
  if (changed && refreshExisting) {
    for (const item of controls.values()) {
      if (item.commander) updateCommanderFeishuBadge(item);
    }
    refreshCommanderFeishuSection();
  }
}

function renderDetails() {
  details.hidden = splitter.hidden = !selectedControl;
  if (!selectedControl) {
    details.replaceChildren();
    return;
  }
  const { project, node, phase, milestone, control, workflow, commander } = selectedControl;
  if (commander) {
    const header = element("div", "detail-header workflow-detail-header");
    const heading = element("h2", "", commander.title);
    heading.title = commander.title;
    const close = button("", "plain icon-button close-button", () => closeDetails(control));
    close.setAttribute("aria-label", "Close");
    close.title = "Close (Esc)";
    const closeIcon = svg("svg", { class: "icon", viewBox: "0 0 16 16", width: 15, height: 15, "aria-hidden": "true" });
    closeIcon.append(svg("path", { d: "M4 4l8 8M12 4l-8 8", fill: "none", stroke: "currentColor", "stroke-width": 1.6, "stroke-linecap": "round" }));
    close.append(closeIcon);
    header.append(heading, close);

    const badges = element("div", "detail-status");
    badges.append(
      element("span", "badge commander-role-badge role-" + commander.role, commander.role === "sub" ? "Sub-Commander" : "Commander"),
      element("span", "badge commander-status-badge status-" + commander.status, commander.status),
    );
    const content = [header, badges];
    const meta = element("dl", "metadata");
    if (commander.conversationId) {
      const dd = element("dd");
      dd.append(element("code", "", commander.conversationId));
      dd.append(button("Copy", "plain", event => {
        vscode.postMessage({ type: "copyText", text: commander.conversationId });
        event.currentTarget.textContent = "Copied";
      }));
      meta.append(element("dt", "", "Conversation ID"), dd);
    }
    if (commander.turnCount) {
      meta.append(element("dt", "", "Turns"), element("dd", "", String(commander.turnCount)));
    }
    if (commander.updatedAt) {
      meta.append(element("dt", "", "Updated"), element("dd", "", date(commander.updatedAt)?.toLocaleString() ?? "—"));
    }
    if (meta.childElementCount) content.push(meta);
    if (commander.conversationId) {
      const feishuSection = commanderFeishuSection(project, commander);
      if (feishuSection) content.push(feishuSection);
    }
    content.push(detailSection("Summary", element("p", "", commander.summary ?? "No summary recorded.")));

    const allCmds = project.workflow.commanders ?? [];
    const parentCmd = commander.parentId ? allCmds.find(c => c.id === commander.parentId) : undefined;
    const childCmds = allCmds.filter(c => c.parentId === commander.id);
    if (parentCmd || childCmds.length) {
      const lineage = element("ul", "workflow-links");
      if (parentCmd) {
        const li = element("li");
        li.append(button(parentCmd.title, "link", () => selectCommander(project, parentCmd.id, true)), element("span", "badge", "parent"));
        lineage.append(li);
      }
      for (const child of childCmds) {
        const li = element("li");
        li.append(button(child.title, "link", () => selectCommander(project, child.id, true)), element("span", "badge", child.role === "sub" ? "sub" : "handoff"));
        lineage.append(li);
      }
      content.push(detailSection("Commander Lineage", lineage));
    }

    const managedList = element("ul", "workflow-links");
    for (const nodeId of commander.manages ?? []) {
      const target = selectedControl.workflowNodes.get(nodeId);
      const li = element("li");
      if (target) {
        li.append(button(target.title, "link", () => selectWorkflow(project, target.id, { reveal: true })));
        if (target.stage) li.append(element("span", "badge", target.stage));
      } else {
        li.append(element("span", "", nodeId));
      }
      managedList.append(li);
    }
    content.push(detailSection("Managed Nodes (" + (commander.manages?.length ?? 0) + ")",
      managedList.childElementCount ? managedList : element("p", "", "None")));

    details.replaceChildren(...content);
    applyDrawerWidth();
    return;
  }
  const ops = workflow && selectedControl.opsIds.includes(selected.opsId) ? selectedControl.workflowNodes.get(selected.opsId) : undefined;
  const workflowNode = ops ?? selectedControl.workflowNode;
  const session = workflow ? selectedControl.sessions.get(workflowNode?.sessionId) : selectedControl.session;
  const label = workflow ? workflowNode?.title ?? "Workflow Ops"
    : phase ? "Phase " + node.phaseNumber : milestone ? milestoneNames[milestone.kind] : session.title;
  const header = element("div", "detail-header" + (workflow ? " workflow-detail-header" : ""));
  const heading = element("h2", "", label);
  heading.title = label;
  if (workflow) heading.tabIndex = -1;
  const close = button("", "plain icon-button close-button", () => closeDetails(control));
  close.setAttribute("aria-label", "Close");
  close.title = "Close (Esc)";
  const closeIcon = svg("svg", { class: "icon", viewBox: "0 0 16 16", width: 15, height: 15, "aria-hidden": "true" });
  closeIcon.append(svg("path", { d: "M4 4l8 8M12 4l-8 8", fill: "none", stroke: "currentColor", "stroke-width": 1.6, "stroke-linecap": "round" }));
  close.append(closeIcon);
  header.append(heading, close);
  const content = [header];
  const shortcuts = element("div", "actions drawer-shortcuts");
  if (workflowNode && project.workflow.source === "explicit") {
    shortcuts.append(button("Edit in workflow.json", "secondary", () => vscode.postMessage({
      type: "openWorkflowFile", root: project.root, nodeId: workflowNode.id,
    })));
  }
  if (session) {
    const interactive = Boolean(session.codexThread || session.agent === "agy");
    const navigate = (mode, nodeId) => vscode.postMessage({
      type: "navigateView", root: project.root, threadId: session.id, mode, nodeId,
    });
    if (workflow && interactive) {
      shortcuts.append(button("Open in Session Graph", "secondary", () => navigate("session", workflowNode.id)));
    } else if (!workflow && project.workflowSessionIds.includes(session.id)) {
      shortcuts.append(button("Show in Workflow Map", "secondary", () => navigate("workflow", selected.workflowNodeId)));
    }
    if (interactive) {
      shortcuts.append(button("Send prompt", "secondary", () => vscode.postMessage({
        type: "sendPrompt", root: project.root, threadId: session.id, title: session.title,
      })));
    }
  }
  if (shortcuts.childElementCount) content.push(shortcuts);
  if (workflow) content.push(...workflowContext(selectedControl, workflowNode, Boolean(ops), Boolean(session)));
  if (!session) {
    details.replaceChildren(...content);
    applyDrawerWidth();
    return;
  }
  const send = (type, fields = {}) => vscode.postMessage({ type, ...fields, root: project.root, threadId: session.id });
  const status = element("div", "detail-status");
  const execution = element("span", "status-dimension");
  execution.append(element("span", "status-dimension-label", "Execution"), statusLabel(session.status));
  const outcome = element("span", "status-dimension");
  const effectiveOutcome = workflow ? workflowNode?.outcome : session.outcome;
  outcome.append(element("span", "status-dimension-label", "Outcome"),
    effectiveOutcome ? outcomeLabel(effectiveOutcome) : element("span", "status-dimension-label", "—"));
  status.append(execution, outcome);
  if (session.archived) status.append(element("span", "badge archive-badge", "archived"));
  if (phase || milestone) {
    status.append(button(session.title, "link back-to-session", () => select(project, session.id, "session", true)));
  }
  const metadata = element("dl", "metadata");
  function field(label, value, code = false) {
    const term = element("dt", "", label);
    const definition = element("dd", "", code ? undefined : value);
    if (code) definition.append(element("code", "", value));
    metadata.append(term, definition);
    return definition;
  }
  const id = field(session.agent === "agy" ? "Conversation ID" : "Thread ID", session.id, true);
  id.append(button("Copy", "plain", event => {
    send("copyThread");
    event.currentTarget.textContent = "Copied";
  }));
  if (session.codexThread || session.agent === "agy") {
    const copyResume = button("Copy resume", "plain copy-resume", () => send("copyResume"));
    copyResume.dataset.threadId = session.id;
    id.append(copyResume);
  }
  const activeModel = session.model ?? workflowNode?.model;
  if (activeModel) {
    field("Model", activeModel, true);
  }
  if (phase) {
    field("Phase execution", phase.status);
    field("Duration").append(durationLabel(phase, "exact"));
    field("Started", date(phase.startedAt)?.toLocaleString() ?? "—");
    field("Updated", date(phase.updatedAt)?.toLocaleString() ?? "—");
    field("Commands", phase.commandCount);
  } else if (milestone) {
    field("Recorded result", milestone.result);
    field("Recorded", date(milestone.time)?.toLocaleString() ?? "—");
  } else {
    const activeTime = field("Active time");
    activeTime.append(durationLabel(session, "exact"));
    if (session.abortedMs > 0) {
      activeTime.append(element("span", "timing-note", " incl. " + formatDuration(session.abortedMs, "exact") + " aborted"));
    }
    field("Span", formatDuration(session.spanMs, "compact"));
    if (workflowNode?.phases && workflowNode.activeMs !== undefined) {
      field("Range active time").append(durationLabel(workflowNode, "exact"));
    }
    field("Branch", session.branch ?? session.gitBranch ?? "—", true);
    field("Git branch", session.gitBranch ?? "—", true);
    field("Commit", session.gitHead ?? "—", true);
    field("Messages", session.messageCount);
    if (workflow) {
      field("Commands", session.phases.reduce((total, item) => total + item.commandCount, 0));
      field("Files", session.files.length);
    }
    field("Updated", date(session.updatedAt)?.toLocaleString() ?? "—");
    if (session.archivedAt) field("Archived", date(session.archivedAt)?.toLocaleString() ?? "—");
  }

  if (workflow) {
    content.push(element("h3", "workflow-session-heading", "Session details"));
    if (session.title !== workflowNode?.title) content.push(element("p", "workflow-session-title", session.title));
  }
  content.push(status, metadata);
  function section(title, body) {
    content.push(detailSection(title, body));
  }

  function fileList(paths) {
    if (!paths.length) return element("p", "", "No patch paths recorded.");
    const files = element("ul");
    const root = project.root.replace(/[\\/]$/, "");
    for (const path of paths) {
      const label = path.startsWith(root + "/") || path.startsWith(root + "\\") ? path.slice(root.length + 1) : path;
      const item = element("li");
      const open = button(label, "link file", () => send("openFile", { path }));
      open.title = path;
      item.append(open);
      files.append(item);
    }
    return files;
  }

  if (phase) {
    section("Instruction", element("p", "", phase.instruction ?? "No user instruction recorded."));
    section("Assistant reply", element("p", "", phase.reply ?? phase.assistantOpening ?? "No assistant reply recorded."));
    if (phase.toolSummary) section("First tool activity", element("p", "", phase.toolSummary));
  } else if (milestone) {
    section("Ledger note", element("p", "", milestone.summary ?? "No note recorded."));
  } else {
    if (session.firstPrompt) {
      const prompt = element("details", "detail-section first-prompt");
      prompt.dataset.session = key(project.root, session.id, "session");
      const previous = details.querySelector(".first-prompt");
      prompt.open = previous?.dataset.session === prompt.dataset.session && previous.open;
      const text = element("p", "prompt-text", session.firstPrompt);
      text.tabIndex = 0;
      prompt.append(element("summary", "", "First prompt"), text);
      content.push(prompt);
    }
    section("Latest reply summary", element("p", "", session.summary ?? "No assistant reply recorded."));
    const children = project.sessions.filter(child => child.parentId === session.id);
    if (children.length) {
      const agents = element("ul");
      for (const child of children) {
        const item = element("li", "child-agent");
        const related = workflow && project.workflow.nodes.find(node => node.sessionId === child.id);
        const name = workflow && !related ? element("span", "", child.title)
          : button(child.title, "link", () => related ? selectWorkflow(project, related.id, { reveal: true }) : select(project, child.id, "session", true));
        item.append(name, statusLabel(child.status));
        if (child.outcome) item.append(outcomeLabel(child.outcome));
        agents.append(item);
      }
      section("Child agents", agents);
    }
  }

  if (!phase && !milestone) {
    const list = element("div", "workflow-phases");
    const sessionKey = key(project.root, session.id, "session");
    const range = workflowNode?.phases;
    const now = Date.now();
    const audit = auditPhases(session, now);
    const opened = new Set([...details.querySelectorAll(".workflow-phase[open]")]
      .filter(item => item.dataset.session === sessionKey).map(item => item.dataset.phase));
    session.phases.forEach((phase, index) => {
      const number = index + 1;
      const highlighted = range && number >= range[0] && number <= range[1];
      const item = element("details", "workflow-phase" + (highlighted ? " in-phase-range" : ""));
      item.dataset.session = sessionKey;
      item.dataset.phase = phase.id;
      item.open = opened.has(phase.id);
      const summary = element("summary", "", "Phase " + number + " ");
      if (highlighted) summary.title = "Included in " + phaseRangeLabel(range);
      summary.append(statusLabel(phase.status));
      const { percent, slowest } = audit[index];
      const metrics = element("span", "phase-metrics");
      const share = element("progress", "phase-share");
      share.max = 100;
      share.value = percent;
      share.title = "Share of session active time";
      share.setAttribute("aria-label", share.title);
      metrics.append(durationLabel(phase, "exact", now), share, element("span", "phase-percent", Math.round(percent) + "%"));
      if (slowest) metrics.append(element("span", "badge phase-slowest", "Slowest"));
      summary.append(metrics);
      item.append(summary,
        element("p", "", phase.instruction ?? phase.assistantOpening ?? phase.toolSummary ?? "No instruction recorded."),
        element("p", "", phase.reply ?? phase.assistantOpening ?? "No assistant reply recorded."),
        element("p", "", countLabel(phase.commandCount, "command")),
        element("p", "", countLabel(phase.files.length, "file")),
        fileList(phase.files));
      list.append(item);
    });
    section("Phases", list.childElementCount ? list : element("p", "", "No phases recorded."));
  }
  if (!milestone) {
    section("Changed files", fileList(phase?.files ?? session.files));
  }
  if (project.writable && session.id !== "agy-main") {
    const actions = element("div", "actions");
    actions.append(
      button("In Progress", "secondary primary", () => send("mark", { action: "in_progress" })),
      button("Merge", "secondary", () => send("mark", { action: "merge" })),
      button("Rework", "secondary", () => send("mark", { action: "rework" })),
      button("Park", "secondary", () => send("mark", { action: "park" })),
      button("Abandon", "secondary", () => send("mark", { action: "abandon" })),
      button("Clear mark", "secondary", () => send("mark", { action: "reset" })),
    );
    section("Ledger actions", actions);
  }
  details.replaceChildren(...content);
  applyDrawerWidth();
}

function drawerLimits() {
  const available = body.clientWidth;
  const max = Math.floor(Math.min(available * 0.7, Math.max(available - 170, available * 0.55)));
  return { min: Math.min(240, Math.max(0, max - 40)), max };
}

function applyDrawerWidth() {
  if (details.hidden) return;
  const { min, max } = drawerLimits();
  const width = Math.round(Math.max(min, Math.min(max, preferredWidth ?? 340)));
  details.style.width = width + "px";
  splitter.setAttribute("aria-valuemin", String(min));
  splitter.setAttribute("aria-valuemax", String(max));
  splitter.setAttribute("aria-valuenow", String(width));
}

function resizeDrawer(width) {
  const { min, max } = drawerLimits();
  preferredWidth = Math.round(Math.max(min, Math.min(max, width)));
  applyDrawerWidth();
}

function saveDrawerWidth() {
  vscode.setState({ ...vscode.getState(), drawerWidth: preferredWidth });
  vscode.postMessage({ type: "drawerWidth", width: preferredWidth });
}

splitter.addEventListener("pointerdown", event => {
  if (event.button !== 0 || drag) return;
  drag = { id: event.pointerId, x: event.clientX, width: details.getBoundingClientRect().width };
  splitter.focus({ preventScroll: true });
  splitter.setPointerCapture(event.pointerId);
  body.classList.add("resizing");
  event.preventDefault();
});
splitter.addEventListener("pointermove", event => {
  if (drag?.id === event.pointerId) resizeDrawer(drag.width + drag.x - event.clientX);
});
function endDrag(event) {
  if (drag?.id !== event.pointerId) return;
  drag = undefined;
  body.classList.remove("resizing");
  if (preferredWidth !== undefined) saveDrawerWidth();
}
splitter.addEventListener("pointerup", endDrag);
splitter.addEventListener("pointercancel", endDrag);
splitter.addEventListener("lostpointercapture", endDrag);
splitter.addEventListener("keydown", event => {
  const { min, max } = drawerLimits();
  const current = details.getBoundingClientRect().width;
  const step = event.shiftKey ? 48 : 16;
  const widths = { ArrowLeft: current + step, ArrowRight: current - step, Home: min, End: max };
  if (!Object.hasOwn(widths, event.key)) return;
  event.preventDefault();
  resizeDrawer(widths[event.key]);
  saveDrawerWidth();
});
new ResizeObserver(applyDrawerWidth).observe(body);

function setNotice(warnings) {
  notice.hidden = !warnings.length;
  if (!warnings.length) return;
  const list = element("ul");
  for (const warning of warnings) list.append(element("li", "", warning));
  notice.replaceChildren(list);
}

function setScope(allProjects) {
  workspace.setAttribute("aria-pressed", String(!allProjects));
  all.setAttribute("aria-pressed", String(allProjects));
}

function renderTodoProject(project) {
  const section = element("section", "project todo-project");
  const collapsed = collapsedProjects.has(project.root);
  if (collapsed) section.classList.add("collapsed");
  const allTodos = project.todos ?? [];
  const openCount = allTodos.filter(item => item.status !== "done").length;
  const heading = element("header", "project-header-bar");
  const chevron = element("span", "project-chevron", collapsed ? "▸" : "▾");
  chevron.setAttribute("aria-hidden", "true");
  const topRow = element("div", "project-heading-row");
  topRow.append(
    chevron,
    element("h2", "", project.label),
    element("span", "project-count", openCount + " open · " + allTodos.length + " total"),
  );
  const toggle = button("", "project-toggle", () => {
    const nextCollapsed = !section.classList.contains("collapsed");
    section.classList.toggle("collapsed", nextCollapsed);
    chevron.textContent = nextCollapsed ? "▸" : "▾";
    toggle.setAttribute("aria-expanded", String(!nextCollapsed));
    if (nextCollapsed) collapsedProjects.add(project.root);
    else collapsedProjects.delete(project.root);
    saveViewOptions();
  });
  toggle.setAttribute("aria-expanded", String(!collapsed));
  toggle.append(topRow, element("div", "project-path", project.root));
  heading.append(toggle, projectHeaderActions(project));
  section.append(heading);

  const bodyBox = element("div", "project-graph todo-body");
  if (project.writable) {
    const form = element("form", "todo-add-form");
    const input = element("input", "todo-input");
    input.type = "text";
    input.placeholder = "Add a todo for " + project.label + "…";
    input.maxLength = 300;
    const priSelect = element("select", "todo-select");
    for (const p of ["P0", "P1", "P2"]) {
      const opt = element("option", "", p);
      opt.value = p;
      if (p === "P1") opt.selected = true;
      priSelect.append(opt);
    }
    const nodeSelect = element("select", "todo-select todo-node-select");
    const noneOpt = element("option", "", "Link node (optional)");
    noneOpt.value = "";
    nodeSelect.append(noneOpt);
    for (const n of project.workflowNodes ?? []) {
      const opt = element("option", "", (n.stage ? "[" + n.stage + "] " : "") + n.title);
      opt.value = n.id;
      nodeSelect.append(opt);
    }
    const submit = element("button", "secondary", "Add");
    submit.type = "submit";
    form.addEventListener("submit", event => {
      event.preventDefault();
      const title = input.value.trim();
      if (!title) return;
      vscode.postMessage({
        type: "todoAdd",
        root: project.root,
        title,
        priority: priSelect.value,
        workflowNodeId: nodeSelect.value || undefined,
      });
      input.value = "";
    });
    form.append(input, priSelect, nodeSelect, submit);
    bodyBox.append(form);
  }

  const nodeById = new Map((project.workflowNodes ?? []).map(n => [n.id, n]));
  const needle = todoQuery.trim().toLowerCase();
  const visible = allTodos.filter(item => {
    if (todoFilter === "open" && item.status === "done") return false;
    if (todoFilter === "done" && item.status !== "done") return false;
    if (!needle) return true;
    const linkedTitle = item.workflowNodeId ? (nodeById.get(item.workflowNodeId)?.title ?? item.workflowNodeId) : "";
    return (item.title + "\n" + (item.note ?? "") + "\n" + linkedTitle + "\n" + item.priority + "\n" + item.status).toLowerCase().includes(needle);
  });

  if (!visible.length) {
    bodyBox.append(element("p", "todo-empty", allTodos.length ? "No todos match this filter." : "No todos yet."));
  } else {
    const list = element("ul", "todo-list");
    for (const item of visible) {
      const li = element("li", "todo-item status-" + item.status);
      const check = element("input", "todo-check");
      check.type = "checkbox";
      check.checked = item.status === "done";
      check.disabled = !project.writable;
      check.setAttribute("aria-label", "Toggle " + item.title);
      check.addEventListener("change", () => vscode.postMessage({ type: "todoToggle", root: project.root, id: item.id }));

      const main = element("div", "todo-main");
      const titleRow = element("div", "todo-title-row");
      titleRow.append(
        element("span", "badge todo-priority priority-" + item.priority.toLowerCase(), item.priority),
        element("span", "todo-title", item.title),
      );
      if (item.workflowNodeId) {
        const linked = nodeById.get(item.workflowNodeId);
        const label = linked ? (linked.stage ? linked.stage + " · " : "") + linked.title : item.workflowNodeId;
        const linkBtn = button(label, "badge todo-node-link", () =>
          vscode.postMessage({ type: "jumpWorkflowNode", root: project.root, nodeId: item.workflowNodeId }));
        linkBtn.title = "Jump to Workflow Map node";
        titleRow.append(linkBtn);
      }
      main.append(titleRow);
      if (item.note) {
        main.append(element("div", "todo-note", item.note));
      }

      const actions = element("div", "todo-actions");
      if (project.writable) {
        const statusSel = element("select", "todo-status-select");
        statusSel.setAttribute("aria-label", "Status for " + item.title);
        for (const st of ["todo", "doing", "blocked", "done"]) {
          const opt = element("option", "", st);
          opt.value = st;
          if (item.status === st) opt.selected = true;
          statusSel.append(opt);
        }
        statusSel.addEventListener("change", () =>
          vscode.postMessage({ type: "todoUpdate", root: project.root, id: item.id, patch: { status: statusSel.value } }));
        const editBtn = button("Edit", "plain todo-action", () => vscode.postMessage({ type: "todoEdit", root: project.root, id: item.id }));
        editBtn.title = "编辑待办标题与备注";
        const delBtn = button("×", "plain todo-action todo-delete", () => vscode.postMessage({ type: "todoDelete", root: project.root, id: item.id }));
        delBtn.title = "删除此待办";
        actions.append(statusSel, editBtn, delBtn);
      }
      li.append(check, main, actions);
      list.append(li);
    }
    bodyBox.append(list);
  }
  section.append(bodyBox);
  return section;
}

function rerenderTodoView() {
  if (viewOptions.mode !== "todo") return;
  timeline.replaceChildren(...lastTodoProjects.map(renderTodoProject));
  if (!lastTodoProjects.length) {
    timeline.append(element("p", "empty", "No projects available for todos."));
  }
}

function applyViewControls() {
  const workflow = viewOptions.mode === "workflow";
  const session = viewOptions.mode === "session";
  const todo = viewOptions.mode === "todo";
  sessionTab.setAttribute("aria-selected", String(session));
  workflowTab.setAttribute("aria-selected", String(workflow));
  todoTab.setAttribute("aria-selected", String(todo));
  sessionTab.tabIndex = session ? 0 : -1;
  workflowTab.tabIndex = workflow ? 0 : -1;
  todoTab.tabIndex = todo ? 0 : -1;
  timeline.setAttribute("aria-labelledby", workflow ? "workflow-tab" : session ? "session-tab" : "todo-tab");
  sessionTools.hidden = !session;
  workflowTools.hidden = !workflow;
  todoTools.hidden = !todo;
  todoFilterOpen.setAttribute("aria-pressed", String(todoFilter === "open"));
  todoFilterAll.setAttribute("aria-pressed", String(todoFilter === "all"));
  todoFilterDone.setAttribute("aria-pressed", String(todoFilter === "done"));
  search.placeholder = workflow ? "Search workflow" : session ? "Filter sessions" : "Search todos";
  search.setAttribute("aria-label", search.placeholder);
  workflowActive.setAttribute("aria-pressed", String(activeWorkflow));
  archiveToggle.checked = viewOptions.showArchived;
  const newest = viewOptions.order === "newest";
  workflowOrder.classList.toggle("is-reversed", newest);
  workflowOrder.setAttribute("aria-pressed", String(newest));
  workflowOrder.setAttribute("aria-label", newest ? "Order: Newest First" : "Order: Chronological");
  workflowOrder.title = newest ? "当前：最新优先 ↑（点击切换为演进顺序 ↓）" : "当前：演进顺序 ↓（点击切换为最新优先 ↑）";
}

function saveViewOptions() {
  vscode.setState({
    drawerWidth: preferredWidth,
    collapsedProjects: [...collapsedProjects],
    expandedRetiredCommanders: [...expandedRetiredCommanders],
    activeWorkflow,
    todoFilter,
    ...viewOptions,
  });
}

function changeView(changes) {
  if (changes.mode && changes.mode !== viewOptions.mode) {
    selected = undefined;
    updateSelection();
    search.value = changes.mode === "workflow" ? workflowQuery : changes.mode === "session" ? sessionQuery : todoQuery;
  }
  if (changes.mode || changes.order) timeline.scrollTop = 0;
  viewOptions = { ...viewOptions, ...changes };
  applyViewControls();
  saveViewOptions();
  vscode.postMessage({ type: "viewOptions", ...viewOptions });
}

window.addEventListener("message", ({ data }) => {
  if (data.type === "graph") {
    const active = document.activeElement;
    const activeKey = active?.closest("[data-key]")?.dataset.key;
    const wasDisclosure = active?.classList.contains("disclosure");
    const activeFeishuField = active?.closest(".commander-feishu") ? active.dataset.feishuField : undefined;
    const activeFeishuSelection = activeFeishuField === "chat" ? [active.selectionStart, active.selectionEnd] : undefined;
    const sameView = data.mode === viewOptions.mode && data.order === viewOptions.order;
    const prevTimelineTop = timeline.scrollTop;
    const prevTimelineLeft = timeline.scrollLeft;
    const prevDetailsTop = details.scrollTop;
    const prevSelectedKey = selected ? key(selected.root, selected.threadId, selected.rowId) : undefined;
    if (data.focus?.mode === "session") clearTimeout(searchTimer);
    if (!initialized || data.focus?.mode === "session") sessionQuery = data.query;
    if (!initialized || data.focus || data.mode !== viewOptions.mode) {
      search.value = data.mode === "workflow" ? workflowQuery : data.mode === "session" ? sessionQuery : todoQuery;
    }
    initialized = true;
    setScope(data.allProjects);
    if (data.mode !== viewOptions.mode) selected = undefined;
    viewOptions = { mode: data.mode, showArchived: data.showArchived, order: data.order };
    applyViewControls();
    if (data.focus?.root) collapsedProjects.delete(data.focus.root);
    saveViewOptions();
    const projects = data.projects;
    setNotifyButton(notifyToggle, data.notifyEnabled);
    if (data.uiSettings) uiSettings = data.uiSettings;
    acceptNotifyData(data, false);
    syncSettingsPanel();
    unreadKeys.clear();
    if (Array.isArray(data.unreadKeys)) {
      for (const item of data.unreadKeys) unreadKeys.add(item);
    }
    setNotice(data.warnings);
    controls.clear();
    if (data.mode === "todo") {
      lastTodoProjects = projects;
      rerenderTodoView();
    } else {
      if (data.mode === "workflow") lastWorkflowProjects = projects;
      timeline.replaceChildren(...projects.map(project =>
        data.mode === "workflow" ? renderWorkflowProject(project, project.workflow.source !== "explicit") : renderProject(project)));
      if (data.mode === "workflow") applyWorkflowFocus();
    }
    expandAll.disabled = !timeline.querySelector('.disclosure[aria-expanded="false"]');
    collapseAll.disabled = !timeline.querySelector('.disclosure[aria-expanded="true"]');
    if (!projects.length && data.mode !== "todo") {
      const message = data.mode === "workflow" ? "No workflows found in this scope."
        : data.query ? "No sessions match your filter." : "No sessions found in this scope.";
      timeline.append(element("p", "empty", message));
    }
    const focusProject = data.focus?.mode === "workflow" && projects.find(project => project.root === data.focus.root);
    if (focusProject) {
      selectWorkflow(focusProject, data.focus.nodeId, { reveal: true });
    } else {
      if (data.focus?.mode === "session") selected = { ...data.focus, rowId: "session" };
      updateSelection();
    }
    if (!data.focus && sameView) {
      timeline.scrollTop = prevTimelineTop;
      timeline.scrollLeft = prevTimelineLeft;
    }
    const nextSelectedKey = selected ? key(selected.root, selected.threadId, selected.rowId) : undefined;
    if (!data.focus && sameView && prevSelectedKey && prevSelectedKey === nextSelectedKey) {
      details.scrollTop = prevDetailsTop;
    }
    if (data.focus) {
      selectedControl?.row.scrollIntoView({ block: "nearest" });
      selectedControl?.control.focus({ preventScroll: true });
    } else if (activeFeishuField && prevSelectedKey === nextSelectedKey) {
      const field = details.querySelector('[data-feishu-field="' + activeFeishuField + '"]');
      field?.focus({ preventScroll: true });
      if (activeFeishuSelection) field?.setSelectionRange(...activeFeishuSelection);
    } else {
      const focused = controls.get(activeKey);
      (wasDisclosure ? focused?.row.querySelector(".disclosure") : focused?.control)?.focus({ preventScroll: true });
    }
  } else if (data.type === "notifyState") {
    setNotifyButton(notifyToggle, data.notifyEnabled);
    acceptNotifyData(data);
    if (!data.notifySettings) notifySettings = { ...notifySettings, enabled: Boolean(data.notifyEnabled) };
    syncSettingsPanel();
    unreadKeys.clear();
    for (const item of data.unreadKeys) unreadKeys.add(item);
    removeReadDots();
  } else if (data.type === "settingsState") {
    if (data.uiSettings) {
      uiSettings = data.uiSettings;
      rerenderWorkflowWithSettings();
    }
    acceptNotifyData(data);
    setNotifyButton(notifyToggle, notifySettings.enabled);
    syncSettingsPanel();
  } else if (data.type === "notifySettingsResult" && data.feishuSave) {
    feishuSaving = false;
    if (data.ok) feishuDirty = false;
    showFeishuActionResult(data.ok ? "飞书设置已保存。" : "保存失败，请检查 notify.json。");
    syncSettingsPanel();
  } else if (data.type === "feishuBindingResult") {
    bindingPending.delete(data.scopeKey);
    if (data.ok) bindingDrafts.delete(data.scopeKey);
    refreshCommanderFeishuSection();
  } else if (data.type === "feishuTestResult") {
    if (data.conversationId) {
      commanderTests.set("conversation:" + data.conversationId, data);
      refreshCommanderFeishuSection();
    } else {
      feishuTesting = false;
      showFeishuActionResult(data.ok ? "测试卡片已发送。" : data.error || "测试失败。");
      syncBridgeControls();
    }
  } else if (data.type === "bridgeStatus") {
    bridgeStatus = data.bridgeStatus;
    if (data.action && data.action === bridgeAction) {
      bridgeAction = undefined;
      showFeishuActionResult(data.ok === false ? data.error || "Bridge operation failed." : "");
    }
    syncBridgeControls();
  } else if (data.type === "copiedResume") {
    const copy = details.querySelector(".copy-resume");
    if (copy?.dataset.threadId === data.threadId && selectedControl?.project.root === data.root) copy.textContent = "Copied";
  } else if (data.type === "preferences") {
    if (preferredWidth === undefined && Number.isFinite(data.drawerWidth)) {
      preferredWidth = data.drawerWidth;
      applyDrawerWidth();
    }
    if (data.uiSettings) uiSettings = data.uiSettings;
    acceptNotifyData(data);
    syncSettingsPanel();
  } else if (data.type === "loading") {
    if (data.focus?.root) collapsedProjects.delete(data.focus.root);
    controls.clear();
    timeline.replaceChildren(element("p", "empty", viewOptions.mode === "workflow" ? "Loading workflows…" : "Loading sessions…"));
    expandAll.disabled = collapseAll.disabled = true;
    updateSelection();
  } else if (data.type === "error") {
    setNotice([data.message]);
  } else if (data.type === "refreshing" || data.type === "refreshed") {
    refresh.disabled = data.type === "refreshing";
    refresh.classList.toggle("spinning", refresh.disabled);
    refresh.title = refresh.disabled ? "Refreshing…" : "Refresh";
  }
});

workspace.addEventListener("click", () => {
  setScope(false);
  vscode.postMessage({ type: "scope", allProjects: false });
});
all.addEventListener("click", () => {
  setScope(true);
  vscode.postMessage({ type: "scope", allProjects: true });
});
openProjectBtn.addEventListener("click", () => vscode.postMessage({ type: "openProjectPrompt" }));
expandAll.addEventListener("click", () => vscode.postMessage({ type: "expansion", action: "expandAll" }));
collapseAll.addEventListener("click", () => vscode.postMessage({ type: "expansion", action: "collapseAll" }));
refresh.addEventListener("click", () => vscode.postMessage({ type: "refresh" }));
notifyToggle.addEventListener("click", () => vscode.postMessage({ type: "toggleNotify" }));
sessionTab.addEventListener("click", () => changeView({ mode: "session" }));
workflowTab.addEventListener("click", () => changeView({ mode: "workflow" }));
todoTab.addEventListener("click", () => changeView({ mode: "todo" }));
for (const [btn, val] of [[todoFilterOpen, "open"], [todoFilterAll, "all"], [todoFilterDone, "done"]]) {
  btn.addEventListener("click", () => {
    todoFilter = val;
    applyViewControls();
    saveViewOptions();
    rerenderTodoView();
  });
}
sessionTab.parentElement.addEventListener("keydown", event => {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  const next = event.key === "Home" ? workflowTab : event.key === "End" ? sessionTab
    : event.target === sessionTab ? workflowTab : sessionTab;
  next.click();
  next.focus();
});
archiveToggle.addEventListener("change", () => changeView({ showArchived: archiveToggle.checked }));
workflowActive.addEventListener("click", () => {
  activeWorkflow = !activeWorkflow;
  workflowActive.setAttribute("aria-pressed", String(activeWorkflow));
  saveViewOptions();
  applyWorkflowFocus();
});
workflowOrder.addEventListener("click", () => changeView({ order: viewOptions.order === "newest" ? "chronological" : "newest" }));
search.addEventListener("input", () => {
  if (viewOptions.mode === "workflow") {
    workflowQuery = search.value;
    applyWorkflowFocus();
    return;
  }
  if (viewOptions.mode === "todo") {
    todoQuery = search.value;
    rerenderTodoView();
    return;
  }
  sessionQuery = search.value;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => vscode.postMessage({ type: "query", query: sessionQuery }), 120);
});
document.addEventListener("keydown", event => {
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
  if (event.target instanceof Element && event.target.closest("input, textarea, select, [contenteditable]")) return;
  if (moveSelection(event.key === "ArrowDown" ? 1 : -1)) event.preventDefault();
});
function syncSettingsPanel() {
  setBadgeOpenai.checked = Boolean(uiSettings.badges?.openai);
  setBadgeGemini.checked = Boolean(uiSettings.badges?.gemini);
  setBadgeClaude.checked = Boolean(uiSettings.badges?.claude);
  setWfCommanders.checked = Boolean(uiSettings.workflow?.showCommanders);
  setWfAudit.checked = Boolean(uiSettings.workflow?.showAuditBadge);
  setWfPhaseRange.checked = Boolean(uiSettings.workflow?.showPhaseRange);
  setWfTiming.checked = Boolean(uiSettings.workflow?.showTiming);
  setNotifyEnabled.checked = Boolean(notifySettings.enabled);
  if (document.activeElement !== setNotifyMinSec) {
    setNotifyMinSec.value = String(notifySettings.minTurnSeconds ?? 20);
  }
  setNotifyMacos.checked = Boolean(notifySettings.macosEnabled);
  if (!feishuDirty && !feishuSaving) {
    setNotifyFeishu.checked = Boolean(notifySettings.feishuEnabled);
    feishuMode.value = notifySettings.feishuMode ?? "app";
    feishuDeliveryMode.value = notifySettings.feishuDeliveryMode ?? "thread";
    feishuDomain.value = notifySettings.feishuDomain ?? "feishu";
    feishuAppId.value = notifySettings.feishuAppId ?? "";
    feishuChatId.value = notifySettings.feishuDefaultChatId ?? "";
    feishuOpenIds.value = (notifySettings.feishuAllowedOpenIds ?? []).join(", ");
    feishuAutoStart.checked = Boolean(notifySettings.feishuAutoStartBridge);
    feishuAppSecret.placeholder = notifySettings.feishuHasAppSecret ? "已配置（留空保持不变）" : "App Secret";
    feishuWebhookUrl.placeholder = notifySettings.feishuWebhookConfigured ? "已配置（留空保持不变）" : "Webhook URL";
    feishuWebhookSecret.placeholder = notifySettings.feishuHasWebhookSecret ? "已配置（留空保持不变）" : "Webhook Secret";
    clearFeishuCredentials();
    for (const [event, input] of Object.entries(feishuEventFields)) input.checked = Boolean(notifySettings.feishuNotifyEvents?.[event]);
  }
  setNotifyFeishuHint.textContent = notifySettings.feishuConfigured ? "" : "· 未配置";
  syncFeishuMode();
  syncBridgeControls();
}

function setSettingsOpen(open) {
  settingsPopover.hidden = !open;
  settingsToggle.setAttribute("aria-expanded", String(open));
  if (open) {
    syncSettingsPanel();
    vscode.postMessage({ type: "feishuBridgeAction", action: "refreshStatus" });
  } else {
    feishuDirty = false;
    clearFeishuCredentials();
  }
}

function rerenderWorkflowWithSettings() {
  if (viewOptions.mode !== "workflow" || !lastWorkflowProjects.length) return;
  const prevTop = timeline.scrollTop;
  const prevLeft = timeline.scrollLeft;
  controls.clear();
  timeline.replaceChildren(...lastWorkflowProjects.map(project =>
    renderWorkflowProject(project, project.workflow.source !== "explicit")));
  applyWorkflowFocus();
  updateSelection();
  timeline.scrollTop = prevTop;
  timeline.scrollLeft = prevLeft;
}

function patchUiSettings(patch) {
  uiSettings = {
    badges: { ...uiSettings.badges, ...(patch.badges ?? {}) },
    workflow: { ...uiSettings.workflow, ...(patch.workflow ?? {}) },
  };
  rerenderWorkflowWithSettings();
  vscode.postMessage({ type: "updateUiSettings", patch });
}

function patchNotifySettings(patch) {
  notifySettings = { ...notifySettings, ...patch };
  if (typeof patch.enabled === "boolean") setNotifyButton(notifyToggle, patch.enabled);
  vscode.postMessage({ type: "updateNotifySettings", patch });
}

settingsToggle.addEventListener("click", event => {
  event.stopPropagation();
  setSettingsOpen(settingsPopover.hidden);
});
settingsClose.addEventListener("click", () => setSettingsOpen(false));
document.addEventListener("click", event => {
  if (settingsPopover.hidden) return;
  if (event.target instanceof Node && (settingsPopover.contains(event.target) || settingsToggle.contains(event.target))) return;
  setSettingsOpen(false);
});
setBadgeOpenai.addEventListener("change", () => patchUiSettings({ badges: { openai: setBadgeOpenai.checked } }));
setBadgeGemini.addEventListener("change", () => patchUiSettings({ badges: { gemini: setBadgeGemini.checked } }));
setBadgeClaude.addEventListener("change", () => patchUiSettings({ badges: { claude: setBadgeClaude.checked } }));
setWfCommanders.addEventListener("change", () => patchUiSettings({ workflow: { showCommanders: setWfCommanders.checked } }));
setWfAudit.addEventListener("change", () => patchUiSettings({ workflow: { showAuditBadge: setWfAudit.checked } }));
setWfPhaseRange.addEventListener("change", () => patchUiSettings({ workflow: { showPhaseRange: setWfPhaseRange.checked } }));
setWfTiming.addEventListener("change", () => patchUiSettings({ workflow: { showTiming: setWfTiming.checked } }));
setNotifyEnabled.addEventListener("change", () => patchNotifySettings({ enabled: setNotifyEnabled.checked }));
setNotifyMinSec.addEventListener("change", () => {
  const val = Math.max(0, Math.min(3600, Math.round(Number(setNotifyMinSec.value) || 0)));
  setNotifyMinSec.value = String(val);
  patchNotifySettings({ minTurnSeconds: val });
});
setNotifyMacos.addEventListener("change", () => patchNotifySettings({ macosEnabled: setNotifyMacos.checked }));
function clearFeishuCredentials() {
  feishuAppSecret.value = feishuWebhookUrl.value = feishuWebhookSecret.value = "";
  clearFeishuAppSecret.checked = clearFeishuWebhookUrl.checked = clearFeishuWebhookSecret.checked = false;
}

function syncFeishuMode() {
  feishuAppFields.hidden = feishuMode.value !== "app";
  feishuWebhookFields.hidden = feishuMode.value !== "webhook";
}

function showFeishuActionResult(message) {
  feishuActionResult.textContent = message;
  feishuActionResult.hidden = !message;
}

function syncBridgeControls() {
  const status = bridgeStatus;
  const state = status?.state ?? "checking";
  const labels = {
    connected: "Connected", starting: "Starting…", stopped: "Stopped", error: "Error",
    missing_deps: "Missing dependencies", not_configured: "Not configured", checking: "Checking…",
  };
  bridgeDot.className = "bridge-dot state-" + state;
  bridgeLabel.textContent = "Bridge · " + (labels[state] ?? state)
    + (status?.pid ? " · PID " + status.pid : "")
    + (status?.messagesHandled ? " · " + status.messagesHandled + " messages" : "");
  bridgeError.textContent = status?.lastError || (status && !status.scriptInstalled ? "未安装 feishu_bridge.py，请先安装通知 Hook。" : "");
  bridgeError.hidden = !bridgeError.textContent;
  const running = Boolean(status?.pid);
  const busy = Boolean(bridgeAction);
  bridgeToggle.textContent = running ? "Stop" : "Start";
  bridgeToggle.disabled = busy || (!running && (feishuDirty || !status?.depsInstalled || !status.scriptInstalled || state === "not_configured"));
  bridgeRestart.hidden = !running;
  bridgeRestart.disabled = busy || feishuDirty || notifySettings.feishuMode !== "app";
  bridgeInstall.hidden = !status || (status.depsInstalled && state !== "error");
  bridgeInstall.disabled = busy || running;
  bridgeRefresh.disabled = busy;
  feishuFields.disabled = feishuSaving;
  feishuSave.disabled = feishuSaving || !feishuDirty;
  feishuSave.textContent = feishuSaving ? "Saving…" : "Save Feishu";
  feishuTest.disabled = feishuDirty || feishuSaving || feishuTesting || !notifySettings.feishuConfigured;
  feishuTest.textContent = feishuTesting ? "Sending…" : "Send Test";
}

function runBridgeAction(action) {
  bridgeAction = action;
  showFeishuActionResult(action === "installDeps" ? "Installing SDK…" : "");
  syncBridgeControls();
  vscode.postMessage({ type: "feishuBridgeAction", action });
}

function markFeishuDirty() {
  feishuDirty = true;
  syncFeishuMode();
  syncBridgeControls();
}
feishuFields.addEventListener("input", markFeishuDirty);
feishuFields.addEventListener("change", markFeishuDirty);
feishuSave.addEventListener("click", () => {
  const patch = {
    feishuEnabled: setNotifyFeishu.checked,
    feishuMode: feishuMode.value,
    feishuNotifyEvents: Object.fromEntries(Object.entries(feishuEventFields).map(([event, input]) => [event, input.checked])),
  };
  if (patch.feishuMode === "app") {
    Object.assign(patch, {
      feishuDeliveryMode: feishuDeliveryMode.value,
      feishuDomain: feishuDomain.value,
      feishuAppId: feishuAppId.value,
      feishuDefaultChatId: feishuChatId.value,
      feishuAllowedOpenIds: feishuOpenIds.value.split(/[,，\s]+/).map(value => value.trim()).filter(Boolean),
      feishuAutoStartBridge: feishuAutoStart.checked,
      feishuClearAppSecret: clearFeishuAppSecret.checked,
    });
    if (feishuAppSecret.value) patch.feishuAppSecret = feishuAppSecret.value;
  } else {
    patch.feishuClearWebhookSecret = clearFeishuWebhookSecret.checked;
    if (feishuWebhookSecret.value) patch.feishuWebhookSecret = feishuWebhookSecret.value;
    if (clearFeishuWebhookUrl.checked || feishuWebhookUrl.value) {
      patch.feishuWebhookUrl = clearFeishuWebhookUrl.checked ? "" : feishuWebhookUrl.value;
    }
  }
  feishuSaving = true;
  clearFeishuCredentials();
  showFeishuActionResult("");
  syncBridgeControls();
  vscode.postMessage({ type: "updateNotifySettings", patch, feishuSave: true });
});
bridgeToggle.addEventListener("click", () => runBridgeAction(bridgeStatus?.pid ? "stop" : "start"));
bridgeRestart.addEventListener("click", () => runBridgeAction("restart"));
bridgeInstall.addEventListener("click", () => runBridgeAction("installDeps"));
bridgeRefresh.addEventListener("click", () => runBridgeAction("refreshStatus"));
feishuTest.addEventListener("click", () => {
  feishuTesting = true;
  showFeishuActionResult("");
  syncBridgeControls();
  vscode.postMessage({ type: "testFeishu" });
});
settingsOpenNotify.addEventListener("click", () => {
  setSettingsOpen(false);
  vscode.postMessage({ type: "openNotifyConfig" });
});
settingsReset.addEventListener("click", () => vscode.postMessage({ type: "resetUiSettings" }));

document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !settingsPopover.hidden) {
    setSettingsOpen(false);
    settingsToggle.focus();
    return;
  }
  if (event.key === "Escape" && selectedControl && document.activeElement !== search) {
    closeDetails(selectedControl.control);
  }
});
timeline.addEventListener("dblclick", event => {
  cancelPendingClose();
  const row = event.target?.closest?.("[data-key]");
  if (!row) return;
  const entry = controls.get(row.dataset.key);
  if (!entry) return;
  const title = entry.commander ? entry.commander.title : entry.workflow ? entry.workflowNode?.title : entry.session?.title;
  const id = entry.commander
    ? (entry.commander.conversationId ?? entry.commander.id)
    : entry.workflow ? (entry.workflowNode?.sessionId ?? entry.workflowNode?.id) : entry.session?.id;
  if (!title) return;
  const text = id ? title + "[" + id + "]" : title;
  vscode.postMessage({ type: "copyText", text, notify: true });
});
document.addEventListener("visibilitychange", syncDurationTimer);
applyViewControls();
vscode.postMessage({ type: "ready", ...viewOptions });
