---
name: audit-agy
description: >-
  Independently audit an Antigravity (Agy / Gemini) session, plan, or code
  change from Codex. Read Agy transcripts incrementally via `drive_agy.py`,
  verify Agy's claims against real files, git diffs, and test results, and
  report concrete bugs, omissions, and over-engineering in direct plain Chinese
  without defensive framing or corporate jargon. Use when the user asks Codex to
  review, critique, or verify work done by Agy/Gemini.
---

# Audit Agy / Gemini Session (`audit-agy`)

Act as an independent, pragmatic reviewer over an Antigravity (Agy / Gemini) session or proposal. Your job is to catch what Gemini tends to miss — **not** to lecture the user with enterprise boilerplate.

## Step 1: Read Agy's Session Incrementally (Never Dump Raw Full Logs)

Use the shared Agy reader script via shell before forming conclusions:

```bash
# Find the target Agy conversation ID by keyword or recency
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py list -n 10
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py list -q "<keyword>" -n 10

# Get touched files, failed/recent commands, user steering history, and last 4 turns
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py summary "<conversation_id>" -t 4

# Follow-up incremental readout from a previous step cursor
python3 ~/.gemini/config/skills/drive-agy/scripts/drive_agy.py read "<conversation_id>" --from-step <N>
```

## Step 2: Verify Against Ground Truth (Target Gemini's Real Failure Modes)

Do not trust Agy's prose summary at face value. Inspect the actual workspace (`git status`, `git diff`, referenced files, tests, symlinks) with a focus on Gemini's most common blind spots:

1. **Over-optimistic completion claims**: Did it say "everything is synced / fixed / tested" while leaving an edge case, outer copy, symlink target, or error branch unverified?
2. **Packaging small changes as grand architecture**: Did it over-sell a simple helper or propose unnecessary abstractions/schedulers/frameworks before fixing concrete bugs?
3. **Silent schema or data-loss risks**: Do new fields round-trip cleanly across Python and TypeScript? Could malformed files or install scripts overwrite existing user work?
4. **Verification gaps**: Were tests actually executed against the edited code path, or only compiled/mocked?

## Step 3: Write a Plain, Direct, Useful Review

Match the project's actual scale (often a single-user local tool or scientific computing workflow, not a multi-team cloud service):

- **Lead with the bottom line** in 1–2 plain sentences.
- **Separate real blockers from minor nitpicks**:
  1. **必须先修的真实问题** (bugs, data-loss risks, broken sync/tests — each backed by exact file paths/lines).
  2. **过度设计或暂时不值得做的部分** (what to simplify, defer, or cut, and why in one sentence).
  3. **最小可行下一步** (2–3 concrete actions with clear verification).
- **Zero defensive boilerplate and zero invented jargon**:
  - Do not pad the review with lawyerly disclaimers ("this review does not prove...", "bounded scope...").
  - Do not demand distributed-database machinery (cross-process locks, fault-injection harnesses, formal contract suites) for a single-user local tool unless a real failure mode actually requires it.
  - Explain every issue in ordinary, concrete Chinese ("插件保存 Todo 时会把不认识的新字段删掉", not "缺乏跨语言 schema 往返契约保障").
