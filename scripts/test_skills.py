#!/usr/bin/env python3
"""Offline regression tests for the commander, dispatch and watchdog CLIs."""

import contextlib
from datetime import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True

SKILLS = Path(__file__).resolve().parents[1] / "skills"
WORKFLOW = SKILLS / "workflow-graph/scripts/workflow_graph.py"
CODEX = SKILLS / "drive-codex/scripts/drive_codex.py"
AGY = SKILLS / "drive-agy/scripts/drive_agy.py"
WATCH = SKILLS / "drive-codex/scripts/watch_job.py"
READ = SKILLS / "read-codex-session/scripts/read_session.py"
TID = "11111111-1111-4111-8111-111111111111"
LAUNCHER = "22222222-2222-4222-8222-222222222222"


def load_module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OfflineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / ".codex"),
                        AGY_HOME=str(self.home / ".gemini" / "antigravity-cli"),
                        PATH=os.pathsep.join((str(self.bin), str(Path(sys.executable).parent), os.defpath)),
                        PYTHONDONTWRITEBYTECODE="1")
        for key in ("ANTIGRAVITY_CONVERSATION_ID", "CODEX_BIN", "AGY_BIN"):
            self.env.pop(key, None)
        # Every subprocess must find a stub before any real SSH executable.
        self.stub("ssh", "import sys\nsys.exit('Unexpected SSH probe')")
        self.stub("scontrol", "import sys\nsys.exit('No mock Slurm log')")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body).lstrip(), encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_cli(self, script, *args, expected=0, env=None, timeout=10):
        result = subprocess.run([sys.executable, str(script), *map(str, args)], cwd=self.project,
                                env=env or self.env, capture_output=True, text=True, timeout=timeout)
        self.assertEqual(result.returncode, expected, f"{result.args}\n{result.stdout}\n{result.stderr}")
        return result.stdout

    def invoke(self, module, *args, env=None):
        output = io.StringIO()
        with mock.patch.dict(os.environ, env or self.env, clear=True), \
                mock.patch.object(sys, "argv", [module.__file__, *map(str, args)]), \
                contextlib.redirect_stdout(output):
            module.main()
        return output.getvalue()

    def graph(self, *args, env=None):
        return self.run_cli(WORKFLOW, *args, "--project", self.project, env=env)

    def workflow(self):
        return json.loads((self.project / ".agy-codex/workflow.json").read_text())

    def register_main(self):
        self.graph("commander", "register", "--id", "main", "--title", "Main", "--conversation-id", "main-conv")

    def node(self, node_id, *args):
        self.graph("add-node", "--id", node_id, "--title", node_id, *args)

    def owners(self):
        return {n: c["id"] for c in self.workflow().get("commanders", []) if c["status"] == "active"
                for n in c["manages"]}

    def load(self, script):
        with mock.patch.dict(os.environ, self.env, clear=True):
            return load_module(script)


class WatchJobTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.stub("squeue", '''
            import sys
            assert sys.argv[1:] == ["-h", "-j", "123", "-o", "%i|%T|%R|%S"]
        ''')

    def watch(self, *args, code):
        out = self.run_cli(WATCH, "--poll", "0.02", *args, expected=code)
        status = ("completed", "failed", "timeout", "stalled", "ssh_error")[code]
        self.assertEqual(out.splitlines()[-1], f"STATUS: {status}")
        return out

    def accounting(self, rows):
        self.stub("sacct", f'''
            import sys
            assert sys.argv[1:] == ["-n", "-P", "-j", "123", "--format=JobIDRaw,State,ExitCode"]
            print({rows!r})
        ''')

    def live_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=self.env)
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        return proc

    def assert_summary(self, output, status, lines=5):
        self.assertEqual(len(output.splitlines()), lines, output)
        self.assertIn("ELAPSED:", output)
        self.assertIn("LAST_PROGRESS:", output)
        self.assertIn("DETAIL:", output)
        self.assertTrue(output.endswith(f"STATUS: {status}\n"))

    def test_silent_verbose_and_timestamped_log(self):
        self.stub("squeue", """
            from pathlib import Path
            marker = Path("poll-count")
            count = int(marker.read_text()) + 1 if marker.exists() else 1
            marker.write_text(str(count))
            if count < 4:
                print("123|RUNNING|node")
        """)
        self.accounting("123|COMPLETED|0:0")
        log = self.project / "watch log.txt"
        log.write_text("previous entry\n")
        for flags in ((), ("--verbose",), ("--log-file", log), ("--verbose", "--log-file", log)):
            with self.subTest(flags=flags):
                (self.project / "poll-count").unlink(missing_ok=True)
                old_log = log.read_text()
                out = self.watch("--slurm", "123", "--progress-cmd", "cat poll-count", *flags, code=0)
                self.assertEqual((self.project / "poll-count").read_text(), "4")
                self.assertIn("LAST_PROGRESS: 3", out)
                if "--verbose" in flags:
                    self.assertEqual(out.count("SLURM_QUEUE:"), 3)
                    self.assertEqual(sum(line.startswith("PROGRESS:") for line in out.splitlines()), 3)
                else:
                    self.assert_summary(out, "completed")
                    self.assertNotIn("SLURM_QUEUE:", out)
                    self.assertFalse(any(line.startswith("PROGRESS:") for line in out.splitlines()))
                new_log = log.read_text()
                if "--log-file" in flags:
                    self.assertTrue(new_log.startswith(old_log))
                    heartbeats = new_log[len(old_log):].splitlines()
                    messages = []
                    for line in heartbeats:
                        timestamp, _, message = line.partition(" ")
                        self.assertIsNotNone(datetime.fromisoformat(timestamp).tzinfo)
                        messages.append(message)
                    unavailable = [message for message in messages if message.startswith("LOG_UNAVAILABLE:")]
                    self.assertEqual(len(unavailable), 2)
                    lifecycle = [message for message in messages if not message.startswith("LOG_UNAVAILABLE:")]
                    self.assertEqual(len(lifecycle), 7)
                    self.assertTrue(all(message.startswith(("SLURM_QUEUE:", "SLURM_STATES:", "PROGRESS:"))
                                        for message in lifecycle))
                else:
                    self.assertEqual(new_log, old_log)

    def test_batch_waits_for_all_slurm_jobs_and_pids(self):
        self.stub("ssh", """
            import os, shlex, sys
            from pathlib import Path
            command = shlex.split(sys.argv[-1])
            if command[:3] == ["LC_ALL=C", "kill", "-0"]:
                pid = command[-1]
                marker = Path(f"pid-{pid}")
                n = int(marker.read_text()) + 1 if marker.exists() else 1
                marker.write_text(str(n))
                sys.exit(0 if n < int(pid) - 1230 else 1)
            os.execvp("sh", ["sh", "-c", sys.argv[-1]])
        """)
        self.stub("squeue", """
            import sys
            from pathlib import Path
            job = sys.argv[3]
            marker = Path(f"job-{job}")
            n = int(marker.read_text()) + 1 if marker.exists() else 1
            marker.write_text(str(n))
            if n < int(job) - 1000:
                print(f"{job}|RUNNING|node")
        """)
        self.stub("sacct", """
            import sys
            print(f"{sys.argv[4]}|COMPLETED|0:0")
        """)
        out = self.watch("--host", "mock-host", "--slurm", "1001,1002", "--slurm", "1003,1001",
                         "--pid", "1231,1232", "--pid", "1234", code=0)
        self.assert_summary(out, "completed", lines=6)
        self.assertIn("SLURM_STATES: COMPLETED=3", out)
        self.assertIn("1001=completed, 1002=completed, 1003=completed", out)
        self.assertIn("PID_STATES: exited=3", out)
        self.assertIn("1231=exited, 1232=exited, 1234=exited", out)
        for target, count in (("job-1001", 1), ("job-1002", 2), ("job-1003", 3),
                              ("pid-1231", 1), ("pid-1232", 2), ("pid-1234", 4)):
            self.assertEqual((self.project / target).read_text(), str(count))

    def test_batch_fails_immediately_on_one_slurm_failure(self):
        self.stub("squeue", """
            import sys
            from pathlib import Path
            job = sys.argv[3]
            with Path("probes").open("a") as log:
                log.write(job + "\\n")
            if job == "1001":
                print("1001|RUNNING|node")
            elif job != "1002":
                sys.exit("Should not probe later jobs after a failure")
        """)
        self.stub("sacct", 'print("1002|COMPLETED|7:0")')
        out = self.watch("--slurm", "1001", "--slurm", "1002,1003", "--pid", 1234, code=1)
        self.assert_summary(out, "failed", lines=6)
        self.assertIn("SLURM_FAILURE: job=1002 state=COMPLETED exit=7:0", out)
        self.assertIn("1001=running, 1002=failed, 1003=unknown", out)
        self.assertEqual((self.project / "probes").read_text().splitlines(), ["1001", "1002"])

    def test_batch_stall_names_running_targets(self):
        self.stub("squeue", """
            import sys
            job = sys.argv[3]
            state = "PENDING" if job == "1001" else "RUNNING"
            print(f"{job}|{state}|node")
        """)
        out = self.watch("--slurm", "1001,1002", "--progress-cmd", "echo 7", "--stall-checks", 1, code=3)
        self.assert_summary(out, "stalled")
        self.assertIn("1001=queued, 1002=running", out)
        self.assertIn("Unchanged progress for Slurm job 1002", out)
        self.assertIn("LAST_PROGRESS: 7", out)

    def test_batch_stall_counter_does_not_carry_over_to_new_running_job(self):
        self.stub("squeue", """
            import sys
            from pathlib import Path
            job = sys.argv[3]
            marker = Path(f"job-{job}")
            n = int(marker.read_text()) + 1 if marker.exists() else 1
            marker.write_text(str(n))
            if job == "1001" and n == 1:
                print("1001|RUNNING|node")
            elif job == "1002" and n < 3:
                print(f"1002|{'PENDING' if n == 1 else 'RUNNING'}|node")
        """)
        self.stub("sacct", 'import sys; print(f"{sys.argv[4]}|COMPLETED|0:0")')
        out = self.watch("--slurm", "1001,1002", "--progress-cmd", "echo 7", "--stall-checks", 1, code=0)
        self.assert_summary(out, "completed")
        self.assertIn("1001=completed, 1002=completed", out)

    def test_batch_ssh_failure_reports_target_and_stays_silent(self):
        self.stub("ssh", """
            import sys
            from pathlib import Path
            if "1001" in sys.argv[-1]:
                print("1001|RUNNING|node")
            else:
                marker = Path("attempts")
                n = int(marker.read_text()) + 1 if marker.exists() else 1
                marker.write_text(str(n))
                sys.exit(255)
        """)
        out = self.watch("--host", "mock-host", "--slurm", "1001,1002", "--ssh-fail-limit", 2, code=4)
        self.assert_summary(out, "ssh_error")
        self.assertIn("SSH communication failed (Slurm job 1002)", out)
        self.assertEqual((self.project / "attempts").read_text(), "2")
        self.assertNotIn("SSH_FAILURE:", out)

    def test_completed_slurm_array_ignores_job_steps(self):
        self.accounting("123_1|COMPLETED|0:0\n124|COMPLETED|0:0\n124.batch|FAILED|1:0")
        out = self.watch("--slurm", "123", code=0)
        self.assertIn("SLURM_STATES: COMPLETED=2", out)

    def test_successful_remote_slurm_probes(self):
        self.stub("ssh", '''
            import os, sys
            assert sys.argv[-2] == "mock-host"
            os.execvp("sh", ["sh", "-c", sys.argv[-1]])
        ''')
        self.accounting("123|COMPLETED|0:0")
        self.watch("--host", "mock-host", "--slurm", "123", code=0)

    def test_completed_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"], env=self.env)
        proc.wait(timeout=5)
        self.watch("--pid", proc.pid, code=0)

    def test_slurm_failures_and_nonzero_exit_codes(self):
        for state, exit_code in [(s, "0:0") for s in ("FAILED", "TIMEOUT", "OUT_OF_MEMORY", "CANCELLED by 42", "NODE_FAIL")] + [("COMPLETED", "2:0"), ("COMPLETED", "0:9")]:
            with self.subTest(state=state, exit_code=exit_code):
                self.accounting(f"123_1|COMPLETED|0:0\n123_2|{state}|{exit_code}")
                out = self.watch("--slurm", "123", code=1)
                self.assertIn("SLURM_FAILURE: job=123_2", out)

    def test_accounting_delay_and_purged_queue_entry(self):
        self.stub("squeue", '''
            import sys
            sys.exit("slurm_load_jobs error: Invalid job id specified")
        ''')
        self.stub("sacct", '''
            from pathlib import Path
            marker = Path("accounting-seen")
            if marker.exists():
                print("123|COMPLETED|0:0")
            marker.touch()
        ''')
        out = self.watch("--verbose", "--slurm", "123", "--timeout", 0, code=0)
        self.assertIn("awaiting allocation records", out)

    def test_squeue_failure_state_is_reported(self):
        self.stub("squeue", 'print("123_1|FAILED+ by 42|NonZeroExitCode")')
        out = self.watch("--slurm", "123", code=1)
        self.assertIn("state=FAILED", out)

    def test_queued_slurm_skips_progress_and_stall(self):
        self.stub("squeue", '''
            from pathlib import Path
            marker = Path("queue-count")
            count = int(marker.read_text()) if marker.exists() else 0
            marker.write_text(str(count + 1))
            states = ["PENDING", "PENDING", "PENDING", "PENDING", "CONFIGURING", "SUSPENDED"]
            if count < len(states):
                print(f"123|{states[count]}|Resources")
        ''')
        self.accounting("123|COMPLETED|0:0")
        out = self.watch("--verbose", "--slurm", "123", "--progress-file", self.project / "progress.log",
                         "--progress-cmd", "echo 0", "--stall-checks", 3, "--timeout", 5, code=0)
        self.assertEqual(out.count("SLURM_QUEUE:"), 6)
        self.assertFalse(any(line.startswith("PROGRESS:") for line in out.splitlines()))

    def test_queued_slurm_resets_stall_count_before_resuming(self):
        self.stub("squeue", '''
            from pathlib import Path
            marker = Path("queue-count")
            count = int(marker.read_text()) if marker.exists() else 0
            marker.write_text(str(count + 1))
            states = ["RUNNING+", "RUNNING", "SUSPENDED+", "COMPLETING", "STAGE_OUT"]
            if count < len(states):
                print(f"123|{states[count]}|node")
        ''')
        self.accounting("123|COMPLETED|0:0")
        out = self.watch("--verbose", "--slurm", "123", "--progress-cmd", "echo 7",
                         "--stall-checks", 2, "--timeout", 5, code=0)
        self.assertEqual([line for line in out.splitlines() if line.startswith("PROGRESS:")], [
            "PROGRESS: 7 | unchanged=0/2", "PROGRESS: 7 | unchanged=1/2",
            "PROGRESS: 7 | unchanged=0/2", "PROGRESS: 7 | unchanged=1/2",
        ])

    def test_slurm_array_with_active_task_checks_progress(self):
        self.stub("squeue", 'print("123_1|PENDING|Resources\\n123_2|RUNNING+ by 42|node")')
        self.accounting("123_1|PENDING|0:0\n123_2|RUNNING|0:0")
        out = self.watch("--verbose", "--slurm", "123", "--progress-cmd", "echo 7", "--stall-checks", 1, code=3)
        self.assertIn("PROGRESS: 7 | unchanged=1/1", out)

    def test_array_failure_is_detected_while_sibling_is_running(self):
        self.stub("squeue", 'print("123_2|RUNNING|node")')
        self.accounting("123_1|FAILED|1:0\n123_2|RUNNING|0:0")
        out = self.watch("--slurm", "123", "--timeout", 5, code=1)
        self.assert_summary(out, "failed")
        self.assertIn("SLURM_FAILURE: job=123_1 state=FAILED exit=1:0", out)

    def test_timeout_does_not_kill_live_process(self):
        proc = self.live_pid()
        out = self.watch("--pid", proc.pid, "--timeout", "0.10", code=2)
        self.assertIn("job left untouched", out)
        self.assertIsNone(proc.poll())

    def test_stalled_progress_command_does_not_kill_live_process(self):
        proc = self.live_pid()
        out = self.watch("--verbose", "--pid", proc.pid, "--progress-cmd", "echo 7", "--stall-checks", 3, code=3)
        self.assertIn("unchanged=3/3", out)
        self.assertEqual(sum(line.startswith("PROGRESS:") for line in out.splitlines()), 4)
        self.assertIsNone(proc.poll())

    def test_progress_file_and_disabled_stall(self):
        proc = self.live_pid()
        file = self.project / "progress with spaces.csv"
        file.write_text("abc")
        out = self.watch("--verbose", "--pid", proc.pid, "--progress-file", file, "--stall-checks", 0,
                         "--timeout", "0.12", code=2)
        self.assertIn("PROGRESS: 3", out)
        self.assertIsNone(proc.poll())

    def test_combined_progress_sources(self):
        proc = self.live_pid()
        file = self.project / "progress.log"
        file.write_text("abc")
        out = self.watch("--verbose", "--pid", proc.pid, "--progress-file", file, "--progress-cmd", "echo 7",
                         "--stall-checks", 1, code=3)
        self.assertIn("PROGRESS: 7 | 3 | unchanged=1/1", out)
        self.assertIsNone(proc.poll())

    def test_advancing_slurm_progress_is_not_stalled(self):
        self.stub("squeue", '''
            from pathlib import Path
            marker = Path("progress")
            if not marker.exists() or int(marker.read_text()) < 2:
                print("123|RUNNING|node")
        ''')
        self.accounting("123|COMPLETED|0:0")
        self.stub("advance", '''
            from pathlib import Path
            marker = Path("progress")
            value = int(marker.read_text()) + 1 if marker.exists() else 1
            marker.write_text(str(value))
            print(value)
        ''')
        out = self.watch("--verbose", "--slurm", "123", "--progress-cmd", "advance", "--stall-checks", 1,
                         "--timeout", 5, code=0)
        self.assertIn("SLURM_QUEUE: 123|RUNNING|node", out)
        self.assertIn("PROGRESS: 2 | unchanged=0/1", out)

    def test_ssh_error_after_three_consecutive_failures(self):
        self.stub("ssh", '''
            import sys
            from pathlib import Path
            assert sys.argv[1:-2] == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2", "--"]
            assert sys.argv[-2] == "mock-host"
            with Path("ssh-attempts").open("a") as log:
                log.write("attempt\\n")
            print("connection reset", file=sys.stderr)
            sys.exit(255)
        ''')
        out = self.watch("--verbose", "--host", "mock-host", "--slurm", 123, code=4)
        self.assertEqual(out.count("SSH_FAILURE:"), 3)
        self.assertIn("job state is unknown", out)
        self.assertEqual((self.project / "ssh-attempts").read_text().count("attempt"), 3)

    def test_ssh_failure_counter_resets_on_success(self):
        self.stub("ssh", '''
            import sys
            from pathlib import Path
            marker = Path("ssh-count")
            count = int(marker.read_text()) + 1 if marker.exists() else 1
            marker.write_text(str(count))
            sys.exit(0 if count == 3 else 255)
        ''')
        self.watch("--host", "mock-host", "--pid", 123, code=4)
        self.assertEqual((self.project / "ssh-count").read_text(), "6")

    def test_hard_ssh_probe_timeout(self):
        self.stub("ssh", "import time\ntime.sleep(10)")
        out = self.watch("--host", "mock-host", "--pid", 123, "--ssh-timeout", "0.05", "--ssh-fail-limit", 1, code=4)
        self.assertIn("timed out", out)

    def test_total_deadline_bounds_slow_probe(self):
        self.stub("ssh", "import time\ntime.sleep(10)")
        out = self.watch("--host", "mock-host", "--pid", 123, "--timeout", "0.1", "--ssh-timeout", 20, code=2)
        self.assertIn("deadline reached during a probe", out)

    def test_scheduler_command_error_is_visible(self):
        self.stub("squeue", 'import sys\nsys.exit("scheduler unavailable")')
        out = self.watch("--slurm", "123", code=1)
        self.assertIn("scheduler unavailable", out)


class ReadSessionTests(OfflineTest):
    def rollout(self, *events):
        path = self.project / "rollout.jsonl"
        path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return path

    def test_tail_preservation_and_unlimited_read(self):
        tail = "tail-marker:" + "T" * 1250 + "\nPID: 12345\nCheckpoint: /cluster/runs/next.chk\nConclusion: verified"
        reply = "head-marker: " + "H" * 18000 + tail
        path = self.rollout({"role": "assistant", "content": reply})
        out = self.run_cli(READ, "read", path, "-m", 2200)
        self.assertIn("head-marker:", out)
        self.assertIn(tail, out)
        self.assertIn("TRUNCATED", out)
        self.assertNotIn("H" * 1000, out)
        full = self.run_cli(READ, "read", path, "--max-chars", 0)
        self.assertIn(reply, full)
        self.assertNotIn("TRUNCATED", full)
        default = self.run_cli(READ, "read", path)
        self.assertIn("TRUNCATED", default)
        self.assertIn(tail, default)
        chunk = self.run_cli(READ, "read", path, "-m", 2200, "--msg", 1, "--chunk", 2)
        self.assertIn("Showing chunk 2/", chunk)
        self.assertIn("H" * 2200, chunk)

    def test_facts_digest_deduplicates_and_caps_paths_and_recent_commands(self):
        paths = [f"/cluster/data/result-{i:02d}.csv" for i in range(15)]
        events = [{"role": "assistant", "content": " ".join(paths + paths)}]
        for i in range(12):
            events.extend([
                {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
                 "call_id": str(i), "arguments": {"cmd": f"command-{i:02d} {paths[0]}"}}},
                {"type": "response_item", "payload": {"type": "function_call_output", "call_id": str(i),
                 "output": {"exit_code": 1 if i in (0, 10) else 0, "output": paths[0]}}},
            ])
        path = self.rollout(*events)
        out = self.run_cli(READ, "read", path, "--facts-only")
        self.assertIn("Referenced data/artifact paths (15", out)
        self.assertIn("+3 more", out)
        for artifact in paths[:12]:
            self.assertEqual(out.count(f"  - `{artifact}`"), 1)
        for artifact in paths[12:]:
            self.assertNotIn(artifact, out)
        for i in (0, 6, 7, 8, 9, 10, 11):
            self.assertEqual(out.count(f"command-{i:02d}"), 1)
        for i in range(1, 6):
            self.assertNotIn(f"command-{i:02d}", out)


class SkillDocumentationTests(unittest.TestCase):
    def test_quick_reference_size_and_reference_files(self):
        for name, ref in (("drive-codex", "advanced.md"), ("workflow-graph", "examples.md")):
            with self.subTest(skill=name):
                base = SKILLS / name
                content = (base / "SKILL.md").read_bytes()
                self.assertLessEqual(len(content), 6500)
                self.assertIn(f"references/{ref}".encode(), content)
                self.assertTrue((base / "references" / ref).is_file())


class CommanderTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.register_main()
        for nid in ("owned", "free", "fresh", "other"):
            self.node(nid, "--session-id", f"session-{nid}")
        self.graph("commander", "register", "--role", "sub", "--id", "sub", "--title", "Sub",
                   "--conversation-id", "sub-conv", "--manages", "owned")

    def test_keep_existing_active_and_explicit_transfer(self):
        self.graph("commander", "link", "--id", "@active-main", "--keep-existing-active", "--manages", "session-owned", "free")
        self.assertEqual(self.owners(), {"owned": "sub", "free": "main"})
        self.graph("commander", "link", "--id", "main", "--manages", "owned")
        self.assertEqual(self.owners()["owned"], "main")
        self.graph("validate")

    def test_keep_existing_active_resolves_legacy_session_reference(self):
        self.graph("commander", "link", "--id", "sub", "--manages", "late-session")
        self.node("late-node", "--session-id", "late-session")
        self.graph("commander", "link", "--id", "@active-main", "--keep-existing-active", "--manages", "late-node")
        self.assertEqual(self.owners()["late-session"], "sub")
        self.assertNotIn("late-node", self.owners())
        self.graph("commander", "link", "--id", "main", "--manages", "late-node")
        self.assertNotIn("late-session", self.owners())
        self.assertEqual(self.owners()["late-node"], "main")
        self.graph("validate")

    def test_existing_nodes_only_skips_unbound_session_ids(self):
        self.graph("commander", "link", "--id", "sub", "--existing-nodes-only",
                   "--manages", TID, "session-free")
        self.assertEqual(self.owners(), {"owned": "sub", "free": "sub"})
        self.graph("validate")

    def test_caller_resolution_and_fallback(self):
        self.graph("commander", "link", "--id", "@caller", "--manages", "session-fresh",
                   env=dict(self.env, ANTIGRAVITY_CONVERSATION_ID="sub-conv"))
        self.graph("commander", "link", "--id", "@caller", "--manages", "owned", "fresh", "free",
                   env=dict(self.env, ANTIGRAVITY_CONVERSATION_ID="unregistered"))
        self.assertEqual(self.owners(), {"owned": "sub", "fresh": "sub", "free": "main"})
        self.graph("commander", "retire", "--id", "sub")
        self.graph("commander", "link", "--id", "@caller", "--manages", "owned",
                   env=dict(self.env, ANTIGRAVITY_CONVERSATION_ID="sub-conv"))
        self.assertEqual(self.owners()["owned"], "main")
        self.graph("validate")

    def test_codex_auto_link_uses_caller_and_respects_existing_owner(self):
        codex = self.load(CODEX)
        for caller in (None, "unregistered", "main-conv"):
            env = dict(self.env)
            if caller:
                env["ANTIGRAVITY_CONVERSATION_ID"] = caller
            with mock.patch.dict(os.environ, env, clear=True):
                codex.auto_link_active_commander(str(self.project), "session-owned")
                codex.auto_link_active_commander(str(self.project), "free")
            self.assertEqual(self.owners()["owned"], "sub")
            self.assertEqual(self.owners()["free"], "main")
        with mock.patch.dict(os.environ, dict(self.env, ANTIGRAVITY_CONVERSATION_ID="sub-conv"), clear=True):
            codex.auto_link_active_commander(str(self.project), "fresh")
            codex.auto_link_active_commander(str(self.project), "other", "main")
        self.assertEqual(self.owners()["fresh"], "sub")
        self.assertEqual(self.owners()["other"], "main")
        self.graph("validate")

    def test_parallel_workflow_mutations_preserve_all_owners(self):
        commands = [
            [sys.executable, str(WORKFLOW), "commander", "link", "--project", str(self.project),
             "--id", owner, "--manages", node]
            for owner, node in (("main", "free"), ("sub", "fresh"), ("main", "other"))
        ]
        processes = [subprocess.Popen(cmd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for cmd in commands]
        for proc in processes:
            out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, out + err)
        self.assertEqual(self.owners(), {"owned": "sub", "free": "main", "fresh": "sub", "other": "main"})
        self.graph("validate")


class CodexTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.codex = self.load(CODEX)
        self.rollout = self.project / "rollout.jsonl"
        self.thread = {"id": TID, "title": "Worker", "cwd": str(self.project), "source": "exec",
                       "rollout_path": str(self.rollout), "updated_at": "-"}
        self.write_rollout(self.event("task_started"))
        db = self.home / ".codex/state_test.sqlite"
        db.parent.mkdir()
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, source TEXT, rollout_path TEXT, updated_at INTEGER, name TEXT, archived INTEGER, first_user_message TEXT)")
            conn.execute("INSERT INTO threads (id, title, cwd, source, rollout_path, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                         (TID, "Worker", str(self.project), "exec", str(self.rollout), 1))

    @staticmethod
    def event(event_type):
        return {"type": "event_msg", "payload": {"type": event_type}}

    def write_rollout(self, *events):
        self.rollout.write_text("".join(json.dumps(e) + "\n" for e in events))

    def test_read_incremental_selects_compact_full_and_facts_only(self):
        with mock.patch.object(self.codex.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="Readout\n")) as run:
            out = self.codex.read_incremental(TID, 42)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[cmd.index("-m") + 1], "1500")
            self.assertIn("--compact", cmd)
            self.assertIn("--facts-first", cmd)
            self.assertIn(f"read_session.py read {TID} --from-line 42 -m 0", out)

            self.codex.read_incremental(TID, 42, full_prose=True)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[cmd.index("-m") + 1], "0")
            self.assertIn("--all", cmd)
            self.assertNotIn("--compact", cmd)

            self.codex.read_incremental(TID, 42, full_prose=True, facts_only=True)
            cmd = run.call_args.args[0]
            self.assertIn("--facts-only", cmd)
            self.assertNotIn("--compact", cmd)
            self.assertNotIn("-m", cmd)

    def test_watch_compact_and_full_readout(self):
        reply = "Final reply: " + "X" * 15000 + "\nPID: 9876\nCheckpoint: /cluster/run/data.chk"
        self.write_rollout(self.event("task_started"),
                           {"role": "assistant", "content": "Previous reply: " + "Y" * 5000 + " /cluster/run/early.csv"},
                           {"role": "assistant", "content": reply},
                           self.event("task_complete"))
        out = self.run_cli(CODEX, "watch", TID, "--from-line", 2, "--poll", 60, timeout=3)
        self.assertIn("Final reply:", out)
        self.assertIn("PID: 9876\nCheckpoint: /cluster/run/data.chk", out)
        self.assertIn("/cluster/run/early.csv", out)
        self.assertNotIn("Previous reply:", out)
        self.assertIn(f"read_session.py read {TID} --from-line 2 -m 0", out)
        self.assertLess(len(out), 3500)
        full = self.run_cli(CODEX, "watch", TID, "--from-line", 2, "--full-prose", timeout=3)
        self.assertIn(reply, full)
        self.assertIn("Previous reply:", full)
        self.assertNotIn("TRUNCATED", full)
        facts = self.run_cli(CODEX, "watch", TID, "--from-line", 2, "--facts-only", timeout=3)
        self.assertIn("/cluster/run/early.csv", facts)
        self.assertNotIn("Final reply:", facts)

    def test_new_send_reply_forward_readout_mode(self):
        result = {"thread_id": TID, "returncode": 0, "stderr": "", "pid": 42,
                  "exec_log": "mock.jsonl", "status": "done"}
        question = {"question_item_id": "item-1", "call_id": "call-1", "index": 0, "question": "Proceed?"}
        with mock.patch.object(self.codex, "find_codex_bin", return_value="mock-codex"), \
                mock.patch.object(self.codex, "run_codex_exec_sync", return_value=result), \
                mock.patch.object(self.codex, "lookup_thread_in_db", return_value=self.thread), \
                mock.patch.object(self.codex, "queue_thread_message", return_value=""), \
                mock.patch.object(self.codex, "wait_for_turn_complete", return_value=(True, "task_complete", 2)), \
                mock.patch.object(self.codex, "wait_for_reply_delivery", return_value=True), \
                mock.patch.object(self.codex, "resolve_reply_pairs", return_value=[(question, "Yes")]), \
                mock.patch.object(self.codex, "read_incremental", return_value="Readout") as read:
            for command in (("new", "--project", self.project, "-p", "Run"),
                            ("send", TID, "-m", "Run"), ("reply", TID, "-a", "Yes")):
                for flags, full, facts in (((), False, False), (("--full-prose",), True, False),
                                           (("--facts-only",), False, True)):
                    with self.subTest(command=command[0], flags=flags):
                        self.invoke(self.codex, *command, *flags)
                        self.assertEqual(read.call_args.kwargs["full_prose"], full)
                        self.assertEqual(read.call_args.kwargs["facts_only"], facts)

    def test_desktop_new_keeps_launcher_readout_full_and_worker_compact(self):
        launcher = dict(self.thread, id=LAUNCHER, source="vscode")
        with mock.patch.object(self.codex, "find_codex_bin", return_value="mock-codex"), \
                mock.patch.object(self.codex, "resolve_desktop_thread", return_value=launcher), \
                mock.patch.object(self.codex, "queue_thread_message", return_value=""), \
                mock.patch.object(self.codex, "wait_for_turn_complete", return_value=(True, "task_complete", 2)), \
                mock.patch.object(self.codex, "read_incremental", side_effect=[TID, "Readout"]) as read, \
                mock.patch.object(self.codex, "query_db", return_value=[(TID, "Worker", str(self.project), "vscode", str(self.rollout), 1)]):
            self.invoke(self.codex, "new", "--project", self.project, "--desktop", "-p", "Run")
            self.assertTrue(read.call_args_list[0].kwargs["full_prose"])
            self.assertFalse(read.call_args_list[1].kwargs["full_prose"])

    def test_watch_cursor_catches_preexisting_completion_without_poll_delay(self):
        self.write_rollout(self.event("task_started"), self.event("task_complete"))
        for target in ((TID,), ("--threads", TID)):
            with self.subTest(target=target):
                out = self.run_cli(CODEX, "watch", *target, "--from-line", 2, "--poll", 60, "--timeout", 5, timeout=3)
                self.assertIn("EVENT: task_complete", out)
                self.assertIn("total_lines=2 (new=1)", out)
                self.assertIn("from_line=2", out)
                self.assertNotIn("Traceback", out)
        out = self.run_cli(CODEX, "watch", TID, "--timeout", 0, expected=2)
        self.assertIn("EVENT: timeout", out)

    def test_watch_cursor_catches_preexisting_question(self):
        question = {"type": "response_item", "payload": {"type": "function_call", "name": "request_user_input_async",
                    "call_id": "question-1", "arguments": json.dumps({"questions": [{"title": "Proceed?"}]})}}
        self.write_rollout(self.event("task_started"), question)
        out = self.run_cli(CODEX, "watch", TID, "--from-line", 2, "--poll", 60, timeout=3)
        self.assertIn("EVENT: pending_question", out)
        self.assertIn("Proceed?", out)

    def test_watch_default_baseline_does_not_miss_completion_during_startup(self):
        def complete_during_startup(*args, **kwargs):
            with self.rollout.open("a") as log:
                log.write(json.dumps(self.event("task_complete")) + "\n")
            return set(), set()

        with mock.patch.object(self.codex, "load_queued_question_ids", side_effect=complete_during_startup), \
                mock.patch.object(self.codex, "read_incremental", return_value="Readout"):
            out = self.invoke(self.codex, "watch", TID, "--timeout", 0)
        self.assertIn("EVENT: task_complete", out)

    def test_compute_new_and_async_parallel_candidates(self):
        self.register_main()
        self.graph("commander", "register", "--role", "sub", "--id", "sub", "--title", "Sub", "--conversation-id", "sub-conv")
        self.node("compute")
        self.node("downstream", "--from", "compute")
        self.node("independent", "--outcome", "rework")
        self.node("finished", "--outcome", "merged")
        self.node("parked", "--outcome", "parked")
        for tid, status, node in (("todo-ready", "todo", None), ("todo-doing", "doing", None), ("todo-blocked", "blocked", None),
                                  ("todo-done", "done", None), ("todo-current", "todo", "compute"), ("todo-downstream", "todo", "downstream")):
            self.graph("todo", "add", "--id", tid, "--title", tid, "--status", status, *(["--node", node] if node else []))

        with mock.patch.object(self.codex, "find_codex_bin", return_value="mock-codex"), \
                mock.patch.object(self.codex, "spawn_codex_exec_detached", return_value=(TID, 42, "mock.jsonl")) as spawn, \
                mock.patch.object(self.codex, "lookup_thread_in_db", return_value=self.thread), \
                mock.patch.object(self.codex, "run_codex_exec_sync", side_effect=AssertionError("Should dispatch asynchronously")):
            out = self.invoke(self.codex, "new", "--project", self.project, "--workflow-node", "compute", "--compute", "-p", "Run benchmark",
                              env=dict(self.env, ANTIGRAVITY_CONVERSATION_ID="sub-conv"))
            prompt = spawn.call_args.args[1]
            self.assertEqual(prompt, "Run benchmark\n\n" + self.codex.COMPUTE_DISPATCH_CONTRACT)
            self.assertEqual(len(prompt.split("[Compute Dispatch Contract]")[1].strip().splitlines()), 3)
            self.assertIn("final 5 lines", prompt)
            self.assertIn(f"watch {TID} --from-line 1", out)
            self.assertIn("NEXT_PARALLEL_CANDIDATES:", out)
            candidates = out.split("NEXT_PARALLEL_CANDIDATES:", 1)[1]
            for candidate in ("todo-ready", "todo-doing", "independent"):
                self.assertIn(candidate, candidates)
            for excluded in ("todo-blocked", "todo-done", "todo-current", "downstream", "finished", "parked"):
                self.assertNotIn(excluded, candidates)
            node = next(n for n in self.workflow()["nodes"] if n["id"] == "compute")
            self.assertEqual(node["outcome"], "in_progress")
            self.assertEqual(self.owners()["compute"], "sub")

            for i in range(5):
                self.graph("todo", "add", "--id", f"extra-{i}", "--title", f"Extra {i}")
            out = self.invoke(self.codex, "new", "--project", self.project, "--workflow-node", "compute", "--workflow-outcome", "rework",
                              "--no-wait-new", "-p", "Ordinary async dispatch")
            self.assertEqual(spawn.call_args.args[1], "Ordinary async dispatch")
            self.assertEqual(len(out.split("NEXT_PARALLEL_CANDIDATES:\n")[1].splitlines()), 5)
            self.assertEqual(next(n for n in self.workflow()["nodes"] if n["id"] == "compute")["outcome"], "rework")
            self.assertEqual(self.owners()["compute"], "sub")
            self.invoke(self.codex, "new", "--project", self.project, "--workflow-node", "compute", "--workflow-outcome", "parked",
                        "--compute", "-p", "Explicit outcome")
            self.assertEqual(next(n for n in self.workflow()["nodes"] if n["id"] == "compute")["outcome"], "parked")
        self.graph("validate")

    def test_compute_send_exec_and_desktop(self):
        self.register_main()
        self.node("worker", "--session-id", TID)
        for source in ("exec", "vscode"):
            with self.subTest(source=source), \
                    mock.patch.object(self.codex, "find_codex_bin", return_value="mock-codex"), \
                    mock.patch.object(self.codex, "resolve_desktop_thread", return_value=dict(self.thread, source=source)), \
                    mock.patch.object(self.codex, "spawn_codex_exec_detached", return_value=(None, 42, "mock.jsonl")) as spawn, \
                    mock.patch.object(self.codex, "queue_thread_message", return_value="") as queue, \
                    mock.patch.object(self.codex, "wait_for_turn_complete", side_effect=AssertionError("Should dispatch asynchronously")), \
                    mock.patch.object(self.codex, "run_codex_exec_sync", side_effect=AssertionError("Should dispatch asynchronously")):
                out = self.invoke(self.codex, "send", TID, "--compute", "--commander", "main-conv", "-m", "Run follow-up")
                prompt = spawn.call_args.args[1] if source == "exec" else queue.call_args.args[2]
                self.assertEqual(prompt, "Run follow-up\n\n" + self.codex.COMPUTE_DISPATCH_CONTRACT)
                self.assertIn(f"watch {TID} --from-line 2", out)
                self.assertEqual(self.owners()["worker"], "main")

    def test_send_unbound_thread_preserves_commander_ownership(self):
        self.register_main()
        self.node("worker")
        self.graph("commander", "register", "--role", "sub", "--id", "sub", "--title", "Sub",
                   "--conversation-id", "sub-conv", "--manages", "worker")
        before = self.workflow()["commanders"]
        env = dict(self.env, ANTIGRAVITY_CONVERSATION_ID="sub-conv")
        for source in ("exec", "vscode"):
            for commander in ((), ("--commander", "main")):
                with self.subTest(source=source, commander=commander), \
                        mock.patch.object(self.codex, "find_codex_bin", return_value="mock-codex"), \
                        mock.patch.object(self.codex, "resolve_desktop_thread", return_value=dict(self.thread, source=source)), \
                        mock.patch.object(self.codex, "spawn_codex_exec_detached", return_value=(None, 42, "mock.jsonl")), \
                        mock.patch.object(self.codex, "queue_thread_message", return_value=""):
                    out = self.invoke(self.codex, "send", TID, "--no-wait", *commander, "-m", "Follow up", env=env)
                    self.assertIn(f"watch {TID} --from-line 2", out)
                    self.assertEqual(self.workflow()["commanders"], before)
        self.graph("validate")

    def test_compute_new_desktop(self):
        launcher = dict(self.thread, id=LAUNCHER, source="vscode")
        with mock.patch.object(self.codex, "find_codex_bin", return_value="mock-codex"), \
                mock.patch.object(self.codex, "resolve_desktop_thread", return_value=launcher), \
                mock.patch.object(self.codex, "queue_thread_message", return_value="") as queue, \
                mock.patch.object(self.codex, "wait_for_turn_complete", return_value=(True, "task_complete", 2)), \
                mock.patch.object(self.codex, "read_incremental", return_value=TID), \
                mock.patch.object(self.codex, "query_db", return_value=[(TID, "Worker", str(self.project), "vscode", str(self.rollout), 1)]):
            out = self.invoke(self.codex, "new", "--project", self.project, "--desktop", "--compute", "-p", "Run desktop benchmark")
            prompt = queue.call_args.args[2]
            self.assertIn(self.codex.COMPUTE_DISPATCH_CONTRACT + "\n<<<END_INITIAL_PROMPT>>>", prompt)
            self.assertIn(f"watch {TID} --from-line 1", out)
            self.assertEqual(self.workflow()["nodes"][0]["outcome"], "in_progress")

    def test_async_review_watch_command_preserves_full_prose(self):
        with mock.patch.object(self.codex, "find_codex_bin", return_value="mock-codex"), \
                mock.patch.object(self.codex, "spawn_codex_exec_detached", return_value=(TID, 42, "mock.jsonl")), \
                mock.patch.object(self.codex, "lookup_thread_in_db", return_value=self.thread):
            for flags, line in (((), 1), (("--thread", TID), 2)):
                with self.subTest(flags=flags):
                    out = self.invoke(self.codex, "review", "--project", self.project, "--no-wait",
                                      "-p", "Review this", *flags)
                    self.assertIn(f"WATCH_CMD: drive_codex.py watch {TID} --from-line {line} --full-prose", out)

    def test_review_forwards_commander_to_new_and_send(self):
        with mock.patch.object(self.codex, "cmd_send") as send, mock.patch.object(self.codex, "cmd_new") as new:
            self.invoke(self.codex, "review", "--project", self.project, "--commander", "sub", "-p", "Review this", "--thread", TID)
            self.assertEqual(send.call_args.args[0].commander, "sub")
            self.assertTrue(send.call_args.args[0].full_prose)
            self.invoke(self.codex, "review", "--project", self.project, "--commander", "sub", "-p", "Review this")
            self.assertEqual(new.call_args.args[0].commander, "sub")
            self.assertTrue(new.call_args.args[0].full_prose)


class AgyTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.register_main()
        self.node("branch")
        self.node("first-worker")

    def test_register_subcmd_under_active_main(self):
        out = self.run_cli(AGY, "register-subcmd", "--project", self.project, "--conversation-id", "sub-conv", "--title", "Branch lead",
                           "--id", "sub", "--manages", "branch", "--summary", "Own branch")
        self.assertIn("REGISTERED COMMANDER 'sub' (sub/active)", out)
        entry = next(c for c in self.workflow()["commanders"] if c["id"] == "sub")
        self.assertEqual(entry["parent_id"], "main")
        self.assertEqual(entry["conversation_id"], "sub-conv")
        self.assertEqual(entry["summary"], "Own branch")
        self.assertEqual(entry["manages"], ["branch"])
        self.assertEqual(self.owners(), {"branch": "sub"})
        self.graph("validate")

    def test_register_subcmd_without_id_is_repeatable(self):
        self.graph("commander", "register", "--id", "new-main", "--title", "New main")
        args = ("register-subcmd", "--project", self.project, "--conversation-id", "repeat-conv", "--title", "Branch lead")
        self.run_cli(AGY, *args, "--manages", "branch")
        self.run_cli(AGY, *args)
        entries = [c for c in self.workflow()["commanders"] if c["role"] == "sub"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["manages"], ["branch"])
        self.assertEqual(entries[0]["parent_id"], "new-main")
        self.graph("validate")

    def test_agy_auto_link_preserves_active_branch_owner(self):
        agy = self.load(AGY)
        self.graph("commander", "register", "--role", "sub", "--id", "sub", "--title", "Sub",
                   "--conversation-id", "sub-conv", "--manages", "branch")
        env = dict(self.env, ANTIGRAVITY_CONVERSATION_ID="main-conv")
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(agy.subprocess, "run", wraps=subprocess.run) as run:
            self.assertEqual(agy.sync_workflow_node(str(self.project), TID, "Reused branch", node_id="branch"), "branch")
            self.assertEqual(agy.sync_workflow_node(str(self.project), LAUNCHER, "New worker", node_id="new-worker"), "new-worker")
        links = [call.args[0] for call in run.call_args_list if "commander" in call.args[0] and "link" in call.args[0]]
        self.assertEqual(len(links), 2)
        for link in links:
            self.assertIn("--keep-existing-active", link)
            self.assertIn("--existing-nodes-only", link)
        self.assertEqual(self.owners(), {"branch": "sub", "new-worker": "main"})
        self.graph("validate")

    def test_new_subcmd_owns_first_turn_workers_and_binds_conversation(self):
        agy = self.load(AGY)
        codex = self.load(CODEX)

        def first_turn(**kwargs):
            entry = next(c for c in self.workflow()["commanders"] if c["role"] == "sub")
            self.assertEqual(entry["parent_id"], "main")
            self.assertEqual(entry["manages"], ["branch"])
            self.assertTrue(kwargs["prompt"].startswith("[Sub-Commander Contract]\n"))
            self.assertEqual(len(kwargs["prompt"].split("\n\n")[0].splitlines()), 5)
            self.assertIn(f"--commander {entry['id']}", kwargs["prompt"])
            self.assertTrue(kwargs["prompt"].endswith("Own the work"))
            codex.auto_link_active_commander(str(self.project), "first-worker", entry["id"])
            return {"conversation_id": "new-sub-conv", "status": "SUCCESS", "response": "Done"}

        with mock.patch.object(agy, "find_agy_bin", return_value="mock-agy"), \
                mock.patch.object(agy, "run_agy_print", side_effect=first_turn):
            out = self.invoke(agy, "new", "--project", self.project, "--title", "Branch supervisor", "--subcmd", "--subcmd-manages", "branch",
                              "-p", "Own the work")
        self.assertIn("NEW_CONVERSATION_ID: new-sub-conv", out)
        data = self.workflow()
        sub = next(c for c in data["commanders"] if c["role"] == "sub")
        self.assertEqual(sub["conversation_id"], "new-sub-conv")
        self.assertEqual(set(sub["manages"]), {"branch", "first-worker"})
        self.assertEqual(sub["parent_id"], "main")
        self.assertFalse(any(n.get("session_id") == "new-sub-conv" for n in data["nodes"]))
        self.graph("validate")

    def test_unavailable_agy_binary_does_not_claim_branch(self):
        agy = self.load(AGY)
        with mock.patch.object(agy, "find_agy_bin", side_effect=SystemExit("Missing mock executable")):
            with self.assertRaises(SystemExit):
                self.invoke(agy, "new", "--project", self.project, "--subcmd", "--subcmd-manages", "branch", "-p", "Work")
        self.assertEqual(len(self.workflow()["commanders"]), 1)
        self.assertNotIn("branch", self.owners())


class AgyExecutionTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.cleanup_mock_processes)

    def mock_agy(self, body):
        self.env["AGY_BIN"] = str(self.stub("agy", body))

    def process_running(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        # On Linux a killed orphan can remain a zombie until PID 1 reaps it.
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError:
            return True
        return stat.rsplit(")", 1)[-1].split()[0] != "Z"

    def cleanup_mock_processes(self):
        (self.project / "release").touch()
        parent_marker = self.project / "agy-parent.pid"
        if not parent_marker.exists():
            return
        parent_pid = int(parent_marker.read_text())
        for name in ("agy-parent.pid", "agy-child.pid"):
            marker = self.project / name
            if marker.exists():
                pid = int(marker.read_text())
                try:
                    if self.process_running(pid) and os.getpgid(pid) == parent_pid:
                        os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def wait_until_exited(self, pid):
        deadline = time.monotonic() + 3
        while self.process_running(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(self.process_running(pid), f"PID {pid} is still running")

    def ledger(self):
        path = self.project / ".agy-codex/graph.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def log_fields(self, out):
        fields = dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)
        self.assertEqual(Path(fields["LOG_PATH"]).parent, self.project.resolve() / ".agy-codex/agy_exec_logs")
        self.assertTrue(Path(fields["LOG_PATH"]).is_file())
        self.assertTrue(Path(fields["STDERR_LOG_PATH"]).is_file())
        return fields

    def mock_waiting_agy(self):
        self.mock_agy(f'''
            import json, os, sys, time
            from pathlib import Path
            Path("agy-parent.pid").write_text(str(os.getpid()))
            print("Agy started", flush=True)
            print("Agy diagnostics", file=sys.stderr, flush=True)
            deadline = time.monotonic() + 30
            while not Path("release").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            cid = sys.argv[sys.argv.index("--resume") + 1] if "--resume" in sys.argv else {TID!r}
            print(json.dumps({{"conversation_id": cid, "status": "SUCCESS", "response": "Background finished"}}), flush=True)
        ''')

    def release_mock_turn(self, fields):
        (self.project / "release").touch()
        self.wait_until_exited(int(fields["PID"]))
        result = json.loads(Path(fields["LOG_PATH"]).read_text().splitlines()[-1])
        self.assertEqual(result["response"], "Background finished")
        return result

    def test_normal_json_and_separate_logs_for_new_and_send(self):
        self.mock_agy(f'''
            import json, sys
            print("Agy diagnostics", file=sys.stderr)
            result = {{"conversation_id": {TID!r}, "status": "SUCCESS", "response": "Done"}}
            if "--resume" in sys.argv:
                assert sys.argv[sys.argv.index("--resume") + 1] == {TID!r}
                print("Agy preamble")
                print(json.dumps(result))
                print(json.dumps({{"trace": "unrelated log entry"}}))
            else:
                print(json.dumps(result, indent=2))
        ''')
        out = self.run_cli(AGY, "new", "--project", self.project, "--workflow-node", "worker", "-p", "Start")
        self.assertIn(f"NEW_CONVERSATION_ID: {TID}", out)
        self.assertIn("STATUS: SUCCESS", out)
        out = self.run_cli(AGY, "send", TID, "--project", self.project, "--timeout", 0, "-m", "Continue")
        self.assertIn(f"CONVERSATION_ID: {TID}", out)
        self.assertIn("STATUS: SUCCESS", out)
        self.assertEqual(self.workflow()["nodes"][0]["session_id"], TID)
        self.assertEqual(self.ledger()[-1]["status"], "done")
        log_dir = self.project / ".agy-codex/agy_exec_logs"
        self.assertEqual(len(list(log_dir.glob("*.stdout.log"))), 2)
        stderr_logs = list(log_dir.glob("*.stderr.log"))
        self.assertEqual(len(stderr_logs), 2)
        self.assertTrue(all(path.read_text().strip() == "Agy diagnostics" for path in stderr_logs))

    def test_new_and_send_default_to_non_destructive_1800_second_wait(self):
        agy = self.load(AGY)
        with mock.patch.object(agy, "run_agy_print", return_value={"conversation_id": TID, "status": "SUCCESS"}) as run:
            self.invoke(agy, "new", "--project", self.project, "--no-workflow", "-p", "Start")
            self.invoke(agy, "send", TID, "--project", self.project, "-m", "Continue")
        self.assertEqual(len(run.call_args_list), 2)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["timeout"], 1800)
            self.assertFalse(call.kwargs["kill_on_timeout"])

    def test_send_timeout_leaves_process_alive_and_ledger_running(self):
        self.mock_waiting_agy()
        out = self.run_cli(AGY, "send", TID, "--project", self.project, "--timeout", 2, "-m", "Work", expected=2)
        fields = self.log_fields(out)
        pid = int(fields["PID"])
        self.assertEqual(pid, int((self.project / "agy-parent.pid").read_text()))
        self.assertTrue(self.process_running(pid))
        self.assertEqual(os.getpgid(pid), pid)
        self.assertIn("STILL_RUNNING:", out)
        self.assertIn(f"CONVERSATION_ID: {TID}", out)
        self.assertIn(f"RESUME_CMD: agy --resume {TID}", out)
        self.assertIn("WATCH_CMD:", out)
        self.assertIn("STATUS: still_running", out)
        self.assertIn("Agy started", Path(fields["LOG_PATH"]).read_text())
        self.assertIn("Agy diagnostics", Path(fields["STDERR_LOG_PATH"]).read_text())
        self.assertEqual([(event["event"], event["status"]) for event in self.ledger()], [("turn_sent", "running")])
        result = self.release_mock_turn(fields)
        self.assertEqual(result["conversation_id"], TID)

    def test_new_subcmd_timeout_preserves_reservation_and_can_bind_later(self):
        self.register_main()
        self.node("branch")
        self.mock_waiting_agy()
        out = self.run_cli(AGY, "new", "--project", self.project, "--title", "Branch lead", "--subcmd",
                           "--subcmd-manages", "branch", "--timeout", 2, "-p", "Work", expected=2)
        fields = self.log_fields(out)
        subcmd_id = fields["SUBCMD_ID"]
        sub = next(c for c in self.workflow()["commanders"] if c["id"] == subcmd_id)
        self.assertEqual(sub["role"], "sub")
        self.assertEqual(sub["status"], "active")
        self.assertEqual(sub["parent_id"], "main")
        self.assertEqual(sub["manages"], ["branch"])
        self.assertNotIn("conversation_id", sub)
        self.assertTrue(self.process_running(int(fields["PID"])))
        self.assertIn("BIND_CMD:", out)
        self.assertIn(f"--id {subcmd_id}", out)
        self.assertIn("STILL_RUNNING:", out)
        result = self.release_mock_turn(fields)
        self.run_cli(AGY, "register-subcmd", "--project", self.project, "--id", subcmd_id,
                     "--conversation-id", result["conversation_id"], "--title", "Branch lead")
        bound = next(c for c in self.workflow()["commanders"] if c["id"] == subcmd_id)
        self.assertEqual(bound["conversation_id"], TID)
        self.assertEqual(bound["manages"], ["branch"])
        self.graph("validate")

    def test_kill_on_timeout_terminates_grandchild_even_after_leader_exits(self):
        child_code = textwrap.dedent('''
            import os, signal, sys, time
            from pathlib import Path
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            print(f"grandchild group={os.getpgrp()}", flush=True)
            Path(sys.argv[1]).write_text(str(os.getpid()))
            time.sleep(30)
        ''')
        self.mock_agy(f'''
            import os, subprocess, sys, time
            from pathlib import Path
            Path("agy-parent.pid").write_text(str(os.getpid()))
            subprocess.Popen([sys.executable, "-c", {child_code!r}, str(Path("agy-child.pid").resolve())])
            time.sleep(30)
        ''')
        started = time.monotonic()
        out = self.run_cli(AGY, "send", TID, "--project", self.project, "--timeout", 2, "--kill-on-timeout",
                           "-m", "Work", expected=2, timeout=9)
        self.assertLess(time.monotonic() - started, 9)
        fields = self.log_fields(out)
        parent = int((self.project / "agy-parent.pid").read_text())
        child = int((self.project / "agy-child.pid").read_text())
        self.assertEqual(int(fields["PID"]), parent)
        self.assertIn(f"grandchild group={parent}", Path(fields["LOG_PATH"]).read_text())
        self.wait_until_exited(parent)
        self.wait_until_exited(child)
        self.assertIn("STATUS: timeout", out)
        self.assertEqual([(event["event"], event["status"]) for event in self.ledger()],
                         [("turn_sent", "running"), ("turn_done", "aborted")])

    def test_completed_turn_returns_while_descendant_still_holds_logs(self):
        self.mock_agy(f'''
            import json, subprocess, sys, time
            import os
            from pathlib import Path
            Path("agy-parent.pid").write_text(str(os.getpid()))
            marker = Path("agy-child.pid").resolve()
            subprocess.Popen([sys.executable, "-c",
                "import os, sys, time; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)", str(marker)])
            deadline = time.monotonic() + 2
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            print(json.dumps({{"conversation_id": {TID!r}, "status": "SUCCESS", "response": "Done"}}), flush=True)
        ''')
        out = self.run_cli(AGY, "new", "--project", self.project, "--no-workflow", "--timeout", 0,
                           "-p", "Work", timeout=5)
        self.assertIn(f"NEW_CONVERSATION_ID: {TID}", out)
        self.assertTrue(self.process_running(int((self.project / "agy-child.pid").read_text())))


if __name__ == "__main__":
    unittest.main(verbosity=2)
