# Drive Codex (`drive-codex`)

See [the quick reference](../SKILL.md) for routine dispatch and current defaults.

Orchestrate OpenAI Codex sessions from Antigravity (Agy) as the Commander, recording every session's `session_id` into `<project>/.agy-codex/workflow.json` and `.agy-codex/graph.jsonl` so every branch stays natively inspectable and resumable in VS Code's **Workflow Map** and via `read-codex-session`.

## Architecture (Dual-Mode: Direct `codex exec` Default + Optional `--desktop`)

1. **Default Mode — Direct `codex exec` / `codex exec resume` (`source = 'exec'`)**:
   - `drive_codex.py new` directly invokes `codex exec --json --approve-for-me -C <project>` (and `review` uses `-s read-only`), eliminating the Desktop Launcher hop, mid-turn popup deadlocks, and Follow-up Queue stalls.
   - Exact `-m <model>` and `-c model_reasoning_effort=<level>` overrides work natively on **both** `new` and `send` (`codex exec resume`).
   - Sessions still persist cleanly into `~/.codex/state_*.sqlite` and `rollout-*.jsonl`, bind automatically onto VS Code's **Workflow Map**, and can be opened anytime via `codex resume <ID>` or `codex://threads/<ID>`.
2. **Optional Desktop Mode (`--desktop`, `source = 'vscode'`)**:
   - Pass `--desktop` to `new` or `review` whenever you explicitly want a session to appear in the Codex Desktop sidebar (spawned via `mcp__codex_app__create_thread` through a Desktop Launcher, with the automatic `[指挥官协作约定]` no-popup note).
   - `drive_codex.py send` auto-routes by target thread `source`: `exec` → `codex exec resume`, `vscode` → `codex queue --resume` (100% backward-compatible with existing Desktop threads).

## Core Commands (`drive_codex.py`)

Always invoke `~/.gemini/config/skills/drive-codex/scripts/drive_codex.py` directly via `run_command`.

### 1. List Codex Sessions & Available Models
```bash
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py list -n 15
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py list --cwd "/path/to/project" --source all
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py models
```

### 2. Send a Prompt to an Existing Session (Auto-Routes `exec` vs `vscode`)
```bash
# By UUID, @latest, or title keyword; waits for completion and prints incremental facts-first readout
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py send "<uuid_or_keyword_or_@latest>" -m "<prompt>"

# Override model/effort when resuming an `exec` thread
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py send "<exec_uuid>" --model "gpt-6.3-astra" --thinking xhigh -m "<prompt>"

# For multi-line prompts, use --stdin or -f <file> to avoid shell escaping issues
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py send "<uuid>" --stdin <<'EOF'
<multi-line steering prompt>
EOF

# Fire-and-forget (detached `codex exec resume` or async `codex queue`)
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py send "<uuid>" -m "<prompt>" --no-wait

# Facts-only readout (returns touched files, commands/exit codes, and data paths with ZERO Codex prose)
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py send "<uuid>" -m "<prompt>" --facts-only
```
- **Automatic Facts-First Isolation**: By default, `new`, `send`, `reply`, and `watch` call `read_session.py --facts-first`, printing `=== TURN FACTS DIGEST ===` (commands, exit codes, touched files, referenced CSV/JSON paths) **above** `[CODEX_PROSE_UNVERIFIED]`. The default readout shows the latest assistant reply with a 1,500-character head/tail allowance (65% tail), capped facts lists, and a full-read command within a 3,000-character readout. Default new/send/watch stdout is capped at 4,000 characters including command metadata. Pass `--full-prose` to retrieve all assistant prose or `--facts-only` to omit it. Independent reviews use full prose.
- **Model Override on `send`**: On `exec` threads, `--model` / `--thinking` override the model/effort for the resumed turn; on legacy `vscode` threads, `codex queue` always reuses the thread's existing model/effort.

### 3. Open a Brand-New Standalone Session in a Target Project
By default spawns directly via `codex exec --approve-for-me` (zero Launcher required). Pass `--desktop` to spawn a Desktop-visible (`source='vscode'`) session via a Launcher instead.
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
- Returns `NEW_THREAD_ID`, `NEW_THREAD_CWD`, `NEW_THREAD_SOURCE` (`exec` by default, or `vscode` with `--desktop`), `NEW_THREAD_ROLLOUT`, `NEW_THREAD_MODEL`, `NEW_THREAD_THINKING`, and the initial turn readout (or `NEW_THREAD_PID` + `NEW_THREAD_EXEC_LOG` when `--no-wait-new` launches detached).
- **Per-Task Model & Reasoning Effort (Default Routing Rule)**:
  - **Theoretical review / scheme exploration / cross-model critique**: `-m "gpt-6.3-astra" --thinking xhigh`
  - **Concrete implementation / benchmark execution / engineering ops**: `-m "gpt-6.2-sol" --thinking xhigh`
  - **Scheduled status checks / routine cluster ops / watcher re-attach**: `-m "gpt-6.2-sol" --thinking medium` (or Agy `Gemini Helium (Medium)`)
  - Pass `-m`/`--model <slug>` and `--thinking` (alias `--effort`: `none|minimal|low|medium|high|xhigh|max|ultra`) — applied directly via `codex exec` (or forwarded into `create_thread` under `--desktop`).
- **Sandbox Mode (`--sandbox`)**: Defaults to `auto` (`--approve-for-me`, automatic review + `workspace-write`). Use `--sandbox read-only` (default for `review`), `workspace-write`, or `danger-full-access` when needed.
- **Desktop Mode No-Popup Convention**: When `--desktop` is used, `drive_codex.py new` automatically appends `[指挥官协作约定]` prohibiting mid-turn `request_user_input_async` popups (opt out with `--allow-async-questions`).
- Pass `--no-wait-new` when the initial task is long-running and you want the new `threadId` back immediately (in `exec` mode, launches detached and returns as soon as `thread.started` emits `thread_id`).
- On `new`, `send`, and `review`, pass `--commander <id_or_conversation_id>` to assign ownership explicitly. Otherwise the active commander matching `ANTIGRAVITY_CONVERSATION_ID` is used. Missing or unregistered callers fall back to the active main while preserving existing active ownership. Automatic linking applies only to existing workflow nodes.
- Use `new --compute` or `send --compute` for compute work. Both inject the four-line compute dispatch contract and return asynchronously. `new --compute` defaults to `--workflow-outcome in_progress`. Async `new` prints up to five `NEXT_PARALLEL_CANDIDATES` from outstanding todos and independent unresolved branches whenever available.
- **Non-Destructive Wait & Idle Timeout (`--timeout` / `--idle-timeout`)**: `new` / `send` / `review` run `codex exec` in a detached process group writing to `.agy-codex/exec_logs/*.jsonl` with a default wall-clock wait of **`--timeout 1800` (30 min; `0` = unlimited)** and **`--idle-timeout 600` (10 min of complete silence)**. Only a truly stalled process (zero log/rollout activity for `--idle-timeout`) is terminated; if `--timeout` elapses while Codex is still actively working, `drive_codex.py` returns `STATUS: still_running` (exit code `2`) with `PID` + `exec_log` and leaves Codex running in the background so you can resume waiting via `drive_codex.py watch <tid>` (pass `--kill-on-timeout` to force-kill on wall-clock timeout).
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

# Resume from the cursor printed by new/send, including events already written
python3 ~/.gemini/config/skills/drive-codex/scripts/drive_codex.py watch "<uuid>" --from-line <N>
```
- `--from-line` is inclusive and 1-based. The default `0` starts completion monitoring at the current end and still reports unanswered questions. Use the printed cursor to avoid missing a fast completion before the watcher starts.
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
2. **Verify & Risk-Tiered Isolation (Pattern B — Avoid Wasteful Audits)**:
   - **Exempt (0 extra subagent tokens)**: Routine ops/retries, **zero core-library diffs** (benchmark-only scripts, report finalization, env/infra work), or any handoff where the Commander has **already verified raw CSV/JSON/log outputs directly** (using `--facts-only` / direct raw inspection without relying on long Codex prose) stay direct with a lightweight spot check—do **not** spawn a redundant blind-review subagent.
   - **Lightweight Blind Review (`invoke_subagent(TypeName="research")`)**: Trigger **only** when (a) **merging core library/algorithm/numerical/memory-path code** (catch hidden bugs or missed edge cases), OR (b) Codex delivers **long persuasive prose** (Go/No-Go rejections, multi-variant comparison conclusions, major compute/pivot requests) where direct reading risks jargon or over-defensiveness contamination (fresh stateless context, two-step raw-data-first then Codex-prose cross-check, three-way neutrality).
   - **Cross-Model Claude Review**: Reserve strictly for major scientific/architecture forks and **explicitly ask the user for approval first**.
3. **Optional Track Sub-Commander (Pattern C)**: Trigger on demand when a track is expected to take **≥ 5 iterative debug/ops turns** or manage **≥ 2 related Codex sessions**. Register in the top `commanders` mini-tree (`workflow_graph.py commander register --role sub --parent <main_cmd_id> --manages ...`). The Sub-Commander autonomously handles Slurm monitoring, OOM retries, and syncs, but must run Pattern B blind review and escalate scientific direction, Go/No-Go rejections, and major GPU budget decisions to Main Commander and the user.
4. **Auxiliary Audit Tags & Clean Workflow Map**: Never add standalone flowchart nodes for intermediate filter/audit subagents. Record blind-review verdicts as auxiliary badges on existing `session` or `merge` nodes via `drive_codex.py mark --event audit --verdict <pass|caution|rework|override> --auditor-session <id> -s "..."` (or `workflow_graph.py audit`), then record terminal `merge`/`park`/`abandon` outcomes cleanly.

## Compute Workload Handoff (Remote / Slurm Tasks)

When dispatching a remote or cluster compute workload through `drive-codex`, keep prompts aligned with the workstation's local compute-scheduling skills (such as `$compute-scheduling` and cluster-specific login/Slurm skills):
- **Placement First**: For a new workload, ask Codex to invoke the local scheduling skill (`$compute-scheduling`) to compare live host/GPU/queue state and report the placement plan (accelerator, host, partition/QoS, resource request, and rationale) before launching unless execution is already authorized.
- **Detached Execution (>5 min)**: For runs expected to exceed ~5 minutes, require Codex to launch detached or under Slurm with logs, atomic checkpoints, and a hard wall-time limit, then **end its turn immediately** returning the PID or Job ID, cluster/QoS, run directory, log & checkpoint paths, and exact status command (`squeue`/`sacct`). Put JobID/PID, log and checkpoint paths in the final five lines. Never let Codex burn LLM turns polling with `sleep`.
- **Lifecycle Sync**: Immediately mark the session's workflow node `in_progress` (`drive_codex.py mark --event in_progress --status in_progress`) while remote compute runs, and transition to `merged`/`parked`/`abandoned` only after verifying actual outputs.

Use the standard-library watchdog instead of manual polling loops. Run it as a background command and wake on exit. Heartbeats are silent by default; use `--verbose` for stdout or `--log-file <path>` for timestamped heartbeats. Default final summaries are limited to 15 lines and 1,500 characters, with full truncated details written to the log when configured. Repeat `--slurm` / `--pid` or comma-separate IDs to monitor one batch. It exits immediately on failure, stall or consecutive SSH failures, and returns success only after every target completes.

```bash
python3 ~/.gemini/config/skills/drive-codex/scripts/watch_job.py \
  --host <ssh_host> --slurm <job_id> --progress-file /path/to/progress.log
python3 ~/.gemini/config/skills/drive-codex/scripts/watch_job.py \
  --pid <pid> --progress-cmd 'wc -l < progress.csv' --timeout 600
```

Omit `--host` for local jobs. Defaults are a 30-second poll, 1800-second watch deadline (`0` unlimited), three unchanged progress intervals (`--stall-checks 0` disables), three consecutive failed SSH polls, and a 20-second hard probe timeout. Progress files are measured in bytes; when both progress sources are supplied, a change in either resets the stall counter. Batch progress is a shared signal. Slurm progress is checked while any allocation is `RUNNING`, `COMPLETING`, or `STAGE_OUT`. Queued or suspended allocations reset the stall counter when no allocation is active. Exit codes are `0 completed`, `1 failed` (job or probe command failure), `2 timeout`, `3 stalled`, and `4 ssh_error`. Slurm completion is checked through accounting, including array allocations. A PID check reports disappearance only. If both Slurm and PID are supplied, completion requires both to end. Watchdog exits leave the monitored job untouched.

### Per-job log silence

Use `--max-log-idle-sec <seconds>` to wake with `STATUS: stalled` (exit 3) when a running target's log stops changing in size or modification time. The default is 3600 seconds; any finite nonnegative value is accepted, and 0 disables log discovery and stat probes. Log monitoring works independently of `--stall-checks 0` and shared progress checks.

```bash
# Discover each running Slurm allocation's StdOut automatically.
python3 ~/.gemini/config/skills/drive-codex/scripts/watch_job.py \
  --host example-host --slurm 1001 --max-log-idle-sec 600 --log-file watchdog.log

# Override individual array-task logs; the parent mapping covers other tasks.
python3 ~/.gemini/config/skills/drive-codex/scripts/watch_job.py \
  --slurm 1001 --job-log 1001:/runs/default.log --job-log 1001_2:/runs/task2.log

# Use explicit log paths for PIDs and external orchestrators.
python3 ~/.gemini/config/skills/drive-codex/scripts/watch_job.py \
  --pid 1234 --job-log /runs/worker.log --max-log-idle-sec 300
python3 ~/.gemini/config/skills/drive-codex/scripts/watch_job.py \
  --status-cmd 'report-job-status' --job-log worker-a:/runs/a.log \
  --job-log worker-b:/runs/b.log --max-log-idle-sec 300
```

- Repeat `--job-log ID:PATH` for multiple targets. The first colon separates the ID from the path, so paths containing colons can use the explicit ID form. A bare path requires one watched target, including one external job if using `--status-cmd`. For Slurm arrays, the exact allocation mapping takes precedence over the parent job mapping. Explicit mappings override automatic discovery.
- Automatic discovery queries Slurm once per running allocation, batching newly running IDs into one `scontrol` call. Relative `StdOut` paths are resolved against `WorkDir`; empty paths, `/dev/null`, and unexpanded Slurm placeholders such as `%a` are skipped. Failed discovery is recorded in heartbeats and cached until the allocation leaves and re-enters `RUNNING`. PIDs and external jobs require explicit bindings.
- Only Slurm allocations in `RUNNING`, live PIDs, and external jobs in `running` are checked. Each has an independent timer; one busy array task cannot reset a sibling's timer. Pending, completing, stage-out, and completed allocations leave log tracking. Requeued allocations receive a fresh observation.
- Logs are probed together using Python 3 on the monitored host (local if `--host` is omitted), with the same host clock used for file modification and job start times. A stale existing log can trigger immediately when resuming a watcher before its usual 1800-second deadline. Slurm's start timestamp and PID start time, when available, cap silence at the current run's age, protecting jobs that append to an old log. A monotonic watcher timer also detects unchanged logs when timestamps are skewed. Newly observed running targets without a start timestamp receive a fresh timer after a queued interval. A missing file accrues idle time from the first running observation without a log; transient stat/SSH errors or unreadable metadata produce heartbeat notes and are retried on later polls.
- Redirected job output can leave Slurm's automatically discovered stdout quiet while the workload is healthy. The watcher suppresses auto-log silence alerts on the first shared progress observation, while the shared progress signal has changed within the idle limit, or while an active numeric throughput guard is evaluating progress. Use explicit `--job-log ID:PATH` for the actual redirected log when its silence must always trigger an alert, even as another progress signal advances.
- On a log stall, the watcher leaves the job running and attempts to read the last 4096 bytes and at most ten lines of the log. The full bounded tail is written to heartbeats (`--verbose` or `--log-file`); the final stdout summary includes a single-line `LOG_TAIL:` snippet of at most 350 characters. A missing log or failed tail read still returns exit 3. The default final output remains within 15 lines and 1500 characters.

## Operational Guardrails

- **No parallel human/agent writes**: Do not send a `drive-codex send` while the user is actively typing or running a manual turn in the exact same Codex Desktop thread.
- **Long-running turns**: `drive_codex.py send` / `new` may run longer than `WaitMsBeforeAsync` and transition into a background task; do not poll in a loop—wait for the background task completion notification.
- **Keep prompts self-contained**: When steering Codex, give direct imperatives with clear acceptance criteria and never insert mid-way human confirmation pauses unless the user explicitly wants to approve a risky action.
