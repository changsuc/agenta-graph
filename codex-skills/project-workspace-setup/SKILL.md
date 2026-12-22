---
name: project-workspace-setup
description: Establish or reorganize a project's paired local and remote workspaces, Git repositories, worktrees, `.agy-codex/` container metadata, and local/SSH instructions. Use when choosing or correcting the project layout; do not invoke for routine implementation in an established workspace.
---

# Project Workspace Setup

Distinguish the project workspace root, each Git checkout root, the execution host,
and the Git remote. The project root is the stable container for repositories,
worktrees, workflow metadata, instructions, and supporting files. A Git remote is
a repository endpoint, not necessarily the machine or directory where code executes.

Inspect existing instructions, repositories, worktree registrations, working-tree
changes, symbolic links, and path-dependent configuration before changing the layout.
Honor the user's chosen hosts, paths, and protected branches. Follow the applicable
host-access skill when available.

## Paired local + remote workspace layout

When a project involves remote compute or remote development, maintain **paired
project containers** on both the local workstation and the remote development host,
keeping the project container root separate from its Git checkout root:

```text
# Local workstation project container (editing, Git, orchestration, compact results)
<local-project>/
  AGENTS.md                     Local pointer to remote host/paths + local guardrails
  .agy-codex/                   Workflow Map (workflow.json), ledger (graph.jsonl), todo.json
  repo/                         Optional/synced local Git checkout (including .git)
  development/                  Lightweight local handoffs, notes, and compact synced CSV/JSON results

# Corresponding remote dev-host project container (authoritative remote execution)
<remote-project>/
  AGENTS.md                     Authoritative remote engineering, env, data, and compute conventions
  repo/                         Primary Git repository and checkout, including .git
  development/
    worktrees/                  Development/test worktrees and necessary independent clones
    sessions/                   Session contracts and supporting configuration
    runs/                       Heavy runtime outputs, logs, and checkpoints
    archive/                    Historical material or links to preserved external data
```

- **Keep `.agy-codex/` at the project container root** (alongside `AGENTS.md`), never inside `repo/`.
- **Single-machine projects** (purely local or purely remote) use the same `project/ + AGENTS.md + .agy-codex/ + repo/ + development/` container layout without needing a remote pair.
- **Sibling sub-projects**: When a direction splits into an independent sub-project (`<NN>-<k>-<slug>`), create a paired sibling container locally (with its own `.agy-codex/workflow.json` + `AGENTS.md`) and, when remote compute is needed, a matching sibling container on the remote execution host.

Each worktree has its own checkout root and branch while sharing Git objects and
history with its owning repository. Independent clones have their own Git metadata;
use them only when that isolation is needed. Keep source, tests, maintained docs,
and deliberate test fixtures inside their checkout. Keep generated outputs and
additional checkouts under the project container rather than inside another
checkout's source tree.

When retaining external files or directories, expose them through symbolic links
inside the project root. Conda environments may remain in the appropriate external
Conda environment directory. Record the actual project and repository paths in
project instructions rather than hard-coding one project's paths into this skill.

## Instructions across hosts

Keep shared project conventions in the project root's `AGENTS.md`. Preserve existing
instructions and role ownership when adding checkout-specific pointers or rules.

When Codex runs locally and operates over SSH, update the local workspace's
`AGENTS.md` with the SSH host, remote project root, primary repository path, and an
instruction to read the remote project-root `AGENTS.md` after connecting and before
project work. Keep detailed remote conventions authoritative on the remote host
instead of maintaining two independent copies. Enter the selected checkout before
Git or source operations; the project container itself need not be a Git repository.

When Codex runs on the remote host, make the project instructions discoverable from
its checkout. Do not assume that opening an SSH shell loads remote instructions
into a locally running Codex session.

## Reorganizing an existing workspace

Within the requested scope:

1. Inventory checkout paths, owning Git directories, branches/HEADs, protected refs,
   remotes, dirty/untracked files, `.agy-codex/` metadata, current instruction files,
   and active jobs using those paths. Preserve a before-state and a relocation map
   outside the source tree.
2. Move the primary checkout and its Git metadata together into its `repo/`
   subdirectory, leaving project-container assets (`AGENTS.md`, `.agy-codex/`,
   `development/`) at the project root. Relocate registered worktrees with Git's
   supported worktree commands and repair their Git-directory back-pointers after
   moving the owner. Preserve the HEAD, index, local changes, and refs of each
   checkout. Verify Git associations on older installations that lack
   `git worktree repair`.
3. Update active local-path remotes, checkout/session metadata, instruction pointers,
   and launch configuration. Preserve old path aliases where existing consumers need
   them. Do not rewrite historical logs or provenance to make a move appear invisible.
4. Check whether artifact identities include canonical absolute paths. If moving data
   would invalidate a frozen reference or checkpoint, preserve its physical location
   and expose it inside the project through links. A legacy symlink alone does not
   preserve an identity that hashes or compares the resolved path. Keep runtime-data
   moves separate from code-checkout moves.
5. Verify checkout roots, worktree registrations, local remotes, compatibility paths,
   protected refs, pre-existing changes, `.agy-codex/` integrity, and representative
   artifact bindings. Use lightweight checks appropriate to the move; workspace
   organization does not itself authorize a numerical workload.

Reuse appropriate existing repositories. Preserve running work, files, and repository
history. Creating, moving, or linking paths and changing instructions requires the
user's requested setup or reorganization scope. A setup request does not authorize
publishing or pushing a repository.

Report the local workspace, remote project root, repository root, Git remote, migrated
checkouts, compatibility exceptions, and verification results separately.
