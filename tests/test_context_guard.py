"""Offline tests of the standalone Antigravity protojson hook."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


HOOK = Path(__file__).resolve().parents[1] / "hooks" / "context_guard.py"


class ContextGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "guard.json"
        self.state = self.root / "state.json"
        self.env = dict(os.environ, AGY_CONTEXT_GUARD_CONFIG=str(self.config))
        self.env.pop("AGY_CONTEXT_GUARD_BYPASS", None)
        self.transcript = self.root / "brain" / "main" / "logs" / "transcript.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
        self.configure()

    def configure(self, command_denies=None, **ssh):
        self.config.write_text(json.dumps({
            "command_denies": command_denies or [],
            "ssh_guard": {"state_file": str(self.state), **ssh},
        }), encoding="utf-8")

    def invoke(self, raw, env=None):
        result = subprocess.run(
            [sys.executable, str(HOOK)], input=raw, text=True,
            capture_output=True, env=env or self.env, timeout=2,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        return json.loads(result.stdout)

    def call(self, name, args, cid="main", transcript=None, env=None):
        return self.invoke(json.dumps({
            "conversationId": cid,
            "transcriptPath": str(transcript or self.transcript),
            "toolCall": {"id": "tool-1", "name": name, "args": args},
        }), env)

    def command(self, command, **kwargs):
        return self.call("run_command", {"CommandLine": command}, **kwargs)

    def assert_denied(self, response, reason):
        self.assertEqual(response["decision"], "deny")
        self.assertIn(reason, response["reason"])
        self.assertEqual(set(response), {"decision", "reason"})

    def test_pdf_overwrite_preserves_all_arguments(self):
        args = {"Path": "/example/Report.PDF", "DocumentOptions": {
            "StartPage": 2, "EndPage": 8, "MediaResolution": "high",
        }, "OtherOption": True}
        self.assertEqual(self.call("read_file", args), {"decision": "allow", "overwrite": {
            **args, "DocumentOptions": {**args["DocumentOptions"], "ContentLayers": ["page_text"]},
        }})
        self.config.unlink()  # No machine-local configuration is required.
        self.assertEqual(self.call("read_file", {"Path": "report.pdf"}), {
            "decision": "allow", "overwrite": {"Path": "report.pdf", "DocumentOptions": {"ContentLayers": ["page_text"]}},
        })
        self.assertEqual(self.call("read_file", {"Path": "report.pdf", "DocumentOptions": None}), {
            "decision": "allow", "overwrite": {"Path": "report.pdf", "DocumentOptions": {"ContentLayers": ["page_text"]}},
        })

    def test_explicit_content_layers_and_unrelated_tools_pass_through(self):
        for layers in (["page_image"], []):
            with self.subTest(layers=layers):
                self.assertEqual(self.call("read_file", {"Path": "a.pdf", "DocumentOptions": {"ContentLayers": layers}}), {})
        # Multi-page dual layers downgrade to page_text; single-page dual layers pass through.
        dual_multi = self.call("read_file", {"Path": "a.pdf", "DocumentOptions": {"StartPage": 1, "EndPage": 4, "ContentLayers": ["page_text", "page_image"]}})
        self.assertEqual(dual_multi["overwrite"]["DocumentOptions"]["ContentLayers"], ["page_text"])
        self.assertEqual(self.call("read_file", {"Path": "a.pdf", "DocumentOptions": {"StartPage": 3, "EndPage": 3, "ContentLayers": ["page_text", "page_image"]}}), {})
        self.assertEqual(self.call("read_file", {"Path": "a.pdf.txt"}), {})
        self.assertEqual(self.call("other_tool", {"Path": "a.pdf"}), {})
        self.assertEqual(self.call("read_file", {"Path": "a.pdf"}, env=dict(self.env, AGY_CONTEXT_GUARD_BYPASS="1"))["decision"], "allow")

    def test_ssh_control_commands_and_root_conversation_id_are_exempt(self):
        self.configure(max_calls=0)
        for cmd in (
            "ssh example-host 'sbatch run.sh'",
            "ssh example-host scancel 12345",
            "ssh example-host 'nohup python3 job.py > out.log 2>&1 &'",
        ):
            self.assertEqual(self.command(cmd), {})
        sub_resp = self.invoke(json.dumps({
            "conversationId": "child-1",
            "rootConversationId": "root-1",
            "toolCall": {"id": "sub-ssh", "name": "run_command", "args": {"CommandLine": "ssh example-host squeue"}},
        }))
        self.assertEqual(sub_resp, {})
        root_resp = self.invoke(json.dumps({
            "conversationId": "root-1",
            "rootConversationId": "root-1",
            "toolCall": {"id": "root-ssh", "name": "run_command", "args": {"CommandLine": "ssh example-host squeue"}},
        }))
        self.assert_denied(root_resp, "Main-Cmd")

    def test_polling_loops_are_denied(self):
        for command in (
            "while true; do check_status; sleep 5; done",
            "while check_status\ndo\n sleep 1\ndone",
            "while sleep 1; do check_status; done",
            "while true; do for x in a b; do check_status; done; sleep 1; done",
            "ssh example-host 'while true; do check_status; sleep 10; done'",
            "bash -c 'while true; do sleep 10; done'",
            "python3 -c 'while True: time.sleep(10)'",
        ):
            with self.subTest(command=command):
                self.assert_denied(self.command(command), "watch_job.py")
        for command in (
            "sleep 1", "while true; do check_status; done", "printf '%s' 'while true; do sleep 1; done'",
            "python3 /example/watch_job.py --pid 42",
            "while true; do python3 /example/watch_job.py --pid 42; sleep 1; done",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.command(command), {})
        self.assertFalse(self.state.exists())

    def test_custom_denies_and_exclusions(self):
        self.configure(command_denies=[
            {"pattern": r"\bexample-inspect\b", "exclude_pattern": r"--summary\b", "reason": "Use a summary."},
            {"pattern": r"\bexample-expensive\b", "reason": "Use the cached result."},
        ])
        self.assert_denied(self.command("example-inspect --all"), "Use a summary.")
        self.assertEqual(self.command("example-inspect --summary"), {})
        self.assert_denied(self.command("example-expensive"), "Use the cached result.")
        self.assertEqual(self.command("example-other"), {})

    def test_default_config_location_and_missing_configuration(self):
        home = self.root / "home"
        config = home / ".gemini" / "config" / "context_guard.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"command_denies": [{"pattern": "blocked", "reason": "Local rule."}]}))
        env = dict(self.env, HOME=str(home))
        env.pop("AGY_CONTEXT_GUARD_CONFIG")
        self.assert_denied(self.command("blocked", env=env), "Local rule.")
        config.unlink()
        self.assertEqual(self.command("blocked", env=env), {})
        self.assert_denied(self.command("while true; do sleep 1; done", env=env), "watch_job.py")

    def test_ssh_window_per_conversation_and_expiry(self):
        for _ in range(3):
            self.assertEqual(self.command("ssh example-host uptime"), {})
        response = self.command("ssh example-host uptime")
        self.assert_denied(response, "Main-Cmd")
        for hint in ("cluster_status.py", "Ops Sub-Cmd", "# guard:allow"):
            self.assertIn(hint, response["reason"])
        self.assertEqual(self.command("ssh example-host uptime", cid="other"), {})
        state = json.loads(self.state.read_text())
        self.assertEqual(len(state["main"]), 3)
        self.assertEqual(len(state["other"]), 1)
        state["main"] = [time.time() - 901] * 3
        state["expired"] = [time.time() - 901]
        self.state.write_text(json.dumps(state))
        self.assertEqual(self.command("ssh example-host uptime"), {})
        state = json.loads(self.state.read_text())
        self.assertEqual(len(state["main"]), 1)
        self.assertNotIn("expired", state)
        self.assertIn("other", state)

    def test_configurable_limit_disabled_mode_and_hint(self):
        self.configure(max_calls=1, window_seconds=60, status_hint="Use example-status or Ops Sub-Cmd.")
        self.assertEqual(self.command("/usr/bin/ssh example-host uptime"), {})
        self.assert_denied(self.command("cd /example && timeout -k 5 10 ssh example-host uptime"), "Use example-status")
        self.configure(enabled=False)
        self.assertEqual(self.command("ssh example-host uptime"), {})
        self.assertEqual(len(json.loads(self.state.read_text())["main"]), 1)

    def test_managed_commands_and_ssh_arguments_are_not_bare_ssh(self):
        for command in (
            "python3 drive_codex.py send thread -m 'ssh example-host uptime'",
            "python3 watch_job.py --host example-host --pid 42",
            "python3 cluster_status.py --host example-host",
            "rsync -e ssh source example-host:destination",
            "scp source example-host:destination",
            "git -c core.sshCommand='ssh -o BatchMode=yes' fetch",
            "echo 'ssh example-host uptime'",
        ):
            with self.subTest(command=command):
                for _ in range(4):
                    self.assertEqual(self.command(command), {})
        self.assertFalse(self.state.exists())

    def test_subagent_transcript_first_line_exempts_only_ssh(self):
        self.transcript.write_text('{"type":"SYSTEM_MESSAGE"}\n{"type":"USER_INPUT"}\n')
        for _ in range(5):
            self.assertEqual(self.command("ssh example-host uptime"), {})
        self.assertFalse(self.state.exists())
        self.assert_denied(self.command("while true; do sleep 1; done"), "watch_job.py")

    def test_subagent_metadata_in_ancestor_database(self):
        database = self.root / "conversation_summaries.db"
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, non_top_level INTEGER, nesting_depth INTEGER, parent_conversation_id TEXT)")
            connection.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)", [
                ("main", 0, 0, ""), ("flag", 1, 0, None), ("depth", 0, 2, ""), ("parent", 0, 0, "main"),
            ])
        original = database.read_bytes()
        self.configure(max_calls=0)
        for cid in ("flag", "depth", "parent"):
            with self.subTest(cid=cid):
                self.assertEqual(self.command("ssh example-host uptime", cid=cid), {})
        self.assertFalse(self.state.exists())
        self.assert_denied(self.command("ssh example-host uptime"), "Main-Cmd")
        self.assert_denied(self.command("ssh example-host uptime", cid="unknown"), "Main-Cmd")
        self.assertEqual(database.read_bytes(), original)

    def test_metadata_with_older_schema_and_missing_transcript(self):
        database = self.transcript.parent / "conversation_summaries.db"
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, nesting_depth INTEGER)")
            connection.execute("INSERT INTO conversation_summaries VALUES ('child', 1)")
        self.transcript.unlink()
        self.configure(max_calls=0)
        self.assertEqual(self.command("ssh example-host uptime", cid="child"), {})
        self.assert_denied(self.command("ssh example-host uptime"), "Main-Cmd")

    def test_command_and_environment_escape_hatches(self):
        self.configure(max_calls=0, command_denies=[{"pattern": "blocked", "reason": "Blocked."}])
        for command in ("ssh example-host uptime", "while true; do sleep 5; done", "blocked"):
            with self.subTest(command=command):
                self.assertEqual(self.command(command + " # guard:allow"), {})
                self.assertEqual(self.command(command, env=dict(self.env, AGY_CONTEXT_GUARD_BYPASS="1")), {})
                self.assertEqual(self.command(command)["decision"], "deny")
        self.assertEqual(len(json.loads(self.state.read_text()).get("main", [])), 0)

    def test_invalid_inputs_and_local_failures_fail_open(self):
        for raw in ("", "{", "null", "[]", "{}", '{"toolCall": null}', '{"toolCall":{"name":"read_file","args":{"Path":42}}}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.invoke(raw), {})
        self.config.write_text("not JSON")
        self.assertEqual(self.command("ssh example-host uptime"), {})
        self.configure(command_denies=[{"pattern": "[", "reason": "bad regex"}])
        self.assertEqual(self.command("example command"), {})
        self.configure(max_calls=1)
        self.state.write_text("not JSON")
        self.assertEqual(self.command("ssh example-host uptime"), {})
        self.assert_denied(self.command("ssh example-host uptime"), "Main-Cmd")
        self.state.unlink()
        self.transcript.write_text("not JSON")
        self.assertEqual(self.command("ssh example-host uptime"), {})
        self.assertFalse(self.state.exists())

    def test_pathological_regex_fails_open_with_a_deadline(self):
        self.configure(command_denies=[{"pattern": "(a+)+$", "reason": "bad regex"}])
        self.assertEqual(self.command("a" * 100 + "!"), {})


if __name__ == "__main__":
    unittest.main()
