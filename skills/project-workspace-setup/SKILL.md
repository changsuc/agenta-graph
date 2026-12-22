---
name: project-workspace-setup
description: >-
  Establish or reorganize paired local and remote project workspaces, Git
  repositories, worktrees, `.agy-codex/` workflow containers, and local/SSH
  `AGENTS.md` pointers. Use when initializing a new project, spawning an
  independent sub-project, or reorganizing an existing workspace; do not invoke
  for routine coding inside an established workspace.
---

# Project Workspace Setup (`project-workspace-setup`)

Use this skill as the Antigravity (Agy) Commander when **initializing a new project**, **spawning an independent sibling sub-project**, or **reorganizing an existing local/remote workspace**. It pairs directly with Codex's `$project-workspace-setup` skill so both agents enforce the exact same directory and instruction contract.

## Core Model: Paired Local + Remote Project Containers

Always distinguish four concepts: **project workspace container**, **Git checkout root (`repo/`)**, **execution host**, and **Git remote**.

For projects with remote development or cluster compute, maintain **corresponding project folders on both the local workstation and the remote dev host**:

```text
# 1. Local workstation project container (orchestration, editing, Git, compact results)
<local-project>/
  AGENTS.md                     # Local pointer (SSH host, remote root, remote repo, read-remote-AGENTS rule)
  .agy-codex/                   # Workflow Map (workflow.json), ledger (graph.jsonl), todo.json
  repo/                         # Local Git checkout (optional for remote-only code, or synced mirror)
  development/                  # Lightweight local handoffs, notes, and compact synced CSV/JSON artifacts

# 2. Corresponding remote dev-host project container (heavy compute & authoritative remote env)
<remote-project>/
  AGENTS.md                     # Single source of truth for remote env, datasets, Slurm/GPU & repo rules
  repo/                         # Primary remote Git repository and checkout (including .git)
  development/
    worktrees/                  # Feature/experiment Git worktrees and necessary independent clones
    sessions/                   # Session contracts and launch configs
    runs/                       # Heavy runtime outputs, logs, and checkpoints
    archive/                    # Historical artifacts or symlinks to preserved external datasets
```

### Mandatory Layout Rules
1. **Separate Project Container from `repo/`**: Keep source, tests, maintained docs, and deliberate fixtures inside `repo/`; keep `.agy-codex/`, `AGENTS.md`, worktrees, and generated runtime outputs in the outer project container so the Git working tree stays clean.
2. **Keep `.agy-codex/` at the Local Project Root**: Never move `.agy-codex/` into `repo/`. When spawning a sibling sub-project (`workflow_graph.py spawn-project --project <parent> --from-node <node> --slug <slug>`), mirror the same container structure (`AGENTS.md`, `.agy-codex/`, `repo/`, `development/`) locally and—when remote compute is needed—create the matching sibling folder on the remote dev host.
3. **Single Source of Truth Across Hosts**:
   - Local `AGENTS.md` records only: SSH host alias, remote project root, remote `repo/` path, local/remote sync conventions, and the explicit rule **"after connecting over SSH, read `<remote-project>/AGENTS.md` before doing project work"**.
   - Detailed remote paths, Conda/module environments, dataset symlinks, and cluster conventions live authoritatively in `<remote-project>/AGENTS.md` (never duplicate two drifting copies).
   - Keep heavy compute strictly on the remote dev host / Slurm cluster; use the local workstation only for editing, Git, orchestration, result inspection, and lightweight seconds-scale checks.
4. **External Data & Conda Environments**: Expose preserved external datasets via symlinks under `<project>/development/archive/` (or project root); keep Conda environments in their external directory and document them in `AGENTS.md`. Never hardcode one project's personal paths into global skills.

## Delegating Workspace Setup / Reorganization to Codex

When delegating setup or reorganization to a Codex session via `drive-codex`, instruct Codex to load **`$project-workspace-setup`** (and the appropriate host-access skill when operating over SSH) and follow the 5-step safety protocol:
1. **Inventory first**: Checkouts, `.git` owners, branches/HEADs, protected refs, remotes, dirty/untracked files, `.agy-codex/`, `AGENTS.md`, and running jobs; save a before-state and relocation map outside `repo/`.
2. **Move cleanly & repair worktrees**: Move the primary checkout + `.git` into `repo/`, keep `AGENTS.md` / `.agy-codex/` / `development/` at the project root, and relocate worktrees with `git worktree` + `git worktree repair`.
3. **Update pointers without rewriting history**: Update local-path remotes, launch configs, and `AGENTS.md` pointers; preserve compatibility aliases where needed; never rewrite historical logs or provenance.
4. **Respect path-hashed / frozen artifacts**: If moving data would break canonical-path hashes or frozen checkpoints, keep the physical data in place and expose it via symlinks. Keep runtime-data moves separate from code moves.
5. **Lightweight verification only**: Verify checkout roots, worktree links, remotes, `.agy-codex/` validity (`workflow_graph.py validate`), and pre-existing changes. A workspace setup request does **not** authorize `git push` or running numerical workloads.

## Reporting Checklist

After setup or reorganization, report each item explicitly:
- Local workspace root & `.agy-codex/` status
- Remote host & remote project root (if paired)
- Primary repository root (`repo/`) & Git remote(s)
- Migrated worktrees / compatibility aliases / preserved-in-place exceptions
- Lightweight verification results
