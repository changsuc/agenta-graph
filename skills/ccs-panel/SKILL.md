---
name: ccs-panel
description: >-
  Run /ccs-panel or a multi-agent blind review committee for independent scientific,
  mathematical, code, architecture, evidence, or decision audits. Convene Codex
  Astra/Sol and Gemini Neon/Carbon/Helium reviewers in parallel with orthogonal
  lenses, neutral frozen inputs, calibrated dissent, partial recovery, and an
  evidence-verified Commander synthesis. Use for committee review, adversarial
  critique, competing proposals, research Go/No-Go, or cross-model second opinions.
---

# CCS Panel

Use `run_command` for the deterministic runner and native `invoke_subagent` for Agy research seats.

## Quick commands

```bash
P=~/.gemini/config/skills/ccs-panel/scripts/panel_runner.py
python3 "$P" plan --project /path/to/project --preset std --topic "<user goal>" --files raw.csv --dry-run
python3 "$P" plan --project /path/to/project --spec '1a+2s+3n' --topic "<user goal>" --brief /path/to/neutral.md --files raw.csv
python3 "$P" run-codex --run-dir "$RUN"
python3 "$P" status --run-dir "$RUN"
python3 "$P" retry --run-dir "$RUN" --failed  # or --seat seat-01
python3 "$P" collect --run-dir "$RUN" --agy-seat "seat-04=$CID"
```

`RUN` is the `Run:` path printed by `plan`, and `CID` is the conversation ID for the mapped Agy seat. Default storage is `$ANTIGRAVITY_ARTIFACT_DIR/scratch/ccs_panel_*` or the system temp directory, outside the project Git tree. Use an explicit `--out-dir` for a dedicated pre-staged run. Defaults are `--timeout 1800 --idle-timeout 600 --jobs 3`; idle timeout 0 disables it. Exit codes are 0 all target seats succeeded, 1 all failed, 2 CLI/init error, 3 partial success, 130 SIGINT, 143 SIGTERM (`status` returns 0 on a valid run).

## Roster and slash syntax

| Preset | Seats | Mix | Model/effort |
|---|---:|---|---|
| `light` | 3 | `1a + 1s + 1n` | 1×astra-high + 1×sol-xhigh + 1×neon-high |
| `code` | 4 | `2s + 2n` | 2×sol-xhigh + 2×neon-high |
| `std` (default) | 6 | `1a + 2s + 3n` | 1×astra-high + 2×sol-xhigh + 3×neon-high |
| `deep` | 9 | `2a + 2s + 3n + 2c` | 2×astra-high + 2×sol-xhigh + 3×neon-high + 2×carbon-high |

- Custom `--spec` terms: `a`/`astra` (high, a panel latency override of the global xhigh), `s`/`sol` (xhigh), `n`/`neon` (high), `c`/`carbon` (high maximum, reject xhigh), `helium` (high, full name only; `2h` can mean hours).
- Efforts: `-l`/`-m`/`-h`/`-xh`, or `-low`/`-med`/`-medium`/`-high`/`-xhigh`. Terms take counts 1–9, optional `*`/`×`/`x`, and space, `+`, or comma separators. Total 1–12 seats; duplicate model/effort terms merge.
- Commander separates roster intent from topic and passes explicit `--preset` or `--spec` with `--topic`. Echo the planned one-line roster before fan-out. For literal slash arguments, `--raw-args='2s+2n -- review the kernel'` consumes only a leading preset or complete spec terms. Use `--` for ambiguous leading scientific text (`-- 1s orbitals`, `-- deep learning`); `2h`, `2c-X2C`, and `n20` are topic tokens unless explicitly given as invalid specs. The topic suffix after the first non-spec token is preserved.

## Five-step blind panel protocol

### 1. Freeze a neutral brief

Read [references/lenses.md](references/lenses.md) for the template, lens routing, and calibration. Pre-fetch any remote data snapshots into `inputs/snapshots/` once, using the project's compute rules, before dispatch. Supply `--files` with the raw paths and `--brief` with the completed brief, or fill the generated `inputs/BRIEF.md` before fan-out. Freeze five sections: User Goal & Hard Constraints, Verified Facts & Raw File Paths, Unverified Assumptions, Open Questions, Acceptance Criteria. Exclude all Commander preferences, favored answers and previous reviewer prose. No `--ssh` or `self` seats in v1.

### 2. Single-turn atomic blind fan-out

In the **same turn**, submit ALL Agy seats in parallel as fresh `invoke_subagent(TypeName="research", Model="<exact>")` calls from the plan's descriptors AND ALL Codex seats through ONE `run-codex` call (background command if needed). Pass the descriptor's TypeName, Model, Role and Prompt, retaining the seat ID separately. Do not await any reviewer or read any verdict before all dispatches are submitted.

- `inputs/` and `outputs/` are physically separate. Codex receives the brief inline over stdin with read-only execution, no memories, no subagents, and no review output paths in its prompt. Agy seats receive only the brief path and project/raw source paths, with no output location. Prohibit reading `outputs/`, `brain/`, sibling reviews, or prior conversations. Reviewers must remain within the supplied evidence boundary (the read-only sandbox does not enforce a filesystem read allowlist).
- Agy sends a structured digest of at most 45 lines via `send_message`. With `--web`, Agy may use `search_web` and Codex evidence/alternatives seats marked `web_enabled` may use cached web search. The default is disabled. Do not share web findings between seats during fan-out.
- `std`/`deep` (any panel of 6+ seats) reserve one unframed blind seat that sees only the user goal and raw file list, plus generic review instructions. It must not receive the brief or a lens. Send the supplied unframed descriptor as-is. Larger panels pair extra framed seats with a different model on the same lens when possible; keep the twins independent.

### 3. Calibrate findings and output

Require **First-Falsify-Then-Verdict**: seek disconfirming evidence, then give a verdict with validity conditions. Every finding must include severity `BLOCKER | RISK_WITH_MITIGATION | NON_BLOCKING_TRADEOFF`, confidence `VERIFIED | INFERRED | UNVERIFIED`, exact `file:line` quote (or explicit missing evidence), and a falsification condition. Codex reports begin with `<!-- DIGEST_START -->` and end the opening digest with `<!-- DIGEST_END -->` (at most 40 digest lines, starting `Verdict: ...`). Apply the model calibration clauses in the lens reference.

### 4. Partial recovery and collection

Use `status` to see seat-level completion. A failed or timed-out Codex seat must never cancel healthy siblings. `retry --failed` creates fresh numbered attempts (e.g. `attempt-002/`) using the frozen brief and no sibling evidence. The runner can also retry transient rate limits up to twice. `run-codex` skips successful seats. After all seats settle, use `collect --agy-seat ID=CID` repeatedly for transcript harvesting (optional `--agy-home`), or save received Agy digests as `outputs/agy/<seat_id>.md` yourself. `collect` combines all available digests into `outputs/SYNTHESIS_INPUT.md`; its exit status covers the full roster, including missing seats. Read partial reports as explicitly incomplete evidence.

### 5. Anti-cherry-picking four-part synthesis

1. **Verdict & validity conditions** — give the recommendation, scope, and exact conditions on which it rests.
2. **Evidence, consensus & dismissed/unresolved dissent** — deduplicate claims, verify every `BLOCKER` against raw files, label each disputed claim `accepted / rejected / unresolved` with evidence, and disclose every missing/timed-out seat. Count corroborating models and evidence rather than majority votes alone.
3. **Strongest alternatives & pivot triggers** — represent the strongest opposing proposals fairly and state measurable conditions for changing course.
4. **Next minimal verification** — give the smallest decisive test with pass/fail/stop criteria.

Only when independently verified `BLOCKER` claims clash, allow one manual cross-exam round using anonymized claims and raw evidence. No default writes to `.agy-codex/workflow.json` or `graph.jsonl`. If explicitly desired, attach the final audit tag with `workflow_graph.py audit --project <dir> --node <id> --verdict <pass|caution|rework|override> --summary "<one sentence>"`.
