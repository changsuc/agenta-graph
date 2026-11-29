---
name: read-codex-session
description: >-
  Locate, search, slice, summarize, and incrementally read OpenAI Codex CLI
  session history (`rollout-*.jsonl` and `state_*.sqlite`) into the current
  context with minimal token usage and zero missed key information. Use when
  the user asks to read, load, resume, search by title/keyword, or sync
  incremental updates from a Codex session.
---

# Read Codex Session

Locate, search, summarize, slice, and incrementally sync OpenAI Codex CLI session records into the current conversation without losing critical intermediate decisions or re-reading already loaded turns.

## When to Use

- User asks to inspect or read a Codex session (e.g., "read the latest Codex session", "check what Codex just did", "继续读 / 看下增量").
- User asks to search for a specific session by title, `/rename` name, project path, or keyword.
- User wants to resume or sync context from a task running in Codex CLI.

## Core Commands (`read_session.py`)

Always invoke `~/.gemini/config/skills/read-codex-session/scripts/read_session.py` directly via `run_command` (using literal absolute paths so prefix-based command approval works smoothly). If the active workspace is outside `~/.codex`, retry with `BypassSandbox: true`.

### 1. First-Time Inspection: Prefer `summary` (Panoramic Map + Full Tail)
Run `summary` first. It is specifically designed for long sessions so **no critical constraint or turning point is missed**:
1. **Touched Files** (`apply_patch` Add/Update/Delete).
2. **Failed & Recent Commands** (with exit codes and error snippets).
3. **Complete User Steering History**: Every user message across the entire session with natural-language instructions preserved in full (only giant pasted code/log blocks are collapsed).
4. **Intermediate Assistant Timeline**: 1-line action + first/last conclusion digest for every earlier assistant turn (`#01..#N-4`).
5. **Latest 4 Messages in Full**: Full text of the last 4 turns (default head+tail cap `12000` chars per message so giant pasted logs never cause blind mid-output truncation).

```bash
# Summarize the most recently updated session (@latest is the default target)
python3 ~/.gemini/config/skills/read-codex-session/scripts/read_session.py summary @latest -t 4

# Summarize a specific session by keyword, custom /rename label, or ID
python3 ~/.gemini/config/skills/read-codex-session/scripts/read_session.py summary "<keyword_or_id>" -t 4
```
- **Tip for Mega-Sessions (>10 KB summary output)**: `run_command` previews inline up to ~10 KB and saves the full output to a step `output.txt` file. Since `summary` condenses even a 430-turn session into ~45 KB (<400 lines), if `run_command` truncates the middle of a `summary`, simply call `read_file` once on the step's `output.txt` path (which supports up to 46,080 bytes / 800 lines in a single read) to get 100% of the condensed summary without missing a single line!

### 2. Handling Long Sessions (`⚠️ [LONG_SESSION_NOTICE]`)
Whenever `read_session.py` triggers timeline condensation, code-block collapsing in user history, or head+tail truncation on an oversized single message, it prints a `⚠️ [LONG_SESSION_NOTICE]` banner at the top of its tool output.
- **Proactive Zoom-In**: If you spot an important turning point in the Intermediate Assistant Timeline (e.g., `#18-#19`) or need the middle chunk of a truncated message, run a targeted `read` call before concluding so no critical information is missed.
- **Brief Boundary Mention**: If any intermediate turns remain condensed in your final report, briefly mention the total message/line count and observation range in one plain sentence (no noisy callout boxes or warning icons needed).

### 3. Stateless Incremental Follow-Up (`--from-line`) — Zero State Files!
Every `summary`, `read`, or `tools` output ends with a cursor footer line:
`--- [Cursor: total_lines=500, last_msg=#20 | Next incremental cmd: --from-line 501] ---`

When the user says **"继续读" / "看增量" / "它跑完了，再看看"** after Codex updates the session:
- Look up `Next incremental cmd: --from-line <N>` from the previous tool output in the current conversation.
- Pass `--from-line <N>` so only newly appended JSONL lines are parsed:

```bash
# Standard incremental readout
python3 ~/.gemini/config/skills/read-codex-session/scripts/read_session.py read "<target>" --from-line <N> --show-tools

# Facts-first isolation (prints TURN FACTS DIGEST above [CODEX_PROSE_UNVERIFIED] boundaries)
python3 ~/.gemini/config/skills/read-codex-session/scripts/read_session.py read "<target>" --from-line <N> --show-tools --facts-first

# Facts-only isolation (omits Codex prose completely; prints touched files, commands, and data paths only)
python3 ~/.gemini/config/skills/read-codex-session/scripts/read_session.py read "<target>" --from-line <N> --facts-only
```
- For first-time panoramic audits, pass `summary --quarantine-prose` to wrap tail assistant turns inside `[CODEX_PROSE_UNVERIFIED]` boundaries so raw commands/files are weighed before Codex's narrative framing.

### 4. Targeted Slicing & Chunk Inspection (`read`)
- **Expand specific intermediate messages spotted in the timeline** (e.g., `#18` to `#19`):
  ```bash
  python3 ~/.gemini/config/skills/read-codex-session/scripts/read_session.py read "<target>" --msg 18-19 --show-tools -m 0
  ```
- **Inspect the middle segment of a giant message** (>12,000 chars) when alerted by `LONG_SESSION_NOTICE`:
  ```bash
  python3 ~/.gemini/config/skills/read-codex-session/scripts/read_session.py read "<target>" --msg <N> -m 12000 --chunk 2
  ```

### 5. Inspect Executed Commands & Patches (`tools`) and Search Sessions (`list`)
```bash
python3 ~/.gemini/config/skills/read-codex-session/scripts/read_session.py tools "<target>" --only-failed
python3 ~/.gemini/config/skills/read-codex-session/scripts/read_session.py list -q "<keyword>" -n 10
```

## Presentation Style When Reporting to the User

- **Clean, natural Chinese prose**: Open directly with the session title, ID, latest update time, execution host/directory, and a one-sentence overview of overall progress.
- **No Codex jargon or translationese**: Do not parrot Codex's internal run/experiment code names, cryptic abbreviations, or stiff literal translations (e.g., "实验臂"). Describe what each method or change actually did in plain Chinese; keep raw English identifiers only when listing exact file paths, scripts, or commands.
- **No decorative emojis, no sycophancy, no formatting bloat**: Do not use emojis or exclamation marks. Never flatter the user's questions. Keep bolding restrained and organize multi-stage session history into clean numbered sections (`1. ...`, `2. ...`) with concise bullet points and key artifact paths at the end.
- **Observation boundary**: If `⚠️ [LONG_SESSION_NOTICE]` was triggered and any part remained condensed after targeted `read` calls, mention the observation range concisely in plain text without noisy warning banners.

## Related Skill for Deep Analysis & Steering
If the user wants to **decode Codex's defensive jargon, audit logic flaws, check for goal drift, and generate the next steering prompt for Codex**, use the `audit-codex` skill on top of the data extracted by this skill.
