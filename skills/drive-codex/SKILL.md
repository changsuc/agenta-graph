---
name: drive-codex
description: >-
  Drive OpenAI Codex Desktop sessions directly from Antigravity (Agy) as the
  orchestrator/supervisor. Supports listing Desktop-visible sessions, sending
  follow-up prompts via `codex queue` with automatic completion wait and
  incremental readout, and spawning brand-new standalone Desktop-visible
  sessions (`source='vscode'`) in a target project directory via a Desktop
  Launcher session. Use when the user asks Agy to dispatch tasks to Codex,
  steer an active Codex Desktop session, or open a new Codex Desktop session
  for a project.
---

# Drive Codex Desktop (`drive-codex`)

Orchestrate OpenAI Codex Desktop sessions from Antigravity (Agy) while keeping every session natively visible, inspectable, and interruptible in the Codex Desktop UI (`source = 'vscode'`).

## Architecture (Why This Works)

- `codex exec` / `codex exec fork` always create `source = 'exec'` sessions that are hidden from the Codex Desktop sidebar, and `codex exec resume` fails with a writer-lock conflict on active Desktop sessions.
- Instead, this skill uses two sanctioned mechanisms:
  1. **`codex queue --thread <ID> --message <TEXT>`**: Safely delivers prompts into any active Codex Desktop session; Codex Desktop consumes the queue automatically and shows the turn live in the UI.
  2. **Desktop Launcher (`mcp__codex_app__create_thread`)**: To open a **brand-new standalone top-level Desktop session** in a specific project directory, `drive_codex.py new` queues a creation request to an existing Desktop session (the "Launcher"), which calls `create_thread` with `target={type:"project", projectId:...}` and returns the new `threadId` (`source = 'vscode'`). Subsequent turns go directly to the new `threadId` via `send`.

## Core Commands (`drive_codex.py`)

Always invoke `~/.gemini/config/skills/drive-codex/scripts/drive_codex.py` directly via `run_command`.

### 1. List Desktop-Visible Sessions & Available Models
```bash
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py list -n 15
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py list --cwd "/path/to/project"
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py models
```

### 2. Send a Prompt to an Existing Desktop Session (Queue + Wait + Incremental Read)
```bash
# By UUID, @latest, or title keyword; waits for task_complete and prints incremental readout
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py send "<uuid_or_keyword_or_@latest>" -m "<prompt>"

# For multi-line prompts, use --stdin or -f <file> to avoid shell escaping issues
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py send "<uuid>" --stdin <<'EOF'
<multi-line steering prompt>
EOF

# Fire-and-forget (do not wait for completion)
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py send "<uuid>" -m "<prompt>" --no-wait

# Facts-only readout (returns touched files, commands/exit codes, and data paths with ZERO Codex prose)
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py send "<uuid>" -m "<prompt>" --facts-only
```
- **Automatic Facts-First Isolation**: By default, `send`, `reply`, and `watch` call `read_session.py --facts-first`, printing `=== TURN FACTS DIGEST ===` (commands, exit codes, touched files, referenced CSV/JSON paths) **above** `[CODEX_PROSE_UNVERIFIED]`. Pass `--facts-only` whenever you want zero Codex prose in the Commander's context.
- **Model Inheritance on `send`**: `codex queue` always reuses the existing thread's model and reasoning effort; to select a specific model/effort per task, pass `--model` / `--thinking` when spawning a new session with `new` or `review`.

### 3. Open a Brand-New Standalone Desktop Session in a Target Project
Requires at least one existing Codex Desktop session to act as `--launcher` (defaults to `@latest` in the same project or globally).
```bash
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py new \
  --project "/path/to/project" \
  --title "新任务标题" \
  --model "gpt-6.2-sol" \
  --thinking xhigh \
  --workflow-from "merge-s1" \
  --workflow-stage "S2" \
  --workflow-edge fork \
  -p "<initial prompt>"
```
- Returns `NEW_THREAD_ID`, `NEW_THREAD_CWD`, `NEW_THREAD_SOURCE` (verified `vscode`), `NEW_THREAD_ROLLOUT`, `NEW_THREAD_MODEL`, `NEW_THREAD_THINKING`, and the initial turn readout.
- **Per-Task Model & Reasoning Effort (Default Routing Rule)**:
  - **Theoretical review / scheme exploration / cross-model critique**: `-m "gpt-6.2-astra" --thinking xhigh`
  - **Concrete implementation / benchmark execution / engineering ops**: `-m "gpt-6.2-sol" --thinking xhigh`
  - Pass `-m`/`--model <slug>` and `--thinking` (alias `--effort`: `none|minimal|low|medium|high|xhigh|max|ultra`) to explicitly forward `model` and `thinking` into `mcp__codex_app__create_thread` (run `drive_codex.py models` to see available slugs; also supported on `drive_codex.py review`).
- **Automatic No-Popup Convention (Prevents Mid-Turn Queue Deadlocks)**: By default, `drive_codex.py new` appends a concise `[指挥官协作约定]` note instructing the spawned Codex worker **not** to invoke `request_user_input_async` / `request_user_input` popups (since `codex queue` cannot steer an active turn), and instead finish its current turn (`task_complete`) with open decisions listed in prose so Agy can reply cleanly into an idle thread via `send`. Pass `--allow-async-questions` to opt out for a specific session.
- Pass `--no-wait-new` when the initial task is long-running and you want the new `threadId` back immediately.
- Optional `--workflow-*` flags (`--workflow-node`, `--workflow-from`, `--workflow-kind`, `--workflow-stage`, `--workflow-edge`, `--workflow-outcome`, `--workflow-summary`) automatically register the new session in `<project>/.agy-codex/workflow.json` (via the `workflow-graph` skill) so the VS Code `Workflow Map` updates in real time. Pass `--workflow-outcome in_progress` for ongoing or long-running cluster tasks.
- **Unified Session Naming**: Always format `--title` and `--workflow-node` according to the `workflow-graph` depth-algebra standard (`P0`, `s0.1`, `s1-1`, `s2-2-1`, `s2-2.1`, `m1`, `m2`, `ops-1`): `-k` = parallel fork (depth `+1`), `.k` = sequential continuation (depth `+0`), `m` = merge (depth `-1`), and never emit concurrent `.1` and `-1` from the same node.
- After obtaining `NEW_THREAD_ID`, drive all subsequent turns directly via `send <NEW_THREAD_ID>`.

### 4. Inspect Subagent Child Threads & Mark Outcome / Logical Merge
If Codex internally spawns subagents (`spawn_agent`), list their rollout paths to audit them individually with `read-codex-session`:
```bash
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py children "<parent_uuid_or_keyword>"
```
Record an ongoing status, audit verdict, or terminal outcome in `.agy-codex/graph.jsonl` and sync `<project>/.agy-codex/workflow.json`:
```bash
# Mark a session as ongoing (e.g. Slurm/GPU job running in background after Codex turn completes)
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py mark "<uuid>" \
  --event in_progress --status in_progress -s "<what is currently running/pending>"

python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py mark "<uuid>" \
  --event audit --status pass \
  --verdict caution --reviewer agy-blind --auditor-session "<subagent_conv_id>" \
  -s "<1-sentence verified conclusion>"

python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py mark "<uuid>" \
  --event merge --status merged \
  --workflow-merge-id "merge-s1" \
  --workflow-merge-title "S1 结论收束 → 启动 S2" \
  --workflow-from "s1-1" "s1-2" \
  -s "<decision summary>"
```
- **Ongoing Long-Job Convention**: Even if a Codex turn has completed (`Execution: done`), whenever the session owns an active Slurm job, multi-round experiment, or unfinished milestone, mark it `in_progress` so `Workflow Map` (and its `Active` filter) keeps showing the green **`in-progress`** badge until it is finalized (`merge` / `park` / `abandon`).
- **Terminal Outcome Required After `audit pass`**: `--event audit --status pass` only records the audit badge and does **not** clear a prior `in_progress` status in `graph.jsonl`. When the branch is actually merged, parked, or abandoned, always follow up with `--event merge --status merged` (or `park`/`abandon`) so `graph.jsonl` and `workflow.json` stay in sync.

### 5. Commander Handling of Codex Questions (`pending`, `reply`, `watch`)
New sessions spawned via `drive_codex.py new` are instructed not to emit mid-turn `request_user_input_async` popups (see Section 3). If an older or manual session still emits `request_user_input_async` (or `request_user_input`), **Agy acts as the Commander** to triage and reply:

```bash
# Check all active project threads for unanswered Codex questions (tags [QUEUED_MID_TURN] if already in Follow-up Queue)
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py pending \
  --project "/path/to/project"

# Reply to a single question (verifies rollout delivery; exits 4 with STATUS: queued_mid_turn if thread is still mid-turn)
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py reply "<uuid>" \
  --call-id "<call_id>" --index 0 --auto-open --answer "<chosen_answer>"

# Reply to a multi-question call_id in ONE compact JSON message (matching Codex Desktop UI format)
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py reply "<uuid>" \
  --call-id "<call_id>" --auto-open --answers "<answer_0>" "<answer_1>"

# Background watcher: exits immediately on any unanswered question or turn completion to wake Agy up
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py watch \
  --project "/path/to/project" --events question,complete --timeout 3600
```
- **Honest Mid-Turn Queue Detection (`STATUS: queued_mid_turn`, exit code `4`)**: Because `codex queue --resume` appends to the Follow-up Queue and cannot call `turn/steer` on a running turn, `drive_codex.py reply` checks the rollout for up to `--delivery-timeout` seconds (default `6s`) to verify whether `<send_user_message_question_reply>` actually landed.
  - If delivered, it records `question_replied` (`delivered: true`) and proceeds to wait for turn completion.
  - If the thread is still mid-turn and the reply stays in the Follow-up Queue, `reply` records `question_reply_queued` (`delivered: false`), prints `STATUS: queued_mid_turn` with an `open "codex://threads/<id>"` hint (click `↪ 引导` to steer immediately, or wait for the current turn to end), and exits `4` instead of hanging or falsely reporting success.
  - `pending` continues surfacing queued-mid-turn questions with `[QUEUED_MID_TURN]`, duplicate `reply` calls refuse to double-queue without `--force`, and `watch` lists `queued_mid_turn_calls` in its banner without spinning.
- **Automatic detection during `send`**: `drive_codex.py send` exits early with `STATUS: pending_question` (printing the exact question, options, and `reply` command) whenever Codex emits a new unanswered question mid-turn.
- **Commander triage protocol**:
  1. **Already answered manually by the user in Codex Desktop**: `pending` ignores it and `reply` prints `ALREADY_ANSWERED` and exits cleanly—zero conflict with manual clicks.
  2. **Routine engineering decision** (mirror retry, minor resource/logging fallback): Agy decides directly and replies via `drive_codex.py reply`.
  3. **Scientific, budget, or high-risk decision**: Agy presents the question and options to the user in the Agy UI (`ask_question` or concise text), then forwards the user's decision back to Codex via `drive_codex.py reply`.

### 6. Risk-Triggered Independent Cross-Model Review (`review`)
Do **not** waste turns having two models polish every trivial prompt. Reserve cross-model review for **high-risk architecture plans, schema/install changes, or major Agy-authored patches**:

```bash
# Spawn a clean read-only Codex review session against an Agy conversation + real codebase
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py review \
  --project "/path/to/project" \
  --agy-conversation "<agy_conversation_id>" \
  --focus "核查 install.sh 防覆盖逻辑与 todo.ts 扩展字段往返是否有遗漏" \
  --files "repo/scripts/install.sh" "repo/extension/src/todo.ts" \
  --auto-open \
  --workflow-node "s3-review" \
  --workflow-from "m-iter14" \
  --workflow-stage "S3"
```
- Automatically runs `drive_agy.py summary <agy_conversation_id>` and frames a plain-Chinese, read-only, zero-jargon review prompt targeting Gemini's real blind spots (optimistic completion claims, skipped edge cases, unsynced copies, over-engineering).
- Pass `--dry-run` to preview the exact review prompt before dispatching, or `--thread <codex_uuid>` to reuse an existing reviewer session.
- Conversely, inside Codex Desktop, the user can also invoke Codex's own `$audit-agy` skill (`~/.codex/skills/audit-agy/`) to pull and audit any Agy session directly.

## Recommended Supervision Loop (Layered Isolation: Pattern B + Optional Pattern C)

Combine four skills into a low-latency, anti-contamination closed loop:
1. **Dispatch with Upstream Hygiene**: Use `drive-codex` (`new` / `send`). In prompts that ask Codex for comparisons or recommendations, explicitly instruct Codex to: (a) separate raw data tables/file paths from its recommendation section, (b) justify any rejection or "not recommended" claim against real physical/engineering scales, and (c) describe variants by physical meaning rather than inventing opaque shorthand codes.
2. **Verify & Selectively Isolate (Pattern B)**:
   - Routine ops turns (job submission, OOM retry, file sync, simple queue checks) stay direct via `send`/`watch` (zero extra latency; facts-first digest automatically precedes quarantined prose).
   - At **major gates** (experiment comparison conclusions, Go/No-Go rejections, big compute/pivot requests, or before `merge` nodes), invoke `audit-codex`'s **stateless blind-review subagent** (fresh context, two-step raw-data-first then Codex-prose cross-check, three-way neutrality). Default to native `invoke_subagent(TypeName="research")`; for major scientific/architecture forks where cross-model **Claude** review is warranted, **explicitly ask the user first** and invoke Claude only after approval.
3. **Optional Track Sub-Commander (Pattern C)**: Trigger on demand when a track is expected to take **≥ 5 iterative debug/ops turns** or manage **≥ 2 related Codex sessions**. Register in the top `commanders` mini-tree (`workflow_graph.py commander register --role sub --parent <main_cmd_id> --manages ...`). The Sub-Commander autonomously handles Slurm monitoring, OOM retries, and syncs, but must run Pattern B blind review and escalate scientific direction, Go/No-Go rejections, and major GPU budget decisions to Main Commander and the user.
4. **Auxiliary Audit Tags & Clean Workflow Map**: Never add standalone flowchart nodes for intermediate filter/audit subagents. Record blind-review verdicts as auxiliary badges on existing `session` or `merge` nodes via `drive_codex.py mark --event audit --verdict <pass|caution|rework|override> --auditor-session <id> -s "..."` (or `workflow_graph.py audit`), then record terminal `merge`/`park`/`abandon` outcomes cleanly.

## Compute Workload Handoff (Remote / Slurm Tasks)

When dispatching a remote or cluster compute workload through `drive-codex`, keep prompts aligned with the workstation's local compute-scheduling skills (such as `$compute-scheduling` and cluster-specific login/Slurm skills):
- **Placement First**: For a new workload, ask Codex to invoke the local scheduling skill (`$compute-scheduling`) to compare live host/GPU/queue state and report the placement plan (accelerator, host, partition/QoS, resource request, and rationale) before launching unless execution is already authorized.
- **Detached Execution (>5 min)**: For runs expected to exceed ~5 minutes, require Codex to launch detached or under Slurm with logs, atomic checkpoints, and a hard wall-time limit, then **end its turn immediately** returning the PID or Job ID, cluster/QoS, run directory, log & checkpoint paths, and exact status command (`squeue`/`sacct`). Never let Codex burn LLM turns polling with `sleep`.
- **Lifecycle Sync**: Immediately mark the session's workflow node `in_progress` (`drive_codex.py mark --event in_progress --status in_progress`) while remote compute runs, and transition to `merged`/`parked`/`abandoned` only after verifying actual outputs.

## Operational Guardrails

- **No parallel human/agent writes**: Do not send a `drive-codex send` while the user is actively typing or running a manual turn in the exact same Codex Desktop thread.
- **Long-running turns**: `drive_codex.py send` / `new` may run longer than `WaitMsBeforeAsync` and transition into a background task; do not poll in a loop—wait for the background task completion notification.
- **Keep prompts self-contained**: When steering Codex, give direct imperatives with clear acceptance criteria and never insert mid-way human confirmation pauses unless the user explicitly wants to approve a risky action.
