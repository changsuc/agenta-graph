---
name: drive-codex
description: >-
  Dispatch, steer, watch, and audit OpenAI Codex sessions from Antigravity (Agy).
  Uses direct codex exec by default, with optional Desktop sessions, facts-first
  readouts, compute handoffs, and Workflow Map ownership and outcome tracking.
  Use for Codex implementation, parallel experiments, and independent reviews.
---

# Drive Codex

Run through `run_command`; reuse the thread ID.

```bash
D=~/.gemini/config/skills/drive-codex/scripts
python3 "$D/drive_codex.py" list --cwd /path/to/project --source all -n 15
python3 "$D/drive_codex.py" models
python3 "$D/drive_codex.py" new --project /path/to/project \
  --title "s2-1-Prototype" --workflow-node s2-1 --workflow-from m1 \
  --workflow-stage S2 --workflow-edge fork -p "<task>"
python3 "$D/drive_codex.py" send <thread_id> --stdin <<'EOF'
<follow-up>
EOF
python3 "$D/drive_codex.py" watch <thread_id> --from-line <N>
python3 "$D/drive_codex.py" watch --project /path/to/project --events question,complete
```

- `new` defaults to direct `codex exec --approve-for-me` (workspace-write). Pass `--desktop` for a Desktop-visible Launcher session. `send` routes exec threads to resume and Desktop threads to queue. Target UUID, title keyword, or `@latest`.
- Choose via `models` (theory/audit: `gpt-6.3-astra --thinking xhigh`; coding/benchmarks: `gpt-6.2-sol --thinking xhigh`; routine ops/checks: `gpt-6.2-sol --thinking medium` or Agy `Gemini Helium (Medium)`). In scientific writing workflows, use Codex for deterministic data extraction, table/figure scripting, and read-only Lens A numerical/factual auditing—do **not** default to Codex for primary manuscript prose authoring (route prose to isolated Agy `Gemini Neon (High)` via `drive-agy` / `ccs-sci-writer`). Set `--model` and `--thinking` on new/send (exec). Use `--stdin` or `-f` for multiline prompts.
- **One major phase per Codex session**: Close/retire a Codex thread after its milestone is audited and committed, and spawn a fresh session for the next phase or independent track.
- `new` returns NEW_THREAD_ID and rollout metadata. `--no-wait-new` / `send --no-wait` launch asynchronously and print a watch cursor. Watch cursor: inclusive, 1-based (default current end). Async new may print parallel candidates.
- Wait defaults: 1800s (`--timeout 0` unlimited) and 600s exec silence (`--idle-timeout 0` disables). Wall timeout returns `STATUS: still_running`, exit 2, PID/log and watch command with the process still running. `--kill-on-timeout` explicitly terminates it. Let background commands wake on exit.

## Read results with minimal context

`new`, `send`, `watch`, and `reply` default to a capped Facts Digest plus the latest assistant reply (1,500 characters of prose, 35% head and 65% tail when truncated). The compact readout is capped at 3,000 characters, with a 4,000-character stdout limit for default new/send/watch. Facts cover the range (12 unique paths, 8 failed and 6 recent commands at most). Verify raw files and exit codes before prose.
- `--facts-only` omits prose. `--full-prose` restores all assistant prose from the range without the character cap. `review` uses full prose.
- Full read command (`read_session.py read <thread_id> --from-line <N> -m 0 --all`).

## Compute handoff and batched watchdog

`new --compute` / `send --compute` inject a four-line contract and return asynchronously. New compute nodes default to in_progress. Check live host/partition capacity, split independent cases, and detach jobs over five minutes with atomic checkpoints, time limits and logs. End the worker turn with the run directory, exact status command and JobID/PID, log and checkpoint paths in the final five lines.

```bash
python3 "$D/drive_codex.py" new --project /path/to/project --compute -p "<compute task>"
python3 "$D/drive_codex.py" send <thread_id> --compute -m "<next batch>"
python3 "$D/watch_job.py" --host <ssh_host> --slurm 1001,1002 --slurm 1003 \
  --progress-file /path/to/progress.log --log-file watchdog.log
python3 "$D/watch_job.py" --pid 1234 --pid 5678 --progress-cmd 'wc -l < progress.csv'
```

Watch once per batch; all targets must complete for exit 0, unless `--ready-cmd` returns exit 0 early (`core_ready`, exit 5) to unblock mainline while long-tail jobs keep running. Use `--status-cmd <cmd>` (`<id>|<queued|running|completed|failed>[|<detail>]`) for external orchestrators, `--max-sec-per-step <S>` (numeric or `key=step` `--progress-cmd`, `--warmup-steps`) for slowdown alerts (`slow_throughput`, exit 7), and `--notify-cmd <cmd>` for out-of-band alerts. Failure (1), deadline (2), stall (3), probe/SSH failures (4), or `--budget-hours` (`--state`) escalation (6) wake immediately. Watcher checks accounting/PID exit, leaves jobs untouched, and skips stalls while queued. Defaults: 30s poll, 1800s deadline, 3 unchanged intervals, 3 probe failures, 20s timeout; `--verbose`/`--log-file` log heartbeats, else summary only (<=15 lines, <=1,500 chars).

Per-job log stalls: `--job-log` / `--max-log-idle-sec` (3600s; 0 disables). See advanced.md.

## Ownership, audit, and closure

- `--commander <id_or_conversation_id>` assigns the owner on new/send/review. Otherwise use the active caller (ANTIGRAVITY_CONVERSATION_ID), falling back to active main for unowned existing nodes. Preserve active ownership.
- Follow workflow-graph depth naming. Mark jobs in_progress until verified. Audit via auxiliary badge, then close with merge, park or abandon.
```bash
python3 "$D/drive_codex.py" mark <thread_id> --event in_progress --status in_progress -s "<running>"
python3 "$D/drive_codex.py" mark <thread_id> --event audit --status pass \
  --verdict caution --reviewer agy-blind --auditor-session <id> -s "<verified>"
python3 "$D/drive_codex.py" mark <thread_id> --event merge --status merged -s "<decision>"
python3 "$D/drive_codex.py" review --project /path/to/project \
  --agy-conversation <id> --focus "<risk>" --files path/to/file.py
```

**Pattern B risk tiers:** Routine ops, benchmark-only changes, and handoffs with directly verified raw results need only a spot check. For core library/algorithm/numerical/memory changes or persuasive Go/No-Go prose, use a fresh `invoke_subagent(TypeName="research")` blind review: inspect raw evidence first, then compare the prose. Reserve cross-model Claude review for major scientific/architecture forks with user approval. Use read-only `review` for risky Agy proposals or patches; `--dry-run` previews and `--thread` reuses a reviewer. **Isolated `ccs-sci-reviewer` Lens A rule**: when invoking `drive_codex.py review` as Lens A, **NEVER** pass `--agy-conversation` (which injects drafting chat history and breaks Write–Review isolation); pass only explicit `--files` (raw data, `public_naming_map.json`, manuscript/SI/tables) and `--focus`. Sub-commanders own iterative branches and escalate major decisions.

For Desktop, pending/reply, legacy details and extended examples, see [references/advanced.md](references/advanced.md).
