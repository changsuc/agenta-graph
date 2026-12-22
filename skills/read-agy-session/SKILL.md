---
name: read-agy-session
description: >-
  Locate, search, summarize, slice, and incrementally read Antigravity App
  (`~/.gemini/antigravity`) and `agy` CLI/TUI (`~/.gemini/antigravity-cli`)
  sessions (`transcript.jsonl` + `conversation_summaries.db`), and optionally
  forward follow-up prompts to an existing `agy` CLI session. Use when syncing
  context between Antigravity App and `agy` CLI/TUI, reading another Agy
  conversation with minimal tokens, or searching recent Agy sessions by keyword
  or ID.
---

# Read Antigravity Session (`read-agy-session`)

Bridge **Antigravity App (GUI)** and **`agy` CLI / TUI** sessions cleanly—symmetric to `read-codex-session`. Automatically discovers conversations across both `~/.gemini/antigravity/brain` (`[app]`) and `~/.gemini/antigravity-cli/brain` (`[cli]`), extracts only `USER_INPUT`, `PLANNER_RESPONSE`, and compact tool/file digests (filtering out raw tool noise), and tracks stateless `--from-step` cursors for incremental follow-ups.

## When to Use

- User asks an `agy` CLI session to read/sync an Antigravity App conversation (or vice versa).
- User wants to search recent App or CLI conversations by keyword, title, or UUID prefix.
- User wants to hand off context or incrementally pull new turns from another Agy session (`继续读 / 同步最新进展`).
- An Antigravity App session wants to send a follow-up prompt directly to an existing `agy` CLI session (`send`).

## Core Commands (`read_agy_session.py`)

Always invoke `~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py` directly via `run_command`.

### 1. List & Search App + CLI Sessions (`list`)
```bash
# List recent conversations across both App and CLI
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py list -n 15

# Filter by source (app | cli) or keyword
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py list -s app -n 10
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py list -q "MC-PDFT" -n 10
```

### 2. First-Time Sync: Panoramic Low-Token Summary (`summary`)
Targets accept: full UUID, >=6-char UUID prefix, title keyword, `@latest`, `@app` (`@latest-app`), `@cli` (`@latest-cli`), or direct `transcript.jsonl` path.
```bash
# Summarize latest Antigravity App conversation
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py summary @app -t 4

# Summarize a specific CLI or App session by prefix or keyword
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py summary b0a3df4d -t 4
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py summary "PairKS" -s app -t 4
```

### 3. Stateless Incremental Read & Turn Slicing (`read`)
Every output ends with a cursor footer:
`--- [Cursor: total_steps=142 | Next incremental cmd: --from-step 142] ---`

```bash
# Pull only new turns since previous read (skips raw tool outputs)
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py read b0a3df4d --from-step 142 --show-tools

# Read specific turn range (e.g., turns 3 to 5) without truncation
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py read b0a3df4d --turns 3-5 -m 0
```

### 4. Inspect Touched Files & Commands (`tools`)
```bash
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py tools 0edafa47 --only-failed
```

### 5. App → CLI Active Message Bridge (`send`)
When running inside Antigravity App (or another CLI session) and wanting to push a follow-up prompt directly into an existing `agy` CLI session:
```bash
python3 ~/.gemini/config/skills/read-agy-session/scripts/read_agy_session.py send 0edafa47 \
  --project "/path/to/project" \
  -m "请基于刚才 App 里的 MC-PDFT 结论更新对照脚本"
```
- Note: `send` works for `[cli]` targets via `agy --resume`. Antigravity App (`[app]`) windows cannot be injected externally from CLI; sync CLI → App by invoking `read_agy_session.py summary/read` from inside the App session.
