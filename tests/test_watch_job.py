"""Deterministic tests for external orchestration and throughput monitoring."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "skills/drive-codex/scripts/watch_job.py"
spec = importlib.util.spec_from_file_location("watch_job", SCRIPT)
watch_job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch_job)

SQUEUE = 'squeue -h -j 10 -o "%i|%T|%R|%S"'
SACCT = "sacct -n -P -j 10 --format=JobIDRaw,State,ExitCode"
STAT = "python3 -c"
EPOCH = 1700000000


class MockClock:
    def __init__(self, epoch=1700000000):
        self.now = 0.0
        self.epoch = epoch

    def monotonic(self):
        return self.now

    def time(self):
        return self.epoch + self.now

    def sleep(self, seconds):
        self.now += seconds


class WatchJobTests(unittest.TestCase):
    def run_watch(self, responses, *flags, expected, notify_error=None, epoch=1700000000):
        """Exercise the CLI and actual probe logic with simulated shell processes."""
        clock = self.clock = MockClock(epoch)
        self.commands = []
        output = io.StringIO()
        sequences = {cmd: iter(reply) if isinstance(reply, list) else reply
                     for cmd, reply in responses.items()}

        def popen(argv, **kwargs):
            command = argv[-1]
            self.commands.append((clock.now, argv))
            key = STAT if command.startswith(STAT + " ") else command
            self.assertIn(key, sequences, f"Unexpected probe: {argv}")
            source = sequences[key]
            try:
                reply = source(clock.now) if callable(source) else next(source)
            except StopIteration:
                self.fail(f"Too many probes of {command!r} at {clock.now}s")
            process = mock.MagicMock()
            proc = process.__enter__.return_value
            proc.pid = 12345
            if isinstance(reply, Exception):
                proc.communicate.side_effect = reply
            else:
                code, stdout, stderr = (0, reply, "") if isinstance(reply, str) else reply
                proc.returncode = code
                proc.communicate.return_value = (stdout, stderr)
            return process

        with mock.patch.object(watch_job, "time", clock), \
                mock.patch.object(watch_job.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(watch_job.subprocess, "run", side_effect=notify_error) as notify, \
                mock.patch.object(watch_job.os, "killpg") as killpg, \
                mock.patch.object(sys, "argv", [str(SCRIPT), *map(str, flags)]), \
                contextlib.redirect_stdout(output):
            code = watch_job.main()
        self.notify = notify
        self.killpg = killpg
        summary = output.getvalue()
        self.assertEqual(code, expected, summary)
        status = ("completed", "failed", "timeout", "stalled", "ssh_error", "core_ready",
                  "budget_exceeded", "slow_throughput")[expected]
        self.assertTrue(summary.endswith(f"STATUS: {status}\n"), summary)
        if "--verbose" not in flags:
            self.assertLessEqual(len(summary), 1500)
            self.assertLessEqual(len(summary.splitlines()), 15)
        return summary

    def probe_times(self, command):
        return [when for when, argv in self.commands if argv[-1] == command]

    def stat_requests(self):
        return [(when, json.loads(shlex.split(argv[-1])[-1]))
                for when, argv in self.commands if argv[-1].startswith(STAT + " ")]

    def assert_cli_error(self, *flags):
        with mock.patch.object(sys, "argv", [str(SCRIPT), *map(str, flags)]), \
                contextlib.redirect_stderr(io.StringIO()) as stderr, \
                self.assertRaises(SystemExit) as exc:
            watch_job.main()
        self.assertEqual(exc.exception.code, 2)
        return stderr.getvalue()

    def test_external_lifecycle_skips_queued_only_progress(self):
        output = self.run_watch({
            "status": ["\n a | QUEUED \n b|pending\n", "a|starting|allocating\nb|QUEUED"] * 5
            + ["a|RUNNING\nb|pending", "a|Succeeded\nb|running", "a|succeeded\nb|sUcCeEd"],
            "progress": ["42.0", "43"],
        }, "--status-cmd", "status", "--progress-cmd", "progress", "--max-sec-per-step", 10,
            "--host", "example-host", expected=0)
        self.assertIn("EXTERNAL_STATES: completed=2", output)
        self.assertEqual(self.probe_times("progress"), [300, 330])
        for _, argv in self.commands:
            if argv[-1] == "status":
                self.assertEqual(argv, ["sh", "-c", "status"])
            else:
                self.assertEqual(argv[0], "ssh")
                self.assertEqual(argv[-2], "example-host")

    def test_external_terminal_failures_and_success_aliases(self):
        for state in ("failed", "STOPPED", "Preempted", "cancelled", "error", "unknown"):
            with self.subTest(state=state):
                output = self.run_watch({"status": [f"a|running\nb|{state}|reason|extra"]},
                                        "--status-cmd", "status", expected=1)
                self.assertIn(f"EXTERNAL_FAILURE: job=b state={state} reason|extra", output)
                self.assertEqual(self.clock.now, 0)
        for state in ("completed", "SUCCEEDED", "succeed"):
            with self.subTest(state=state):
                self.run_watch({"status": [f"job|{state}"]}, "--status-cmd", "status", expected=0)

    def test_repeated_external_probe_errors_are_exit_four(self):
        for bad in ((2, "job|completed", "probe error"),
                    subprocess.TimeoutExpired("status", 20), "", "\n \n", "no delimiter",
                    "job|unrecognized", "|running", "job|completed\ninvalid row",
                    "job|running\njob|completed"):
            with self.subTest(bad=bad):
                output = self.run_watch({"status": [bad, bad]}, "--status-cmd", "status",
                                        "--ssh-fail-limit", 2, expected=4)
                self.assertIn("External status probe failed", output)
                self.assertEqual(self.probe_times("status"), [0, 30])
                self.assertEqual(self.killpg.call_count, 2 if isinstance(bad, subprocess.TimeoutExpired) else 0)

    def test_external_probe_recovers_and_resets_failure_counter(self):
        self.run_watch({"status": ["", "malformed", "a|queued", "", "no delimiter", "a|completed"]},
                       "--status-cmd", "status", "--ssh-fail-limit", 3, expected=0)
        self.assertEqual(self.clock.now, 150)

    def test_missing_unfinished_job_cannot_be_silent_completion(self):
        self.run_watch({"status": ["a|running\nb|completed", "b|completed", "b|completed"]},
                       "--status-cmd", "status", "--ssh-fail-limit", 2, expected=4)

    def test_combined_targets_wait_for_every_mode_and_respect_transport(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                status_flag = ("--status-remote",) if remote else ()
                output = self.run_watch({
                    SQUEUE: ["10|RUNNING|node", ""],
                    SACCT: ["10|COMPLETED|0:0"],
                    'for j in 10; do scontrol -o show job "$j"; done': [(1, "", "job unavailable")],
                    "LC_ALL=C kill -0 20": [(0, "", ""), (0, "", ""), (1, "", "No such process")],
                    "status": ["a|completed\nb|running", "b|running", "b|running", "b|completed"],
                }, "--host", "example-host", "--slurm", 10, "--pid", 20, "--status-cmd", "status",
                    *status_flag, expected=0)
                self.assertEqual(self.clock.now, 90)
                self.assertIn("SLURM_STATES: COMPLETED=1", output)
                self.assertIn("PID_STATES: exited=1", output)
                self.assertIn("EXTERNAL_STATES: completed=2", output)
                for _, argv in self.commands:
                    if argv[-1] == "status" and not remote:
                        self.assertEqual(argv, ["sh", "-c", "status"])
                    else:
                        self.assertEqual(argv[0], "ssh")
                        self.assertEqual(argv[-2], "example-host")

    def test_remote_status_ssh_failures_and_local_status_failures_share_exit_four(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                self.run_watch({"status": [(255, "", "unavailable")] * 2}, "--host", "example-host",
                               "--status-cmd", "status", "--ssh-fail-limit", 2,
                               *(("--status-remote",) if remote else ()), expected=4)

    def test_keyed_straggler_triggers_sustained_average(self):
        output = self.run_watch({
            "status": lambda _: "fast|running\nslow|running",
            "progress": lambda now: f"fast={int(now / 30)}\nslow={int(now / 90)}.0",
        }, "--status-cmd", "status", "--progress-cmd", "progress", "--max-sec-per-step", 60, expected=7)
        self.assertEqual(self.clock.now, 360)
        self.assertIn("SEC_PER_STEP: 90.0s (key=slow)", output)
        self.assertIn("over 3 steps", output)

    def test_keyed_straggler_triggers_drought_even_while_other_key_advances(self):
        output = self.run_watch({
            "status": lambda _: "fast|running\nslow|running",
            "progress": lambda now: f"fast={int(now / 30)} slow=0",
        }, "--status-cmd", "status", "--progress-cmd", "progress", "--max-sec-per-step", 60, expected=7)
        self.assertEqual(self.clock.now, 210)
        self.assertIn("No progress for slow", output)
        self.assertIn("SEC_PER_STEP: 210.0s (lower bound, key=slow)", output)

    def test_healthy_110_second_steps_do_not_trip_90_second_stall(self):
        output = self.run_watch({
            "status": lambda now: "job|running" if now < 900 else "job|completed",
            "progress": lambda now: str(int(now / 110)),
        }, "--status-cmd", "status", "--progress-cmd", "progress", "--max-sec-per-step", 150,
            "--poll", 30, "--stall-polls", 3, expected=0)
        self.assertEqual(self.clock.now, 900)
        self.assertIn("LAST_PROGRESS: 7", output)
        self.assertIn("SEC_PER_STEP:", output)

    def test_reset_reanchors_with_fresh_warmup_and_still_detects_slowdown(self):
        for interval, expected in ((30, 0), (90, 7)):
            with self.subTest(interval=interval):
                def progress(now):
                    initial = {0: 100, 30: 102, 60: 103, 90: 1, 120: 2, 150: 4}
                    return str(initial[now] if now <= 150 else 4 + int((now - 150) / interval))

                output = self.run_watch({
                    "status": lambda now: "job|completed" if interval == 30 and now >= 270 else "job|running",
                    "progress": progress,
                }, "--status-cmd", "status", "--progress-cmd", "progress", "--max-sec-per-step", 60,
                    "--warmup-steps", 2, "--verbose", expected=expected)
                self.assertIn("PROGRESS_RESET: default 103 -> 1", output)
                self.assertEqual(self.clock.now, 270 if expected == 0 else 420)

    def test_zero_warmup_and_new_window_detect_later_slowdown(self):
        output = self.run_watch({
            "status": lambda _: "job|running",
            "progress": lambda now: str(int(now / 30) if now <= 90 else 3 + int((now - 90) / 90)),
        }, "--status-cmd", "status", "--progress-cmd", "progress", "--max-sec-per-step", 60,
            "--warmup-steps", 0, "--slow-window-steps", 3, expected=7)
        self.assertEqual(self.clock.now, 360)
        self.assertIn("SEC_PER_STEP: 90.0s", output)

    def test_first_step_drought_is_detected_during_warmup(self):
        for initial in ("0", "42.0"):
            with self.subTest(initial=initial):
                output = self.run_watch({"status": lambda _: "job|running", "progress": lambda _: initial},
                                        "--status-cmd", "status", "--progress-cmd", "progress",
                                        "--max-sec-per-step", 150, "--warmup-steps", 10, expected=7)
                self.assertEqual(self.clock.now, 480)
                self.assertIn("No progress for default in 480.0s", output)

    def test_queued_interval_pauses_existing_drought_timer(self):
        self.run_watch({
            "status": lambda now: "job|queued" if 60 <= now < 630 else "job|running",
            "progress": lambda _: "0",
        }, "--status-cmd", "status", "--progress-cmd", "progress", "--max-sec-per-step", 60, expected=7)
        self.assertEqual(self.clock.now, 810)
        self.assertEqual(self.probe_times("progress"), [0, 30, 630, 660, 690, 720, 750, 780, 810])

    def test_unparseable_numeric_progress_fails_without_retry(self):
        for progress in ("", "iteration unknown", "nan", "inf", "a=nan", "a=1 b=broken", "a=1 a=2"):
            with self.subTest(progress=progress):
                output = self.run_watch({"status": ["job|running"], "progress": [progress]},
                                        "--status-cmd", "status", "--progress-cmd", "progress",
                                        "--max-sec-per-step", 100, expected=1)
                self.assertIn("Invalid numeric --progress-cmd output", output)
                self.assertEqual(self.clock.now, 0)

    def test_pid_disappearance_checks_ready_before_finishing(self):
        for ready_code, expected in ((0, 5), (1, 1), (127, 1)):
            with self.subTest(ready_code=ready_code):
                output = self.run_watch({"LC_ALL=C kill -0 20": [(1, "", "No such process")],
                                         "ready": [(ready_code, "deliverable ready", "")]},
                                        "--host", "example-host", "--pid", 20, "--ready-cmd", "ready",
                                        expected=expected)
                self.assertEqual([argv[-1] for _, argv in self.commands], ["LC_ALL=C kill -0 20", "ready"])
                self.assertEqual(self.commands[-1][1][0], "ssh")
                if ready_code == 0:
                    self.assertIn("CORE_READY: deliverable ready", output)
        self.run_watch({"LC_ALL=C kill -0 20": [(1, "", "No such process")]}, "--pid", 20, expected=0)

    def assert_notification(self, summary, status, code):
        self.notify.assert_called_once()
        call = self.notify.call_args
        self.assertEqual(call.args[0], ["sh", "-c", "notify"])
        self.assertEqual(call.kwargs["timeout"], 15)
        self.assertEqual(call.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(call.kwargs["env"]["WATCH_STATUS"], status)
        self.assertEqual(call.kwargs["env"]["WATCH_EXIT_CODE"], str(code))
        self.assertEqual(call.kwargs["env"]["WATCH_SUMMARY"], summary.rstrip("\n"))

    def test_notifications_are_local_and_best_effort_on_terminal_exit(self):
        for failure in (None, subprocess.CalledProcessError(2, "notify"),
                        subprocess.TimeoutExpired("notify", 15), OSError("not executable")):
            for job_state, expected, status in (("completed", 0, "completed"), ("failed", 1, "failed")):
                with self.subTest(failure=failure, job_state=job_state):
                    output = self.run_watch({"status": [f"job|{job_state}"]}, "--status-cmd", "status",
                                            "--host", "example-host", "--notify-cmd", "notify",
                                            expected=expected, notify_error=failure)
                    self.assert_notification(output, status, expected)

    def test_notification_on_slow_throughput_and_external_probe_failure(self):
        output = self.run_watch({"status": lambda _: "job|running", "progress": lambda _: "0"},
                                "--status-cmd", "status", "--progress-cmd", "progress", "--max-sec-per-step", 10,
                                "--notify-cmd", "notify", expected=7,
                                notify_error=subprocess.CalledProcessError(1, "notify"))
        self.assert_notification(output, "slow_throughput", 7)
        output = self.run_watch({"status": [""]}, "--status-cmd", "status", "--ssh-fail-limit", 1,
                                "--notify-cmd", "notify", expected=4)
        self.assert_notification(output, "ssh_error", 4)

    def test_state_is_initialized_without_budget_and_reused_with_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "nested" / "watch.json"
            self.run_watch({"status": ["job|completed"]}, "--status-cmd", "status", "--state", state, expected=0)
            old_state = state.read_text()
            self.assertEqual(json.loads(old_state)["first_started_epoch"], 1700000000)
            output = self.run_watch({"status": ["job|running"]}, "--status-cmd", "status", "--state", state,
                                    "--budget-hours", 1, epoch=1700003600, expected=6)
            self.assertIn("BUDGET_EXCEEDED", output)
            self.assertEqual(state.read_text(), old_state)

    def test_summary_cap_with_large_external_target_and_numeric_progress(self):
        job = "job-" + "a" * 5000
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "watch.log"
            output = self.run_watch({"status": lambda _: f"{job}|running", "progress": lambda _: f"{job}=0"},
                                    "--status-cmd", "status", "--progress-cmd", "progress", "--max-sec-per-step", 10,
                                    "--log-file", log, expected=7)
            self.assertIn("SEC_PER_STEP: 60.0s", output)
            self.assertIn("Summary truncated", output)
            self.assertIn(f"LAST_PROGRESS: {job}=0", log.read_text())

    def test_slurm_auto_log_silence_and_bounded_tail(self):
        path = "/runs/job log.txt"
        tail = "\n".join(f"line {i} " + "x" * 300 for i in range(10)) + "\n"
        command = "tail -c 4096 -- '/runs/job log.txt' | tr '\\r\\0' '\\n ' | tail -n 10"
        with tempfile.TemporaryDirectory() as directory:
            heartbeat = Path(directory) / "watch.log"
            output = self.run_watch({
                SQUEUE: lambda _: "10|RUNNING|node|Unknown",
                'for j in 10; do scontrol -o show job "$j"; done': ["JobId=10 WorkDir=/runs StdOut=job log.txt StdErr=other.log"],
                STAT: lambda now: f"NOW|{EPOCH + now}\n10|1|100|{EPOCH}",
                command: [tail],
            }, "--host", "example-host", "--slurm", 10, "--max-log-idle-sec", 60,
                "--stall-checks", 0, "--log-file", heartbeat, expected=3)
            self.assertEqual(self.clock.now, 60)
            self.assertIn("Slurm job 10 log silent for 60.0s", output)
            snippet = next(line for line in output.splitlines() if line.startswith("LOG_TAIL:"))
            self.assertLessEqual(len(snippet), 350)
            self.assertIn("line 0", snippet)
            for line in tail.splitlines():
                self.assertIn("LOG_TAIL: " + line, heartbeat.read_text())
        self.assertEqual(self.probe_times('for j in 10; do scontrol -o show job "$j"; done'), [0])
        self.assertEqual([when for when, _ in self.stat_requests()], [0, 30, 60])
        for _, argv in self.commands:
            self.assertEqual(argv[0], "ssh")
        self.assertEqual(self.stat_requests()[0][1], [["10", path, "", ""]])
        self.killpg.assert_not_called()

    def test_slurm_array_tracks_independent_tasks_and_drops_finished_sibling(self):
        def queue(now):
            rows = ["10_1|RUNNING|node", "10_2|RUNNING|node"]
            if now == 0:
                rows.append("10_3|RUNNING|node")
            return "\n".join(rows)

        def stats(now):
            rows = [f"NOW|{EPOCH + now}", f"10_1|1|{now}|{EPOCH + now}", f"10_2|1|8|{EPOCH}"]
            if now == 0:
                rows.append(f"10_3|1|8|{EPOCH - 30}")
            return "\n".join(rows)

        output = self.run_watch({
            SQUEUE: queue,
            SACCT: lambda now: "10_1|RUNNING|0:0\n10_2|RUNNING|0:0\n10_3|"
                                + ("RUNNING" if now == 0 else "COMPLETED") + "|0:0",
            'for j in 10_1 10_2 10_3; do scontrol -o show job "$j"; done': [
                "JobId=11 ArrayJobId=10 ArrayTaskId=1 StdOut=/runs/1.log\n"
                "JobId=12 ArrayJobId=10 ArrayTaskId=2 StdOut=/runs/2.log\n"
                "JobId=13 ArrayJobId=10 ArrayTaskId=3 StdOut=/runs/3.log"
            ],
            STAT: stats,
            "tail -c 4096 -- /runs/2.log | tr '\\r\\0' '\\n ' | tail -n 10": ["silent task"],
        }, "--slurm", 10, "--max-log-idle-sec", 60, expected=3)
        self.assertEqual(self.clock.now, 60)
        self.assertIn("Slurm job 10_2 log silent", output)
        self.assertEqual([[r[0] for r in rows] for _, rows in self.stat_requests()],
                         [["10_1", "10_2", "10_3"], ["10_1", "10_2"], ["10_1", "10_2"]])

    def test_pending_and_requeued_old_log_do_not_count_queued_time(self):
        start = "2023-11-14T22:14:50"

        def queue(now):
            if 30 <= now < 90:
                return "10|PENDING|Resources|N/A"
            return "10|RUNNING|node|" + (start if now >= 90 else "2023-11-14T22:13:20")

        output = self.run_watch({
            SQUEUE: queue,
            'for j in 10; do scontrol -o show job "$j"; done': ["JobId=10 StdOut=/runs/job.log"] * 2,
            STAT: lambda now: f"NOW|{EPOCH + now}\n10|1|100|{EPOCH - 1000}|{EPOCH + (90 if now >= 90 else 0)}",
            "tail -c 4096 -- /runs/job.log | tr '\\r\\0' '\\n ' | tail -n 10": ["old log"],
        }, "--slurm", 10, "--max-log-idle-sec", 60, expected=3)
        self.assertEqual(self.clock.now, 150)
        self.assertIn("log silent for 60.0s", output)
        self.assertEqual(self.probe_times('for j in 10; do scontrol -o show job "$j"; done'), [0, 90])
        self.assertEqual([when for when, _ in self.stat_requests()], [0, 90, 120, 150])
        self.assertEqual(self.stat_requests()[1][1][0][2], start)

    def test_reattach_uses_remote_clock_and_default_idle_limit(self):
        output = self.run_watch({
            SQUEUE: ["10|RUNNING|node|2023-11-14T00:00:00"],
            'for j in 10; do scontrol -o show job "$j"; done': ["JobId=10 StdOut=/runs/job.log"],
            STAT: ["NOW|900000\n10|1|100|896400|890000"],
            "tail -c 4096 -- /runs/job.log | tr '\\r\\0' '\\n ' | tail -n 10": ["last checkpoint"],
        }, "--slurm", 10, expected=3)
        self.assertEqual(self.clock.now, 0)
        self.assertIn("3600.0s", output)
        self.assertIn("LOG_TAIL: last checkpoint", output)

    def test_log_idle_disabled_and_nonrunning_slurm_have_no_log_probes(self):
        self.run_watch({
            SQUEUE: ["10|RUNNING|node", ""],
            SACCT: ["10|COMPLETED|0:0"],
        }, "--slurm", 10, "--job-log", "10:/runs/job.log", "--max-log-idle-sec", 0, expected=0)
        self.run_watch({
            SQUEUE: ["10|PENDING|Resources", "10|COMPLETING|node", "10|STAGE_OUT|node", ""],
            SACCT: ["10|COMPLETED|0:0"],
        }, "--slurm", 10, "--job-log", "/runs/job.log", "--max-log-idle-sec", 1, expected=0)

    def test_explicit_array_mapping_precedence_and_independent_progress(self):
        output = self.run_watch({
            SQUEUE: lambda _: "10_1|RUNNING|node\n10_2|RUNNING|node",
            SACCT: lambda _: "10_1|RUNNING|0:0\n10_2|RUNNING|0:0",
            "progress": lambda now: str(now),
            STAT: lambda now: f"NOW|{EPOCH + now}\n10_1|1|{now}|{EPOCH + now}\n10_2|1|1|{EPOCH}",
            "tail -c 4096 -- /runs/second:log | tr '\\r\\0' '\\n ' | tail -n 10": ["stalled"],
        }, "--slurm", 10, "--job-log", "10:/runs/parent.log",
            "--job-log", "10_2:/runs/second:log", "--progress-cmd", "progress",
            "--max-log-idle-sec", 30, expected=3)
        self.assertIn("Slurm job 10_2 log silent", output)
        self.assertEqual(self.stat_requests()[0][1],
                         [["10_1", "/runs/parent.log", "", ""], ["10_2", "/runs/second:log", "", ""]])

    def test_explicit_pid_and_external_logs_batched_and_pid_start_caps_idle(self):
        output = self.run_watch({
            "LC_ALL=C kill -0 20": lambda _: (0, "", ""),
            "status": lambda _: "worker|running",
            STAT: lambda now: f"NOW|{EPOCH + now}\n20|1|1|{EPOCH - 9000}|{EPOCH}\n"
                              f"worker|1|{now}|{EPOCH + now}",
            "tail -c 4096 -- /runs/pid.log | tr '\\r\\0' '\\n ' | tail -n 10": ["pid tail"],
        }, "--pid", 20, "--status-cmd", "status", "--job-log", "20:/runs/pid.log",
            "--job-log", "worker:/runs/worker.log", "--max-log-idle-sec", 30, expected=3)
        self.assertEqual(self.clock.now, 30)
        self.assertIn("PID 20 log silent", output)
        self.assertEqual(self.stat_requests()[0][1],
                         [["20", "/runs/pid.log", "", "20"], ["worker", "/runs/worker.log", "", ""]])
        self.run_watch({
            "status": ["worker|queued", "worker|running", "worker|running", "worker|running"],
            STAT: lambda now: f"NOW|{EPOCH + now}\nworker|1|10|{EPOCH - 9000}",
            "tail -c 4096 -- /runs/worker.log | tr '\\r\\0' '\\n ' | tail -n 10": ["worker tail"],
        }, "--status-cmd", "status", "--job-log", "/runs/worker.log", "--max-log-idle-sec", 60, expected=3)
        self.assertEqual(self.clock.now, 90)

    def test_missing_log_and_unavailable_tail_preserve_stalled_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            heartbeat = Path(directory) / "watch.log"
            output = self.run_watch({
                "status": lambda _: "worker|running",
                STAT: lambda now: f"NOW|{EPOCH + now}\nworker|0|0|0",
            }, "--status-cmd", "status", "--job-log", "worker:/runs/missing.log",
                "--max-log-idle-sec", 60, "--log-file", heartbeat, expected=3)
            self.assertEqual(self.clock.now, 60)
            self.assertIn("log file missing", output)
            self.assertIn("missing=30.0s", heartbeat.read_text())
            self.assertIn("LOG_TAIL: (log missing)", output)
        for failure in ((1, "", "permission denied"), (0, "", "tail: file disappeared"),
                        (255, "", "connection lost"), subprocess.TimeoutExpired("tail", 20)):
            with self.subTest(failure=failure):
                output = self.run_watch({
                    "status": ["worker|running"],
                    STAT: [f"NOW|{EPOCH}\nworker|1|1|{EPOCH - 60}"],
                    "tail -c 4096 -- /runs/worker.log | tr '\\r\\0' '\\n ' | tail -n 10": [failure],
                }, "--host", "example-host", "--status-cmd", "status", "--job-log", "worker:/runs/worker.log",
                    "--max-log-idle-sec", 60, expected=3)
                self.assertIn("LOG_TAIL: (unavailable)", output)
                self.assertEqual(self.clock.now, 0)
        output = self.run_watch({
            "status": ["worker|running"],
            STAT: [f"NOW|{EPOCH}\nworker|1|1|{EPOCH - 60}"],
            "tail -c 4096 -- /runs/worker.log | tr '\\r\\0' '\\n ' | tail -n 10": [
                subprocess.TimeoutExpired("tail", 10)],
        }, "--status-cmd", "status", "--job-log", "worker:/runs/worker.log",
            "--max-log-idle-sec", 60, "--timeout", 10, expected=3)
        self.assertIn("LOG_TAIL: (unavailable)", output)

    def test_explicit_log_stall_detected_even_if_progress_probe_fails(self):
        output = self.run_watch({
            "status": ["worker|running"],
            "progress": [(1, "", "progress temporarily unavailable")],
            STAT: [f"NOW|{EPOCH}\nworker|1|1|{EPOCH - 60}"],
            "tail -c 4096 -- /runs/worker.log | tr '\\r\\0' '\\n ' | tail -n 10": ["last line"],
        }, "--status-cmd", "status", "--job-log", "worker:/runs/worker.log",
            "--progress-cmd", "progress", "--max-log-idle-sec", 60, expected=3)
        self.assertIn("worker log silent", output)
        self.assertIn("LOG_TAIL: last line", output)

    def test_transient_stat_failures_and_future_mtime_use_monotonic_timer(self):
        output = self.run_watch({
            "status": lambda _: "worker|running",
            STAT: [f"NOW|{EPOCH}\nworker|1|1|{EPOCH + 1000}", (255, "", "connection lost"),
                   f"NOW|{EPOCH + 60}\nworker|1|1|{EPOCH + 1000}"],
            "tail -c 4096 -- /runs/worker.log | tr '\\r\\0' '\\n ' | tail -n 10": ["last line"],
        }, "--host", "example-host", "--status-cmd", "status", "--job-log", "worker:/runs/worker.log",
            "--max-log-idle-sec", 60, expected=3)
        self.assertEqual(self.clock.now, 60)
        self.assertIn("log silent for 60.0s", output)

    def test_size_or_mtime_change_resets_monotonic_idle(self):
        output = self.run_watch({
            "status": lambda _: "worker|running",
            STAT: [f"NOW|{EPOCH + now}\nworker|1|{size}|{mtime}"
                   for now, size, mtime in [(0, 1, EPOCH + 1000), (30, 2, EPOCH + 1000),
                                            (60, 2, EPOCH + 2000), (90, 2, EPOCH + 2000),
                                            (120, 2, EPOCH + 2000)]],
            "tail -c 4096 -- /runs/worker.log | tr '\\r\\0' '\\n ' | tail -n 10": ["last line"],
        }, "--status-cmd", "status", "--job-log", "worker:/runs/worker.log",
            "--max-log-idle-sec", 60, expected=3)
        self.assertEqual(self.clock.now, 120)
        self.assertIn("60.0s", output)

    def test_unavailable_auto_discovery_is_cached_and_skips_invalid_paths(self):
        for result in ((1, "", "job disappeared"), (255, "", "ssh lost"),
                       "JobId=10 StdOut=/dev/null", "JobId=10 WorkDir=/runs StdOut=%j.log",
                       "JobId=10 StdOut=", "JobId=10 WorkDir=/runs StdOut=(null)",
                       "JobId=10 StdOut=relative.log"):
            with self.subTest(result=result):
                self.run_watch({
                    SQUEUE: ["10|RUNNING|node", "10|RUNNING|node", ""],
                    SACCT: ["10|COMPLETED|0:0"],
                    'for j in 10; do scontrol -o show job "$j"; done': [result],
                }, "--host", "example-host", "--slurm", 10, "--max-log-idle-sec", 1, expected=0)
                self.assertEqual(self.probe_times('for j in 10; do scontrol -o show job "$j"; done'), [0])
                self.assertEqual(self.stat_requests(), [])

    def test_auto_log_suppressed_while_progress_advances_then_stalls(self):
        for progress_flags, progress_command in (
                (("--progress-cmd", "progress"), "progress"),
                (("--progress-file", "/runs/progress"),
                 "if [ -e /runs/progress ]; then wc -c < /runs/progress; else echo 0; fi")):
            with self.subTest(progress_flags=progress_flags):
                output = self.run_watch({
                    SQUEUE: lambda _: "10|RUNNING|node",
                    'for j in 10; do scontrol -o show job "$j"; done': ["JobId=10 StdOut=/runs/job.log"],
                    STAT: lambda now: f"NOW|{EPOCH + now}\n10|1|1|{EPOCH - 1000}",
                    progress_command: ["1", "2", "3", "3", "3"],
                    "tail -c 4096 -- /runs/job.log | tr '\\r\\0' '\\n ' | tail -n 10": ["old stdout"],
                }, "--slurm", 10, "--max-log-idle-sec", 60, "--stall-checks", 0,
                    *progress_flags, expected=3)
                self.assertEqual(self.clock.now, 120)
                self.assertIn("Slurm job 10 log silent", output)

    def test_auto_log_suppressed_by_active_throughput_guard(self):
        self.run_watch({
            SQUEUE: ["10|RUNNING|node"] * 3 + [""],
            SACCT: ["10|COMPLETED|0:0"],
            'for j in 10; do scontrol -o show job "$j"; done': ["JobId=10 StdOut=/runs/job.log"],
            STAT: lambda now: f"NOW|{EPOCH + now}\n10|1|1|{EPOCH - 1000}",
            "progress": ["0", "0", "0"],
        }, "--slurm", 10, "--max-log-idle-sec", 10, "--progress-cmd", "progress",
            "--max-sec-per-step", 150, expected=0)
        self.assertEqual(self.clock.now, 90)

    def test_log_cli_validation(self):
        for limit in ("-1", "nan", "inf", "-inf"):
            with self.subTest(limit=limit):
                self.assertIn("--max-log-idle-sec", self.assert_cli_error(
                    "--pid", 20, "--max-log-idle-sec=" + limit))
        self.assertIn("single target", self.assert_cli_error("--pid", "20,21", "--job-log", "worker.log"))
        self.assertIn("single target", self.assert_cli_error("--pid", 20, "--status-cmd", "status",
                                                            "--job-log", "worker.log"))
        for mapping in ("", ":worker.log", "worker:"):
            self.assertIn("--job-log", self.assert_cli_error("--pid", 20, "--job-log", mapping))
        with mock.patch.object(watch_job, "probe",
                               return_value=subprocess.CompletedProcess([], 0, "a|running\nb|running", "")):
            self.assertIn("single target", self.assert_cli_error("--status-cmd", "status",
                                                                "--job-log", "worker.log"))

    def test_truncation_with_tiny_allowances(self):
        for allowance in range(-1, 4):
            self.assertLessEqual(len(watch_job.truncate("abcdefghij", allowance)), max(0, allowance))

    def test_portable_stat_and_tail_commands_with_real_files(self):
        args = SimpleNamespace(host=None, deadline=None, ssh_timeout=20)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "log with 'quotes' and spaces"
            data = b"x" * 5000 + b"\n" + b"old\n" * 10 + b"last\rline\0end\n"
            path.write_bytes(data)
            os.utime(path, (EPOCH, EPOCH))
            # Supply portable ps output without depending on access to the host process table.
            ps = Path(directory) / "ps"
            ps.write_text("#!/bin/sh\necho '20 Tue Nov 14 22:13:20 2023'\n")
            ps.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": directory + os.pathsep + os.environ["PATH"], "TZ": "UTC"}):
                _, stats = watch_job.log_stats(args, [
                    ["10", str(path), "1970-01-01T00:01:00+00:00", ""],
                    ["missing", str(path) + ".missing", "", ""],
                    ["pid", str(path), "", "20"],
                ], self.fail)
            self.assertEqual(stats["10"], (True, len(data), EPOCH, 60.0))
            self.assertEqual(stats["missing"], (False, 0, 0, None))
            self.assertEqual(stats["pid"][3], EPOCH)
            heartbeats = []
            snippet = watch_job.LogSilenceGuard(args).tail(str(path), heartbeats.append)
            self.assertEqual(len(heartbeats), 10)
            self.assertTrue(snippet.endswith("last line end"))
            self.assertNotIn("x" * 100, snippet)


if __name__ == "__main__":
    unittest.main()
