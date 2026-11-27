# agenta-graph

**agenta-graph** is a multi-agent collaboration toolkit and VS Code visualization extension for orchestrating **Antigravity (Agy / Gemini)** and **OpenAI Codex** workflows together.

It combines:
- A zero-native-dependency **VS Code extension** (`extension/`) providing a Git-graph style **Workflow Map** (with native Codex + Agy/Gemini nodes), **Session Graph**, **Commander** lineage tree, **Project Todos**, and live completion notifications.
- Five **Antigravity Skills** (`skills/`) for reading, auditing, driving, and mapping both Codex Desktop sessions and Agy (Gemini) sessions.
- A lightweight **Codex Skill** (`codex-skills/audit-agy/`) so Codex can directly read and audit Agy sessions on demand.
- An optional **notification hook** (`hooks/`) for macOS native alerts and Feishu webhooks.

## Repository Structure

```text
agenta-graph/
├── extension/                  # VS Code extension source (agy-codex-graph)
│   ├── src/                    # TypeScript extension host, loader, workflow, todo, notify
│   ├── media/                  # Webview UI (HTML/CSS/JS)
│   ├── scripts/                # Local Codex SQLite/rollout reader & build helpers
│   └── test/                   # Automated unit & live-workspace tests
├── skills/                     # Antigravity (Agy) skills -> ~/.gemini/config/skills/
│   ├── read-codex-session/     # Locate, summarize, slice, and incrementally read Codex rollouts
│   ├── audit-codex/            # Critical supervisor & prompt-steering framework for Codex runs
│   ├── drive-codex/            # Drive Codex Desktop sessions, reply to questions, and dispatch reviews
│   ├── drive-agy/              # Launch/resume/summarize Agy (Gemini) sessions & register subagents
│   └── workflow-graph/         # Maintain `.agy-codex/workflow.json`, `todo.json`, and Commanders
├── codex-skills/               # OpenAI Codex skills -> ~/.codex/skills/
│   └── audit-agy/              # Plain-language independent auditor for Agy (Gemini) sessions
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
