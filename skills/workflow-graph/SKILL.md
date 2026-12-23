---
name: workflow-graph
description: >-
  Manage and maintain a project's explicit logical development workflow DAG
  (`<project>/.agy-codex/workflow.json`) for the `agy-codex-graph` VS Code
  extension's Workflow Map view. Tracks how research/engineering plans, Codex
  sessions, parallel exploration forks, logical merge/decision points, and
  auxiliary ops sessions connect logically. Use when mapping a project's
  existing sessions into a logical flowchart, recording a fork or logical merge
  between branches, updating a stage's key conclusion, or coordinating with
  `drive-codex`.
---

# Logical Development Workflow Graph (`workflow-graph`)

Maintain `<project>/.agy-codex/workflow.json` so the `agy-codex-graph` VS Code extension can render a clean **Workflow Map (开发流程图)** alongside its physical **Session Graph (泳道时间线)**.

## Why a Separate Logical Graph?

Physical Codex threads (`~/.codex/state_*.sqlite`) only record parent-child subagent spawns, not *why* two independent sessions forked or *where* their conclusions merged before starting the next stage. `<project>/.agy-codex/workflow.json` captures that logical structure in plain, Git-friendly JSON:

- **Node kinds (`kind`)**:
  - `plan`: Top-level research proposal, design doc, or master planning session.
  - `session`: Mainline or branch engineering/experiment session (usually bound to `session_id`).
  - `merge`: Logical convergence / decision node (e.g. synthesizing `s1-1` + `s1-2` before forking `s2-1` + `s2-2`). May or may not have a `session_id`.
  - `milestone`: Key checkpoint or release gate.
  - `ops`: Auxiliary troubleshooting/environment/infra side-session (collapsible/hideable in the UI).
- **Edge kinds (`kind`)**:
  - `flow`: Sequential progression (e.g. `P0 -> s0.1 -> s0.2`, `m2 -> s3`).
  - `fork`: Parallel exploration split (`1 -> N`, nesting depth `+1`, e.g. `s0.3 -> s1-1, s1-2`).
  - `merge`: Converging branches into a logical merge/decision node (`N -> 1`, nesting depth `-1`).
  - `ref`: Cross-branch reference or horizontal comparison (dashed edge, e.g. `s2-1 -.-> s2-2`).
  - `ops`: Auxiliary troubleshooting sidecar attached to a mainline node (dashed edge).

## Unified Node & Session Naming Standard (Depth-Algebra Convention)

Apply this exact naming scheme to both `workflow.json` (`id` and `title` prefix) and Codex Desktop session names across projects:

- **Prefixes by Node Kind**:
  - `P` for `plan` nodes (e.g. `P0`)
  - `s` for mainline/experiment `session` nodes (top-level sequential stages `s.0`, `s.1`, `s.2`, `s.3` omit the first dot → `s0`, `s1`, `s2`, `s3`)
  - `m` for `merge` decision nodes (e.g. `m1`, `m2-2`, `m2`)
  - `ops` for auxiliary troubleshooting `ops` nodes (e.g. `ops-1`, `ops-2`)
- **Nesting Depth Algebra (`-` vs `.` vs `m`)**:
  - **`-k` (Parallel Fork, depth `+1`)**: Appending `-1`, `-2`, ... creates parallel sibling branches under the current node (e.g. `s2-1`, `s2-2`; nested sub-forks `s2-2-1`, `s2-2-2`).
  - **`.k` (Sequential Continuation, depth `+0`)**: Appending `.1`, `.2`, ... extends the exact same logical line sequentially (`X` implicitly equals `X.0`; e.g. `s0.1 -> s0.2 -> s0.3`, `s3 -> s3.1`). Never use `-` for sequential follow-ups.
  - **`m` (Merge Node, depth `-1`)**: Each `m` node strictly pops one level of parallel nesting back to the parent depth (e.g. `s2-2-1` + `s2-2-2` → `m2-2` → `s2-2.1`; `s2-1` + `s2-2.1` + `s2-3` + `s2-4` → `m2` → `s3`).
- **Single-Node Exclusivity Rule (No `.1` / `-1` Collision)**:
  - A node `X` either continues linearly without forking (`X -> X.1`), OR forks into parallel sub-branches (`X -> X-1, X-2`) and only advances to `X.1` after those sub-branches converge via `mX`. Never emit both a concurrent `X.1` and `X-1` from the same node. If `X.1` later forks again, name the new sub-branches `X.1-1`, `X.1-2`.
- **Title Format**: `<id>-<concise Chinese task title>` (e.g. `s2-2.1-配对与 12 处分叉同步数合体定标`, `s3-MACE 自动诊断分叉与等参对照`). Keep `workflow.json` node `id`/`title` and Codex Desktop session name synchronized.

## Core Commands (`workflow_graph.py`)

Always invoke `~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py` via `run_command`.

### 1. Auto-Infer Starter Graph from Existing Project Sessions
Scans Codex SQLite + `session_index.jsonl` + cross-thread references (`Referenced chats`) + naming prefixes (`s1-1`, `s2-1`, etc.) to draft `<project>/.agy-codex/workflow.json`:
```bash
# Preview inferred graph
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py infer \
  --project "/path/to/project"

# Write starter .agy-codex/workflow.json (won't overwrite unless --force)
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py infer \
  --project "/path/to/project" --write
```
After `infer --write`, review the project's key sessions (using `read-codex-session`) and refine logical merges, stage labels, and 1-sentence `summary` takeaways with `add-node`, `merge`, and `update`.

### 2. Add or Upsert a Node (with Optional Upstream Edges & Phase Range)
The same `session_id` may appear multiple times in `workflow.json` under different node IDs when you revisit an earlier session (e.g. returning to a Plan session after S1). Pass `--phases 1-2` / `--phases 3-4` to bind each logical node to its specific Phase range; the VS Code `Workflow Map` marks revisit nodes with a left-side return arrow and highlights those phases in the drawer:
```bash
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py add-node \
  --project "/path/to/project" \
  --id "s2-1-prototype" \
  --kind session \
  --agent codex \
  --stage "S2" \
  --title "s2-1-多精度分叉架构原型" \
  --session-id "01a1fbd1-1571-77d1-9acb-178c3216663f" \
  --phases "1-4" \
  --summary "在 SchNet 上验证多精度分叉架构原型" \
  --from "merge-s1" \
  --edge-kind fork \
  --edge-label "原型验证"
```
- Pass `--agent agy` (with `--session-id <agy_conversation_id>`) to bind an Agy (Gemini) standalone session or `invoke_subagent` conversation directly onto `Workflow Map` (rendered with `✦ Agy` badge, star lane dot, real duration/phases from `transcript.jsonl`, and `agy --resume` / `Send prompt` actions).

### 3. Record a Logical Merge / Decision Node
Use this when multiple parallel sessions converge into a decision or synthesis before the next stage forks:
```bash
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py merge \
  --project "/path/to/project" \
  --id "merge-s1" \
  --stage "Merge" \
  --title "S1 结论收束 → 启动多精度分叉" \
  --from "s1-1" "s1-2" \
  --summary "确认分离选参与 SchNet 参照规律，决定在 S2 并行验证多精度分叉架构"
```

### 4. Add a Reference / Dependency Edge
```bash
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py add-edge \
  --project "/path/to/project" \
  --from "s2-1" --to "s2-2" --kind ref --label "横向对比"
```

### 5. Update a Node's Conclusion or Attach Auxiliary Blind-Audit Tags (Zero Flowchart Clutter)
```bash
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py update \
  --project "/path/to/project" \
  --id "s1-1" \
  --summary "完成 AlphaNet E/F 分离选参与隐状态诊断，发现能量/力敏感通道差异"

# Attach a blind-review / filter verdict directly onto an existing session or merge node
# NEVER create a separate standalone flowchart node for an intermediate audit/filter subagent
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py audit \
  --project "/path/to/project" \
  --node "s1-1" \
  --verdict caution \
  --reviewer agy-blind \
  --session-id "<subagent_conversation_id>" \
  --summary "原始力误差仅 0.014–0.081 eV/Å，但高密度碳稳定化需实测灵敏度"
```
- **Why Auxiliary Tags Instead of Extra Nodes**: Intermediate blind-review / filter subagents exist to de-bias conclusions, not to expand the scientific DAG. Attaching them to `node.reviews` surfaces a compact badge on the existing node row and keeps the full audit record inside the node's detail drawer so `Workflow Map` stays clean and readable.
- **Track Sub-Commanders (Pattern C)**: When using an Agy Sub-Commander to isolate noisy multi-round Codex babysitting from the Main Commander, register it in the top `commanders` mini-tree (`commander register --role sub --parent <main_cmd_id> --manages ...`) rather than adding proxy nodes to `nodes[]`.

### 6. Inspect & Validate
```bash
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py show --project "/path/to/project"
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py validate --project "/path/to/project"
```

### 7. Manage Project Todo List (`<project>/.agy-codex/todo.json`)
Keep upcoming work, follow-ups, and blocked items synced with the VS Code `Project Todos` sidebar and `Todo` tab (with optional linkage to a `workflow_node_id`):
```bash
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py todo add \
  --project "/path/to/project" \
  --title "等 17228 跑完对比 MACE 与 AlphaNet 指标" \
  --priority P1 \
  --node "s3-1" \
  --note "重点对比 unseen MAE 与力误差"

python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py todo list --project "/path/to/project"
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py todo done --project "/path/to/project" --id "todo-1"
```

### 8. Spawn an Independent Sub-Project Workflow Tree (`spawn-project`)
When a research/engineering direction graduates into an independent sub-project (not just a method fork within the same DAG), use `spawn-project` to create a sibling workspace directory following the `<NN>-<k>-<slug>` auto-increment convention (e.g. `04-betaNet` → `04-1-mf-infomap`, `04-2-force2elec`, `04-3-...`; `07-fractional_dft` → `07-2-errsh_next`, `07-3-er_dftu_pbc`, `07-4-...`), initialize its own `.agy-codex/workflow.json` with an `origin` back-link, and attach a clickable outward `spinoffs[]` link on the parent node:
```bash
# Auto-create sibling folder <NN>-<k>-<slug>, initialize child workflow.json, and link bidirectionally
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py spawn-project \
  --project "/path/to/04-betaNet" \
  --from-node "m8-1" \
  --slug "mf-infomap" \
  --title "P0-多精度信息熵图谱独立课题" \
  --summary "从主线派生的独立子课题"

# Or bind an already-existing sibling sub-project without overwriting its nodes
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py spawn-project \
  --project "/path/to/04-betaNet" \
  --from-node "m8-1" \
  --dir-name "04-1-mf-infomap" \
  --bind-existing \
  --summary "绑定既有独立子课题"
```
- In the VS Code `Workflow Map`, the source node displays an outward arrow beside its dot plus clickable `↗ <label>` badge(s); clicking automatically opens the child project (if not already open) and jumps to its root node, while the child project header displays a clickable `← 来自 <parent> · <node_id>` back-link.

### 9. Manage Commander (Agy) Sessions (`commanders` in `workflow.json`)
Use three layers of responsibility:

- **Main-Cmd**: strategic and technical reasoning partner to the user, DAG owner and parallel dispatcher. Delegate heavy tests and SSH operations.
- **Sub-Cmd**: independently own a branch across multiple iterations and workers, including tests, retries and watchdog monitoring. Escalate direction changes, No-Go decisions and major budget changes.
- **Worker**: execute a concrete coding, testing or compute task and return verified results and artifact paths.

Track three acceptance metrics: Main-Cmd's fraction of time spent on direct operations, elapsed time from failure/stall to detection, and avoidable serial idle time while independent branches are ready. Keep all three low through delegation, watchdogs and parallel dispatch.

Track orchestrating Agy sessions as a separate commander mini-tree above the Workflow Map (`✦` active main commander, `✧` active sub-commander, muted `✦` retired). Registering a new `main` commander automatically retires the previous active `main` commander and links it as `parent_id`; active ownership of each workflow node is strictly unique across active commanders:
- **When to Register vs. Not Hijack `main`**:
  - When you load `workflow-graph` to actively orchestrate a project's `workflow.json`, check whether your current `Conversation ID` is already listed in `commanders` (`workflow_graph.py commander list --project ...`).
  - If this session is taking over as the project's primary orchestrator, run `commander register --role main --conversation-id <Conversation ID> --manages ...` (this automatically retires the previous `main` commander and records the handoff lineage).
  - If this session is only a short ad-hoc lookup/troubleshooting chat or a parallel branch orchestrator, **do NOT register as `main`** (either leave `commanders` untouched or register as `--role sub --parent <active_main_id>` so you never mistakenly retire the real main commander).
  - Whenever you spawn or take over supervision of a workflow node, run `commander link` so `manages` stays accurate.
```bash
python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py commander register \
  --project "/path/to/project" \
  --title "统筹插件开发与工作流维护" \
  --conversation-id "<agy-conversation-uuid>" \
  --role main \
  --manages "s-01a20303" \
  --summary "负责 MVP 至 Iteration 14 统筹与审计"

python3 ~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py commander link \
  --project "/path/to/project" --id "cmd-1" --manages "node-a" "node-b"
```
- Use `commander link --id @caller --manages ...` to resolve the active commander from `ANTIGRAVITY_CONVERSATION_ID`. An unknown caller falls back to assigning unowned nodes to the active main. Add `--keep-existing-active` to preserve existing active ownership and `--existing-nodes-only` to skip references absent from the workflow. Explicit links without the ownership flag transfer ownership.

## Integration with `drive-codex`

- **Branch Lifecycle & Termination Philosophy (No Ambiguous Dangling Tails)**: Every branch tip in `workflow.json` should clearly signal its true engineering/research state, independent of whether the Codex turn itself is currently streaming:
  - **Ongoing / Long-Running Background Work (`outcome: "in_progress"`)**: When a Codex session has finished its current turn (`Execution: done`) after submitting long-running Slurm/GPU jobs, waiting on external compute, or between multi-round iterations, **explicitly mark the node `--outcome in_progress`** (shows a green **`in-progress`** badge in `Workflow Map` and stays highlighted under the **`Active`** filter). Transition it to `merged`, `parked`, or `abandoned` once the work truly concludes.
  - **Adopted / Converged (`outcome: "merged"`)**: Connect back to the mainline or a `merge` node and mark `--outcome merged`.
  - **Dead-end / No-Go (`outcome: "abandoned"`)**: Do NOT force a dead-end branch back onto the mainline just to hide a dangling tail. Terminate it cleanly with `--outcome abandoned` (renders as **`✕`** on the Workflow Map rail with an `abandoned` badge) and record why in `--summary`.
  - **Deferred / On-hold (`outcome: "parked"`)**: For branches that are paused for later reconsideration rather than rejected, mark `--outcome parked` (renders as **`⏸`** with a `parked` badge).
  - **Unresolved / Needs Follow-up**: Leaving a leaf node without an outgoing edge or terminal outcome also keeps it surfaced under **`Active`** as a reminder to review or close it.
  - **`audit pass` Does NOT Clear `in_progress` (Dual-Ledger Sync)**: Recording `drive_codex.py mark --event audit --status pass` only logs an audit verdict; it does **not** terminate an `in_progress` lifecycle state. Once a branch is actually merged, parked, or abandoned, always record its terminal outcome via `drive_codex.py mark --event <merge|park|abandon> --status <merged|parked|abandoned>` or `workflow_graph.py update --outcome <merged|parked|abandoned>` (which automatically syncs `.agy-codex/graph.jsonl` when `session_id` is bound) so neither `workflow.json` nor `graph.jsonl` retains stale `in_progress` badges.
  - **Structural Edges for Forked Plans**: When a sub-plan or parallel exploration track forks from a milestone or earlier node, connect it with a structural `--edge-kind fork` (or `flow`) rather than `ref`—`ref` edges do not participate in topological layering and would float the sub-plan back to the root layer of the graph.
- When spawning a new Codex Desktop session with `drive_codex.py new`, pass `--workflow-from <upstream_node_id>`, `--workflow-stage <stage>`, `--workflow-kind <session|ops|plan>`, and `--workflow-edge <flow|fork|ops>` to automatically register the new session in `<project>/.agy-codex/workflow.json`.
- When auditing or concluding a session via `drive_codex.py mark`, pass `-s "<1-sentence conclusion>"` (and `--workflow-merge-id` / `--workflow-from` when creating a logical merge) to keep `workflow.json` up to date automatically.
- Keep node `summary` concise (1 sentence, <= 100 chars): state the *decision or verified outcome*, not raw prompt boilerplate.
