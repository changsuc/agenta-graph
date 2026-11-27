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

### 1. List Desktop-Visible Sessions
```bash
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py list -n 15
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py list --cwd "/path/to/project"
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
```

### 3. Open a Brand-New Standalone Desktop Session in a Target Project
Requires at least one existing Codex Desktop session to act as `--launcher` (defaults to `@latest` in the same project or globally).
```bash
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py new \
  --project "/path/to/project" \
  --title "新任务标题" \
  --workflow-from "merge-s1" \
  --workflow-stage "S2" \
  --workflow-edge fork \
  -p "<initial prompt>"
```
- Returns `NEW_THREAD_ID`, `NEW_THREAD_CWD`, `NEW_THREAD_SOURCE` (verified `vscode`), `NEW_THREAD_ROLLOUT`, and the initial turn readout.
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
  --event audit --status pass -s "<1-sentence verified conclusion>"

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
When a Codex Desktop worker calls `request_user_input_async` (or `request_user_input`), it does not need to bypass Agy or silently guess—**Agy acts as the Commander** to triage and reply:

```bash
# Check all active project threads for unanswered Codex questions
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py pending \
  --project "/path/to/project"

# Reply programmatically as Commander (auto-skips safely if the user already answered manually in Codex Desktop)
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py reply "<uuid>" \
  --call-id "<call_id>" --index 0 --auto-open --answer "<chosen_answer>"

# Background watcher: exits immediately on any unanswered question or turn completion to wake Agy up
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py watch \
  --project "/path/to/project" --events question,complete --timeout 3600
```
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

## Recommended Supervision Loop (Agy + Codex + Workflow Graph)

Combine four skills into a clean closed loop:
1. **Dispatch & Map**: Use `drive-codex` (`new` with `--workflow-from` / `--workflow-stage`, then `send`) to assign well-scoped tasks while keeping `.agy-codex/workflow.json` aligned with the logical plan.
2. **Verify & Audit**: Inspect the incremental readout returned by `send` (or run `read-codex-session` on any child subagent threads) and apply `audit-codex` standards—check actual commands, exit codes, and patches rather than trusting Codex's prose summary.
3. **Steer or Conclude**: If logical flaws, unverified claims, or goal drift appear, send a concise corrective prompt via `drive-codex send`. Once verified, run `drive-codex mark --event audit --status pass -s "<conclusion>"` to record the outcome in both `graph.jsonl` and `workflow.json`.
4. **Logical Merge & Fork**: When parallel branches converge into a decision before starting the next stage, record a logical merge node via `workflow-graph` (`merge`) or `drive-codex mark --event merge --workflow-from ...`, then fork the next stage's sessions from that merge node.

## Operational Guardrails

- **No parallel human/agent writes**: Do not send a `drive-codex send` while the user is actively typing or running a manual turn in the exact same Codex Desktop thread.
- **Long-running turns**: `drive_codex.py send` / `new` may run longer than `WaitMsBeforeAsync` and transition into a background task; do not poll in a loop—wait for the background task completion notification.
- **Keep prompts self-contained**: When steering Codex, give direct imperatives with clear acceptance criteria and never insert mid-way human confirmation pauses unless the user explicitly wants to approve a risky action.
