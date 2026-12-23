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

Let the Agy Commander dispatch work to **other Agy (Gemini) sessions** — not only Codex — and surface every Agy worker natively in the VS Code `Workflow Map` (rendered with a cyan `✦ Agy` badge, star lane dot, real active duration, phase timeline, and `agy --resume` / `Send prompt` support).

## Choosing the Right Execution Mode

| Mode | Mechanism | Best For |
| :--- | :--- | :--- |
| **1. Standalone Agy Session (`drive_agy.py new/send`)** | `agy -p ... --output-format json` & `agy --resume <id>` | Independent persistent Gemini sessions that survive parent closure, can be resumed anytime in terminal (`agy --resume <id>`) or sent follow-up prompts directly from VS Code. |
| **2. Native Agy Subagent (`invoke_subagent`)** | Built-in `invoke_subagent(TypeName="self"\|"research", Workspace="inherit"\|"share"\|"branch")` + `drive_agy.py register-subagent` | Fast parallel fan-out with built-in git worktree/branch isolation (`share`/`branch`) and automatic reactive wakeup when finished. |
| **3. Codex Session (`drive-codex`)** | `codex queue --resume` | Codex Desktop visibility, Codex-specific coding/patch execution, or independent cross-model auditing against Gemini. |

## Core Commands (`drive_agy.py`)

Always invoke `~/.gemini/config/skills/drive-agy/scripts/drive_agy.py` via `run_command`.

### 1. List Available Models & Start a Standalone Agy Session (Gemini or Claude)
```bash
# List all models available in `agy` CLI (Gemini 4, Claude Opus/Sonnet, GPT-OSS, etc.)
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py models

# Start a Claude Opus / Sonnet or Gemini session and auto-register on Workflow Map
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py new \
  --project "/path/to/project" \
  --title "s3-2 Claude 重构与架构核查" \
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
- Note: native `invoke_subagent` only accepts `inherit / pro / flash / flash_lite`, so always use `drive_agy.py new/send --model ...` when you want to dispatch a specific Claude or Gemini model.

For an independent multi-round branch, launch a Sub-Commander or register an existing conversation:

```bash
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py new \
  --project /path/to/project --title "Branch supervisor" --subcmd \
  --subcmd-manages node-a node-b -p "Own this branch end to end."
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py register-subcmd \
  --project /path/to/project --conversation-id <id> --title "Branch supervisor" \
  --manages node-a node-b
```

Both register a `sub` commander in `commanders` under the active main when present; `register-subcmd` also accepts `--id`, `--parent` and `--summary`. `new --subcmd` reserves an ID before launch, injects the five-line Sub-Commander contract with that dispatch ID, then binds the returned conversation ID. Workers dispatched in the first turn use that ID via `--commander`; after binding, caller-based attribution also works. If the launch is interrupted before binding, use the printed commander ID with `register-subcmd --id` to recover it.

### 2. Send a Follow-Up Prompt to an Existing Agy Session
```bash
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py send "<conversation_id>" \
  --project "/path/to/project" \
  -m "<follow-up instruction>"
```

### 3. Register a Native `invoke_subagent` Session onto Workflow Map
After calling `invoke_subagent(TypeName="self", Role=..., Prompt=..., Workspace="share")` and receiving its `conversationId`:
```bash
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py register-subagent \
  --project "/path/to/project" \
  --conversation-id "<subagent_conversation_id>" \
  --title "s3-3 并行代码审计子会话" \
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
- Never omit `mark` / `workflow_graph.py update` when a subagent or standalone Agy session concludes, so `Workflow Map` accurately reflects `merged`, `parked`, or `abandoned`.
