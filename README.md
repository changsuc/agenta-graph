# agenta-graph

**agenta-graph** is a multi-agent collaboration toolkit and VS Code visualization extension for orchestrating **Antigravity (Agy)** and **OpenAI Codex** workflows.

It combines:
- A zero-native-dependency **VS Code extension** (`extension/`) providing a Git-graph style **Workflow Map**, **Session Graph**, **Commander** lineage tree, **Project Todos**, and live completion notifications.
- Four **Antigravity Skills** (`skills/`) for reading, auditing, driving, and mapping Codex Desktop sessions.
- An optional **notification hook** (`hooks/`) for macOS native alerts and Feishu webhooks.

## Repository Structure

```text
agenta-graph/
├── extension/                  # VS Code extension source (agy-codex-graph)
│   ├── src/                    # TypeScript extension host, loader, workflow, todo, notify
│   ├── media/                  # Webview UI (HTML/CSS/JS)
│   ├── scripts/                # Local Codex SQLite/rollout reader & build helpers
│   └── test/                   # Automated unit & live-workspace tests
├── skills/
│   ├── read-codex-session/     # Locate, summarize, slice, and incrementally read Codex rollouts
│   ├── audit-codex/            # Critical supervisor & prompt-steering framework for Codex runs
│   ├── drive-codex/            # Drive Codex Desktop sessions via `codex queue --resume` & Launcher
│   └── workflow-graph/         # Maintain `.agy-codex/workflow.json`, `todo.json`, and Commanders
├── hooks/
│   ├── notify_user.py          # Antigravity & VS Code notification hook (macOS + Feishu)
│   └── notify.example.json     # Sanitized configuration template (copy to ~/.gemini/config/notify.json)
├── scripts/
│   └── install.sh              # Install skills/hooks and build/install the VS Code extension
├── LICENSE
└── README.md
```

## Quick Start

### 1. Install Skills, Hook, and VS Code Extension
```bash
chmod +x scripts/install.sh
./scripts/install.sh            # Symlinks skills/hooks into ~/.gemini/config and installs VSIX
# or: ./scripts/install.sh --copy
```

### 2. Configure Notifications (Optional)
Copy `hooks/notify.example.json` to `~/.gemini/config/notify.json` and customize `macos` / `feishu` settings. Never commit your personal `~/.gemini/config/notify.json`.

### 3. Develop & Test the Extension
```bash
cd extension
npm install
npm run compile
npm test
```

See [extension/README.md](extension/README.md) for detailed extension usage, `.agy-codex/graph.jsonl` ledger format, and packaging instructions.

## License

MIT — see [LICENSE](LICENSE).
