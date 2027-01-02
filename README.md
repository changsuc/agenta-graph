# agenta-graph

**agenta-graph** is a multi-agent collaboration toolkit and VS Code visualization extension for orchestrating **Antigravity (Agy: Gemini / Claude / GPT)** and **OpenAI Codex** workflows together.

It combines:
- A zero-native-dependency **VS Code extension** (`extension/`) providing a Git-graph style **Workflow Map** (with native Codex + Agy/Gemini/Claude nodes, single-letter `O/G/C` provider badges, auxiliary blind-audit badges, and a live toolbar **Settings** popover), **Session Graph**, **Commander** lineage tree, **Project Todos**, and live completion notifications.
- **Antigravity Skills** (`skills/`) for facts-first reading, stateless blind auditing, driving, and mapping both Codex Desktop sessions and Agy (Gemini / Claude) sessions.
- A lightweight **Codex Skill** (`codex-skills/audit-agy/`) so Codex can directly read and audit Agy sessions on demand.
- An optional **notification hook** (`hooks/`) for macOS native alerts and Feishu webhooks.

## Key Capabilities

- **Heterogeneous Multi-Model Workflow Map**: Mix OpenAI Codex (`O`), Gemini (`G`), and Claude (`C`) sessions on one logical DAG (`workflow.json`) with live durations, phases, `Copy resume`, and `Send prompt`.
- **Toolbar Settings Popover**: Toggle inline `O / G / C` provider badges (default: `O` hidden, `G` & `C` shown), Workflow clutter controls (Commander bar, blind-audit badges, `P1–P3` phase ranges, timing/timestamps), and live `~/.gemini/config/notify.json` settings without leaving the graph.
- **Anti-Contamination & Blind-Review Gates**:
  - `read_session.py read --facts-first` / `--facts-only` & `summary --quarantine-prose` surface touched files, executed/failed commands, and raw artifact paths before isolated Codex prose.
  - `workflow_graph.py audit` (and `drive_codex.py mark --event audit --verdict ...`) attaches auxiliary blind-review verdicts (`pass | caution | rework | override`) directly onto existing nodes (`reviews[]`) as dashed badges + detail drawer records without adding extra flowchart nodes.
- **Blind Review Committee (`ccs-panel`)**: Run `/ccs-panel` with `light`, `code`, `std`, `deep`, or a custom model/effort mix. The deterministic Python runner plans orthogonal reviewers, executes read-only Codex seats independently, and collects Agy research digests for an evidence-verified synthesis.
- **Agy-to-Agy & Model Selection (`drive-agy`)**: Launch standalone resumable Agy CLI sessions (`drive_agy.py new/send --model ...`, `drive_agy.py models`, `summary`, `list -q`) or register native `invoke_subagent` conversations directly onto the Workflow Map.

## Repository Structure

```text
agenta-graph/
├── extension/                  # VS Code extension source (agy-codex-graph)
│   ├── src/                    # Extension host, loader, workflow, settings, todo, notify
│   ├── media/                  # Webview UI (HTML/CSS/JS)
│   ├── scripts/                # Local Codex SQLite/rollout reader & build helpers
│   └── test/                   # Automated unit & live-workspace tests
├── skills/                     # Antigravity (Agy) skills -> ~/.gemini/config/skills/
│   ├── read-codex-session/     # Facts-first/facts-only slicing & incremental Codex readout
│   ├── read-agy-session/       # Antigravity App <-> agy CLI/TUI transcript sync & CLI bridge
│   ├── audit-codex/            # Three-way neutral supervisor & stateless blind-review protocol
│   ├── drive-codex/            # Drive Codex exec/Desktop sessions, reply to questions, dispatch reviews
│   ├── drive-agy/              # Launch/resume/summarize Agy (Gemini/Claude) sessions & subagents
│   ├── ccs-panel/              # Blind multi-model committee, deterministic runner & lens reference
│   ├── workflow-graph/         # Maintain workflow.json, spinoffs, reviews[], todo.json, and Commanders
│   └── project-workspace-setup/# Paired local + remote project container, worktree & AGENTS.md setup
├── codex-skills/               # OpenAI Codex skills -> ~/.codex/skills/
│   ├── audit-agy/              # Plain-language independent auditor for Agy (Gemini) sessions
│   └── project-workspace-setup/# Paired local + remote workspace, Git worktree & SSH layout setup
├── hooks/
│   ├── notify_user.py          # Antigravity & VS Code notification hook (macOS + Feishu)
│   └── notify.example.json     # Sanitized configuration template (copy to ~/.gemini/config/notify.json)
├── scripts/
│   └── install.sh              # Overwrite-safe installer for Agy skills, Codex skills, hook, and VSIX
├── LICENSE
└── README.md
```

## Quick Start

### 1. Install Skills, Hook, and VS Code Extension
```bash
chmod +x scripts/install.sh
./scripts/install.sh --backup   # Symlinks skills/hooks into ~/.gemini/config & ~/.codex/skills (backs up conflicts) and installs VSIX
# Other flags: --symlink (default), --copy, --skip-extension, --force
```

### 2. Configure Notifications (Optional)
Copy `hooks/notify.example.json` to `~/.gemini/config/notify.json` and customize `macos` / `feishu` settings (or adjust toggles directly from the extension's toolbar Settings popover). Never commit your personal `~/.gemini/config/notify.json`.

### 3. Configure the Context Guard

Register `hooks/context_guard.py` as an Antigravity `PreToolUse` command using its absolute checkout path. It accepts the hook's JSON on stdin and emits one JSON decision on stdout. The guard defaults to PDF text extraction, rejects hand-written while/sleep polling, and limits bare SSH probes to three calls per 900 seconds per top-level conversation. Subagent SSH calls are exempt.

Optional machine-local configuration lives at `~/.gemini/config/context_guard.json` (override with `AGY_CONTEXT_GUARD_CONFIG`). An example configuration follows.

```json
{
  "command_denies": [
    {
      "pattern": "\\bexample-inspect\\b",
      "exclude_pattern": "--summary",
      "reason": "Use the aggregate status summary."
    }
  ],
  "ssh_guard": {
    "enabled": true,
    "max_calls": 3,
    "window_seconds": 900,
    "state_file": "/tmp/agy_context_guard_state.json",
    "status_hint": "Use an aggregate status script or a separate Ops Sub-Cmd."
  }
}
```

Append `# guard:allow` to a command for a one-off bypass, or set `AGY_CONTEXT_GUARD_BYPASS=1` in the hook environment. Explicit PDF `ContentLayers` always take precedence. Keep machine-local configuration outside the repository.

Run the offline Python regression suite from the repository root.

```bash
python3 -m unittest discover -s tests
```

### 4. Convene a Blind Review Committee

Use `/ccs-panel std -- <review topic>` in Antigravity or inspect the roster offline.

```bash
python3 skills/ccs-panel/scripts/panel_runner.py plan --project . --preset std --topic "Review the proposed changes" --dry-run
```

See [the committee skill](skills/ccs-panel/SKILL.md) for neutral briefs, simultaneous Agy/Codex dispatch, retries, and synthesis. Run artifacts live outside the project Git tree by default, with separate input and output directories. The runner uses Python standard library modules and leaves the Workflow Map untouched.

### 5. Develop & Test the Extension
```bash
cd extension
npm install
npm run compile
npm test
```

See [extension/README.md](extension/README.md) for detailed extension usage, `.agy-codex/graph.jsonl` ledger format, and packaging instructions.

## License

MIT — see [LICENSE](LICENSE).
