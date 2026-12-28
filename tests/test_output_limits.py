"""Regression tests for bounded default completion readouts."""

import json
import sqlite3
import unittest
from unittest import mock

from test_existing_skills import legacy


class WatchJobOutputTests(legacy.OfflineTest):
    def test_long_progress_summary_is_bounded_and_full_log_is_available(self):
        self.stub("squeue", """
            from pathlib import Path
            marker = Path('first-poll')
            if not marker.exists():
                marker.touch()
                print('123|RUNNING|node')
        """)
        self.stub("sacct", "print('123|COMPLETED|0:0')")
        self.stub("progress-report", "print('progress:' + 'x' * 5000 + ':end-marker')")
        log = self.project / "watch.log"
        for flags in ((), ("--log-file", log), ("--verbose",)):
            with self.subTest(flags=flags):
                (self.project / "first-poll").unlink(missing_ok=True)
                output = self.run_cli(legacy.WATCH, "--slurm", 123, "--poll", 0.01,
                                      "--progress-cmd", "progress-report", *flags)
                self.assertTrue(output.endswith("STATUS: completed\n"))
                self.assertIn("ELAPSED:", output)
                self.assertIn("SLURM_STATES: COMPLETED=1", output)
                self.assertIn("LAST_PROGRESS: progress:", output)
                self.assertIn("DETAIL: All monitored", output)
                if "--verbose" in flags:
                    self.assertIn("x" * 5000 + ":end-marker", output)
                    self.assertNotIn("Summary truncated", output)
                else:
                    self.assertLessEqual(len(output), 1500)
                    self.assertLessEqual(len(output.splitlines()), 15)
                    self.assertIn("--log-file", output)
                    self.assertNotIn(":end-marker", output)
        self.assertIn("LAST_PROGRESS: progress:" + "x" * 5000 + ":end-marker", log.read_text())

    def test_long_failure_retains_status_and_details_in_log(self):
        self.stub("squeue", "import sys\nsys.exit('probe error ' + 'x' * 5000 + '\\nerror-end')")
        log = self.project / "failure.log"
        output = self.run_cli(legacy.WATCH, "--slurm", 123, "--poll", 0.01, "--log-file", log, expected=1)
        self.assertLessEqual(len(output), 1500)
        self.assertLessEqual(len(output.splitlines()), 15)
        self.assertIn("DETAIL: Monitoring probe failed", output)
        self.assertIn("--log-file", output)
        self.assertTrue(output.endswith("STATUS: failed\n"))
        self.assertIn("x" * 5000 + " error-end", log.read_text())

    def test_ready_cmd_wakes_mainline_early_while_job_running(self):
        self.stub("squeue", "print('123|RUNNING|node')")
        self.stub("ready-check", "print('core 85% complete')")
        output = self.run_cli(
            legacy.WATCH, "--slurm", 123, "--poll", 0.01,
            "--ready-cmd", "ready-check", expected=5,
        )
        self.assertIn("CORE_READY: core 85% complete", output)
        self.assertTrue(output.endswith("STATUS: core_ready\n"))

    def test_budget_hours_persists_across_watcher_restarts(self):
        self.stub("squeue", "print('123|RUNNING|node')")
        state = self.project / "watch_state.json"
        state.write_text(json.dumps({"first_started_epoch": 1.0}), encoding="utf-8")
        output = self.run_cli(
            legacy.WATCH, "--slurm", 123, "--poll", 0.01,
            "--budget-hours", 1, "--state", state, expected=6,
        )
        self.assertIn("BUDGET_EXCEEDED:", output)
        self.assertTrue(output.endswith("STATUS: budget_exceeded\n"))

    def test_transient_probe_failure_recovers_and_cli_aliases_work(self):
        self.stub("squeue", """
            from pathlib import Path
            import sys
            c = Path('count.txt')
            n = int(c.read_text()) + 1 if c.exists() else 1
            c.write_text(str(n))
            if n <= 2:
                sys.exit('transient slurmctld timeout')
        """)
        self.stub("sacct", "print('123|COMPLETED|0:0')")
        output = self.run_cli(
            legacy.WATCH, "--slurm", 123,
            "--interval", 0.01, "--deadline", 10, "--stall-intervals", 3,
            expected=0,
        )
        self.assertTrue(output.endswith("STATUS: completed\n"))

    def test_dependency_never_satisfied_and_missing_ready_cmd_fail_immediately(self):
        self.stub("squeue", "print('123|PENDING|(DependencyNeverSatisfied)')")
        output = self.run_cli(legacy.WATCH, "--slurm", 123, "--poll", 0.01, expected=1)
        self.assertIn("DependencyNeverSatisfied", output)
        self.assertTrue(output.endswith("STATUS: failed\n"))

        self.stub("squeue", "print('123|RUNNING|node')")
        output = self.run_cli(
            legacy.WATCH, "--slurm", 123, "--poll", 0.01,
            "--ready-cmd", "nonexistent_ready_check_binary_xyz", expected=1,
        )
        self.assertIn("not executable/found", output)
        self.assertTrue(output.endswith("STATUS: failed\n"))

    def test_pid_probe_unexpected_error_does_not_false_complete(self):
        self.stub("ssh", "import sys\nsys.stderr.write('remote shell glitch\\n')\nsys.exit(2)")
        output = self.run_cli(
            legacy.WATCH, "--host", "mock-host", "--pid", 999999,
            "--poll", 0.01, "--ssh-fail-limit", 2, expected=1,
        )
        self.assertIn("Monitoring probe failed", output)
        self.assertTrue(output.endswith("STATUS: failed\n"))


class DriveCodexOutputTests(legacy.OfflineTest):
    def setUp(self):
        super().setUp()
        self.codex = self.load(legacy.CODEX)
        self.rollout = self.project / "rollout.jsonl"
        self.thread = {"id": legacy.TID, "title": "Worker", "cwd": str(self.project), "source": "exec",
                       "rollout_path": str(self.rollout), "updated_at": "-"}
        self.paths = [f"/example/data/{'a' * 200}/result-{i}.csv" for i in range(12)]
        self.reply = "Final reply: " + "X" * 15000 + "\nPID: 9876\nCheckpoint: /example/run/data.chk"
        self.events = [
            {"role": "assistant", "content": "Previous reply: " + " ".join(self.paths)},
            {"role": "assistant", "content": self.reply},
            {"type": "event_msg", "payload": {"type": "task_complete"}},
        ]
        self.reset_rollout()
        database = self.home / ".codex/state_test.sqlite"
        database.parent.mkdir()
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, source TEXT, rollout_path TEXT, updated_at INTEGER, name TEXT, archived INTEGER, first_user_message TEXT)")
            connection.execute("INSERT INTO threads (id, title, cwd, source, rollout_path, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                               (legacy.TID, "Worker", str(self.project), "exec", str(self.rollout), 1))

    def reset_rollout(self):
        self.rollout.write_text(json.dumps({"type": "event_msg", "payload": {"type": "task_started"}}) + "\n")

    def complete_turn(self, *args, **kwargs):
        with self.rollout.open("a", encoding="utf-8") as stream:
            for event in self.events:
                stream.write(json.dumps(event) + "\n")
        return {"thread_id": legacy.TID, "returncode": 0, "stderr": "", "pid": 42,
                "exec_log": "mock.jsonl", "status": "done"}

    def assert_compact(self, output, header):
        self.assertIn(header, output)
        readout = output.split(header + "\n", 1)[1].rstrip("\n") + "\n"
        self.assertLessEqual(len(readout), 3000)
        self.assertLessEqual(len(output), 3500)
        self.assertIn("TURN FACTS DIGEST", readout)
        self.assertIn("END TURN FACTS DIGEST", readout)
        self.assertIn("CODEX_PROSE_UNVERIFIED", readout)
        self.assertIn("END_CODEX_PROSE", readout)
        self.assertIn("Final reply:", readout)
        self.assertIn("PID: 9876\nCheckpoint: /example/run/data.chk", readout)
        self.assertIn("Compact readout truncated", readout)
        self.assertIn("Next incremental cmd: --from-line 5", readout)
        self.assertIn("Full readout: read_session.py read", readout)
        self.assertNotIn("Previous reply:", readout)
        self.assertNotIn("X" * 1501, readout)

    def test_watch_large_facts_and_prose_default_and_opt_out(self):
        self.complete_turn()
        output = self.run_cli(legacy.CODEX, "watch", legacy.TID, "--from-line", 2, "--poll", 60)
        self.assert_compact(output, "=== INCREMENTAL OUTPUT ===")
        full = self.run_cli(legacy.CODEX, "watch", legacy.TID, "--from-line", 2, "--full-prose")
        self.assertIn(self.reply, full)
        self.assertIn("Previous reply:", full)
        self.assertNotIn("Compact readout truncated", full)
        facts = self.run_cli(legacy.CODEX, "watch", legacy.TID, "--from-line", 2, "--facts-only")
        for path in self.paths:
            self.assertIn(path, facts)
        self.assertNotIn("Final reply:", facts)
        self.assertNotIn("Compact readout truncated", facts)

    def test_send_and_new_compact_readouts_use_same_limit(self):
        with mock.patch.object(self.codex, "find_codex_bin", return_value="mock-codex"), \
                mock.patch.object(self.codex, "resolve_desktop_thread", return_value=self.thread), \
                mock.patch.object(self.codex, "lookup_thread_in_db", return_value=self.thread), \
                mock.patch.object(self.codex, "run_codex_exec_sync", side_effect=self.complete_turn):
            for args, header in (
                (("send", legacy.TID, "-m", "Run"), "=== INCREMENTAL OUTPUT ==="),
                (("new", "--project", self.project, "-p", "Run"), "=== NEW THREAD READOUT ==="),
            ):
                with self.subTest(command=args[0]):
                    self.reset_rollout()
                    output = self.invoke(self.codex, *args)
                    self.assert_compact(output, header)

    def test_failed_reader_output_is_also_bounded_in_compact_mode(self):
        result = mock.Mock(returncode=1, stdout="reader failure\n" + "Y" * 4000, stderr="Z" * 4000)
        with mock.patch.object(self.codex.subprocess, "run", return_value=result):
            compact = self.codex.read_incremental(legacy.TID, 1)
            self.assertLessEqual(len(compact), 3000)
            self.assertIn("reader failure", compact)
            self.assertIn("Full readout:", compact)
            self.assertEqual(self.codex.read_incremental(legacy.TID, 1, full_prose=True), result.stdout + "\n" + result.stderr)
            self.assertEqual(self.codex.read_incremental(legacy.TID, 1, facts_only=True), result.stdout + "\n" + result.stderr)

    def test_stdout_cap_includes_command_metadata_and_keeps_exit_tail(self):
        def large_output(_args):
            print("START: " + "A" * 6000, flush=True)
            print("END: final status")

        for command, args in (
            ("watch", (legacy.TID,)),
            ("send", (legacy.TID, "-m", "Run")),
            ("new", ("--project", self.project, "-p", "Run")),
        ):
            with self.subTest(command=command), mock.patch.object(self.codex, f"cmd_{command}", side_effect=large_output):
                output = self.invoke(self.codex, command, *args)
                self.assertLessEqual(len(output), 4000)
                self.assertTrue(output.startswith("START: "))
                self.assertTrue(output.endswith("END: final status\n"))
                self.assertIn("Output truncated", output)
                for flag in ("--full-prose", "--facts-only"):
                    output = self.invoke(self.codex, command, *args, flag)
                    self.assertIn("A" * 6000, output)
                    self.assertNotIn("Output truncated", output)


    def test_exec_log_path_unique_under_frozen_timestamp(self):
        frozen = self.codex.dt.datetime(2026, 12, 28, 17, 24, 41, 709652)
        with mock.patch.object(self.codex.dt, "datetime") as mock_dt:
            mock_dt.now.return_value = frozen
            p1 = self.codex._exec_log_path(str(self.project), "resume_01a2b7c3")
            p2 = self.codex._exec_log_path(str(self.project), "resume_01a2b7c3")
        self.assertNotEqual(p1, p2)


if __name__ == "__main__":
    unittest.main()
