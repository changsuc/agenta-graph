const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { mkdtemp, mkdir, writeFile, readFile, appendFile, readdir, rm, stat, symlink, utimes } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { delimiter, dirname, join, resolve } = require("node:path");
const { test } = require("node:test");
const { resolveCodexBinary, resumeCommand, agyResumeCommand } = require("../out/codex");
const { GraphLoader, appendDisposition, ledgerPath } = require("../out/loader");
const { layoutProject } = require("../out/layout");
const { displayTitle, firstSentence } = require("../out/model");
const { readAgyTranscript, readRollout } = require("../out/telemetry");
const { bindWorkflow, enrichCommanders, findWorkflowNodeLine, inferWorkflow, layoutWorkflow, readWorkflow, resolveGraphFocus } = require("../out/workflow");
const { deliverExternalNotification, detectSessionTransitions, notifySettingsView, readNotifyConfig, resolveCommanderFeishuState, sendFeishuTestNotification, sessionStatuses, setNotifyEnabled, unreadKey, updateFeishuBinding, updateNotifyConfig } = require("../out/notify");
const { FeishuBridgeManager } = require("../out/feishuBridge");
const { FeishuTerminalInjector } = require("../out/terminalInjector");
const { closeManagedProject, normalizeManagedProjects, openManagedProject, resolveActiveRoots } = require("../out/projects");
const { defaultUiSettings, mergeUiSettings, normalizeUiSettings } = require("../out/settings");
const { addTodo, deleteTodo, readTodos, sortTodos, toggleTodoDone, updateTodo } = require("../out/todo");

const script = resolve(__dirname, "../scripts/dump_codex_state.py");
const minute = n => "2026-01-01T00:" + String(n).padStart(2, "0") + ":00.000Z";
const jsonl = records => records.map(record => JSON.stringify(record)).join("\n") + "\n";
const row = (n, type, payload) => ({ timestamp: minute(n), type, payload });
const task = (n, type, turn_id, extra) => row(n, "event_msg", { type, turn_id, ...extra });

async function injectionFixture(t, overrides = {}) {
  const inboxDir = await mkdtemp(join(tmpdir(), "feishu-inbox-test-"));
  t.after(() => rm(inboxDir, { recursive: true, force: true }));
  const req = { id: "request", conversation_id: "conversation", agy_pid: 123, ancestor_pids: [123, 456],
    text: "  2\r\nContinue\n\nwith this  ", created_at: Date.now() / 1000, ...overrides };
  const requestPath = join(inboxDir, `${req.id}.json`);
  const ackPath = join(inboxDir, `${req.id}.ack.json`);
  await writeFile(requestPath, JSON.stringify(req), { mode: 0o600 });
  return { inboxDir, req, requestPath, ackPath };
}

test("Feishu terminal injector claims matching PID, pastes text, then submits and acknowledges", async t => {
  const { inboxDir, ackPath } = await injectionFixture(t);
  const calls = [];
  const terminal = { name: "Commander", processId: Promise.resolve(456), sendText: (...args) => calls.push(args) };
  const injector = new FeishuTerminalInjector({ inboxDir, getTerminals: () => [terminal], delayFn: async ms => {
    calls.push(ms);
    assert.deepEqual(await readdir(inboxDir), ["request.claimed"]);
    assert.equal((await stat(join(inboxDir, "request.claimed"))).mode & 0o777, 0o600);
  } });
  t.after(() => injector.dispose());
  await injector.sweep();
  assert.deepEqual(calls, [["2 Continue with this", false], 120, ["", true]]);
  assert.deepEqual(JSON.parse(await readFile(ackPath, "utf8")), { ok: true, terminalName: "Commander", pid: 456 });
  assert.deepEqual(await readdir(inboxDir), ["request.ack.json"]);
  assert.equal((await stat(ackPath)).mode & 0o777, 0o600);
  assert.equal((await stat(inboxDir)).mode & 0o777, 0o700);
});

test("Feishu terminal injector leaves another window's request untouched", async t => {
  const { inboxDir, requestPath, req } = await injectionFixture(t);
  const before = await stat(requestPath);
  const injector = new FeishuTerminalInjector({ inboxDir, getTerminals: () => [
    { name: "Other", processId: Promise.resolve(999), sendText: () => assert.fail("wrong terminal") },
    { name: "Unavailable", processId: Promise.resolve(undefined), sendText: () => assert.fail("unknown PID") },
    { name: "Wrong type", processId: Promise.resolve("456"), sendText: () => assert.fail("non-integer PID") },
  ] });
  t.after(() => injector.dispose());
  await injector.sweep();
  assert.deepEqual(JSON.parse(await readFile(requestPath, "utf8")), req);
  assert.equal((await stat(requestPath)).mtimeMs, before.mtimeMs);
  assert.deepEqual(await readdir(inboxDir), ["request.json"]);
});

test("Feishu terminal injector removes expired requests and abandoned protocol files", async t => {
  const { inboxDir } = await injectionFixture(t, { created_at: Date.now() / 1000 - 16 });
  for (const name of ["old.claimed", "old.ack.json", "old.ack.json.tmp"]) {
    const path = join(inboxDir, name);
    await writeFile(path, "{}");
    const expired = new Date(Date.now() - 61_000);
    await utimes(path, expired, expired);
  }
  const injector = new FeishuTerminalInjector({ inboxDir, getTerminals: () => [
    { name: "Commander", processId: Promise.resolve(456), sendText: () => assert.fail("expired request") },
  ] });
  t.after(() => injector.dispose());
  await injector.sweep();
  assert.deepEqual(await readdir(inboxDir), []);
});

test("Feishu terminal injector resolves multi-window atomic rename races exactly once", async t => {
  const { inboxDir, ackPath } = await injectionFixture(t);
  const calls = [];
  let arrivals = 0;
  let release;
  const bothReady = new Promise(resolve => { release = resolve; });
  const injectors = ["First", "Second"].map(name => new FeishuTerminalInjector({
    inboxDir, delayFn: async () => {}, getTerminals: () => {
      arrivals += 1;
      if (arrivals === 2) release(456);
      return [{ name, processId: bothReady, sendText: (...args) => calls.push([name, ...args]) }];
    },
  }));
  t.after(() => injectors.forEach(injector => injector.dispose()));
  await Promise.all(injectors.map(injector => injector.sweep()));
  assert.equal(arrivals, 2);
  assert.equal(calls.length, 2);
  const winner = calls[0][0];
  assert.deepEqual(calls, [[winner, "2 Continue with this", false], [winner, "", true]]);
  assert.deepEqual(JSON.parse(await readFile(ackPath, "utf8")), { ok: true, terminalName: winner, pid: 456 });
  assert.deepEqual(await readdir(inboxDir), ["request.ack.json"]);
});

test("Feishu terminal injector acknowledges a send failure and disposes cleanly", async t => {
  const { inboxDir, ackPath, requestPath, req } = await injectionFixture(t);
  const injector = new FeishuTerminalInjector({ inboxDir, getTerminals: () => [
    { name: "Closed", processId: Promise.resolve(456), sendText: () => { throw new Error("terminal closed"); } },
  ] });
  t.after(() => injector.dispose());
  await injector.sweep();
  assert.deepEqual(JSON.parse(await readFile(ackPath, "utf8")), { ok: false, terminalName: "Closed", pid: 456, error: "terminal closed" });
  injector.dispose();
  await writeFile(requestPath, JSON.stringify(req));
  await injector.sweep();
  assert.deepEqual(JSON.parse(await readFile(requestPath, "utf8")), req);
});

test("Feishu terminal injector does not deadlock on unfocused terminals with pending processId", async t => {
  const { inboxDir, ackPath } = await injectionFixture(t);
  const calls = [];
  const hungTerminal = { name: "RevivedUnfocused", processId: new Promise(() => {}), sendText: () => assert.fail("hung terminal") };
  const liveTerminal = { name: "LiveAgy", processId: Promise.resolve(456), sendText: (...args) => calls.push(args) };
  const injector = new FeishuTerminalInjector({
    inboxDir,
    pidTimeoutMs: 30,
    delayFn: async () => {},
    getTerminals: () => [hungTerminal, liveTerminal],
  });
  t.after(() => injector.dispose());
  await injector.sweep();
  assert.deepEqual(calls, [["2 Continue with this", false], ["", true]]);
  assert.deepEqual(JSON.parse(await readFile(ackPath, "utf8")), { ok: true, terminalName: "LiveAgy", pid: 456 });
});

async function fixture(t) {
  const directory = await mkdtemp(join(tmpdir(), "agy-codex-graph-test-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const root = join(directory, "work");
  const other = join(directory, "workshop");
  const codex = join(directory, "codex");
  const workerCwd = join(directory, "worker-checkout");
  await Promise.all([root, other, codex, workerCwd].map(path => mkdir(path)));
  const rollout = join(codex, "rollout-top.jsonl");
  const worker = join(codex, "rollout-worker.jsonl");
  const db = join(codex, "state_5.sqlite");
  const rows = [
    ["top", "vscode", join(root, "src"), "Implement&#x20;parser &amp; reader", rollout, null, "feature", "feedface"],
    ["worker", "subagent", workerCwd, "Test file reader", worker, null, null, null],
    ["nested", JSON.stringify({ subagent: { thread_spawn: { parent_thread_id: "worker" } } }), workerCwd, "Check malformed input", null, null, null, null],
    ["column-child", "worker", workerCwd, "Validate metadata", null, "top", null, null],
    ["other", "vscode", other, "Separate project", null, null, null, null],
    ["unrelated", "exec", root, "Background task", null, null, null, null],
  ];
  execFileSync("python3", ["-c", [
    "import json, sqlite3, sys",
    "with sqlite3.connect(sys.argv[1]) as db:",
    "    db.execute('CREATE TABLE threads(id, source, cwd, title, rollout_path, parent_thread_id, git_branch, git_sha, created_at)')",
    "    db.executemany('INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1767225600)', json.loads(sys.argv[2]))",
    "    db.execute('CREATE TABLE thread_spawn_edges(parent_thread_id, child_thread_id)')",
    "    db.execute(\"INSERT INTO thread_spawn_edges VALUES ('top', 'worker')\")",
  ].join("\n"), db, JSON.stringify(rows)]);
  await writeFile(rollout, jsonl([
    row(1, "event_msg", { type: "user_message", message: "Implement the parser. Include empty input." }),
    task(2, "task_started", "turn-1"),
    row(3, "response_item", { type: "message", role: "user", content: "Implement the parser. Include empty input." }),
    row(4, "response_item", {
      type: "custom_tool_call", name: "apply_patch",
      input: "*** Begin Patch\n*** Update File: ../parser.ts\n*** Move to: ../src/parser.ts\n*** End Patch",
    }),
    row(4, "response_item", {
      type: "function_call", name: "apply_patch",
      arguments: JSON.stringify({ patch: "*** Begin Patch\n*** Add File: ../reader.ts\n*** End Patch" }),
    }),
    row(5, "response_item", { type: "message", role: "assistant", content: [{ type: "output_text", text: "Initial result." }] }),
    task(5, "item_completed", "turn-1", { item: { id: "command-1", type: "CommandExecution", command: ["npm", "run", "compile"] } }),
    task(6, "task_complete", "turn-1", { last_agent_message: "Implemented the parser." }),
    task(9, "task_started", "turn-2"),
    row(9, "response_item", { type: "function_call", name: "exec_command", arguments: "{\"cmd\":\"npm test\"}" }),
    task(10, "turn_aborted", "turn-2"),
  ]) + "{partial");
  await writeFile(worker, jsonl([
    task(3, "task_started", "worker-turn"),
    row(4, "response_item", { type: "message", role: "assistant", phase: "commentary", content: "Checking input." }),
    row(5, "event_msg", { type: "item_completed", item: { type: "fileChange", changes: [{ path: "reader.test.ts" }] } }),
  ]));
  return { root, other, codex, db, workerCwd, worker, loader: new GraphLoader(script, codex) };
}

test("prefers the final desktop rename, honors explicit ledger titles, and shortens SQLite fallbacks", async t => {
  const { root, codex, db, loader } = await fixture(t);
  const index = join(codex, "session_index.jsonl");
  await writeFile(index, jsonl([
    { id: "top", thread_name: "Old desktop title", updated_at: minute(5) },
    { id: "worker", thread_name: "Old worker title" },
    { id: "top", thread_name: "Parser&#x20;experiment &amp; tests", updated_at: minute(3) },
    { id: "worker", thread_name: " " },
  ]) + "{partial");
  const prompt = "Validate the generated records. ".repeat(70).trim();
  execFileSync("python3", ["-c", [
    "import sqlite3, sys",
    "with sqlite3.connect(sys.argv[1]) as db:",
    "    db.execute('ALTER TABLE threads ADD COLUMN first_user_message')",
    "    db.execute(\"UPDATE threads SET title = ?, first_user_message = ? WHERE id = 'nested'\", (sys.argv[2], sys.argv[2]))",
  ].join("\n"), db, prompt]);
  const options = { workspaceRoots: [root] };
  let data = await loader.load(options);
  assert.deepEqual(data.warnings, []);
  let [project] = data.projects;
  let top = project.sessions.find(session => session.id === "top");
  assert.equal(top.title, "Parser experiment & tests");
  assert.equal(project.sessions.find(session => session.id === "worker").title, "Test file reader");
  const nested = project.sessions.find(session => session.id === "nested");
  assert.equal(Array.from(nested.title).length, 90);
  assert.ok(nested.title.endsWith("…"));
  assert.equal(nested.firstPrompt, prompt);
  await appendDisposition(project, top, "rework");
  await appendFile(index, "\n" + jsonl([{ id: "top", thread_name: "Latest desktop rename" }]));
  [project] = (await loader.load(options)).projects;
  top = project.sessions.find(session => session.id === "top");
  assert.equal(top.title, "Latest desktop rename");
  await appendFile(ledgerPath(root), jsonl([
    { ts: minute(5), event: "spawn", thread_id: "top", title: "Explicit ledger title" },
  ]));
  [project] = (await loader.load(options)).projects;
  assert.equal(project.sessions.find(session => session.id === "top").title, "Explicit ledger title");
});

test("skips injected user content and retains the full first human prompt", async t => {
  const { worker, workerCwd } = await fixture(t);
  const prompt = "Check the actual inputs.\n" + "Keep the complete instruction. ".repeat(70).trim();
  await writeFile(worker, jsonl([
    task(1, "task_started", "first"),
    row(2, "response_item", { type: "message", role: "user", content: [
      { text: "# AGENTS.md instructions for /tmp/work\n<INSTRUCTIONS>Injected rules</INSTRUCTIONS>" },
      { text: "<environment_context>Injected workspace</environment_context>" },
    ] }),
    task(2, "user_message", "first", { message: "<permissions instructions>\nInjected permissions" }),
    task(2, "user_message", "first", { message: "  <collaboration_mode>Injected mode</collaboration_mode>" }),
    task(2, "item_completed", "first", { item: { type: "UserMessage", content: [
      { text: "<INSTRUCTIONS>Injected rules</INSTRUCTIONS>" }, { text: prompt },
    ] } }),
    task(3, "task_complete", "first"),
  ]));
  const telemetry = await readRollout(worker, workerCwd);
  assert.equal(telemetry.phases.length, 1);
  assert.equal(firstSentence(telemetry.phases[0].instruction), "Check the actual inputs.");
  assert.equal(telemetry.firstPrompt, prompt);
  assert.ok(telemetry.phases[0].instruction.length < telemetry.firstPrompt.length);
});

test("keeps a detached list number with its first meaningful sentence", () => {
  assert.equal(firstSentence("1\\.\n\nCheck the parser. Then update tests."), "1. Check the parser.");
  assert.equal(firstSentence("一、\\\n检查解析器。然后更新测试。"), "一、 检查解析器。");
  assert.equal(firstSentence("2\\. Update the parser. Leave the API intact."), "2. Update the parser.");
  assert.equal(firstSentence("Check the \\*parser\\*\\\nMore details."), "Check the *parser*");
});

test("fuses sources into one node per session and expands turns and milestones beneath it", async t => {
  const { root, other, workerCwd, loader } = await fixture(t);
  const file = ledgerPath(root);
  await mkdir(dirname(file));
  await writeFile(file, jsonl([
    { ts: minute(0), event: "turn_done", thread_id: "agy-main", project: "Cooperation", title: "Coordinate the parser" },
    { ts: minute(2), event: "turn_sent", thread_id: "top" },
    { ts: minute(5), event: "spawn", thread_id: "top", parent_id: "agy-main", branch: "parser", title: "Parser\\&#x20;branch\\n&amp; tests" },
    { ts: minute(7), event: "audit", thread_id: "top", status: "pass", summary: "Tests passed" },
    { ts: minute(8), event: "merge", thread_id: "top" },
  ]) + "{partial ledger");

  const data = await loader.load({ workspaceRoots: [root] });
  assert.equal(data.warnings.length, 1);
  assert.match(data.warnings[0], /skipped 1 invalid line/);
  const [project] = data.projects;
  assert.equal(data.projects.length, 1);
  assert.equal(project.label, "Cooperation");
  const byId = Object.fromEntries(project.sessions.map(session => [session.id, session]));
  assert.deepEqual(Object.keys(byId).sort(), ["agy-main", "column-child", "nested", "top", "worker"]);
  assert.equal(byId.top.branch, "parser");
  assert.equal(byId.top.title, "Parser branch & tests");
  assert.equal(byId.top.gitBranch, "feature");
  assert.equal(byId.top.gitHead, "feedface");
  assert.equal(byId.top.messageCount, 2);
  assert.equal(byId.top.summary, "Implemented the parser.");
  assert.equal(byId.top.status, "aborted");
  assert.equal(byId.top.outcome, "merged");
  assert.equal(byId.worker.status, "running");
  assert.equal(byId.worker.parentId, "top");
  assert.equal(byId.nested.parentId, "worker");
  assert.equal(byId["column-child"].parentId, "top");
  assert.deepEqual(byId.top.files, [join(root, "parser.ts"), join(root, "reader.ts"), join(root, "src/parser.ts")]);
  assert.deepEqual(byId.worker.files, [join(workerCwd, "reader.test.ts")]);

  const graph = layoutProject(project);
  const main = graph.rows[0];
  const top = graph.rows.find(node => node.threadId === "top");
  assert.deepEqual([top.status, top.outcome], ["aborted", "merged"]);
  const worker = graph.rows.find(node => node.threadId === "worker");
  assert.equal(graph.rows.length, project.sessions.length);
  assert.ok(graph.rows.every(node => node.kind === "session" && !node.expanded));
  assert.equal(main.threadId, "agy-main");
  assert.equal(main.lane, 0);
  assert.ok(main.x > 20, "Lane zero leaves room for the pulse and selection ring");
  assert.ok(top.y < worker.y && top.lane < worker.lane);
  assert.ok(graph.edges.some(edge => edge.kind === "spawn" && edge.threadId === "worker" && edge.path.startsWith("M " + top.x + " ")));
  assert.ok(graph.edges.some(edge => edge.kind === "spawn" && edge.threadId === "top" && edge.path.startsWith("M " + main.x + " ")));
  const merge = graph.edges.find(edge => edge.kind === "merge" && edge.threadId === "top");
  assert.ok(merge.path.startsWith("M " + top.x + " " + top.y + " C "));
  assert.equal(merge.anchor.x, main.x);

  const expanded = layoutProject(project, "", new Set(["top", "worker"]));
  const branch = expanded.rows.filter(node => node.threadId === "top");
  assert.deepEqual(branch.map(node => node.kind), ["session", "phase", "milestone", "milestone", "phase"]);
  assert.ok(branch.every(node => node.lane === top.lane));
  assert.equal(branch[0].expanded, true);
  assert.ok(branch[0].y < branch[1].y, "A late ledger spawn never puts the first phase above its session");
  assert.ok(byId.top.phases[0].startedAt < Date.parse(minute(5)));
  assert.deepEqual(byId.top.phases.map(phase => phase.status), ["done", "aborted"]);
  assert.deepEqual(branch.filter(node => node.kind === "milestone").map(node => node.result), ["pass", "merged"]);
  assert.equal(branch[1].phaseNumber, 1);
  assert.equal(branch[1].primary, "Implement the parser.");
  assert.equal(branch[1].conclusion, "Implemented the parser.");
  assert.equal(branch[4].phaseNumber, 2);
  assert.equal(branch[4].primary, "npm test");
  assert.equal(byId.top.phases[0].instruction, "Implement the parser. Include empty input.");
  assert.deepEqual(byId.top.phases[0].files, byId.top.files);
  assert.deepEqual(byId.top.phases[1].files, []);
  assert.deepEqual(byId.top.phases.map(phase => phase.commandCount), [1, 1]);
  assert.equal(expanded.rows.find(node => node.kind === "phase" && node.threadId === "worker").primary, "Checking input.");
  const filtered = layoutProject(project, "malformed input");
  assert.deepEqual([...new Set(filtered.rows.map(node => node.threadId))].sort(), ["agy-main", "nested", "top", "worker"]);
  assert.equal(layoutProject(project, "no matches anywhere"), undefined);

  const all = await loader.load({ workspaceRoots: [root], allProjects: true });
  assert.equal(all.projects.length, 2);
  assert.equal(all.projects.find(project => project.root === other).writable, false);
});

test("renders SQLite history with a missing or empty ledger and refreshes a changed rollout", async t => {
  const { root, worker, loader } = await fixture(t);
  const options = { workspaceRoots: [root] };
  const missing = await loader.load(options);
  assert.deepEqual(missing.warnings, []);
  const graph = layoutProject(missing.projects[0]);
  assert.ok(graph.rows.some(node => node.kind === "session" && node.threadId === "top"));
  assert.ok(graph.rows.some(node => node.threadId === "agy-main" && node.lane === 0));
  const top = missing.projects[0].sessions.find(session => session.id === "top");
  assert.equal(top.status, "aborted");
  assert.equal(top.title, "Implement parser & reader");
  const file = ledgerPath(root);
  await mkdir(dirname(file));
  await writeFile(file, "");
  assert.deepEqual(await loader.load(options), missing);
  await appendFile(worker, jsonl([
    task(6, "task_started", "worker-turn-2"),
    task(7, "task_complete", "worker-turn", { last_agent_message: "Older turn finished" }),
  ]));
  const newer = await loader.load(options);
  const running = newer.projects[0].sessions.find(session => session.id === "worker");
  assert.equal(running.status, "running");
  assert.deepEqual(running.phases.map(phase => phase.status), ["done", "running"]);
  await appendFile(worker, jsonl([
    task(8, "task_complete", "worker-turn-2", { last_agent_message: "Verified file changes." }),
  ]));
  const refreshed = await loader.load(options);
  const child = refreshed.projects[0].sessions.find(session => session.id === "worker");
  assert.equal(child.status, "done");
  assert.equal(child.summary, "Verified file changes.");
  assert.deepEqual(child.phases.map(phase => phase.status), ["done", "done"]);
});

test("separates active time from span and audits phase shares and the slowest phase", async () => {
  const start = Date.parse(minute(0));
  const phases = [
    ["done", 1, 4], ["aborted", 14, 16], ["done", 21, 20], ["running", 30, 30], ["running", 29, 29],
  ].map(([status, from, to], index) => ({
    id: "phase:" + (index + 1), status, startedAt: start + from * 60_000, updatedAt: start + to * 60_000,
    files: [], commandCount: 0,
  }));
  const session = {
    id: "timed", title: "Measure phases", status: "running", startedAt: start, updatedAt: start + 30 * 60_000,
    phases, milestones: [], rolloutPath: "/private/rollout.jsonl",
  };
  const project = { root: "/timed", label: "Timed", sessions: [session] };
  const view = layoutProject(project, "", new Set([session.id]));
  const [timed] = view.sessions;
  assert.equal(timed.activeMs, 5 * 60_000);
  assert.equal(timed.abortedMs, 2 * 60_000);
  assert.equal(timed.spanMs, 30 * 60_000);
  assert.equal(timed.runningSince, phases[4].startedAt);
  assert.equal(timed.rolloutPath, undefined);
  assert.deepEqual(timed.phases.map(phase => phase.activeMs), [180_000, 120_000, 0, 0, 0]);
  assert.deepEqual(timed.phases.map(phase => phase.runningSince),
    [undefined, undefined, undefined, phases[3].startedAt, phases[4].startedAt]);

  const { auditPhases, formatDuration } = await mediaModule("timing.js");
  const audit = auditPhases(timed, session.updatedAt);
  assert.deepEqual(audit.map(item => Math.round(item.percent)), [50, 33, 0, 0, 17]);
  assert.deepEqual(audit.map(item => item.slowest), [true, false, false, false, false]);
  assert.equal(auditPhases(timed, session.updatedAt + 3 * 60_000)[4].slowest, true);
  assert.equal(auditPhases({ activeMs: 180_000, phases: [timed.phases[0]] })[0].slowest, false);
  assert.deepEqual(auditPhases({ activeMs: 0, phases: [timed.phases[2], timed.phases[2]] }),
    [{ percent: 0, slowest: false }, { percent: 0, slowest: false }]);
  assert.equal(formatDuration(45_000, "compact"), "45s");
  assert.equal(formatDuration(18 * 60_000 + 59_000, "compact"), "18m");
  assert.equal(formatDuration(72 * 60_000, "compact"), "1h 12m");
  assert.equal(formatDuration(76 * 3_600_000, "compact"), "3d 4h");
  assert.equal(formatDuration(135_000, "exact"), "2m 15s");
});

test("decodes named and numeric entities and folds escaped line breaks in titles", () => {
  assert.equal(displayTitle("Parser\\&#x20;&amp;\\r\\nreader&#32;&mdash; &quot;ready&quot;"), 'Parser & reader — "ready"');
  assert.equal(displayTitle("Inspect C:\\new\\reader.ts"), "Inspect C:\\new\\reader.ts");
});

test("reads message-only rollouts, preserving the instruction and assistant opening of each phase", async t => {
  const { worker, workerCwd } = await fixture(t);
  await writeFile(worker, jsonl([
    task(1, "item_completed", "first", { item: { type: "UserMessage", content: [{ text: "Review empty input." }] } }),
    task(2, "item_completed", "first", { item: { type: "AgentMessage", phase: "commentary", content: [{ text: "I found a missing guard." }] } }),
    task(3, "item_completed", "first", { item: { type: "AgentMessage", content: [{ text: "Add a guard before parsing." }] } }),
    row(4, "response_item", { type: "message", role: "user", content: "Check UTF-8 next." }),
  ]));
  const telemetry = await readRollout(worker, workerCwd);
  assert.deepEqual(telemetry.phases.map(phase => phase.status), ["done", "running"]);
  assert.equal(telemetry.phases[0].assistantOpening, "I found a missing guard.");
  assert.equal(telemetry.phases[0].reply, "Add a guard before parsing.");
  assert.equal(telemetry.phases[1].instruction, "Check UTF-8 next.");
});

test("retains complete long phase replies from message and completion records", async t => {
  const { worker, workerCwd } = await fixture(t);
  const message = "Validation results.\n" + "| Parser | Passed |\n".repeat(90) + "End of results.";
  const completion = message + "\nFinal check passed.";
  await writeFile(worker, jsonl([
    task(1, "task_started", "first"),
    row(2, "response_item", { type: "message", role: "assistant", content: message }),
    task(3, "task_complete", "first"),
    task(4, "task_started", "second"),
    task(5, "task_complete", "second", { last_agent_message: completion }),
  ]));
  const telemetry = await readRollout(worker, workerCwd);
  assert.deepEqual(telemetry.phases.map(phase => phase.reply), [message, completion]);
});

test("pairs ledger-only turns and shows abandon as a milestone", async t => {
  const { root, loader } = await fixture(t);
  const file = ledgerPath(root);
  await mkdir(dirname(file));
  await writeFile(file, jsonl([
    { ts: minute(1), event: "turn_sent", thread_id: "ledger", summary: "Validate the export." },
    { ts: minute(2), event: "turn_done", thread_id: "ledger", summary: "Export validated." },
    { ts: minute(4), event: "abandon", thread_id: "ledger", summary: "Superseded by another branch." },
  ]));
  const [project] = (await loader.load({ workspaceRoots: [root] })).projects;
  const expanded = layoutProject(project, "", new Set(["ledger"]));
  const rows = expanded.rows.filter(node => node.threadId === "ledger");
  assert.deepEqual(rows.map(row => [row.kind, row.status, row.outcome, row.result]), [
    ["session", "idle", "abandoned", undefined],
    ["phase", "done", undefined, undefined],
    ["milestone", undefined, undefined, "abandoned"],
  ]);
  assert.equal(rows[1].primary, "Validate the export.");
  assert.equal(rows[1].conclusion, "Export validated.");
});

test("writes ledger actions and preserves a final line without a newline", async t => {
  const { root, loader } = await fixture(t);
  const options = { workspaceRoots: [root] };
  const file = ledgerPath(root);
  const [project] = (await loader.load(options)).projects;
  const top = project.sessions.find(session => session.id === "top");
  await appendDisposition(project, top, "rework");
  const first = (await readFile(file, "utf8")).trimEnd();
  await writeFile(file, first);
  await appendDisposition(project, top, "merge");
  await appendDisposition(project, top, "abandon");
  const content = await readFile(file, "utf8");
  assert.equal(content.split("\n")[0], first);
  const events = content.trimEnd().split("\n").map(line => JSON.parse(line));
  assert.deepEqual(events.map(({ event, status }) => [event, status]), [
    ["audit", "rework"], ["merge", "merged"], ["abandon", "abandoned"],
  ]);
  assert.ok(events.every(event => event.thread_id === "top" && event.git_head === "feedface"));
  const [reloaded] = (await loader.load(options)).projects;
  const abandoned = reloaded.sessions.find(session => session.id === "top");
  assert.deepEqual([abandoned.status, abandoned.outcome], ["aborted", "abandoned"]);
});

test("keeps rollout execution independent of outcomes and clears only the mark", async t => {
  const { root, worker, loader } = await fixture(t);
  const file = ledgerPath(root);
  await mkdir(dirname(file));
  await writeFile(file, jsonl([
    { ts: minute(1), event: "audit", status: "rework", thread_id: "worker" },
    { ts: minute(11), event: "audit", status: "rework", thread_id: "top" },
    { ts: minute(12), event: "abandon", thread_id: "top" },
    { ts: minute(13), event: "merge", thread_id: "top" },
    { ts: minute(14), event: "turn_sent", thread_id: "top" },
    { ts: minute(15), event: "audit", status: "pass", thread_id: "top" },
    { ts: minute(16), event: "spawn", status: "running", thread_id: "nested" },
  ]));
  async function loadProject() {
    const result = await loader.load({ workspaceRoots: [root] });
    assert.deepEqual(result.warnings, []);
    return result.projects[0];
  }
  const project = await loadProject();
  const session = (data, id) => data.sessions.find(item => item.id === id);
  function assertState(data, id, status, outcome) {
    const thread = session(data, id);
    const node = data.workflow.nodes.find(node => node.sessionId === id);
    assert.deepEqual([thread.status, thread.outcome], [status, outcome]);
    assert.deepEqual([node.status, node.outcome], [status, outcome]);
    return thread;
  }
  const top = assertState(project, "top", "aborted", "merged");
  const active = assertState(project, "worker", "running", "rework");
  assertState(project, "nested", "idle", undefined);

  await appendDisposition(project, active, "in_progress");
  const marked = assertState(await loadProject(), "worker", "running", "in_progress");
  assert.deepEqual(marked.phases, active.phases);
  await appendDisposition(project, active, "reset");
  assertState(await loadProject(), "worker", "running", undefined);

  await appendDisposition(project, top, "reset");
  const clearedProject = await loadProject();
  const cleared = assertState(clearedProject, "top", "aborted", undefined);
  assert.deepEqual(cleared.phases, top.phases);
  assert.deepEqual(cleared.milestones, top.milestones);
  assert.ok(!layoutProject(clearedProject).edges.some(edge => edge.kind === "merge" && edge.threadId === "top"));
  await appendDisposition(project, top, "abandon");
  assertState(await loadProject(), "top", "aborted", "abandoned");
  await appendFile(file, jsonl([{ ts: new Date().toISOString(), event: "done", status: "done", thread_id: "top" }]));
  assertState(await loadProject(), "top", "aborted", undefined);

  await appendDisposition(project, active, "rework");
  await appendFile(worker, jsonl([task(7, "task_complete", "worker-turn")]));
  assertState(await loadProject(), "worker", "done", "rework");
  await appendDisposition(project, active, "merge");
  assertState(await loadProject(), "worker", "done", "merged");
  await appendDisposition(project, active, "reset");
  assertState(await loadProject(), "worker", "done", undefined);

  const events = (await readFile(file, "utf8")).trimEnd().split("\n").map(line => JSON.parse(line));
  assert.deepEqual(events.slice(7, 9).map(({ event, status }) => [event, status]), [["in_progress", "in_progress"], ["reset", "clear"]]);
});

test("round-trips Park and restores the explicit workflow outcome after Clear mark", async t => {
  const { root, loader } = await fixture(t);
  const file = join(root, ".agy-codex", "workflow.json");
  await mkdir(dirname(file));
  await writeFile(file, JSON.stringify({
    version: 1, edges: [], nodes: [
      { id: "top", kind: "session", title: "No-go approach", session_id: "top", outcome: "abandoned" },
      { id: "later", kind: "session", title: "Later experiment", outcome: "parked" },
      { id: "unavailable", kind: "session", title: "Archived experiment", session_id: "missing", outcome: "parked" },
      { id: "invalid", kind: "session", title: "Unrecognized outcome", outcome: "done" },
    ],
  }));

  async function load() {
    const result = await loader.load({ workspaceRoots: [root] });
    assert.deepEqual(result.warnings, [file + ": ignored invalid outcome for invalid"]);
    return result.projects[0];
  }
  const project = await load();
  const resultFor = data => {
    const session = data.sessions.find(session => session.id === "top");
    const workflowNode = layoutWorkflow(data.workflow).rows.find(row => row.id === "top");
    const sessionRow = layoutProject(data).rows.find(row => row.threadId === "top");
    return [session.status, session.outcome, workflowNode.status, workflowNode.outcome, sessionRow.outcome];
  };
  assert.deepEqual(resultFor(project), ["aborted", undefined, "aborted", "abandoned", undefined]);
  assert.deepEqual(project.workflow.nodes.map(node => node.outcome), ["abandoned", "parked", "parked", undefined]);

  const top = project.sessions.find(session => session.id === "top");
  await appendDisposition(project, top, "park");
  assert.deepEqual(resultFor(await load()), ["aborted", "parked", "aborted", "parked", "parked"]);
  await appendDisposition(project, top, "reset");
  assert.deepEqual(resultFor(await load()), ["aborted", undefined, "aborted", "abandoned", undefined]);

  const lines = (await readFile(ledgerPath(root), "utf8")).trim().split("\n").map(line => JSON.parse(line));
  assert.deepEqual(lines.map(({ event, status }) => [event, status]), [["park", "parked"], ["reset", "clear"]]);
});

test("keeps descendants with a parent assigned to a workspace by the ledger", async t => {
  const { other, loader } = await fixture(t);
  const file = ledgerPath(other);
  await mkdir(dirname(file));
  await writeFile(file, jsonl([
    { ts: minute(1), event: "spawn", thread_id: "top", parent_id: "agy-main" },
  ]));
  const [project] = (await loader.load({ workspaceRoots: [other] })).projects;
  assert.deepEqual(project.sessions.map(session => session.id).sort(), [
    "agy-main", "column-child", "nested", "other", "top", "worker",
  ]);
});

test("loads archive metadata and keeps active descendants visible by default", async t => {
  const { root, db, loader } = await fixture(t);
  execFileSync("python3", ["-c", [
    "import sqlite3, sys",
    "with sqlite3.connect(sys.argv[1]) as db:",
    "    db.execute('ALTER TABLE threads ADD COLUMN archived DEFAULT 0')",
    "    db.execute('ALTER TABLE threads ADD COLUMN archived_at')",
    "    db.execute(\"UPDATE threads SET archived = 1, archived_at = 1767225600 WHERE id = 'top'\")",
  ].join("\n"), db]);
  const [project] = (await loader.load({ workspaceRoots: [root] })).projects;
  const top = project.sessions.find(session => session.id === "top");
  assert.equal(top.archived, true);
  assert.equal(top.archivedAt, Date.parse(minute(0)));
  assert.equal(project.sessions.find(session => session.id === "worker").archived, false);
  const hidden = layoutProject(project);
  assert.ok(!hidden.rows.some(row => row.threadId === "top"));
  assert.ok(!hidden.sessions.some(session => session.id === "top"));
  assert.equal(hidden.rows.find(row => row.threadId === "worker").lane, 1);
  const shown = layoutProject(project, "", new Set(["top"]), true);
  assert.ok(shown.rows.some(row => row.threadId === "top" && row.kind === "phase"));
  assert.ok(shown.sessions.find(session => session.id === "top").archived);
  assert.equal(shown.rows.find(row => row.threadId === "worker").lane, 2);
});

test("prefers the explicit workflow file and binds live session fields", async t => {
  const { root, db, loader } = await fixture(t);
  execFileSync("python3", ["-c", [
    "import sqlite3, sys",
    "with sqlite3.connect(sys.argv[1]) as db:",
    "    db.execute('ALTER TABLE threads ADD COLUMN archived DEFAULT 0')",
    "    db.execute(\"UPDATE threads SET archived = 1 WHERE id = 'top'\")",
  ].join("\n"), db]);
  const file = join(root, ".agy-codex", "workflow.json");
  const explicitSummary = "  ## Decision\n\n**Keep the parser.**\n";
  await mkdir(dirname(file));
  await writeFile(file, JSON.stringify({
    version: 1, project: root, updated_at: minute(14),
    nodes: [
      { id: "plan", title: "Plan", kind: "plan", stage: "Plan" },
      { id: "implementation", title: "Implement", kind: "session", session_id: "top", status: "stale" },
      { id: "merge-s1", title: "Decision", kind: "merge", stage: "Merge", summary: explicitSummary, status: "merged" },
    ],
    edges: [
      { from: "plan", to: "implementation", kind: "fork", label: "Parser" },
      { from: "implementation", to: "merge-s1", kind: "merge" },
    ],
  }));
  const result = await loader.load({ workspaceRoots: [root] });
  assert.deepEqual(result.warnings, []);
  const { workflow, sessions } = result.projects[0];
  const implementation = workflow.nodes.find(node => node.id === "implementation");
  assert.equal(workflow.source, "explicit");
  assert.equal(workflow.updatedAt, Date.parse(minute(14)));
  assert.equal(workflow.edges[0].label, "Parser");
  assert.equal(implementation.status, "aborted");
  assert.equal(implementation.archived, true);
  assert.equal(implementation.phaseCount, 2);
  assert.equal(implementation.updatedAt, sessions.find(session => session.id === "top").updatedAt);
  assert.equal(implementation.summary, "Implemented the parser.");
  assert.equal(workflow.nodes.find(node => node.id === "merge-s1").summary, explicitSummary);
  assert.equal(workflow.nodes.find(node => node.id === "merge-s1").status, "merged");

  await rm(file);
  const fallback = await loader.load({ workspaceRoots: [root] });
  assert.equal(fallback.projects[0].workflow.source, "inferred");
  assert.ok(fallback.projects[0].workflow.nodes.some(node => node.sessionId === "top" && node.archived));
});

test("uses a short plain-text workflow summary while preserving explicit summaries and phase replies", () => {
  const table = "| Variant | Result |\n| --- | --- |\n| Parser | Passed |";
  const reply = "## **The parser passed all checks.** Other results follow.\n\n" + table.repeat(6);
  const explicit = "**Decision**\n\nKeep this wording.\n\n" + table;
  const session = { id: "top", summary: reply, phases: [{ reply }], status: "done" };
  const workflow = {
    source: "explicit",
    nodes: [
      { id: "fallback", title: "Implement", kind: "session", sessionId: "top" },
      { id: "explicit", title: "Decide", kind: "session", sessionId: "top", summary: explicit },
    ],
    edges: [],
  };
  const [fallback, supplied] = bindWorkflow(workflow, [session]).nodes;
  assert.equal(fallback.summary, "The parser passed all checks.");
  assert.equal(supplied.summary, explicit);
  assert.equal(session.summary, reply);
  assert.equal(session.phases[0].reply, reply);
  const flattened = "**All checks passed** " + table.replace(/\s+/g, " ");
  assert.equal(bindWorkflow(workflow, [{ ...session, summary: flattened }]).nodes[0].summary, "All checks passed");
  assert.equal(bindWorkflow(workflow, [{ ...session, summary: table, firstPrompt: "Check the parser." }]).nodes[0].summary, "Check the parser.");
});

test("binds workflow active times to the inclusive phase interval of each occurrence", () => {
  const phases = [
    { status: "done", startedAt: 1_000, updatedAt: 46_000 },
    { status: "aborted", startedAt: 120_000, updatedAt: 240_000 },
    { status: "running", startedAt: 360_000, updatedAt: 361_000 },
  ];
  const session = { id: "shared", status: "running", updatedAt: 361_000, phases };
  const workflow = {
    source: "explicit", edges: [],
    nodes: [undefined, [1, 1], [2, 3], [3, 3], [4, 5]].map((range, index) => ({
      id: String(index), kind: "session", title: String(index), sessionId: "shared", phases: range,
    })),
  };
  const bound = bindWorkflow(workflow, [session]);
  const timing = ({ activeMs, runningSince }) => [activeMs, runningSince];
  const expected = [[165_000, 360_000], [45_000, undefined], [120_000, 360_000], [0, 360_000], [0, undefined]];
  assert.deepEqual(bound.nodes.map(timing), expected);
  assert.deepEqual(layoutWorkflow(bound).rows.map(timing), expected);
});

test("focuses running and marked work or unresolved leaves without changing workflow lanes", () => {
  const nodes = [
    { id: "start", kind: "plan" },
    { id: "intermediate" },
    { id: "running", status: "running", outcome: "parked" },
    { id: "working", outcome: "in_progress" },
    { id: "fixing", outcome: "rework" },
    { id: "open", status: "done" },
    { id: "merged", outcome: "merged" },
    { id: "retired", outcome: "abandoned" },
    { id: "shelved", outcome: "parked" },
    { id: "join", kind: "merge" },
    { id: "ops", kind: "ops" },
  ].map(node => ({ kind: "session", title: node.id, ...node }));
  const workflow = { source: "explicit", nodes, edges: [
    { from: "start", to: "intermediate", kind: "flow" },
    { from: "intermediate", to: "open", kind: "fork" },
    { from: "running", to: "join", kind: "flow" },
    { from: "working", to: "join", kind: "merge" },
    { from: "fixing", to: "join", kind: "merge" },
    { from: "open", to: "shelved", kind: "ref" },
    { from: "open", to: "ops", kind: "ops" },
  ] };
  const layout = layoutWorkflow(workflow);
  const active = ["fixing", "open", "running", "working"];
  assert.deepEqual(layout.rows.filter(node => node.active).map(node => node.id).sort(), active);
  assert.deepEqual(layoutWorkflow(workflow, "newest").rows.filter(node => node.active).map(node => node.id).sort(), active);
  assert.equal(layout.rows.length, nodes.length - 1);
  assert.equal(layout.lines.length, 5);
});

test("locates the exact workflow node ID key across formatting and escaped JSON strings", () => {
  const escaped = 'branch-"α"';
  const source = [
    "{",
    '  "id": "ship",',
    '  "nodes": [',
    '    {"id":"shipped","details":{"id":"ship"}},',
    '    {',
    '      "id":',
    '        "ship", "summary": ' + JSON.stringify('Text mentioning "id": "different".'),
    '    },',
    '    {"id": ' + JSON.stringify(escaped) + '}',
    '  ]',
    '}',
  ].join("\r\n");
  assert.equal(findWorkflowNodeLine(source, "ship"), 5);
  assert.equal(findWorkflowNodeLine(source, "shipped"), 3);
  assert.equal(findWorkflowNodeLine(source, escaped), 8);
  assert.equal(findWorkflowNodeLine(source, "different"), undefined);
  assert.equal(findWorkflowNodeLine('{"nodes":[{"id":"s\\u0031"}]}', "s1"), 0);
});

test("resolves both jump directions, preferring the original occurrence or the earliest main row", () => {
  const project = {
    root: "/example", sessions: [{ id: "shared", codexThread: true }, { id: "aux" }, { id: "unlinked" }],
    workflow: { source: "explicit", nodes: [
      { id: "later", title: "Revisit", sessionId: "shared", kind: "session" },
      { id: "ops-match", title: "Extra", sessionId: "shared", kind: "ops" },
      { id: "early", title: "First", sessionId: "shared", kind: "session" },
      { id: "ops-only", title: "Investigate", sessionId: "aux", kind: "ops" },
    ], edges: [{ from: "early", to: "later", kind: "flow" }] },
  };
  assert.deepEqual(resolveGraphFocus(project, "shared", "session", "later"),
    { mode: "session", root: project.root, threadId: "shared", workflowNodeId: "later" });
  assert.deepEqual(resolveGraphFocus(project, "shared", "workflow", "later"),
    { mode: "workflow", root: project.root, nodeId: "later" });
  assert.equal(resolveGraphFocus(project, "shared", "workflow", "ops-only").nodeId, "early");
  assert.equal(resolveGraphFocus(project, "aux", "workflow").nodeId, "ops-only");
  assert.equal(resolveGraphFocus(project, "unlinked", "workflow"), undefined);
  assert.equal(resolveGraphFocus(project, "missing", "session"), undefined);
});

test("resolves Codex executables in override, PATH, and bundled order", async t => {
  const directory = await mkdtemp(join(tmpdir(), "agy-codex-binary-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const name = process.platform === "win32" ? "codex.exe" : "codex";
  const override = join(directory, "custom codex");
  const bundled = join(directory, "bundled");
  const onPath = join(directory, "bin", name);
  const unusable = join(directory, "not-a-file", name);
  await Promise.all([mkdir(dirname(onPath)), mkdir(unusable, { recursive: true })]);
  await Promise.all([override, bundled, onPath].map(file => writeFile(file, "", { mode: 0o700 })));
  const env = { CODEX_BIN: override, PATH: [dirname(unusable), dirname(onPath)].join(delimiter) };
  assert.equal(await resolveCodexBinary(env, bundled), override);
  assert.equal(await resolveCodexBinary({ ...env, CODEX_BIN: unusable }, bundled), onPath);
  assert.equal(await resolveCodexBinary({ PATH: dirname(unusable) }, bundled), bundled);
  assert.equal(await resolveCodexBinary({}, join(directory, "missing")), undefined);
  assert.equal(resumeCommand("my-thread"), "codex resume my-thread");
});

test("queues literal prompts through an executable stub", { skip: process.platform === "win32" }, async t => {
  const directory = await mkdtemp(join(tmpdir(), "agy-codex-queue-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const stub = join(directory, "fake codex");
  const output = join(directory, "arguments.jsonl");
  await writeFile(stub, "#!/usr/bin/env node\n"
    + 'require("node:fs").appendFileSync(process.env.AGY_TEST_QUEUE_OUTPUT, JSON.stringify(process.argv.slice(2)) + "\\n");\n'
    + 'if (process.argv.includes("--message=--help")) process.stderr.write("warning: failed to resume thread-1 (--help)\\n");\n',
  { mode: 0o700 });
  const code = [
    'const { queuePrompt, threadDeepLink } = require(process.argv[1]);',
    'const [root, prompt] = process.argv.slice(2);',
    '(async () => {',
    '  const first = await queuePrompt(root, "thread-1", prompt);',
    '  const second = await queuePrompt(root, "thread-1", "--help");',
    '  process.stdout.write(JSON.stringify({ first, second, link: threadDeepLink("thread-1") }));',
    '})().catch(error => { console.error(error); process.exitCode = 1; });',
  ].join("\n");
  const prompt = 'Review "inputs"; preserve $(echo literal) and spaces.';
  const stdout = execFileSync(process.execPath, ["-e", code, require.resolve("../out/codex"), directory, prompt], {
    env: { ...process.env, CODEX_BIN: stub, AGY_TEST_QUEUE_OUTPUT: output,
      PATH: dirname(process.execPath) + delimiter + (process.env.PATH ?? "") },
    encoding: "utf8",
  });
  assert.deepEqual(JSON.parse(stdout), {
    first: {},
    second: { warning: "warning: failed to resume thread-1 ([prompt])" },
    link: "codex://threads/thread-1",
  });
  assert.deepEqual((await readFile(output, "utf8")).trim().split("\n").map(JSON.parse), [
    ["queue", "--resume", "--thread", "thread-1", "--message", prompt],
    ["queue", "--resume", "--thread", "thread-1", "--message=--help"],
  ]);
});

test("resumes exec sessions via codex exec resume with literal stdin", { skip: process.platform === "win32" }, async t => {
  const directory = await mkdtemp(join(tmpdir(), "agy-codex-exec-resume-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const stub = join(directory, "fake-codex");
  const output = join(directory, "exec_calls.jsonl");
  await writeFile(stub, "#!/usr/bin/env node\n"
    + 'const fs = require("node:fs");\n'
    + 'const stdin = fs.readFileSync(0, "utf8");\n'
    + 'fs.appendFileSync(process.env.AGY_TEST_EXEC_OUTPUT, JSON.stringify({ argv: process.argv.slice(2), stdin }) + "\\n");\n',
  { mode: 0o700 });
  const code = [
    'const { sendExecPrompt } = require(process.argv[1]);',
    'const [root, prompt] = process.argv.slice(2);',
    'sendExecPrompt(root, "exec-thread-1", prompt).catch(err => { console.error(err); process.exitCode = 1; });',
  ].join("\n");
  const prompt = "--leading-dash and multi\nline prompt $(literal)";
  execFileSync(process.execPath, ["-e", code, require.resolve("../out/codex"), directory, prompt], {
    env: { ...process.env, CODEX_BIN: stub, AGY_TEST_EXEC_OUTPUT: output,
      PATH: dirname(process.execPath) + delimiter + (process.env.PATH ?? "") },
    encoding: "utf8",
  });
  assert.deepEqual((await readFile(output, "utf8")).trim().split("\n").map(JSON.parse), [
    { argv: ["exec", "resume", "--skip-git-repo-check", "exec-thread-1", "-"], stdin: prompt },
  ]);
});

test("loads workflow-bound exec sessions with codexSource='exec' while hiding untracked exec threads", async t => {
  const { root, codex } = await fixture(t);
  const execRollout = join(codex, "rollout-exec-tracked.jsonl");
  await writeFile(execRollout, jsonl([
    row(1, "event_msg", { type: "user_message", message: "Run exec worker task." }),
    task(2, "task_started", "turn-e1"),
    row(3, "turn_context", { model: "gpt-6.2-sol", effort: "xhigh" }),
    row(4, "response_item", { type: "message", role: "assistant", content: [{ type: "output_text", text: "Exec task completed cleanly." }] }),
    task(5, "task_complete", "turn-e1", { last_agent_message: "Exec task completed cleanly." }),
  ]));
  execFileSync("python3", ["-c", [
    "import sqlite3, sys",
    "with sqlite3.connect(sys.argv[1]) as db:",
    "    db.execute('INSERT INTO threads VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, 1767225700)', ('exec-tracked', 'exec', sys.argv[2], 'Exec worker', sys.argv[3]))",
  ].join("\n"), join(codex, "state_5.sqlite"), root, execRollout]);
  await mkdir(join(root, ".agy-codex"), { recursive: true });
  await writeFile(join(root, ".agy-codex", "workflow.json"), JSON.stringify({
    version: 1,
    nodes: [
      { id: "n-exec", kind: "session", title: "Exec worker node", session_id: "exec-tracked", model: "gpt-6.2-sol", stage: "S1" },
    ],
    edges: [],
  }));
  const data = await new GraphLoader(script, codex).load({ workspaceRoots: [root] });
  const project = data.projects[0];
  const tracked = project.sessions.find(s => s.id === "exec-tracked");
  assert.ok(tracked, "workflow-bound exec session must be loaded");
  assert.equal(tracked.codexThread, true);
  assert.equal(tracked.codexSource, "exec");
  assert.equal(tracked.status, "done");
  assert.equal(tracked.summary, "Exec task completed cleanly.");
  assert.equal(project.sessions.find(s => s.id === "unrelated"), undefined, "untracked exec session must remain hidden");
  const wfNode = project.workflow.nodes.find(n => n.id === "n-exec");
  assert.equal(wfNode.model, "gpt-6.2-sol");
  assert.equal(wfNode.status, "done");
});

test("infers stage forks, merge nodes, chronological sessions, and short ops branches", () => {
  const sessions = [
    ["plan", "Plan parser changes"],
    ["prep", "Gather fixtures"],
    ["one", "s1-1 Implement parser"],
    ["ops", "Check SSH connectivity"],
    ["two", "s1-2-验证边界条件"],
    ["next", "s2-1 Build the release"],
  ].map(([id, title], index) => ({
    id, title, startedAt: Date.parse(minute(index)), updatedAt: Date.parse(minute(index)),
    phases: [], milestones: [], status: "done", files: [], messageCount: 0,
  }));
  const workflow = inferWorkflow(sessions);
  assert.equal(workflow.source, "inferred");
  assert.equal(workflow.nodes.find(node => node.sessionId === "ops").kind, "ops");
  assert.equal(workflow.nodes.find(node => node.sessionId === "two").stage, "S1");
  assert.ok(workflow.nodes.some(node => node.id === "merge-s1" && node.kind === "merge"));
  const edges = workflow.edges.map(edge => [edge.from, edge.to, edge.kind]);
  for (const edge of [
    ["session:plan", "session:prep", "flow"],
    ["session:prep", "session:one", "fork"],
    ["session:prep", "session:two", "fork"],
    ["session:one", "merge-s1", "merge"],
    ["session:two", "merge-s1", "merge"],
    ["merge-s1", "session:next", "fork"],
    ["session:one", "session:ops", "ops"],
  ]) assert.ok(edges.some(actual => actual.join() === edge.join()), edge.join());
});

test("keeps the spine on lane zero and reuses fork lanes after the merge", () => {
  const workflow = {
    source: "explicit",
    nodes: [
      ["plan", "plan"], ["prep", "session"], ["left", "session"], ["right", "session"],
      ["left-next", "session"], ["merge", "merge"], ["next-left", "session"],
      ["next-right", "session"], ["done", "milestone"],
    ].map(([id, kind]) => ({ id, title: id, kind })),
    edges: [
      { from: "plan", to: "prep", kind: "flow" },
      { from: "prep", to: "left", kind: "flow" },
      { from: "prep", to: "right", kind: "flow" },
      { from: "left", to: "left-next", kind: "flow" },
      { from: "left-next", to: "merge", kind: "merge" },
      { from: "right", to: "merge", kind: "merge" },
      { from: "merge", to: "next-left", kind: "fork" },
      { from: "merge", to: "next-right", kind: "fork" },
      { from: "next-left", to: "done", kind: "flow" },
      { from: "next-right", to: "done", kind: "flow" },
      { from: "right", to: "plan", kind: "ref", label: "Prior plan" },
    ],
  };
  const chronological = layoutWorkflow(workflow);
  assert.deepEqual(chronological.rows.map(row => [row.id, row.lane]), [
    ["plan", 0], ["prep", 0], ["left", 1], ["left-next", 1], ["right", 2], ["merge", 0],
    ["next-left", 1], ["next-right", 2], ["done", 0],
  ]);
  const [plan, prep, left, , right, merge, nextLeft] = chronological.rows;
  assert.deepEqual(plan.refIds, ["right"]);
  assert.deepEqual(right.refIds, ["plan"]);
  assert.ok(!chronological.lines.some(edge => edge.kind === "ref"));
  const fork = chronological.lines.find(line => line.from === "prep" && line.to === "left");
  const join = chronological.lines.find(line => line.from === "right" && line.to === "merge");
  assert.equal(fork.lane, 1);
  assert.ok(fork.path.startsWith("M " + prep.x + " " + prep.y + " C "));
  assert.ok(fork.path.endsWith("V " + left.y));
  assert.equal(join.lane, 2);
  assert.ok(join.path.startsWith("M " + right.x + " " + right.y + " V "));
  assert.ok(join.path.endsWith(" " + merge.x + " " + merge.y));
  assert.equal(nextLeft.x, left.x);
  assert.deepEqual(chronological.rows.map(row => [row.wave, row.shade]), [
    [undefined, undefined], [undefined, undefined], [0, 0], [0, 0], [0, 1],
    [undefined, undefined], [1, 0], [1, 1], [undefined, undefined],
  ]);
  assert.deepEqual([fork.wave, fork.shade], [left.wave, left.shade]);
  assert.deepEqual([join.wave, join.shade], [right.wave, right.shade]);
  const continuation = chronological.lines.find(line => line.from === "left-next" && line.to === "merge");
  assert.deepEqual([continuation.wave, continuation.shade], [left.wave, left.shade]);
});

test("keeps interleaved parallel branches contiguous, preserves mid-branch plan/milestone lanes, and avoids edge piercing", () => {
  const assertZeroPiercing = layout => {
    const rowIndex = new Map(layout.rows.map((row, i) => [row.id, i]));
    const leftGutter = layout.rows.length ? layout.rows[0].x - layout.rows[0].lane * 20 : 20;
    const xOf = lane => leftGutter + lane * 20;
    for (const line of layout.lines) {
      const fromRow = rowIndex.get(line.from);
      const toRow = rowIndex.get(line.to);
      assert.ok(fromRow !== undefined && toRow !== undefined);
      const lo = Math.min(fromRow, toRow);
      const hi = Math.max(fromRow, toRow);
      const trackX = xOf(line.lane);
      for (let i = lo + 1; i < hi; i++) {
        assert.notEqual(
          layout.rows[i].x,
          trackX,
          `Edge ${line.from}->${line.to} (lane ${line.lane}) pierced row ${i} (${layout.rows[i].id}, lane ${layout.rows[i].lane})`,
        );
      }
    }
  };

  // Interleaved nodes[] simulating multiple sub-commanders appending across S7/S8/S9 over time.
  const workflow = {
    source: "explicit",
    nodes: [
      { id: "P0", kind: "plan", title: "P0" },
      { id: "m5", kind: "merge", title: "m5" },
      { id: "P4", kind: "plan", title: "P4" },
      { id: "s9-1", kind: "session", title: "s9-1", outcome: "merged" },
      { id: "P3", kind: "plan", title: "P3", outcome: "merged" },
      { id: "s8-1", kind: "session", title: "s8-1", outcome: "merged" },
      { id: "s7-1", kind: "session", title: "s7-1", outcome: "merged" },
      { id: "P5", kind: "plan", title: "P5", outcome: "merged" },
      { id: "s8-2", kind: "session", title: "s8-2", outcome: "merged" },
      { id: "s9-2", kind: "session", title: "s9-2", outcome: "parked" },
      { id: "P6", kind: "plan", title: "P6", outcome: "merged" },
      { id: "m8-1", kind: "milestone", title: "m8-1", outcome: "merged" },
      { id: "s7-2", kind: "session", title: "s7-2", outcome: "parked" },
      { id: "s8-3", kind: "session", title: "s8-3", outcome: "merged" },
      { id: "s8-4", kind: "plan", title: "s8-4", outcome: "in_progress" },
    ],
    edges: [
      { from: "P0", to: "m5", kind: "flow" },
      { from: "m5", to: "P4", kind: "fork" },
      { from: "m5", to: "s9-1", kind: "fork" },
      { from: "m5", to: "P3", kind: "fork" },
      { from: "s9-1", to: "P5", kind: "flow" },
      { from: "P5", to: "s9-2", kind: "flow" },
      { from: "P3", to: "s7-1", kind: "flow" },
      { from: "s7-1", to: "P6", kind: "flow" },
      { from: "P6", to: "s7-2", kind: "flow" },
      { from: "P4", to: "s8-1", kind: "flow" },
      { from: "s8-1", to: "s8-2", kind: "flow" },
      { from: "s8-2", to: "m8-1", kind: "flow" },
      { from: "m8-1", to: "s8-3", kind: "flow" },
      { from: "s8-3", to: "s8-4", kind: "flow" },
    ],
  };

  const chronological = layoutWorkflow(workflow);
  const newest = layoutWorkflow(workflow, "newest");
  const ids = chronological.rows.map(row => row.id);

  // Short terminated side-branch S9 completes first, then S7, then long active mainline S8 — each as a contiguous block.
  assert.deepEqual(ids, [
    "P0", "m5",
    "s9-1", "P5", "s9-2",
    "P3", "s7-1", "P6", "s7-2",
    "P4", "s8-1", "s8-2", "m8-1", "s8-3", "s8-4",
  ]);

  const laneOf = id => chronological.rows.find(row => row.id === id).lane;
  // Mid-branch plan & single-in milestone nodes stay on their branch lane instead of jumping back to lane 0.
  assert.equal(laneOf("P5"), laneOf("s9-1"));
  assert.ok(laneOf("P5") > 0);
  assert.deepEqual(["P3", "s7-1", "P6", "s7-2"].map(laneOf), Array(4).fill(laneOf("P3")));
  assert.ok(laneOf("P3") > 0);
  assert.deepEqual(["P4", "s8-1", "s8-2", "m8-1", "s8-3", "s8-4"].map(laneOf), Array(6).fill(laneOf("P4")));
  assert.ok(laneOf("P4") > 0);

  assertZeroPiercing(chronological);
  assertZeroPiercing(newest);

  // Explicit lane-0 collision avoidance: a passing lane-0 edge forces a mid-graph merge/root off lane 0.
  const contended = {
    source: "explicit",
    nodes: [
      { id: "root", kind: "plan", title: "root" },
      { id: "side-root", kind: "session", title: "side-root" },
      { id: "sub-a", kind: "session", title: "sub-a" },
      { id: "sub-b", kind: "session", title: "sub-b" },
      { id: "sub-merge", kind: "merge", title: "sub-merge" },
      { id: "final", kind: "merge", title: "final" },
    ],
    edges: [
      { from: "root", to: "final", kind: "flow" },
      { from: "side-root", to: "sub-a", kind: "fork" },
      { from: "side-root", to: "sub-b", kind: "fork" },
      { from: "sub-a", to: "sub-merge", kind: "merge" },
      { from: "sub-b", to: "sub-merge", kind: "merge" },
      { from: "sub-merge", to: "final", kind: "merge" },
    ],
  };
  const contendedLayout = layoutWorkflow(contended);
  assertZeroPiercing(contendedLayout);
  assertZeroPiercing(layoutWorkflow(contended, "newest"));
  const subMergeRow = contendedLayout.rows.find(row => row.id === "sub-merge");
  const sideRootRow = contendedLayout.rows.find(row => row.id === "side-root");
  assert.ok(sideRootRow.lane > 0, "side-root should shift right when lane 0 is occupied by root->final");
  assert.ok(subMergeRow.lane > 0, "sub-merge should shift right when lane 0 is occupied by root->final");
  assert.ok(contendedLayout.width >= Math.max(...contendedLayout.rows.map(row => row.x)) + 20);
});

test("reverses the rows and mirrors SVG coordinates with stable edge endpoints and lanes", () => {
  const workflow = {
    source: "inferred",
    nodes: [
      { id: "tail", kind: "milestone" }, { id: "end", kind: "merge" },
      { id: "b", kind: "session" }, { id: "a", kind: "session" }, { id: "start", kind: "plan" },
    ].map(node => ({ ...node, title: node.id })),
    edges: [
      { from: "start", to: "a", kind: "fork" },
      { from: "start", to: "b", kind: "fork" },
      { from: "a", to: "end", kind: "merge" },
      { from: "b", to: "end", kind: "merge" },
      { from: "end", to: "tail", kind: "flow" },
    ],
  };
  const forward = layoutWorkflow(workflow);
  const reverse = layoutWorkflow(workflow, "newest");
  assert.deepEqual(forward.rows.map(row => row.id), ["start", "b", "a", "end", "tail"]);
  assert.deepEqual(reverse.rows.map(row => row.id), ["tail", "end", "a", "b", "start"]);
  assert.equal(reverse.width, forward.width);
  assert.deepEqual(reverse.rows, forward.rows.slice().reverse().map(row => ({ ...row, y: forward.height - row.y })));
  const mirror = path => path.replace(/([MCV]) ([^MCV]+)/g, (_, command, coordinates) => {
    const values = coordinates.trim().split(" ").map(Number);
    return command + " " + values.map((value, index) =>
      command === "V" || index % 2 === 1 ? forward.height - value : value).join(" ") + " ";
  }).trim();
  assert.deepEqual(reverse.lines, forward.lines.map(edge => ({ ...edge, path: mirror(edge.path) })));
});

test("validates phase intervals and marks only chronological revisits in either order", async t => {
  const root = await mkdtemp(join(tmpdir(), "agy-codex-workflow-test-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const file = join(root, ".agy-codex", "workflow.json");
  await mkdir(dirname(file));
  const nodes = [
    { id: "ops", kind: "ops", session_id: "shared", phases: [2] },
    { id: "later", kind: "session", session_id: "shared", phases: [3] },
    { id: "first", kind: "plan", session_id: "shared", phases: [1, 2] },
    { id: "last", kind: "session", session_id: "shared", phases: [4, 5] },
    ...[[0], [3, 1], [1.5, 4], ["2"], [1, 2, 3], null, [Number.MAX_SAFE_INTEGER + 1]]
      .map((phases, index) => ({ id: "invalid-" + index, kind: "session", phases })),
  ].map(node => ({ ...node, title: node.id }));
  await writeFile(file, JSON.stringify({
    version: 1, nodes, edges: [
      { from: "first", to: "ops", kind: "ops" },
      { from: "first", to: "later", kind: "flow" },
      { from: "later", to: "last", kind: "flow" },
    ],
  }));
  const warnings = [];
  const workflow = await readWorkflow(root, warnings);
  assert.equal(workflow.source, "explicit");
  assert.equal(warnings.length, 7);
  assert.ok(workflow.nodes.filter(node => node.id.startsWith("invalid-")).every(node => node.phases === undefined));
  const occurrences = layout => layout.rows.filter(row => row.sessionId === "shared")
    .map(row => [row.id, row.revisit, row.phases]);
  const expected = [["first", false, [1, 2]], ["later", true, [3, 3]], ["last", true, [4, 5]]];
  const chronological = layoutWorkflow(workflow);
  assert.deepEqual(occurrences(chronological), expected);
  assert.deepEqual(occurrences(layoutWorkflow(workflow, "newest")), expected.slice().reverse());
  assert.ok(chronological.rows.filter(row => row.revisit).every(row => row.x > 20));
});

async function mediaModule(name) {
  const source = await readFile(resolve(__dirname, "../media", name), "utf8");
  return import("data:text/javascript;base64," + Buffer.from(source).toString("base64"));
}

async function renderWorkflowItems(workflow, now = Date.now(), options = {}) {
  const [{ renderWorkflow }, { durationLabel }, { createUnreadDot }] = await Promise.all([
    mediaModule("workflow.js"), mediaModule("timing.js"), mediaModule("notify.js"),
  ]);
  const element = (tag, className, text) => ({
    tag, className, text, children: [], dataset: {}, style: {},
    get childElementCount() { return this.children.length; },
    append(...children) { this.children.push(...children); },
    setAttribute() {},
    addEventListener() {},
  });
  const helpers = { element, button: (text, className) => element("button", className, text),
    svg: (tag, attrs = {}) => ({ ...element(tag, attrs.class), attributes: attrs }),
    statusLabel: status => element("span", "badge status", status),
    outcomeLabel: outcome => element("span", "badge outcome", outcome.replace("_", "-")),
    timeLabel: time => Object.assign(element("time", "row-time"), { title: new Date(time).toISOString() }),
    durationLabel: timing => durationLabel(element, timing, "compact", now),
    countLabel: count => String(count), createUnreadDot };
  return renderWorkflow({ root: "/project", workflow, layout: layoutWorkflow(workflow) }, helpers, () => {}, false, options).items;
}

test("renders unread markers on every matching workflow appearance and switches the bell to muted", async () => {
  const workflow = { source: "explicit", edges: [], nodes: [
    { id: "first", kind: "session", title: "First", sessionId: "thread" },
    { id: "revisit", kind: "session", title: "Revisit", sessionId: "thread" },
    { id: "logical", kind: "plan", title: "Plan" },
    { id: "similar", kind: "session", title: "Similar", sessionId: "other" },
  ] };
  const unread = new Set([unreadKey("/project", "thread"), unreadKey("/different-project", "other")]);
  const items = await renderWorkflowItems(workflow, Date.now(), { unread });
  assert.deepEqual(items.filter(({ control }) => control.children.some(child => child.className === "unread-dot"))
    .map(({ node }) => node.id), ["first", "revisit"]);
  const first = items.find(({ node }) => node.id === "first");
  assert.equal(first.control.children.find(child => child.className === "unread-dot").title, "Unread session update");

  const { setNotifyButton } = await mediaModule("notify.js");
  const attributes = {};
  const bell = { setAttribute: (name, value) => { attributes[name] = value; } };
  setNotifyButton(bell, false);
  assert.deepEqual(attributes, { "aria-pressed": "false", "aria-label": "Notifications: Muted" });
  assert.equal(bell.title, "Notifications: Muted (click to enable)");
  setNotifyButton(bell, true);
  assert.equal(attributes["aria-pressed"], "true");
  assert.equal(bell.title, "Notifications: On (click to mute)");
  const html = await readFile(resolve(__dirname, "../media/graph.html"), "utf8");
  assert.match(html, /id="notify-toggle"[\s\S]*class="bell-slash"[\s\S]*<\/button>\s*<button id="refresh"/);
});

test("renders workflow hints with only compact duration and timestamp, and marks only live durations", async () => {
  const now = Date.parse(minute(15));
  const workflow = {
    source: "explicit", edges: [],
    nodes: [
      { id: "plan", kind: "plan", title: "Plan", summary: "Drawer summary" },
      { id: "closed", kind: "session", title: "Closed", activeMs: 45_000, phaseCount: 1, updatedAt: now },
      { id: "live", kind: "session", title: "Live", status: "running", summary: "Live summary",
        activeMs: 60_000, runningSince: now - 52_000, updatedAt: now },
    ],
  };
  const [plan, closed, live] = (await renderWorkflowItems(workflow, now))
    .map(({ row }) => row.children.find(child => child.className === "workflow-hint"));
  assert.equal(plan, undefined);
  for (const hint of [closed, live]) {
    assert.deepEqual(hint.children.map(child => child.className), ["duration", "row-time"]);
  }
  assert.equal(closed.children[0].text, "45s");
  assert.deepEqual(closed.children[0].dataset, {});
  assert.equal(live.children[0].text, "1m");
  assert.deepEqual(live.children[0].dataset, {
    runningSince: String(now - 52_000), baseMs: "60000", durationFormat: "compact",
  });
});

test("renders only stage and structural badges and adds the revisit arrow on later appearances", async () => {
  const workflow = {
    source: "explicit", edges: [],
    nodes: [
      { id: "plan", title: "Plan", kind: "plan" },
      { id: "step", title: "Implement", kind: "session", sessionId: "shared" },
      { id: "staged", title: "Continue", kind: "session", sessionId: "shared", stage: "S2", phases: [3, 3] },
      { id: "merge", title: "Review", kind: "merge" },
      { id: "finish", title: "Ship", kind: "milestone" },
    ],
  };
  const items = await renderWorkflowItems(workflow);
  const stages = items.map(({ control }) => control.children.find(child => child.className === "badge workflow-stage")?.text);
  assert.deepEqual(stages, ["Plan", undefined, "S2", "Merge", "Milestone"]);
  assert.deepEqual(items.map(({ dot }) => dot.children.some(child => child.className === "workflow-revisit")),
    [false, false, true, false, false]);
  assert.equal(items[2].control.children.find(child => child.className === "badge workflow-phase-range")?.text, "P3");
});

test("omits quiet execution badges in Workflow Map and keeps outcomes separate", async () => {
  const workflow = {
    source: "explicit", edges: [],
    nodes: [
      { id: "done", title: "Finished", kind: "session", sessionId: "done", status: "done", outcome: "merged" },
      { id: "idle", title: "Waiting", kind: "session", sessionId: "idle", status: "idle", outcome: "in_progress" },
      { id: "running", title: "Active", kind: "session", sessionId: "running", status: "running", outcome: "rework" },
      { id: "aborted", title: "Interrupted", kind: "session", sessionId: "aborted", status: "aborted", outcome: "abandoned" },
      { id: "merge", title: "Logical join", kind: "merge", status: "done" },
    ],
  };
  const items = await renderWorkflowItems(workflow);
  const badges = items.map(({ control }) => control.children
    .filter(child => child.className === "badge status" || child.className === "badge outcome")
    .map(child => [child.className, child.text]));
  assert.deepEqual(badges, [
    [["badge outcome", "merged"]],
    [["badge outcome", "in-progress"]],
    [["badge status", "running"], ["badge outcome", "rework"]],
    [["badge status", "aborted"], ["badge outcome", "abandoned"]],
    [["badge status", "done"]],
  ]);
});

test("draws abandoned and parked end markers and keeps open and structural nodes distinct", async () => {
  const workflow = {
    source: "explicit", edges: [],
    nodes: [
      { id: "plan", title: "Plan", kind: "plan", outcome: "parked" },
      { id: "rejected", title: "No-go approach", kind: "session", outcome: "abandoned" },
      { id: "paused", title: "Later experiment", kind: "session", outcome: "parked" },
      { id: "open", title: "Open question", kind: "session" },
      { id: "merge", title: "Join", kind: "merge", outcome: "abandoned" },
    ],
  };
  const items = new Map((await renderWorkflowItems(workflow)).map(item => [item.node.id, item]));
  const { dot: rejected, control: rejectedRow } = items.get("rejected");
  assert.match(rejected.className, /\boutcome-abandoned\b/);
  assert.ok(!rejected.children.some(shape => shape.tag === "circle"));
  assert.match(rejected.children.find(shape => shape.className === "workflow-terminal-mark").attributes.d,
    /^M [\d.]+ [\d.]+ l 10 10 M [\d.]+ [\d.]+ l -10 10$/);
  assert.equal(rejectedRow.children.find(child => child.className === "badge outcome").text, "abandoned");

  const { dot: paused, control: pausedRow } = items.get("paused");
  assert.match(paused.className, /\boutcome-parked\b/);
  assert.equal(paused.children.find(shape => shape.className === "workflow-pause-ring").tag, "circle");
  assert.match(paused.children.find(shape => shape.className === "workflow-terminal-mark").attributes.d,
    /^M [\d.]+ [\d.]+ v 6 M [\d.]+ [\d.]+ v 6$/);
  assert.equal(pausedRow.children.find(child => child.className === "badge outcome").text, "parked");
  assert.equal(items.get("open").dot.children[0].tag, "circle");
  assert.equal(items.get("plan").dot.children.find(shape => shape.className === "workflow-ring").tag, "circle");
  assert.equal(items.get("merge").dot.children.find(shape => shape.className === "workflow-core").tag, "path");
});

test("folds ops under their owners and retains orphan ops when the graph has no spine", () => {
  const workflow = {
    source: "explicit",
    nodes: [
      ["plan", "plan"], ["build", "session"], ["debug", "ops"], ["check", "ops"], ["orphan", "ops"],
    ].map(([id, kind]) => ({ id, kind, title: id })),
    edges: [
      { from: "plan", to: "build", kind: "flow" },
      { from: "build", to: "debug", kind: "ops" },
      { from: "build", to: "debug", kind: "ops", label: "Same ops session" },
      { from: "build", to: "check", kind: "ops" },
    ],
  };
  const layout = layoutWorkflow(workflow);
  assert.deepEqual(layout.rows.map(row => [row.id, row.lane, row.opsIds]), [
    ["plan", 0, ["orphan"]], ["build", 0, ["debug", "check"]],
  ]);
  assert.deepEqual(layout.lines.map(line => line.kind), ["flow"]);
  assert.deepEqual(layout.unattachedOps, []);
  const opsOnly = layoutWorkflow({ ...workflow, nodes: workflow.nodes.filter(node => node.kind === "ops"), edges: [] });
  assert.deepEqual(opsOnly.rows, []);
  assert.deepEqual(opsOnly.unattachedOps, ["debug", "check", "orphan"]);
});

test("detects only fresh transitions in eligible sessions using the latest phase duration", () => {
  const phase = (status, elapsed, reply) => ({ status, startedAt: 1000, updatedAt: 1000 + elapsed, reply });
  const session = (id, status, elapsed = 0, fields = {}) => ({
    id, title: id, status, phases: [phase(status, elapsed)], ...fields,
  });
  const project = (root, writable, sessions) => ({ root, label: "Demo", writable, sessions });
  const initial = [
    project("/p", true, [
      session("long", "running"), session("quick", "running"), session("abort", "running"),
      session("historical", "done", 60_000), session("archived", "running", 0, { archived: true }),
      session("now-archived", "running"), session("agy-main", "running"),
    ]),
    project("/closed", false, [session("long", "running")]),
    project("/other", true, [session("long", "idle")]),
  ];
  const latest = [
    project("/p", true, [
      session("long", "done", 20_000, { phases: [phase("done", 40_000), phase("done", 20_000, "Latest reply.")] }),
      session("quick", "done", 19_999, { phases: [phase("done", 80_000), phase("done", 19_999)] }),
      session("abort", "aborted", -1000), session("historical", "done", 60_000),
      session("archived", "done", 50_000, { archived: true }),
      session("now-archived", "aborted", 0, { archived: true }), session("agy-main", "done", 50_000),
      session("new", "done", 60_000),
    ]),
    project("/closed", false, [session("long", "done", 90_000)]),
    project("/other", true, [session("long", "aborted")]),
  ];
  const empty = new Map();
  assert.deepEqual(detectSessionTransitions(empty, latest), []);
  assert.equal(empty.size, 0);
  const seen = sessionStatuses(initial);
  assert.equal(seen.has(unreadKey("/p", "agy-main")), false);
  assert.equal(seen.has(unreadKey("/p", "archived")), false);
  assert.equal(seen.has(unreadKey("/closed", "long")), false);
  const baseline = new Map(seen);
  const [completed, aborted] = detectSessionTransitions(seen, latest);
  assert.deepEqual(detectSessionTransitions(seen, latest).map(event => event.threadId), ["long", "abort"]);
  assert.deepEqual(completed, {
    root: "/p", projectLabel: "Demo", threadId: "long", title: "long",
    nextStatus: "done", durationMs: 20_000, summary: "Latest reply.",
  });
  assert.equal(aborted.durationMs, 0);
  assert.equal(aborted.nextStatus, "aborted");
  assert.deepEqual(seen, baseline);
  assert.deepEqual(detectSessionTransitions(seen, latest, 21).map(event => event.threadId), ["abort"]);
  assert.deepEqual(detectSessionTransitions(sessionStatuses(latest), latest), []);
});

test("changes only the global notification switch, creates defaults, and preserves malformed files", async t => {
  const dir = await mkdtemp(join(tmpdir(), "agy-codex-notify-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const file = join(dir, "notify.json");
  const original = {
    enabled: true,
    min_turn_seconds: 25.5,
    notify_on_question: false,
    macos: { enabled: true, sound: "Ping", activate_bundle_id: "com.microsoft.VSCode" },
    feishu: { enabled: true, webhook_url: "https://example.invalid/hook", secret: "fixture-secret" },
    future_field: { nested: ["keep"] },
  };
  await writeFile(file, JSON.stringify(original), { mode: 0o600 });
  assert.deepEqual(readNotifyConfig(file), { enabled: true, minTurnSeconds: 25.5, raw: original });
  assert.equal(setNotifyEnabled(false, file).enabled, false);
  assert.deepEqual(JSON.parse(await readFile(file, "utf8")), { ...original, enabled: false });
  assert.deepEqual(setNotifyEnabled(true, file).raw, original);
  assert.deepEqual(await readdir(dir), ["notify.json"]);

  const missing = join(dir, "new-config", "notify.json");
  assert.equal(readNotifyConfig(missing).minTurnSeconds, 20);
  setNotifyEnabled(false, missing);
  assert.deepEqual(JSON.parse(await readFile(missing, "utf8")), {
    enabled: false, min_turn_seconds: 20, notify_on_question: true,
    macos: { enabled: true, sound: "Glass", activate_bundle_id: "com.microsoft.VSCode" },
    feishu: {
      enabled: false, mode: "app", delivery_mode: "thread", domain: "feishu", app_id: "", app_secret: "", default_chat_id: "",
      allowed_open_ids: [], auto_start_bridge: true,
      notify_events: { question: true, error: true, turn_done: true, codex_worker: false },
      bindings: {}, webhook_url: "", secret: "",
    },
  });
  await writeFile(file, "{ malformed");
  assert.throws(() => setNotifyEnabled(false, file), SyntaxError);
  assert.equal(await readFile(file, "utf8"), "{ malformed");
});

test("passes notification fields to the optional Python hook as literal arguments", async t => {
  const dir = await mkdtemp(join(tmpdir(), "agy-codex-notify-hook-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const hook = join(dir, "notify stub.py");
  await writeFile(hook, [
    "from argparse import ArgumentParser",
    "import json",
    "from pathlib import Path",
    "p = ArgumentParser()",
    "p.add_argument('--deliver', action='store_true')",
    "for key in ('title', 'subtitle', 'body', 'event-type', 'project', 'conversation-id'): p.add_argument('--' + key)",
    "Path(__file__).with_suffix('.json').write_text(json.dumps(vars(p.parse_args())))",
  ].join("\n"));
  const event = {
    root: "/project with spaces", threadId: "-thread", projectLabel: "Demo", title: "-Review", nextStatus: "aborted", durationMs: 2000,
    summary: '--literal "quotes"; $(echo text)\nSecond line',
  };
  await deliverExternalNotification(event, join(dir, "missing.py"));
  await deliverExternalNotification(event, hook);
  assert.deepEqual(JSON.parse(await readFile(join(dir, "notify stub.json"), "utf8")), {
    deliver: true, title: "Codex interrupted · Demo", subtitle: "-Review (2s)",
    body: '--literal "quotes"; $(echo text) Second line',
    event_type: "error", project: "/project with spaces", conversation_id: "-thread",
  });
  await deliverExternalNotification({ ...event, nextStatus: "done" }, hook);
  assert.equal(JSON.parse(await readFile(join(dir, "notify stub.json"), "utf8")).event_type, "codex_worker");
});

test("round-trips project todos with priority sorting, workflow node linkage, and toggle/delete", async () => {
  const dir = await mkdtemp(join(tmpdir(), "agy-codex-todo-"));
  try {
    const warnings = [];
    assert.deepEqual(await readTodos(dir, warnings), []);
    assert.deepEqual(warnings, []);

    const t1 = await addTodo(dir, { title: "Low task", priority: "P2" });
    const t2 = await addTodo(dir, { title: "Urgent task", priority: "P0", workflowNodeId: "s3-1", note: "Check MAE" });
    const t3 = await addTodo(dir, { title: "Active task", priority: "P1", status: "doing" });
    await toggleTodoDone(dir, t1.id);
    await updateTodo(dir, t2.id, { note: "Updated note" });

    const loaded = sortTodos(await readTodos(dir, warnings));
    assert.deepEqual(warnings, []);
    assert.deepEqual(loaded.map(item => [item.id, item.status, item.priority, item.workflowNodeId ?? null]), [
      [t3.id, "doing", "P1", null],
      [t2.id, "todo", "P0", "s3-1"],
      [t1.id, "done", "P2", null],
    ]);
    assert.equal(loaded[1].note, "Updated note");

    await deleteTodo(dir, t1.id);
    assert.equal((await readTodos(dir, warnings)).length, 2);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("preserves unknown todo fields on round-trip and refuses to overwrite malformed todo.json", async () => {
  const dir = await mkdtemp(join(tmpdir(), "agy-codex-todo-safe-"));
  try {
    const file = join(dir, ".agy-codex", "todo.json");
    await mkdir(dirname(file), { recursive: true });
    await writeFile(file, JSON.stringify({
      version: 2,
      project: dir,
      custom_meta: { owner: "cmd-2" },
      items: [
        {
          id: "todo-1",
          title: "Keep extra fields",
          status: "todo",
          priority: "P0",
          depends_on: ["todo-0"],
          acceptance_criteria: "All tests pass",
          evidence: { git_ref: "abc123" },
        },
      ],
    }, null, 2) + "\n", "utf8");

    await toggleTodoDone(dir, "todo-1");
    await addTodo(dir, { title: "Second item", priority: "P1" });

    const saved = JSON.parse(await readFile(file, "utf8"));
    assert.equal(saved.version, 2);
    assert.deepEqual(saved.custom_meta, { owner: "cmd-2" });
    assert.equal(saved.items.length, 2);
    assert.equal(saved.items[0].status, "done");
    assert.deepEqual(saved.items[0].depends_on, ["todo-0"]);
    assert.equal(saved.items[0].acceptance_criteria, "All tests pass");
    assert.deepEqual(saved.items[0].evidence, { git_ref: "abc123" });

    // Malformed todo.json must never be silently overwritten by mutating ops.
    const broken = "{ not valid json";
    await writeFile(file, broken, "utf8");
    await assert.rejects(() => addTodo(dir, { title: "Should fail" }), /malformed/i);
    await assert.rejects(() => toggleTodoDone(dir, "todo-1"), /malformed/i);
    await assert.rejects(() => updateTodo(dir, "todo-1", { note: "x" }), /malformed/i);
    await assert.rejects(() => deleteTodo(dir, "todo-1"), /malformed/i);
    assert.equal(await readFile(file, "utf8"), broken);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("manages plugin-opened and closed projects independently of VS Code workspace folders", () => {
  const ws = ["/tmp/proj-a", "/tmp/proj-b"];
  let state = normalizeManagedProjects(undefined);
  assert.deepEqual(resolveActiveRoots(ws, state), ["/tmp/proj-a", "/tmp/proj-b"]);

  // Open an external project not in VS Code workspace.
  state = openManagedProject(state, "/tmp/proj-c");
  assert.deepEqual(resolveActiveRoots(ws, state), ["/tmp/proj-a", "/tmp/proj-b", "/tmp/proj-c"]);

  // Close a workspace project (hidden in plugin without touching VS Code workspace) and an external project.
  state = closeManagedProject(state, "/tmp/proj-a", ws);
  state = closeManagedProject(state, "/tmp/proj-c", ws);
  assert.deepEqual(resolveActiveRoots(ws, state), ["/tmp/proj-b"]);
  assert.deepEqual(state.hidden, ["/tmp/proj-a"]);
  assert.deepEqual(state.pinned, []);

  // Re-opening a previously hidden workspace project restores it.
  state = openManagedProject(state, "/tmp/proj-a");
  assert.deepEqual(resolveActiveRoots(ws, state), ["/tmp/proj-a", "/tmp/proj-b"]);
  assert.deepEqual(state.hidden, []);
});

test("reads and enriches commander mini-tree from workflow.json and renders star icons with collapsed retired history", async () => {
  const dir = await mkdtemp(join(tmpdir(), "agy-codex-commander-"));
  try {
    const wfDir = join(dir, ".agy-codex");
    await mkdir(wfDir, { recursive: true });
    await writeFile(join(wfDir, "workflow.json"), JSON.stringify({
      version: 1,
      nodes: [{ id: "n1", kind: "session", title: "Worker A" }],
      edges: [],
      commanders: [
        { id: "cmd-1", title: "Old Commander", conversation_id: "conv-old", role: "main", status: "retired", manages: ["n1"] },
        { id: "cmd-2", title: "Current Commander", conversation_id: "conv-now", role: "main", status: "active", parent_id: "cmd-1", manages: ["n1"] },
        { id: "cmd-sub", title: "Sub Commander", role: "sub", status: "active", parent_id: "cmd-2", manages: [] },
      ],
    }), "utf8");

    const brainDir = join(dir, "brain");
    const logDir = join(brainDir, "conv-now", ".system_generated", "logs");
    await mkdir(logDir, { recursive: true });
    await writeFile(join(logDir, "transcript.jsonl"),
      '{"role":"user","text":"hi"}\n{"role":"assistant","text":"ok"}\n{"role":"user","text":"next"}\n', "utf8");

    const warnings = [];
    const loaded = await readWorkflow(dir, warnings);
    assert.deepEqual(warnings, []);
    assert.equal(loaded.commanders.length, 3);

    const enriched = await enrichCommanders(loaded, brainDir);
    const activeMain = enriched.commanders.find(c => c.id === "cmd-2");
    assert.equal(activeMain.turnCount, 2);
    assert.ok(activeMain.updatedAt > 0);

    const { renderWorkflow } = await mediaModule("workflow.js");
    const makeEl = (tag, className = "", text = "") => {
      const el = {
        tag, className, textContent: String(text), children: [], attributes: {}, dataset: {}, style: {},
        classList: {
          add(...c) { el.className = [...new Set([...el.className.split(" ").filter(Boolean), ...c])].join(" "); },
          contains(c) { return el.className.split(" ").includes(c); },
          toggle(c, f) { const has = el.classList.contains(c); const next = f ?? !has; if (next && !has) el.classList.add(c); if (!next && has) el.className = el.className.split(" ").filter(x => x !== c).join(" "); return next; },
        },
        append(...nodes) { el.children.push(...nodes); },
        setAttribute(k, v) { el.attributes[k] = String(v); },
        addEventListener() {},
        get childElementCount() { return el.children.length; },
      };
      return el;
    };
    const project = { root: dir, label: "demo", workflow: enriched, layout: layoutWorkflow(enriched) };
    const helpers = {
      element: makeEl,
      svg: (tag, attrs = {}) => { const e = makeEl(tag, attrs.class ?? ""); e.attributes = attrs; return e; },
      button: (text, cls) => makeEl("button", cls, text),
      statusLabel: s => makeEl("span", "badge", s),
      outcomeLabel: o => makeEl("span", "badge", o),
      timeLabel: t => { const e = makeEl("time", "", String(t)); e.title = String(t); return e; },
      countLabel: (n, u) => n + " " + u + (n === 1 ? "" : "s"),
      durationLabel: () => makeEl("span", "row-duration", "1m"),
      createUnreadDot: () => makeEl("span", "unread-dot"),
    };
    const rendered = renderWorkflow(project, helpers, () => {}, false, {});
    assert.equal(rendered.commanderItems.length, 3);
    const cmdBlock = rendered.section.children.find(c => c.className.includes("commander-block"));
    assert.ok(cmdBlock);
    assert.ok(!cmdBlock.classList.contains("show-retired"));
    assert.ok(cmdBlock.children.some(c => c.className.includes("commander-retired-toggle") && c.textContent.includes("1 retired")));
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("reads real Codex sessions for the specified workspace", {
  skip: !process.env.AGY_CODEX_GRAPH_LIVE_WORKSPACE && "Set AGY_CODEX_GRAPH_LIVE_WORKSPACE to enable the live smoke test",
}, async t => {
  const root = resolve(process.env.AGY_CODEX_GRAPH_LIVE_WORKSPACE);
  const result = await new GraphLoader(script).load({ workspaceRoots: [root] });
  assert.deepEqual(result.warnings, []);
  const project = result.projects.find(project => project.root === root);
  assert.ok(project, "No project was loaded for " + root);
  const sessions = project.sessions.filter(session => session.id !== "agy-main");
  assert.ok(sessions.length > 0, "No real Codex sessions matched the workspace");
  assert.ok(sessions.some(session => session.messageCount > 0), "No real rollout messages were loaded");
  const graph = layoutProject(project);
  assert.equal(graph.rows.length, sessions.filter(session => !session.archived).length + 1);
  assert.ok(graph.rows.every(node => node.kind === "session"));
  const expanded = layoutProject(project, "", new Set(project.sessions.map(session => session.id)));
  const phases = expanded.rows.filter(node => node.kind === "phase");
  assert.ok(phases.length > 0 && phases.some(phase => phase.primary !== "No instruction recorded"));
  if (root.endsWith("/04-betaNet")) {
    const specification = JSON.parse(await readFile(join(root, ".agy-codex", "workflow.json"), "utf8"));
    assert.equal(project.workflow.source, "explicit");
    assert.ok(project.workflow.nodes.some(node => node.id === "merge-s1" && node.kind === "merge"));
    assert.ok(project.workflow.nodes.some(node => node.sessionId && node.phaseCount > 0));
    const workflow = layoutWorkflow(project.workflow);
    const owner = workflow.rows.find(row => row.title === "梳理 AlphaNet 环境与数据");
    assert.deepEqual(workflow.rows.map(row => row.id).sort(),
      specification.nodes.filter(node => node.kind !== "ops").map(node => node.id).sort());
    assert.ok(owner);
    assert.deepEqual([...owner.opsIds].sort(),
      [...new Set(specification.edges.filter(edge => edge.from === owner.id && edge.kind === "ops").map(edge => edge.to))].sort());
    assert.equal(workflow.rows[0].kind, "plan");
    const tracks = ids => ids.map(id => workflow.rows.find(row => row.id === id)).map(row => [row.lane, row.wave, row.shade]);
    assert.deepEqual(tracks(["s1-1", "s1-2"]), [[1, 0, 0], [2, 0, 1]]);
    assert.deepEqual(tracks(["s2-1", "s2-2"]), [[1, 1, 0], [2, 1, 1]]);
    const sessionsById = new Map(sessions.map(session => [session.id, session]));
    for (const node of project.workflow.nodes) {
      const session = sessionsById.get(node.sessionId);
      if (session) {
        const configured = specification.nodes.find(entry => entry.id === node.id)?.outcome;
        assert.deepEqual([node.status, node.outcome], [session.status, session.outcome ?? configured]);
        const phases = node.phases ? session.phases.slice(node.phases[0] - 1, node.phases[1]) : session.phases;
        assert.equal(node.activeMs, phases.filter(phase => phase.status !== "running")
          .reduce((total, phase) => total + Math.max(0, phase.updatedAt - phase.startedAt), 0));
      }
    }
    assert.ok(workflow.rows.some(row => row.refIds.length));
    t.diagnostic("04-betaNet Workflow Map: " + workflow.rows.length + " visible rows, " + owner.opsIds.length + " ops on " + owner.title);
  }
  t.diagnostic(root + ": " + sessions.length + " sessions, " + graph.rows.length + " collapsed nodes, "
    + phases.length + " phases, " + project.workflow.nodes.length + " workflow nodes (" + project.workflow.source + "), "
    + result.warnings.length + " warnings");
});

test("reads Agy transcripts natively, binds Agy workflow nodes, and counts uppercase Commander USER_INPUT turns", async t => {
  const dir = await mkdtemp(join(tmpdir(), "agy-codex-agy-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const root = join(dir, "workspace");
  const codexHome = join(dir, "codex-home");
  const agyBrain = join(dir, "agy-brain");
  const agyConv = "11111111-2222-3333-4444-555555555555";
  const cmdConv = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";

  await mkdir(join(root, ".agy-codex"), { recursive: true });
  await mkdir(codexHome, { recursive: true });
  await mkdir(join(agyBrain, agyConv, ".system_generated", "logs"), { recursive: true });
  await mkdir(join(agyBrain, cmdConv, ".system_generated", "logs"), { recursive: true });

  const agyTranscript = join(agyBrain, agyConv, ".system_generated", "logs", "transcript.jsonl");
  await writeFile(agyTranscript, jsonl([
    {
      step_index: 0,
      type: "USER_INPUT",
      status: "DONE",
      created_at: "2026-11-27T03:00:00Z",
      content: "<USER_REQUEST>\nImplement native Agy workflow node support.\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>",
    },
    {
      step_index: 1,
      type: "PLANNER_RESPONSE",
      status: "DONE",
      created_at: "2026-11-27T03:00:05Z",
      model: "gemini-4-neon-medium",
      tool_calls: [
        { name: "edit_file", args: { Path: JSON.stringify(join(root, "src/workflow.ts")) } },
        { name: "run_command", args: { CommandLine: JSON.stringify("npm test") } },
      ],
    },
    {
      step_index: 2,
      type: "PLANNER_RESPONSE",
      status: "DONE",
      created_at: "2026-11-27T03:01:00Z",
      model: "gemini-4-neon-medium",
      content: "Added Agy transcript reader and wired Workflow Map rendering.",
    },
  ]), "utf8");

  await writeFile(join(agyBrain, cmdConv, ".system_generated", "logs", "transcript.jsonl"), jsonl([
    { step_index: 0, type: "USER_INPUT", status: "DONE", created_at: "2026-11-27T02:00:00Z", content: "Turn 1" },
    { step_index: 1, type: "USER_INPUT", status: "DONE", created_at: "2026-11-27T02:05:00Z", content: "Turn 2" },
  ]), "utf8");

  await writeFile(join(root, ".agy-codex", "workflow.json"), JSON.stringify({
    version: 1,
    project: root,
    nodes: [
      {
        id: "agy-node-1",
        kind: "session",
        agent: "agy",
        title: "Gemini worker task",
        stage: "S3",
        session_id: agyConv,
        outcome: "merged",
      },
    ],
    edges: [],
    commanders: [
      {
        id: "cmd-1",
        title: "Main Commander",
        role: "main",
        status: "active",
        conversation_id: cmdConv,
        manages: ["agy-node-1"],
      },
    ],
  }, null, 2), "utf8");

  const telemetry = await readAgyTranscript(agyTranscript, root);
  assert.equal(telemetry.phases.length, 1);
  assert.equal(telemetry.firstPrompt, "Implement native Agy workflow node support.");
  assert.equal(telemetry.phases[0].status, "done");
  assert.equal(telemetry.phases[0].commandCount, 1);
  assert.deepEqual(telemetry.files, [join(root, "src/workflow.ts")]);
  assert.equal(agyResumeCommand(agyConv), "agy --resume " + agyConv);

  const loader = new GraphLoader(script, codexHome, process.env, agyBrain);
  const data = await loader.load({ workspaceRoots: [root] });
  const project = data.projects.find(item => item.root === root);
  assert.ok(project);
  const agySession = project.sessions.find(item => item.id === agyConv);
  assert.ok(agySession);
  assert.equal(agySession.agent, "agy");
  assert.equal(agySession.codexThread, false);
  assert.equal(agySession.status, "done");
  assert.equal(agySession.phases.length, 1);

  const wfNode = project.workflow.nodes.find(node => node.id === "agy-node-1");
  assert.ok(wfNode);
  assert.equal(wfNode.agent, "agy");
  assert.equal(wfNode.model, "gemini-4-neon-medium");
  assert.equal(agySession.model, "gemini-4-neon-medium");
  assert.equal(wfNode.status, "done");
  assert.equal(wfNode.activeMs, 60_000);
  assert.equal(wfNode.phaseCount, 1);
  assert.equal(project.workflow.commanders[0].turnCount, 2);

  // Verify single-letter provider badges: C (Claude), G (Gemini), O (OpenAI/Codex/GPT)
  const { providerBadgeInfo } = await mediaModule("workflow.js");
  assert.equal(providerBadgeInfo({ agent: "agy", model: "claude-opus-5-5-medium" }).label, "C");
  assert.equal(providerBadgeInfo({ agent: "agy", model: "claude-sonnet-5-5-high" }).family, "claude");
  assert.equal(providerBadgeInfo({ agent: "agy", model: "gemini-4-neon-medium" }).label, "G");
  assert.equal(providerBadgeInfo({ agent: "agy", model: "gemini-4-neon-medium" }).family, "gemini");
  assert.equal(providerBadgeInfo({ agent: "agy", model: "gpt-oss-120b-medium" }).label, "O");
  assert.equal(providerBadgeInfo({ agent: "agy" }).label, "G");
  assert.equal(providerBadgeInfo({ kind: "session", sessionId: "codex-1" }).label, "O");
  assert.equal(providerBadgeInfo({ kind: "session", sessionId: "codex-1" }).family, "openai");
  assert.equal(providerBadgeInfo({ kind: "merge", title: "Merge S1" }), undefined);
});

test("parses auxiliary blind-audit reviews on workflow nodes without adding standalone rows", async () => {
  const dir = await mkdtemp(join(tmpdir(), "agy-codex-reviews-"));
  const root = join(dir, "proj");
  await mkdir(join(root, ".agy-codex"), { recursive: true });
  await writeFile(join(root, ".agy-codex", "workflow.json"), JSON.stringify({
    version: 1,
    project: root,
    nodes: [
      {
        id: "s1",
        kind: "session",
        title: "Dispersion comparison",
        stage: "S1",
        outcome: "in_progress",
        reviews: [
          {
            id: "rev-1",
            verdict: "caution",
            reviewer: "agy-blind",
            model: "gemini-4-pro",
            session_id: "subagent-audit-1",
            summary: "Force diff is small (0.014-0.081 eV/A), but high-density stability needs a direct sp3 check.",
            updated_at: "2026-11-29T12:40:00+08:00",
          },
          {
            id: "rev-bad",
            verdict: "invalid_verdict",
            summary: "Should be ignored with warning.",
          },
        ],
      },
    ],
    edges: [],
  }, null, 2), "utf8");

  const warnings = [];
  const wf = await readWorkflow(root, warnings);
  assert.ok(wf);
  assert.equal(wf.nodes.length, 1);
  assert.equal(wf.nodes[0].reviews.length, 1);
  assert.equal(wf.nodes[0].reviews[0].verdict, "caution");
  assert.equal(wf.nodes[0].reviews[0].sessionId, "subagent-audit-1");
  assert.equal(warnings.length, 1);

  const { auditBadgeInfo } = await mediaModule("workflow.js");
  const badge = auditBadgeInfo(wf.nodes[0].reviews);
  assert.equal(badge.verdict, "caution");
  assert.equal(badge.label, "! caution");
  assert.match(badge.title, /agy-blind/);
});

test("normalizes UI settings, filters workflow badges/sections by settings, and safely updates notify.json", async t => {
  const defaults = defaultUiSettings();
  assert.deepEqual(defaults.badges, { openai: false, gemini: true, claude: true });
  assert.deepEqual(defaults.workflow, {
    showCommanders: true,
    showAuditBadge: true,
    showPhaseRange: true,
    showTiming: true,
  });
  const merged = mergeUiSettings(normalizeUiSettings({ badges: { openai: "bad" } }), {
    badges: { openai: true },
    workflow: { showTiming: false },
  });
  assert.equal(merged.badges.openai, true);
  assert.equal(merged.badges.gemini, true);
  assert.equal(merged.workflow.showTiming, false);
  assert.equal(merged.workflow.showCommanders, true);

  const workflow = {
    source: "explicit",
    edges: [],
    commanders: [{ id: "cmd-1", title: "Main", role: "main", status: "active", manages: ["n-codex"] }],
    nodes: [
      { id: "n-codex", kind: "session", title: "Codex run", sessionId: "codex-1", phases: [1, 2], activeMs: 30_000, reviews: [{ id: "r1", verdict: "pass", summary: "ok" }] },
      { id: "n-gemini", kind: "session", agent: "agy", model: "gemini-4-neon-medium", title: "Gemini run", sessionId: "agy-g" },
      { id: "n-claude", kind: "session", agent: "agy", model: "claude-opus-5-5-medium", title: "Claude run", sessionId: "agy-c" },
    ],
  };

  // Default settings: hide O, show G and C, show phase range/audit/timing
  const defaultItems = await renderWorkflowItems(workflow, Date.now(), { settings: defaults });
  const providerLabels = items => items.map(({ control }) =>
    control.children.find(child => child.className.includes("agent-badge"))?.text ?? null);
  assert.deepEqual(providerLabels(defaultItems), [null, "G", "C"]);
  assert.ok(defaultItems[0].control.children.some(child => child.className === "badge workflow-phase-range"));
  assert.ok(defaultItems[0].control.children.some(child => child.className.includes("audit-badge")));
  assert.ok(defaultItems[0].row.children.some(child => child.className === "workflow-hint"));

  // Custom settings: enable O, hide C, hide phase range / audit / timing
  const customItems = await renderWorkflowItems(workflow, Date.now(), {
    settings: {
      badges: { openai: true, gemini: true, claude: false },
      workflow: { showCommanders: false, showAuditBadge: false, showPhaseRange: false, showTiming: false },
    },
  });
  assert.deepEqual(providerLabels(customItems), ["O", "G", null]);
  assert.equal(customItems[0].control.children.some(child => child.className === "badge workflow-phase-range"), false);
  assert.equal(customItems[0].control.children.some(child => child.className.includes("audit-badge")), false);
  assert.equal(customItems[0].row.children.some(child => child.className === "workflow-hint"), false);

  // Notify config update preserves webhook secret & unknown fields without leaking them in view
  const dir = await mkdtemp(join(tmpdir(), "agy-codex-notify-set-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const file = join(dir, "notify.json");
  await writeFile(file, JSON.stringify({
    enabled: true,
    min_turn_seconds: 20,
    custom_key: "keep-me",
    macos: { enabled: true, sound: "Ping" },
    feishu: { enabled: false, webhook_url: "https://example.invalid/hook", secret: "top-secret" },
  }, null, 2), "utf8");

  const updated = updateNotifyConfig({ enabled: false, minTurnSeconds: 45, macosEnabled: false, feishuEnabled: true }, file);
  const view = notifySettingsView(updated);
  assert.deepEqual(view, {
    enabled: false,
    minTurnSeconds: 45,
    macosEnabled: false,
    feishuEnabled: true,
    feishuConfigured: true,
    feishuMode: "webhook",
    feishuDeliveryMode: "thread",
    feishuDomain: "feishu",
    feishuAppId: "",
    feishuHasAppSecret: false,
    feishuDefaultChatId: "",
    feishuAllowedOpenIds: [],
    feishuAutoStartBridge: true,
    feishuNotifyEvents: { question: true, error: true, turnDone: true, codexWorker: false },
    feishuWebhookConfigured: true,
    feishuHasWebhookSecret: true,
    feishuBindings: {},
  });
  assert.equal("webhook_url" in view, false);
  assert.equal("secret" in view, false);

  const rawSaved = JSON.parse(await readFile(file, "utf8"));
  assert.equal(rawSaved.custom_key, "keep-me");
  assert.equal(rawSaved.macos.sound, "Ping");
  assert.equal(rawSaved.feishu.webhook_url, "https://example.invalid/hook");
  assert.equal(rawSaved.feishu.secret, "top-secret");
  assert.equal(rawSaved.min_turn_seconds, 45);
});

test("normalizes and persists the Feishu session delivery mode", async t => {
  const dir = await mkdtemp(join(tmpdir(), "agy-feishu-delivery-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const file = join(dir, "notify.json");
  for (const value of [undefined, "bad-mode", null, 123, []]) {
    await writeFile(file, JSON.stringify({ feishu: { delivery_mode: value, future_field: true } }));
    assert.equal(notifySettingsView(readNotifyConfig(file)).feishuDeliveryMode, "thread");
    const normalized = updateNotifyConfig({ feishuEnabled: true }, file);
    assert.equal(normalized.raw.feishu.delivery_mode, "thread");
    assert.equal(normalized.raw.feishu.future_field, true);
  }
  for (const mode of ["card_only", "stream", "thread"]) {
    const changed = updateNotifyConfig({ feishuDeliveryMode: mode }, file);
    assert.equal(notifySettingsView(changed).feishuDeliveryMode, mode);
    assert.equal(JSON.parse(await readFile(file, "utf8")).feishu.delivery_mode, mode);
    assert.equal(updateNotifyConfig({ feishuEnabled: false }, file).raw.feishu.delivery_mode, mode);
  }
  updateNotifyConfig({ feishuDeliveryMode: "card_only" }, file);
  assert.equal(updateNotifyConfig({ feishuDeliveryMode: "invalid" }, file).raw.feishu.delivery_mode, "thread");
});

test("reads spinoffs/origin from workflow.json and renders outward arrow, inline badges, and origin back-link", async t => {
  const baseDir = await mkdtemp(join(tmpdir(), "agy-codex-spinoff-"));
  t.after(() => rm(baseDir, { recursive: true, force: true }));
  const parentRoot = join(baseDir, "04-betaNet");
  const childRoot1 = join(baseDir, "04-1-mf-infomap");
  const childRoot2 = join(baseDir, "04-2-force2elec");
  await mkdir(join(parentRoot, ".agy-codex"), { recursive: true });
  await mkdir(join(childRoot1, ".agy-codex"), { recursive: true });

  await writeFile(join(parentRoot, ".agy-codex", "workflow.json"), JSON.stringify({
    version: 1,
    nodes: [
      { id: "P0", kind: "plan", title: "Master Plan" },
      {
        id: "m8-1",
        kind: "milestone",
        title: "Milestone Spawn Point",
        spinoffs: [
          { project: "../04-1-mf-infomap", label: "04-1-mf-infomap", target_node_id: "P0", summary: "InfoMap sub-project" },
          { project: "../04-2-force2elec", summary: "Force2Elec sub-project" },
          { label: "missing-project-ignored" },
        ],
      },
    ],
    edges: [{ from: "P0", to: "m8-1", kind: "flow" }],
  }), "utf8");

  await writeFile(join(childRoot1, ".agy-codex", "workflow.json"), JSON.stringify({
    version: 1,
    origin: { project: "../04-betaNet", node_id: "m8-1", label: "04-betaNet" },
    nodes: [{ id: "P0", kind: "plan", title: "P0-InfoMap Plan" }],
    edges: [],
  }), "utf8");

  const parentWarnings = [];
  const parentWf = await readWorkflow(parentRoot, parentWarnings);
  assert.equal(parentWarnings.length, 1);
  assert.match(parentWarnings[0], /ignored invalid spinoff entry/);
  const spawnNode = parentWf.nodes.find(n => n.id === "m8-1");
  assert.equal(spawnNode.spinoffs.length, 2);
  assert.equal(spawnNode.spinoffs[0].project, resolve(childRoot1));
  assert.equal(spawnNode.spinoffs[0].label, "04-1-mf-infomap");
  assert.equal(spawnNode.spinoffs[0].targetNodeId, "P0");
  assert.equal(spawnNode.spinoffs[1].project, resolve(childRoot2));
  assert.equal(spawnNode.spinoffs[1].label, "04-2-force2elec");

  const childWarnings = [];
  const childWf = await readWorkflow(childRoot1, childWarnings);
  assert.deepEqual(childWarnings, []);
  assert.deepEqual(childWf.origin, {
    project: resolve(parentRoot),
    nodeId: "m8-1",
    label: "04-betaNet",
  });

  const parentLayout = layoutWorkflow(parentWf);
  const childLayout = layoutWorkflow(childWf);
  assert.ok(parentLayout.width > childLayout.width, "spinoff layout should reserve right gutter for outward arrow");

  const { renderWorkflow } = await mediaModule("workflow.js");
  const makeEl = (tag, className = "", text = "") => {
    const listeners = {};
    const el = {
      tag, className, textContent: String(text), children: [], attributes: {}, dataset: {}, style: {}, listeners,
      classList: {
        add(...c) { el.className = [...new Set([...el.className.split(" ").filter(Boolean), ...c])].join(" "); },
        contains(c) { return el.className.split(" ").includes(c); },
        toggle(c, f) { const has = el.classList.contains(c); const next = f ?? !has; if (next && !has) el.classList.add(c); if (!next && has) el.className = el.className.split(" ").filter(x => x !== c).join(" "); return next; },
      },
      append(...nodes) { el.children.push(...nodes); },
      setAttribute(k, v) { el.attributes[k] = String(v); },
      addEventListener(type, fn) { (listeners[type] ??= []).push(fn); },
      click() { for (const fn of listeners.click ?? []) fn({ stopPropagation() {} }); },
      get childElementCount() { return el.children.length; },
    };
    return el;
  };
  const helpers = {
    element: makeEl,
    svg: (tag, attrs = {}) => { const e = makeEl(tag, attrs.class ?? ""); e.attributes = attrs; return e; },
    button: (text, cls, onClick) => { const b = makeEl("button", cls, text); if (onClick) b.addEventListener("click", onClick); return b; },
    statusLabel: s => makeEl("span", "badge", s),
    outcomeLabel: o => makeEl("span", "badge", o),
    timeLabel: t => { const e = makeEl("time", "", String(t)); e.title = String(t); return e; },
    countLabel: (n, u) => n + " " + u + (n === 1 ? "" : "s"),
    durationLabel: () => makeEl("span", "row-duration", "1m"),
    createUnreadDot: () => makeEl("span", "unread-dot"),
  };

  const jumpedSpinoffs = [];
  const parentRendered = renderWorkflow(
    { root: parentRoot, label: "04-betaNet", workflow: parentWf, layout: parentLayout },
    helpers,
    () => {},
    false,
    { onJumpSpinoff: sp => jumpedSpinoffs.push(sp) },
  );
  const m8Item = parentRendered.items.find(it => it.node.id === "m8-1");
  const spinoffArrow = m8Item.dot.children.find(c => c.className === "workflow-spinoff-arrow");
  assert.ok(spinoffArrow, "source node dot should render outward spinoff SVG arrow");
  spinoffArrow.click();
  assert.equal(jumpedSpinoffs.length, 1);
  assert.equal(jumpedSpinoffs[0].project, resolve(childRoot1));

  const spinoffBadges = m8Item.row.children.filter(c => c.className.includes("spinoff-badge"));
  assert.equal(spinoffBadges.length, 2);
  assert.equal(spinoffBadges[0].textContent, "↗ 04-1-mf-infomap");
  assert.equal(spinoffBadges[1].textContent, "↗ 04-2-force2elec");
  spinoffBadges[1].click();
  assert.equal(jumpedSpinoffs.length, 2);
  assert.equal(jumpedSpinoffs[1].project, resolve(childRoot2));

  const jumpedOrigins = [];
  const childRendered = renderWorkflow(
    { root: childRoot1, label: "04-1-mf-infomap", workflow: childWf, layout: childLayout },
    helpers,
    () => {},
    false,
    { onJumpOrigin: orig => jumpedOrigins.push(orig) },
  );
  const heading = childRendered.section.children.find(c => c.className.includes("workflow-heading"));
  const originBar = heading.children.find(c => c.className === "workflow-origin-bar");
  assert.ok(originBar, "child project header should render origin back-link bar");
  const originBtn = originBar.children[0];
  assert.equal(originBtn.textContent, "← 来自 04-betaNet · m8-1");
  originBtn.click();
  assert.equal(jumpedOrigins.length, 1);
  assert.equal(jumpedOrigins[0].project, resolve(parentRoot));
  assert.equal(jumpedOrigins[0].nodeId, "m8-1");
});

test("patches Feishu app and webhook settings atomically without exposing credentials", async t => {
  const dir = await mkdtemp(join(tmpdir(), "agy-feishu-config-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const file = join(dir, "notify.json");
  await writeFile(file, JSON.stringify({
    future: { keep: true },
    feishu: {
      enabled: false, webhook_url: "https://example.invalid/private-hook", secret: "old-webhook-secret",
      notify_events: { future_event: true }, future_field: "keep",
    },
  }), { mode: 0o644 });
  const legacy = notifySettingsView(readNotifyConfig(file));
  assert.equal(legacy.feishuMode, "webhook");
  assert.equal(legacy.feishuConfigured, true);

  const configured = updateNotifyConfig({
    feishuEnabled: true,
    feishuMode: "app",
    feishuDomain: "lark",
    feishuAppId: " cli_example ",
    feishuAppSecret: "app-private-secret",
    feishuDefaultChatId: " oc_default ",
    feishuAllowedOpenIds: [" ou_one ", "ou_two", "ou_one", ""],
    feishuAutoStartBridge: false,
    feishuNotifyEvents: { question: false, error: true, turnDone: false, codexWorker: true },
  }, file);
  assert.equal((await stat(file)).mode & 0o777, 0o600);
  const view = notifySettingsView(configured);
  assert.deepEqual(view.feishuNotifyEvents, { question: false, error: true, turnDone: false, codexWorker: true });
  assert.deepEqual(view.feishuAllowedOpenIds, ["ou_one", "ou_two"]);
  assert.equal(view.feishuAppId, "cli_example");
  assert.equal(view.feishuDomain, "lark");
  assert.equal(view.feishuDefaultChatId, "oc_default");
  assert.equal(view.feishuAutoStartBridge, false);
  assert.equal(view.feishuHasAppSecret, true);
  assert.equal(view.feishuConfigured, true);
  assert.equal(view.feishuWebhookConfigured, true);
  assert.equal(view.feishuHasWebhookSecret, true);
  const serialized = JSON.stringify(view);
  for (const secret of ["app-private-secret", "old-webhook-secret", "private-hook", "app_secret", "webhook_url"]) {
    assert.equal(serialized.includes(secret), false);
  }
  assert.equal(configured.raw.feishu.notify_events.future_event, true);
  assert.equal(configured.raw.feishu.future_field, "keep");
  assert.deepEqual(configured.raw.future, { keep: true });
  assert.equal(configured.raw.feishu.default_chat_id, "oc_default");

  let updated = updateNotifyConfig({
    feishuAppSecret: "  ", feishuWebhookSecret: "", feishuNotifyEvents: { error: false },
  }, file);
  assert.equal(updated.raw.feishu.app_secret, "app-private-secret");
  assert.equal(updated.raw.feishu.secret, "old-webhook-secret");
  assert.deepEqual(notifySettingsView(updated).feishuNotifyEvents, {
    question: false, error: false, turnDone: false, codexWorker: true,
  });
  updated = updateNotifyConfig({ feishuClearAppSecret: true }, file);
  assert.equal(notifySettingsView(updated).feishuHasAppSecret, false);
  assert.equal(notifySettingsView(updated).feishuConfigured, false);
  updated = updateNotifyConfig({
    feishuMode: "webhook", feishuWebhookUrl: "https://example.invalid/new-hook", feishuWebhookSecret: "new-secret",
  }, file);
  assert.equal(notifySettingsView(updated).feishuConfigured, true);
  assert.equal(updated.raw.feishu.secret, "new-secret");
  assert.equal(updated.raw.feishu.app_id, "cli_example");
  updated = updateNotifyConfig({ feishuClearWebhookSecret: true, feishuWebhookUrl: "" }, file);
  assert.equal(notifySettingsView(updated).feishuHasWebhookSecret, false);
  assert.equal(notifySettingsView(updated).feishuWebhookConfigured, false);
  assert.equal(notifySettingsView(updated).feishuConfigured, false);
  assert.deepEqual(await readdir(dir), ["notify.json"]);
});

test("resolves Feishu bindings in conversation, project and global order including empty inheritance and muting", async t => {
  const dir = await mkdtemp(join(tmpdir(), "agy-feishu-bindings-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const file = join(dir, "notify.json");
  const projectRoot = "/test/project";
  const conversationId = "conv-example";
  const scopeKey = "conversation:" + conversationId;
  const projectKey = "project:" + projectRoot;
  const state = () => resolveCommanderFeishuState(readNotifyConfig(file), projectRoot, conversationId);

  assert.equal(state().source, "unconfigured");
  updateNotifyConfig({
    feishuEnabled: true, feishuMode: "app", feishuAppId: "cli_app", feishuAppSecret: "fixture-app-secret",
    feishuDefaultChatId: "oc_global",
  }, file);
  assert.deepEqual(state(), {
    scopeKey, ownBinding: undefined, projectBinding: undefined, effectiveEnabled: true,
    effectiveChatId: "oc_global", source: "global",
  });
  updateFeishuBinding(projectKey, { enabled: true, chatId: "oc_project", label: "Project" }, file);
  assert.equal(state().source, "project");
  assert.equal(state().effectiveChatId, "oc_project");
  updateFeishuBinding(scopeKey, { enabled: true, chatId: " ou_commander ", label: "Commander" }, file);
  assert.deepEqual(state(), {
    scopeKey, ownBinding: { enabled: true, chatId: "ou_commander", label: "Commander" },
    projectBinding: { enabled: true, chatId: "oc_project", label: "Project" },
    effectiveEnabled: true, effectiveChatId: "ou_commander", source: "commander",
  });
  assert.deepEqual(readNotifyConfig(file).raw.feishu.bindings[scopeKey], {
    enabled: true, chat_id: "ou_commander", label: "Commander",
  });
  updateFeishuBinding(scopeKey, { enabled: false }, file);
  assert.equal(state().source, "muted");
  assert.equal(state().effectiveEnabled, false);
  assert.equal(state().effectiveChatId, "");
  assert.equal(state().ownBinding.chatId, "ou_commander");

  updateFeishuBinding(scopeKey, { enabled: true, chatId: "" }, file);
  assert.equal(state().source, "project");
  assert.equal(state().effectiveChatId, "oc_project");
  updateFeishuBinding(projectKey, { enabled: false }, file);
  assert.equal(state().source, "muted");
  assert.equal(state().effectiveEnabled, false);
  updateFeishuBinding(scopeKey, { chatId: "ou_override" }, file);
  assert.equal(state().source, "commander");
  assert.equal(state().effectiveEnabled, true);
  updateFeishuBinding(scopeKey, null, file);
  assert.equal(state().ownBinding, undefined);
  assert.equal(state().source, "muted");
  updateFeishuBinding(projectKey, null, file);
  assert.equal(state().source, "global");
  updateNotifyConfig({ enabled: false }, file);
  assert.equal(state().source, "muted");
  assert.equal(state().effectiveEnabled, false);
  updateNotifyConfig({ enabled: true, feishuDefaultChatId: "" }, file);
  assert.equal(state().source, "unconfigured");
  updateFeishuBinding(scopeKey, { chatId: "ou_only" }, file);
  assert.equal(state().effectiveEnabled, true);
  assert.equal(notifySettingsView(readNotifyConfig(file)).feishuConfigured, false);
  updateNotifyConfig({ feishuMode: "webhook", feishuWebhookUrl: "https://example.invalid/test" }, file);
  updateFeishuBinding(scopeKey, null, file);
  assert.equal(state().effectiveEnabled, true);
  assert.equal(state().source, "global");
  assert.throws(() => updateFeishuBinding("__proto__", {}, file), /Invalid Feishu binding scope/);
  assert.deepEqual(notifySettingsView(readNotifyConfig(file)).feishuBindings, {});
});

test("runs scoped Feishu tests and parses success, nonzero JSON errors and missing hooks", async t => {
  const dir = await mkdtemp(join(tmpdir(), "agy-feishu-test-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const hook = join(dir, "feishu test.py");
  await writeFile(hook, [
    "from argparse import ArgumentParser",
    "import json, sys",
    "p = ArgumentParser()",
    "p.add_argument('--test-feishu', action='store_true')",
    "for key in ('project', 'conversation-id', 'chat-id'): p.add_argument('--' + key)",
    "args = p.parse_args()",
    "if not args.test_feishu: sys.exit(2)",
    "if args.chat_id == 'fail':",
    "    print(json.dumps({'ok': False, 'error': 'test rejected'}))",
    "    sys.exit(1)",
    "print(json.dumps({'ok': True, 'message_id': '|'.join([args.project or '', args.conversation_id or '', args.chat_id or ''])}))",
  ].join("\n"));
  assert.deepEqual(await sendFeishuTestNotification({
    projectRoot: "/a project", conversationId: "-conversation", chatId: "oc_test",
  }, hook), { ok: true, messageId: "/a project|-conversation|oc_test" });
  assert.deepEqual(await sendFeishuTestNotification({ chatId: "fail" }, hook), { ok: false, error: "test rejected" });
  assert.equal((await sendFeishuTestNotification({}, join(dir, "missing.py"))).ok, false);
  await writeFile(hook, "print('invalid json')");
  assert.equal((await sendFeishuTestNotification({}, hook)).ok, false);
});

async function bridgeFixture(t) {
  const home = await mkdtemp(join(tmpdir(), "agy-feishu-bridge-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  const configDir = join(home, ".gemini", "config");
  const configPath = join(configDir, "notify.json");
  const runtimeDir = join(home, ".gemini", "antigravity-cli");
  const statusPath = join(runtimeDir, "feishu_bridge_status.json");
  const python = join(configDir, "feishu-venv", "bin", "python");
  const script = join(configDir, "hooks", "feishu_bridge.py");
  await Promise.all([mkdir(runtimeDir, { recursive: true }), mkdir(dirname(python), { recursive: true }), mkdir(dirname(script), { recursive: true })]);
  return { home, configPath, statusPath, python, script, manager: new FeishuBridgeManager(home) };
}

test("parses bridge status, verifies live PIDs, and distinguishes missing dependencies and configuration", async t => {
  const { manager, configPath, statusPath, python, script } = await bridgeFixture(t);
  assert.deepEqual(manager.getBridgeStatus(), {
    state: "not_configured", pid: undefined, depsInstalled: false, scriptInstalled: false,
    updatedAt: undefined, lastError: undefined, messagesHandled: undefined,
  });
  updateNotifyConfig({ feishuEnabled: true, feishuAppId: "cli_bridge", feishuAppSecret: "bridge-app-secret" }, configPath);
  assert.equal(manager.getBridgeStatus().state, "missing_deps");
  await writeFile(python, "");
  assert.equal(manager.getBridgeStatus().depsInstalled, true);
  assert.equal(manager.getBridgeStatus().scriptInstalled, false);
  await writeFile(script, "");
  assert.equal(manager.getBridgeStatus().state, "stopped");
  const raw = {
    state: "connected", pid: process.pid, updated_at: 12345.5, domain: "feishu",
    last_error: "", messages_handled: 9,
  };
  await writeFile(statusPath, JSON.stringify(raw));
  assert.deepEqual(manager.getBridgeStatus(), {
    state: "connected", pid: process.pid, depsInstalled: true, scriptInstalled: true,
    updatedAt: 12345.5, lastError: "", messagesHandled: 9,
  });
  await writeFile(statusPath, JSON.stringify({ ...raw, state: "starting" }));
  assert.equal(manager.getBridgeStatus().state, "starting");
  await writeFile(statusPath, JSON.stringify({ ...raw, pid: -1 }));
  assert.equal(manager.getBridgeStatus().pid, undefined);
  assert.equal(manager.getBridgeStatus().state, "stopped");
  await writeFile(statusPath, JSON.stringify({ ...raw, state: "error", pid: 0, last_error: "bad bridge-app-secret" }));
  assert.equal(manager.getBridgeStatus().state, "error");
  assert.equal(manager.getBridgeStatus().lastError, "bad [redacted]");
  await writeFile(statusPath, JSON.stringify({ ...raw, pid: "123", updated_at: "now", messages_handled: -1 }));
  assert.equal(manager.getBridgeStatus().pid, undefined);
  assert.equal(manager.getBridgeStatus().updatedAt, undefined);
  assert.equal(manager.getBridgeStatus().messagesHandled, undefined);
  await writeFile(statusPath, "{partial");
  assert.equal(manager.getBridgeStatus().state, "stopped");
  updateNotifyConfig({ feishuMode: "webhook" }, configPath);
  assert.equal(manager.getBridgeStatus().state, "not_configured");
});

test("starts a detached bridge once across manager instances and stops and restarts it", async t => {
  const { home, manager, configPath, statusPath, python, script } = await bridgeFixture(t);
  const python3 = execFileSync("python3", ["-c", "import sys; print(sys.executable)"], { encoding: "utf8" }).trim();
  await symlink(python3, python);
  await writeFile(script, [
    "import json, os, signal, time",
    "from pathlib import Path",
    "status = Path(" + JSON.stringify(statusPath) + ")",
    "def write(state):",
    "    status.write_text(json.dumps({'state': state, 'pid': os.getpid(), 'updated_at': time.time(), 'messages_handled': 0}))",
    "def stop(*args):",
    "    write('stopped')",
    "    raise SystemExit(0)",
    "signal.signal(signal.SIGTERM, stop)",
    "time.sleep(0.15)",
    "write('connected')",
    "while True: time.sleep(0.1)",
  ].join("\n"));
  updateNotifyConfig({ feishuEnabled: true, feishuAppId: "cli_bridge", feishuAppSecret: "bridge-app-secret" }, configPath);
  const other = new FeishuBridgeManager(home);
  try {
    const started = await manager.autoStartBridge();
    assert.ok(started.pid);
    assert.equal((await other.startBridge()).pid, started.pid);
    const { setTimeout: delay } = require("node:timers/promises");
    const deadline = Date.now() + 4000;
    while (other.getBridgeStatus().state !== "connected" && Date.now() < deadline) await delay(25);
    assert.equal(other.getBridgeStatus().state, "connected");
    const restarted = await other.restartBridge();
    assert.ok(restarted.pid);
    assert.notEqual(restarted.pid, started.pid);
    assert.equal((await manager.startBridge()).pid, restarted.pid);
    assert.equal((await other.stopBridge()).state, "stopped");
    assert.equal(manager.getBridgeStatus().pid, undefined);
    assert.equal((await readdir(dirname(statusPath))).includes("feishu_bridge_status.json"), false);
  } finally {
    await other.stopBridge();
  }
});
