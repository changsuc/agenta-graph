export const workflowKinds = { plan: "Plan", session: "Session", merge: "Merge", milestone: "Milestone", ops: "Ops" };

export function providerBadgeInfo(node) {
  if (!node) return undefined;
  const agent = node.agent;
  const model = typeof node.model === "string" ? node.model.trim() : "";
  if (agent === "agy") {
    if (/claude/i.test(model)) {
      return { label: "C", family: "claude", title: "Claude" + (model ? " (" + model + ")" : "") };
    }
    if (/gpt|openai|codex/i.test(model)) {
      return { label: "O", family: "openai", title: "OpenAI" + (model ? " (" + model + ")" : "") };
    }
    if (/gemini/i.test(model)) {
      return { label: "G", family: "gemini", title: "Gemini" + (model ? " (" + model + ")" : "") };
    }
    return { label: "G", family: "gemini", title: "Agy / Gemini" + (model ? " (" + model + ")" : "") };
  }
  if (agent === "codex" || node.sessionId) {
    return { label: "O", family: "openai", title: "OpenAI / Codex" + (model ? " (" + model + ")" : "") };
  }
  return undefined;
}

export function phaseRangeLabel(range) {
  if (!range) return undefined;
  const [start, end] = range;
  return start === end ? "P" + start : "P" + start + "–P" + end;
}

const auditVerdictMeta = {
  pass: { prefix: "✓", text: "audited" },
  caution: { prefix: "!", text: "caution" },
  rework: { prefix: "↻", text: "rework" },
  override: { prefix: "≠", text: "override" },
};

export function auditBadgeInfo(reviews) {
  if (!Array.isArray(reviews) || !reviews.length) return undefined;
  const latest = reviews[reviews.length - 1];
  const meta = auditVerdictMeta[latest.verdict] ?? { prefix: "·", text: latest.verdict };
  const suffix = reviews.length > 1 ? " ×" + reviews.length : "";
  const who = [latest.reviewer, latest.model].filter(Boolean).join(" / ");
  return {
    verdict: latest.verdict,
    label: meta.prefix + " " + meta.text + suffix,
    title: "盲审过滤（" + (who || "blind-audit") + "）：" + latest.summary,
  };
}

function applyBranchColor(element, { wave, shade }) {
  if (wave === undefined) return;
  element.classList.add("workflow-wave-" + (wave % 6), "workflow-shade-" + Math.min(shade, 3));
  if (shade >= 3) {
    element.style.setProperty("--workflow-shade-mix", (100 - 100 / (shade - 1)) + "%");
  }
}

function drawNode(svg, row, options = {}) {
  const { x, y } = row;
  const terminal = row.kind !== "merge" && row.kind !== "plan" &&
    (row.outcome === "abandoned" || row.outcome === "parked") ? row.outcome : undefined;
  const provider = providerBadgeInfo(row);
  const node = svg("g", { class: "workflow-dot kind-" + row.kind
    + (row.agent === "agy" ? " agent-agy" : "")
    + (provider ? " agent-family-" + provider.family : "")
    + (row.archived ? " archived" : "")
    + (terminal ? " outcome-" + terminal : "") });
  applyBranchColor(node, row);
  if (row.revisit) {
    const arrow = svg("path", {
      class: "workflow-revisit",
      d: "M " + (x - 19) + " " + y + " H " + (x - 9) + " m -3 -3 l 3 3 -3 3",
    });
    const title = svg("title");
    title.textContent = "复访此前会话的新阶段（Revisit）";
    arrow.append(title);
    node.append(arrow);
  }
  if (row.spinoffs?.length) {
    const spinoffGroup = svg("g", { class: "workflow-spinoff-arrow" });
    spinoffGroup.append(
      svg("rect", {
        x: x + 7,
        y: y - 8,
        width: 16,
        height: 16,
        class: "workflow-spinoff-hit",
      }),
      svg("path", {
        class: "workflow-spinoff-path",
        d: "M " + (x + 8) + " " + y + " H " + (x + 19) + " m -3 -3 l 3 3 -3 3",
      }),
    );
    const spTitle = svg("title");
    spTitle.textContent = row.spinoffs.length === 1
      ? "派生独立子项目：" + row.spinoffs[0].label + "（点击跳转）"
      : "派生 " + row.spinoffs.length + " 个独立子项目：" + row.spinoffs.map(s => s.label).join("、") + "（点击跳转首个）";
    spinoffGroup.append(spTitle);
    spinoffGroup.addEventListener("click", event => {
      event.stopPropagation();
      options.onJumpSpinoff?.(row.spinoffs[0], row);
    });
    node.append(spinoffGroup);
  }
  if (terminal === "abandoned") {
    const d = "M " + (x - 5) + " " + (y - 5) + " l 10 10 M " + (x + 5) + " " + (y - 5) + " l -10 10";
    node.append(svg("path", { d, class: "workflow-terminal-halo" }),
      svg("path", { d, class: "workflow-terminal-mark" }));
  } else if (terminal === "parked") {
    node.append(svg("circle", { cx: x, cy: y, r: 6.5, class: "workflow-pause-ring" }),
      svg("path", {
        d: "M " + (x - 2) + " " + (y - 3) + " v 6 M " + (x + 2) + " " + (y - 3) + " v 6",
        class: "workflow-terminal-mark",
      }));
  } else if (row.kind === "merge") {
    node.append(svg("path", { d: "M " + row.x + " " + (row.y - 7) + " l 7 7 -7 7 -7 -7 Z", class: "workflow-core" }));
  } else if (row.kind === "milestone") {
    node.append(svg("rect", { x: row.x - 5, y: row.y - 5, width: 10, height: 10, rx: 1, class: "workflow-core" }));
  } else if (row.kind === "session" && row.agent === "agy") {
    node.append(svg("path", {
      d: "M " + x + " " + (y - 6.5) + " L " + (x + 1.9) + " " + (y - 1.9)
        + " L " + (x + 6.5) + " " + y + " L " + (x + 1.9) + " " + (y + 1.9)
        + " L " + x + " " + (y + 6.5) + " L " + (x - 1.9) + " " + (y + 1.9)
        + " L " + (x - 6.5) + " " + y + " L " + (x - 1.9) + " " + (y - 1.9) + " Z",
      class: "workflow-core agy-star-node",
    }));
  } else {
    node.append(svg("circle", { cx: row.x, cy: row.y, r: row.kind === "plan" ? 4 : 5, class: "workflow-core" }));
    if (row.kind === "plan") node.append(svg("circle", { cx: row.x, cy: row.y, r: 8, class: "workflow-ring" }));
  }
  const tip = svg("title");
  tip.textContent = terminal === "abandoned" ? "死路 / 淘汰分支（Abandoned）"
    : terminal === "parked" ? "暂搁置分支（Parked）"
      : row.kind === "plan" ? "总方案 / 规划节点（Plan）"
        : row.kind === "merge" ? "逻辑合并 / 决策节点（Merge）"
          : row.kind === "milestone" ? "里程碑 / 封板节点（Milestone）"
            : provider ? (provider.title + " 执行会话（Session）")
              : "执行节点（Session）";
  node.append(tip);
  return node;
}

function drawCommanderStar(svg, role, status) {
  const icon = svg("svg", {
    class: "commander-star role-" + role + " status-" + status,
    viewBox: "0 0 16 16",
    width: 15,
    height: 15,
  });
  const tip = svg("title");
  tip.textContent = status === "retired"
    ? "已交接的历史指挥官（Agy 会话）：点击查看历史管辖节点"
    : role === "sub"
      ? "活跃子指挥官（Agy 子统筹）：点击高亮所管辖节点"
      : "活跃主指挥官（Agy 会话）：点击高亮所管辖节点";
  icon.append(tip);
  // Crisp 4-point sparkle star (✦ solid for main/retired, ✧ hollow/smaller for sub)
  icon.append(svg("path", {
    d: role === "sub"
      ? "M8 2.2 L9.5 6.5 L13.8 8 L9.5 9.5 L8 13.8 L6.5 9.5 L2.2 8 L6.5 6.5 Z"
      : "M8 1.2 L9.9 6.1 L14.8 8 L9.9 9.9 L8 14.8 L6.1 9.9 L1.2 8 L6.1 6.1 Z",
    class: "commander-star-shape",
  }));
  return icon;
}

function renderCommanders(project, { element, svg, button, timeLabel, countLabel }, options) {
  const list = project.workflow.commanders ?? [];
  if (!list.length) return { block: undefined, commanderItems: [] };
  const active = list.filter(item => item.status === "active")
    .sort((a, b) => Number(a.role === "sub") - Number(b.role === "sub"));
  const retired = list.filter(item => item.status === "retired");
  const showRetired = Boolean(options.showRetiredCommanders);
  const block = element("div", "commander-block" + (showRetired ? " show-retired" : ""));
  const commanderItems = [];

  const makeRow = (commander, isRetired) => {
    const row = element("div", "row commander-row role-" + commander.role + " status-" + commander.status + (isRetired ? " is-retired" : ""));
    row.dataset.commanderId = commander.id;
    const control = button("", "workflow-row-control commander-row-control", () => options.onSelectCommander?.(commander.id));
    control.setAttribute("aria-pressed", "false");
    control.setAttribute("aria-label", commander.title);
    const starWrap = element("span", "commander-rail" + (commander.role === "sub" ? " is-sub" : ""));
    starWrap.append(drawCommanderStar(svg, commander.role, commander.status));
    const roleBadge = element("span", "badge commander-role-badge role-" + commander.role, commander.role === "sub" ? "Sub-Cmd" : "Commander");
    roleBadge.title = commander.role === "sub" ? "子指挥官（负责局部支线统筹的 Agy 会话）" : "主指挥官（负责项目总统筹的 Agy 会话）";
    const title = element("span", "workflow-title", commander.title);
    const updated = commander.updatedAt ? timeLabel(commander.updatedAt) : undefined;
    title.title = updated?.title ? commander.title + "\n" + updated.title : commander.title;
    control.append(starWrap, roleBadge, title);
    const statusBadge = element("span", "badge commander-status-badge status-" + commander.status, commander.status);
    statusBadge.title = commander.status === "active" ? "当前存活指挥官" : "已交接的历史指挥官";
    control.append(statusBadge);
    if (commander.manages?.length) {
      const managesBadge = element("span", "badge commander-manages-badge", countLabel(commander.manages.length, "node"));
      managesBadge.title = "当前管辖 " + commander.manages.length + " 个工作流节点（点击高亮）";
      control.append(managesBadge);
    }
    row.append(control);
    const hint = element("span", "workflow-hint");
    if (commander.turnCount) hint.append(element("span", "row-duration", countLabel(commander.turnCount, "turn")));
    if (updated?.title) hint.append(updated);
    if (hint.childElementCount) row.append(hint);
    commanderItems.push({ commander, row, control });
    return row;
  };

  for (const commander of active) block.append(makeRow(commander, false));
  if (retired.length) {
    const retiredList = element("div", "commander-retired-list");
    for (const commander of retired) retiredList.append(makeRow(commander, true));
    const toggle = button((showRetired ? "▾ " : "▸ ") + retired.length + " retired", "plain commander-retired-toggle", () => {
      const next = !block.classList.contains("show-retired");
      block.classList.toggle("show-retired", next);
      toggle.textContent = (next ? "▾ " : "▸ ") + retired.length + " retired";
      toggle.setAttribute("aria-expanded", String(next));
      options.onToggleRetiredCommanders?.(next);
    });
    toggle.setAttribute("aria-expanded", String(showRetired));
    block.append(toggle, retiredList);
  }
  return { block, commanderItems };
}

export function renderWorkflow(project, { element, svg, button, statusLabel, outcomeLabel, timeLabel, countLabel, durationLabel, createUnreadDot }, select, showSource, options = {}) {
  const { workflow, layout } = project;
  const settings = options.settings ?? {};
  const badgePrefs = {
    openai: settings.badges?.openai ?? false,
    gemini: settings.badges?.gemini ?? true,
    claude: settings.badges?.claude ?? true,
  };
  const wfPrefs = {
    showCommanders: settings.workflow?.showCommanders ?? true,
    showAuditBadge: settings.workflow?.showAuditBadge ?? true,
    showPhaseRange: settings.workflow?.showPhaseRange ?? true,
    showTiming: settings.workflow?.showTiming ?? true,
  };
  const collapsed = Boolean(options.collapsed);
  const section = element("section", "project workflow-project" + (collapsed ? " collapsed" : ""));
  const heading = element("header", "workflow-heading project-header-bar");
  const chevron = element("span", "project-chevron", collapsed ? "▸" : "▾");
  chevron.setAttribute("aria-hidden", "true");
  const topRow = element("div", "project-heading-row");
  topRow.append(chevron, element("h2", "", project.label));
  if (showSource && workflow.source !== "explicit") {
    topRow.append(element("span", "badge source-badge", "Auto-inferred"));
  }
  topRow.append(element("span", "project-count", countLabel(layout.rows.length, "step")));
  const toggle = button("", "project-toggle", () => {
    const nextCollapsed = !section.classList.contains("collapsed");
    section.classList.toggle("collapsed", nextCollapsed);
    chevron.textContent = nextCollapsed ? "▸" : "▾";
    toggle.setAttribute("aria-expanded", String(!nextCollapsed));
    options.onToggle?.(nextCollapsed);
  });
  toggle.setAttribute("aria-expanded", String(!collapsed));
  toggle.append(topRow, element("div", "project-path", project.root));
  heading.append(toggle);
  if (options.actions) heading.append(options.actions);
  if (workflow.origin) {
    const originBar = element("div", "workflow-origin-bar");
    const originLink = button(
      "← 来自 " + workflow.origin.label + " · " + workflow.origin.nodeId,
      "link workflow-origin-link",
      () => options.onJumpOrigin?.(workflow.origin),
    );
    originLink.title = "返回来源主项目 " + workflow.origin.label + " 的节点 " + workflow.origin.nodeId;
    originBar.append(originLink);
    heading.append(originBar);
  }
  section.append(heading);

  const { block: commanderBlock, commanderItems } = wfPrefs.showCommanders
    ? renderCommanders(project, { element, svg, button, timeLabel, countLabel }, options)
    : { block: undefined, commanderItems: [] };
  if (commanderBlock) section.append(commanderBlock);

  const items = [];
  if (layout.unattachedOps.length) {
    const control = button("+" + layout.unattachedOps.length + " ops", "badge ops-badge", () => select(null, true));
    const group = element("div", "workflow-orphan");
    group.append(control);
    section.append(group);
    items.push({ row: group, control, opsIds: layout.unattachedOps });
  }
  if (!layout.rows.length) return { section, items, commanderItems };

  const graph = element("div", "project-graph workflow-graph");
  graph.style.minWidth = layout.width + 142 + "px";
  const drawing = svg("svg", {
    class: "lanes workflow-lines", width: layout.width, height: layout.height,
    viewBox: [0, 0, layout.width, layout.height].join(" "), "aria-hidden": "true",
  });
  for (const edge of layout.lines) {
    const line = svg("path", { class: "lane-line" + (edge.lane === 0 ? " workflow-spine" : ""), d: edge.path });
    applyBranchColor(line, edge);
    drawing.append(line);
  }

  const rows = element("div", "rows workflow-rows");
  for (const node of layout.rows) {
    const row = element("div", "row workflow-row kind-" + node.kind + (node.agent === "agy" ? " agent-agy" : ""));
    row.dataset.nodeId = node.id;
    row.dataset.lane = node.lane;
    row.style.height = layout.rowHeight + "px";
    if (node.archived) row.classList.add("archived");
    const control = button("", "workflow-row-control", () => select(node.id));
    control.setAttribute("aria-pressed", "false");
    control.setAttribute("aria-label", node.title);
    const stage = node.stage ?? (["plan", "merge", "milestone"].includes(node.kind) ? workflowKinds[node.kind] : undefined);
    const title = element("span", "workflow-title", node.title);
    const updated = node.updatedAt ? timeLabel(node.updatedAt) : undefined;
    title.title = updated?.title ? node.title + "\n" + updated.title : node.title;
    if (stage) control.append(element("span", "badge workflow-stage", stage));
    const provider = providerBadgeInfo(node);
    if (provider && badgePrefs[provider.family] !== false) {
      const agentBadge = element("span", "badge agent-badge agent-family-" + provider.family, provider.label);
      agentBadge.title = provider.title;
      control.append(agentBadge);
    }
    if (node.sessionId && options.unread?.has(project.root + "\0" + node.sessionId)) {
      control.append(createUnreadDot(element));
    }
    control.append(title);
    const range = wfPrefs.showPhaseRange ? phaseRangeLabel(node.phases) : undefined;
    if (range) {
      const rangeBadge = element("span", "badge workflow-phase-range", range);
      rangeBadge.title = "绑定该会话的 Phase 区间：" + range;
      control.append(rangeBadge);
    }
    if (node.status && (!node.sessionId || node.status === "running" || node.status === "aborted")) {
      control.append(statusLabel(node.status));
    }
    if (node.outcome) control.append(outcomeLabel(node.outcome));
    const audit = wfPrefs.showAuditBadge ? auditBadgeInfo(node.reviews) : undefined;
    if (audit) {
      const auditEl = element("span", "badge audit-badge verdict-" + audit.verdict, audit.label);
      auditEl.title = audit.title;
      control.append(auditEl);
    }
    if (node.archived) {
      const arch = element("span", "badge archive-badge", "archived");
      arch.title = "该会话已在 Codex 中归档";
      control.append(arch);
    }
    if (node.refIds.length) {
      const refs = element("span", "badge workflow-ref", node.refIds.length === 1 ? "ref" : node.refIds.length + " refs");
      refs.title = "存在 " + node.refIds.length + " 条跨分支参考引用（点击在右侧抽屉查看）";
      control.append(refs);
    }
    row.append(control);

    if (node.spinoffs?.length) {
      for (const spinoff of node.spinoffs) {
        const spBtn = button("↗ " + spinoff.label, "badge spinoff-badge", event => {
          event.stopPropagation();
          options.onJumpSpinoff?.(spinoff, node);
        });
        spBtn.title = "跳转到派生独立子项目 " + spinoff.label + (spinoff.summary ? "\n" + spinoff.summary : "");
        spBtn.setAttribute("aria-label", "Open spinoff project " + spinoff.label);
        row.append(spBtn);
      }
    }

    if (node.opsIds.length) {
      const ops = button("+" + node.opsIds.length + " ops", "badge ops-badge", () => select(node.id, true));
      ops.title = "包含 " + node.opsIds.length + " 个折叠的排障/辅助会话（点击展开查看）";
      ops.setAttribute("aria-label", "Show " + node.opsIds.length + " ops for " + node.title);
      row.append(ops);
    }
    if (wfPrefs.showTiming) {
      const hint = element("span", "workflow-hint");
      if (node.activeMs !== undefined) {
        const duration = durationLabel(node);
        duration.title = "Active time";
        hint.append(duration);
      }
      if (updated?.title) hint.append(updated);
      if (hint.childElementCount) row.append(hint);
    }

    const dot = drawNode(svg, node, options);
    dot.addEventListener("click", () => select(node.id));
    drawing.append(dot);
    rows.append(row);
    items.push({ node, row, control, dot, opsIds: node.opsIds });
  }
  graph.append(drawing, rows);
  section.append(graph);
  return { section, items, commanderItems };
}
