# Agy-Codex Session Graph

Browse Agy and Codex collaboration in VS Code. Each project has an `agy-main` lane and one main node per Codex session. Fork and merge lines connect sessions, and child agents appear under their parents.

## Use the graph

- Select `▸` on a session to show its phases and ledger milestones. **Expand All** and **Collapse All** work across the current scope. Child agents have their own session nodes.
- A phase groups one turn's instruction, reply, patch paths, and command count. If the turn has no instruction, its row shows the assistant's opening or the first tool activity when available.
- Select a session, phase, or milestone to open its details. Phase details show only that turn's files. Drag the divider to resize the drawer, or focus it and use the arrow keys. VS Code remembers your last width.
- **Workflow Map** opens by default. It shows the project's development flow in scrollable lanes. Use **Chronological** or **Newest First** to change the row order. **Show Archived** in Session Graph reveals archived sessions.
- Select a workflow node for its summary and links to upstream, downstream, and reference nodes. A linked session adds its phases, first prompt, files, and command totals. Select **+N ops** to browse auxiliary sessions and return to the owning node.
- A workflow can show the same session at several nodes. Set a node's `phases` to a one-based inclusive interval such as `[1, 2]`. The drawer highlights those phases and links to the session's other appearances.
- A branch step marked **Abandoned** has an X. A step marked **Parked** has a pause symbol. An open branch ends with a round node.

## Run from source

Use VS Code 1.96 or later, Node.js 20 or later for development, and Python 3 on the VS Code extension host's PATH.

1. Open this folder in VS Code and run `npm install`.
2. Press **F5** and choose **Run Agy-Codex Session Graph** if prompted. The launch task compiles the extension and opens an Extension Development Host.
3. Open **Agy-Codex** from the Activity Bar and select **Open Session Graph**. You can also run **Agy-Codex: Open Session Graph** from the Command Palette. Open the folder used by your Codex sessions to see them under **Current Workspace**, or switch to **All Projects**.

## Package and install

Run the packager with Node.js 22 or later.

```sh
npm install
npx @vscode/vsce@4.1.1 package --no-dependencies --allow-missing-repository
code --install-extension agy-codex-graph-0.1.0.vsix
```

You can also pick **Install from VSIX…** from the Extensions view menu.

## How the graph gets its data

- The extension reads each open folder's `.agy-codex/graph.jsonl` ledger. It watches the file for changes and checks for Codex updates every five seconds while the graph or sidebar is visible. In **All Projects**, it also looks for ledgers at project roots discovered from Codex metadata.
- Workflow Map reads and watches each project's `.agy-codex/workflow.json`. When the file is absent, it groups numbered session titles into stages, adds merge nodes, and attaches short troubleshooting sessions to the relevant workflow rows.
- The Python helper reads the SQLite metadata in `$CODEX_HOME/state_*.sqlite`, with `~/.codex` as the default home. It selects `vscode` sessions and linked child agents. SQLite metadata is enough to show sessions when the ledger or rollout is missing. A VS Code runtime with built-in Zstandard support can also read compressed rollouts.
- Rollouts supply phase details. Ledger `turn_sent` and `turn_done` events supply phases when a session has no rollout turns. Ledger audits, merges, and abandons appear as milestones within the session. A `spawn` event sets the fork relationship, and the session stays above its phases even if the ledger records that fork later. File links open the file currently on disk.
- **In Progress**, **Merge**, **Rework**, **Park**, and **Abandon** set the session's outcome in the ledger. **Clear mark** clears the ledger outcome and restores any outcome configured in `workflow.json`. The rollout supplies execution status independently. Workflow Map shows execution badges for running and aborted sessions. Session Graph and the drawer show every execution state. Use your usual Git workflow to merge code.

Each ledger line is a JSON object with `ts` (ISO 8601 or a Unix timestamp), `event`, and `thread_id`. It can also include `project`, `parent_id`, `branch`, `title`, `status`, `summary`, `rollout_path`, `git_branch`, and `git_head`. Supported events are `spawn`, `turn_sent`, `turn_done`, `audit`, `merge`, `park`, `abandon`, `in_progress`, `done`, and `reset`. A legacy `done` event clears the outcome. Use `agy-main` for the main thread and `pass` or `rework` for an audit.

## Test

```sh
npm run compile
npm test
AGY_CODEX_GRAPH_LIVE_WORKSPACE="$PWD" npm test
```

The fixture tests create a temporary SQLite database, ledger, and rollouts. Set `AGY_CODEX_GRAPH_LIVE_WORKSPACE` to a folder with real local Codex sessions to enable the live smoke test. The smoke test prints counts.
