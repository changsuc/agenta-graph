---
name: workflow-graph
description: >-
  Maintain a project's logical development DAG in .agy-codex/workflow.json
  for the VS Code Workflow Map. Use to register sessions and commanders,
  track independent exploration branches, merge decisions, audit outcomes,
  manage project todos, and link independent sub-projects.
---

# Workflow Graph

Record research/engineering decisions alongside the physical Session Graph. Use one-sentence summaries (<=100 chars). Nodes: plan, session, merge, milestone, ops. Edges: flow, fork, merge (structural); ref, ops (auxiliary). Use structural edges for sub-plans so nesting and layering stay correct.

## Depth-algebra naming

Use the same ID prefix in the workflow node and session title (`<id>-<concise Chinese task title>`).
- `P0`: plan; `s0`, `s1`, `s2`: mainline session stages; `m1`, `m2`: merge/decision; `ops-1`: troubleshooting.
- `-k` creates parallel siblings (depth +1), e.g. `s2-1`, `s2-2`, and nested `s2-2-1`, `s2-2-2`.
- `.k` continues a line sequentially (depth +0), e.g. `s0.1 -> s0.2`, `s3 -> s3.1`. X is implicitly X.0.
- `m` pops one nesting level (depth -1). E.g. `s2-2-1 + s2-2-2 -> m2-2 -> s2-2.1`; `s2-1 + s2-2.1 -> m2 -> s3`.
- Each X either continues to X.1 or forks to X-1, X-2. Advance to X.1 only after its branches converge via mX; never emit both concurrent X.1 and X-1. A subsequent fork from X.1 uses X.1-1.

## Core commands

Invoke via `run_command` using the project directory.

```bash
W=~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py
P=/path/to/project
python3 "$W" show --project "$P"
python3 "$W" validate --project "$P"
python3 "$W" add-node --project "$P" --id s2-1 --kind session --agent codex \
  --title "s2-1-Prototype" --session-id <thread_id> --stage S2 \
  --from m1 --edge-kind fork --summary "<goal>"
python3 "$W" merge --project "$P" --id m2 --title "m2-Decision" \
  --from s2-1 s2-2 --summary "<decision>"
python3 "$W" add-edge --project "$P" --from s2-1 --to s2-2 --kind ref
python3 "$W" update --project "$P" --id s2-1 --outcome in_progress --summary "<progress>"
python3 "$W" audit --project "$P" --node s2-1 --verdict caution \
  --reviewer agy-blind --session-id <auditor_id> --summary "<verified finding>"
python3 "$W" spawn-project --project "$P" --from-node m2 --slug next-topic \
  --title "P0-Independent investigation"
python3 "$W" todo add --project "$P" --title "<task>" --priority P1 --node s2-1
python3 "$W" todo list --project "$P"
python3 "$W" todo done --project "$P" --id todo-1
```

- `infer --project "$P" --write` drafts a graph from existing sessions. Preview without `--write`, then refine.
- Use `--agent agy --session-id <conversation_id>` for Agy sessions. Revisit an existing session with a new node and `--phases 1-2` to bind specific phases.
- Attach independent audit results to existing nodes, including merge nodes. Keep intermediate blind-audit sessions out of the DAG.
- `spawn-project` creates a sibling `<NN>-<k>-<slug>` with bidirectional links. See examples for binding an existing child.

## Three-layer responsibility and acceptance

- **Main-Cmd** owns the DAG, strategic/scientific reasoning, and parallel dispatch. Delegate routine testing, retries and SSH.
- **Sub-Cmd** owns a multi-round branch, its workers, tests, watchdogs and retries. Escalate scientific direction, Go/No-Go, and major budget decisions. For independent iterative Agy branches, use native self subagents plus drive-agy register-subcmd by default.
- **Worker** executes concrete coding, testing or compute and returns verified results, paths and status.

Keep four acceptance metrics low per milestone: Main-Cmd fraction of time on direct ops; failure/stall detection latency; avoidable serial idle time with ready independent branches; **Main-Cmd reasoning turns per milestone**.

## Commander ownership

Check `commander list` before registering. Only register main when actually taking over the whole project (retires former active main and links lineage). Register sub for branch supervision; short ad-hoc work can leave commanders alone. Every node has at most one active owner.

```bash
python3 "$W" commander list --project "$P"
python3 "$W" commander register --project "$P" --role main --title "<main>" \
  --conversation-id <conversation_id> --manages s2-1
python3 "$W" commander register --project "$P" --role sub --parent <main_id> \
  --title "<branch>" --conversation-id <conversation_id> --manages s2-2
python3 "$W" commander link --project "$P" --id @caller --manages s2-1 \
  --keep-existing-active --existing-nodes-only
```

`@caller` resolves ANTIGRAVITY_CONVERSATION_ID; unknown callers fall back to active main for unowned nodes. Use explicit commander IDs for intended ownership transfers. Link when spawning or taking over a node.

## Lifecycle

Keep ongoing jobs or multi-round work in_progress even if a turn is done. When verified, mark merged for adopted results, parked for deferred work, or abandoned for a rejected branch (with reason). Audit pass records a badge; it does not end in_progress. Use drive-codex mark or workflow-graph update to sync terminal status across the graph and ledger.

With drive-codex new, use `--workflow-node`, `--workflow-from`, `--workflow-stage`, and `--workflow-edge` to register. On mark, give a verified conclusion; include merge ID and upstream nodes when merging.

For expanded templates, phase ranges, ownership handoff and lifecycle examples, see [references/examples.md](references/examples.md).
