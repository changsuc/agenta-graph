---
name: drive-agy
description: >-
  Launch, steer, inspect, and track Agy (Gemini) worker sessions alongside Codex
  sessions on the project's Workflow Map. Supports spawning standalone resumable
  Agy CLI sessions (`agy -p ... --output-format json` / `agy --resume`),
  registering native `invoke_subagent` conversations onto `.agy-codex/workflow.json`
  with `agent: "agy"`, and reading Agy transcripts incrementally. Use when the
  user wants Agy to delegate work to another Agy (Gemini) session rather than
  only Codex, or map Agy conversations directly onto Workflow Map.
---

# Drive Agy / Gemini Sessions (`drive-agy`)

Dispatch Agy workers and Sub-Commanders, with native Workflow Map sessions, model badges, phase timelines, and resume actions.

## Choosing the Right Execution Mode

For **two or more independent branches requiring multiple rounds of iteration, retries, or job monitoring**, default to native `invoke_subagent(TypeName="self")` plus `drive_agy.py register-subcmd`. Use bidirectional `send_message` for low-friction, real-time questions and corrections. After a server restart, `send_message` revives the same subagent in place; retain its conversation ID and ownership.

- Native `invoke_subagent` also supports one-shot research/worker fan-out; register workers with `register-subagent`.
- **Scientific manuscript drafting & Lens B blind review**: Default primary prose authoring/restructuring (`ccs-sci-writer`) to a **single isolated `Gemini Neon (High)` subagent** (`invoke_subagent(TypeName="self", Model="Gemini Neon (High)")`) reading ONLY the clean handoff pack (never raw `results/` logs) with one-way Pass 1→2 freeze; dispatch `ccs-sci-reviewer` Lens B to a separate fresh stateless `Gemini Neon (High)` `research` subagent blinded to raw logs, `public_naming_map.json`, and linter pass badges.
- Use standalone `drive_agy.py new --subcmd` only when the branch needs a heterogeneous model (e.g. Claude) or independent terminal resumption via `agy --resume`. Native `invoke_subagent` supports standard tiers (`inherit`/`pro`/`flash`/`flash_lite`) as well as explicit Gemini tier names when routed by `GEMINI.md` / skills.
- Use `drive-codex` for Codex implementation or independent cross-model auditing.

## Core Commands (`drive_agy.py`)

Always invoke `~/.gemini/config/skills/drive-agy/scripts/drive_agy.py` via `run_command`.

### 1. List Available Models & Start a Standalone Agy Session (Gemini or Claude)
```bash
# List all models available in `agy` CLI (Gemini 4, Claude Opus/Sonnet, GPT-OSS, etc.)
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py models

# Start a Claude Opus / Sonnet or Gemini session and auto-register on Workflow Map
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py new \
  --project "/path/to/project" \
  --title "s3-2-Claude architecture review" \
  --model claude-opus-5-5-medium \
  --workflow-node "s3-2" \
  --workflow-from "m-iter14" \
  --workflow-stage "S3" \
  --workflow-edge fork \
  --workflow-outcome in_progress \
  --mode accept-edits \
  -p "<self-contained task prompt>"
```
- Returns `NEW_CONVERSATION_ID`, `MODEL`, `TRANSCRIPT_PATH`, `DURATION_SECONDS`, `RESUME_CMD`, and the session's response.
- `new` and `send` default to a 1800-second wall-clock wait (`--timeout 0` is unlimited) and write separate stdout/stderr logs to `.agy-codex/agy_exec_logs/`; on timeout they return exit code 2 with `STILL_RUNNING`, the PID and log paths so the turn continues in the background. Use `--kill-on-timeout` to terminate the detached process group, or follow the printed watch and resume commands to recover the completed turn; an interrupted `new --subcmd` also prints its reserved commander ID and binding command.
- Automatically writes `agent: "agy"` and `model` to `<project>/.agy-codex/workflow.json`, appends to `.agy-codex/graph.jsonl`, and links existing unowned nodes to the active caller or active main, preserving all active ownership. The VS Code `Workflow Map` renders distinct **`✦ Claude Opus`** / **`✦ Claude Sonnet`** (amber) vs **`✦ Gemini`** (cyan) badges automatically.

For multi-round branches, first invoke native self subagents with explicit branch ownership and acceptance criteria. Register each returned conversation ID as a Sub-Commander:

```bash
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py register-subcmd \
  --project /path/to/project --conversation-id <id> --title "Branch supervisor" \
  --manages node-a node-b
```

Sub-Commanders own iteration, watchdogs and retries; escalate major direction and budget decisions to Main-Cmd.

If an independent terminal or heterogeneous model is required, use:
```bash
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py new \
  --project /path/to/project --title "Branch supervisor" --subcmd \
  --subcmd-manages node-a node-b -p "Own this branch end to end."
```

Both register a `sub` commander beneath active main; `register-subcmd` accepts `--id`, `--parent`, and `--summary`. Standalone `new --subcmd` reserves the commander ID before launch and injects the first-turn contract. Workers use that ID via `--commander` until binding enables caller-based attribution. Recover an interrupted binding via `register-subcmd --id <reserved_id>`.

### 2. Send a Follow-Up Prompt to an Existing Agy Session
```bash
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py send "<conversation_id>" \
  --project "/path/to/project" --stdin <<'EOF'
<follow-up instruction>
EOF
```

### 3. Register a Native `invoke_subagent` Session onto Workflow Map
After calling `invoke_subagent(TypeName="self", Role=..., Prompt=..., Workspace="share")` and receiving its `conversationId`:
```bash
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py register-subagent \
  --project "/path/to/project" \
  --conversation-id "<subagent_conversation_id>" \
  --title "s3-3-Parallel code audit" \
  --workflow-node "s3-3" \
  --workflow-from "m-iter14" \
  --workflow-stage "S3" \
  --workflow-edge fork \
  --workflow-outcome in_progress
```

### 4. List, Search, Summarize, Read, and Mark Outcome
```bash
# List or search recent Agy conversations by keyword
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py list -n 15
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py list -q "Commander" -n 10

# Structured low-token summary (touched files, failed/recent commands, steering history, last N turns)
# Ideal for Commander handovers, auditing long Agy subagents, or cross-model review by Codex
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py summary "<conversation_id>" -t 4

# Compact incremental readout of an Agy transcript
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py read "<conversation_id>" --from-step <N> -t 4

# Mark terminal outcome (merged / parked / abandoned) or in_progress
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py mark "<conversation_id>" \
  --project "/path/to/project" \
  --event merge --status merged \
  -s "<1-sentence verified conclusion>"
```

## Operational Guardrails
- Keep standalone prompts self-contained with explicit acceptance criteria and stop conditions (`--mode accept-edits` for normal repo work, `--mode plan` for read-only research/audits).
- For long-running `drive_agy.py new/send` runs, let the command background naturally and wait for completion rather than polling.
- **Milestone rotation for long-lived Ops Sub-Cmds**: Hand over and retire long-running Ops Sub-Commanders at major phase/milestone boundaries (with active job IDs, log/checkpoint paths, and `watch_job.py --state` paths persisted on disk) rather than accumulating multi-day context bloat.
- **Post-restart recovery**: Agy server restarts stop both `schedule` timers and background `watch_job.py` tasks. On receiving a server-restart notice, revive the Ops Sub-Commander via `send_message`, re-check live remote job status and `DONE.json` markers, and re-attach `watch_job.py --state <path>`.
- Never omit `mark` / `workflow_graph.py update` when a subagent or standalone Agy session concludes, so `Workflow Map` accurately reflects `merged`, `parked`, or `abandoned`.
