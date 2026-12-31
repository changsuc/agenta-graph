#!/usr/bin/env python3
"""Watch Slurm allocations, PIDs and external jobs without modifying them."""

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
import shlex
import signal
import subprocess
import time


FAILURE_STATES = {
    "FAILED", "TIMEOUT", "OUT_OF_MEMORY", "CANCELLED", "NODE_FAIL",
    "BOOT_FAIL", "DEADLINE", "PREEMPTED", "REVOKED", "SPECIAL_EXIT",
}
RUNNING_STATES = {"RUNNING", "COMPLETING", "STAGE_OUT"}
EXTERNAL_STATES = {
    **dict.fromkeys(("queued", "pending", "starting"), "queued"),
    "running": "running",
    **dict.fromkeys(("completed", "succeeded", "succeed"), "completed"),
    **dict.fromkeys(("failed", "stopped", "preempted", "cancelled", "canceled", "error", "unknown"), "failed"),
}
SUMMARY_MAX_CHARS = 1500


class ProbeError(Exception):
    def __init__(self, message, ssh_error=False):
        super().__init__(message)
        self.ssh_error = ssh_error


class WatchTimeout(Exception):
    pass


def probe(args, command, allow_failure=False, *, remote=True):
    host = args.host if remote else None
    if host:
        argv = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
            "--", host, command,
        ]
    else:
        argv = ["sh", "-c", command]
    remaining = args.deadline - time.monotonic() if args.deadline is not None else args.ssh_timeout
    if remaining <= 0:
        raise WatchTimeout
    try:
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, errors="replace", start_new_session=True) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=min(args.ssh_timeout, remaining))
            except subprocess.TimeoutExpired:
                # Bound the probe process group, never the monitored PID or job.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
        result = subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired as exc:
        if args.deadline is not None and remaining <= args.ssh_timeout:
            raise WatchTimeout from exc
        raise ProbeError(f"Probe {command!r}: {exc}", ssh_error=bool(host)) from exc
    except OSError as exc:
        raise ProbeError(f"Probe {command!r}: {exc}", ssh_error=bool(host)) from exc
    if host and result.returncode == 255:
        raise ProbeError(f"SSH to {host}: {result.stderr.strip() or 'exit 255'}", ssh_error=True)
    if result.returncode and not allow_failure:
        raise ProbeError(f"Probe {command!r} exited {result.returncode}: {result.stderr.strip()}")
    return result


def external_states(args, previous, heartbeat):
    output = probe(args, args.status_cmd, remote=args.status_remote).stdout
    states = {}
    failure = ""
    for line in output.splitlines():
        if not line.strip():
            continue
        fields = line.split("|", 2)
        if len(fields) < 2:
            raise ProbeError(f"Unexpected status command row: {line!r}")
        job, raw_state = (part.strip() for part in fields[:2])
        state = EXTERNAL_STATES.get(raw_state.lower())
        if not job or state is None or job in states:
            raise ProbeError(f"Unexpected status command row: {line!r}")
        states[job] = state
        if state == "failed" and not failure:
            detail = fields[2].strip() if len(fields) == 3 else ""
            failure = f"EXTERNAL_FAILURE: job={job} state={raw_state} {detail}".rstrip()
    if not states:
        raise ProbeError("Status command returned no job rows")
    missing = [job for job, state in previous.items() if job not in states and state != "completed"]
    if missing and not failure:
        raise ProbeError(f"Status command omitted unfinished jobs: {', '.join(missing)}")
    # Finished jobs may disappear from an orchestrator's listing.
    states = {**previous, **states}
    heartbeat(f"EXTERNAL_STATES: {format_counts(Counter(states.values()))} | "
              + "; ".join(output.splitlines()))
    return states, failure


def slurm_state(args, job_id, heartbeat):
    job = shlex.quote(job_id)
    result = probe(args, f'squeue -h -j {job} -o "%i|%T|%R"', allow_failure=True)
    if result.returncode and "Invalid job id specified" not in result.stderr:
        raise ProbeError(f"squeue exited {result.returncode}: {result.stderr.strip()}")
    queue = result.stdout.strip()
    queue_state = None
    queue_counts = Counter()
    if queue:
        heartbeat("SLURM_QUEUE: " + "; ".join(queue.splitlines()))
        has_child_allocations = False
        for line in queue.splitlines():
            fields = line.split("|", 2)
            if len(fields) != 3:
                raise ProbeError(f"Unexpected squeue row: {line!r}")
            state = fields[1].strip()
            state = state.split()[0].rstrip("+") if state else "UNKNOWN"
            reason = fields[2].strip()
            queue_counts[state] += 1
            if state in FAILURE_STATES:
                return "failed", queue_counts, f"SLURM_FAILURE: job={fields[0]} state={state} reason={reason}"
            if state == "PENDING" and "DependencyNeverSatisfied" in reason:
                return "failed", queue_counts, f"SLURM_FAILURE: job={fields[0]} state={state} reason={reason}"
            has_child_allocations = has_child_allocations or fields[0].strip() != job_id
        queue_state = "running" if any(state in RUNNING_STATES for state in queue_counts) else "queued"
        if not has_child_allocations:
            return queue_state, queue_counts, ""
        # Some array tasks may have left the queue while siblings are still active.
        # Inspect accounting for failed allocations without ending a live array early.

    accounting = probe(args, f"sacct -n -P -j {job} --format=JobIDRaw,State,ExitCode").stdout
    rows = []
    for line in accounting.splitlines():
        if not line.strip():
            continue
        fields = line.split("|")
        if len(fields) < 3:
            raise ProbeError(f"Unexpected sacct row: {line!r}")
        allocation, state, exit_code = (field.strip() for field in fields[:3])
        # Job steps (.batch, .extern, .0) are not separate allocations.
        if not allocation or "." in allocation:
            continue
        state = state.split()[0].rstrip("+") if state else "UNKNOWN"
        rows.append((allocation, state, exit_code))
    if not rows:
        heartbeat(f"SLURM_ACCOUNTING: job={job_id} awaiting allocation records")
        if queue_state:
            return queue_state, queue_counts, ""
        return "accounting", Counter({"ACCOUNTING": 1}), ""

    counts = Counter(state for _, state, _ in rows)
    heartbeat(f"SLURM_STATES: job={job_id} {format_counts(counts)}")
    for allocation, state, exit_code in rows:
        if state in FAILURE_STATES or (exit_code and exit_code != "0:0"):
            return "failed", counts, f"SLURM_FAILURE: job={allocation} state={state} exit={exit_code}"
    if queue_state:
        return queue_state, queue_counts, ""
    if all(state == "COMPLETED" and exit_code == "0:0" for _, state, exit_code in rows):
        return "completed", counts, ""
    return "accounting", counts, ""


def format_counts(counts):
    return ", ".join(f"{state}={count}" for state, count in sorted(counts.items()))


def one_line(value):
    return " ".join(value.splitlines())


def progress_value(args):
    values = []
    if args.progress_cmd:
        values.append(probe(args, args.progress_cmd).stdout.strip())
    if args.progress_file:
        path = shlex.quote(args.progress_file)
        values.append(probe(args, f"if [ -e {path} ]; then wc -c < {path}; else echo 0; fi").stdout.strip())
    return tuple(values) if values else None


def numeric_progress(value):
    """Parse a finite scalar or a set of unique, finite keyed step counts."""
    tokens = value.split()
    values = {}
    if len(tokens) == 1 and "=" not in tokens[0]:
        values["default"] = float(tokens[0])
    else:
        for token in tokens:
            key, separator, number = token.partition("=")
            if not key or not separator or key in values:
                raise ValueError("Expected unique key=number pairs")
            values[key] = float(number)
    if not values or not all(math.isfinite(step) for step in values.values()):
        raise ValueError("Expected finite numeric progress")
    return values


@dataclass
class StepProgress:
    anchor_step: float
    anchor_ts: float
    last_step: float
    last_advance_ts: float
    warmup_remaining: float
    sec_per_step: float = 0.0


class ThroughputGuard:
    def __init__(self, args):
        self.limit = args.max_sec_per_step
        self.warmup = args.warmup_steps
        self.window = args.slow_window_steps
        self.streams = {}
        self.active_time = 0.0
        self.last_active_ts = None
        self.measurement = "(unavailable)"

    def pause(self):
        # Only count time between consecutive successful running observations.
        self.last_active_ts = None

    def observe(self, values, now, heartbeat):
        if self.last_active_ts is not None:
            self.active_time += now - self.last_active_ts
        self.last_active_ts = now
        now = self.active_time
        # A stream no longer reported by the progress command has no observation.
        self.streams = {key: state for key, state in self.streams.items() if key in values}
        for key, step in values.items():
            state = self.streams.get(key)
            if state is None or step < state.last_step:
                if state is not None:
                    heartbeat(f"PROGRESS_RESET: {key} {state.last_step:g} -> {step:g}")
                self.streams[key] = StepProgress(step, now, step, now, self.warmup)
                continue

            advance = step - state.last_step
            if advance > 0:
                state.sec_per_step = (now - state.last_advance_ts) / advance
                state.last_advance_ts = now
                state.last_step = step
                if state.warmup_remaining > 0:
                    state.warmup_remaining -= advance
                    if state.warmup_remaining <= 0:
                        state.anchor_step, state.anchor_ts = step, now

            drought = now - state.last_advance_ts
            if drought > self.window * self.limit:
                self.measurement = f"{drought:.1f}s (lower bound, key={key})"
                return f"No progress for {key} in {drought:.1f}s of running time. Job left untouched."

            steps = step - state.anchor_step
            if state.warmup_remaining <= 0 and steps >= self.window:
                rate = (now - state.anchor_ts) / steps
                state.sec_per_step = rate
                if rate > self.limit:
                    self.measurement = f"{rate:.1f}s (key={key})"
                    return (f"Slow throughput for {key}: {rate:.1f}s/step over {steps:g} steps "
                            f"(limit {self.limit:g}s/step). Job left untouched.")
                state.anchor_step, state.anchor_ts = step, now

        key, state = max(self.streams.items(), key=lambda item: item[1].sec_per_step)
        self.measurement = (f"{state.sec_per_step:.1f}s (key={key})"
                            if state.sec_per_step else "(unavailable)")
        return ""


def load_or_init_budget_start(state_path):
    now = time.time()
    if not state_path:
        return now
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("first_started_epoch"), (int, float)):
            return float(data["first_started_epoch"])
    except (OSError, ValueError, TypeError):
        pass
    payload = {
        "first_started_epoch": now,
        "first_started_utc": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
    }
    try:
        parent = os.path.dirname(os.path.abspath(state_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{state_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, state_path)
    except OSError as exc:
        raise ProbeError(f"Cannot persist budget state {state_path!r}: {exc}") from exc
    return now


def notify(command, status, exit_code, summary):
    env = dict(os.environ, WATCH_STATUS=status, WATCH_EXIT_CODE=str(exit_code), WATCH_SUMMARY=summary)
    subprocess.run(["sh", "-c", command], env=env, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=True)


def watch(args, log=None):
    started = time.monotonic()
    args.deadline = started + args.timeout if args.timeout else None
    slurm = {job: ("unknown", Counter({"UNKNOWN": 1})) for job in args.slurm}
    pids = {pid: "unknown" for pid in args.pid}
    external = {}
    throughput = ThroughputGuard(args) if args.max_sec_per_step is not None else None
    last_progress = None
    previous_progress = None
    unchanged = {}
    ssh_failures = 0
    probe_failures = 0
    status_failures = 0

    def heartbeat(message):
        if args.verbose:
            print(message, flush=True)
        if log is not None:
            timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            print(f"{timestamp} {one_line(message)}", file=log, flush=True)

    def finish(status, message):
        lines = [f"ELAPSED: {time.monotonic() - started:.1f}s"]
        if slurm:
            counts = Counter()
            for _, states in slurm.values():
                counts.update(states)
            targets = ", ".join(f"{job}={state}" for job, (state, _) in slurm.items())
            lines.append(one_line(f"SLURM_STATES: {format_counts(counts)} | targets: {targets}"))
        if pids:
            targets = ", ".join(f"{pid}={state}" for pid, state in pids.items())
            lines.append(f"PID_STATES: {format_counts(Counter(pids.values()))} | targets: {targets}")
        if args.status_cmd:
            targets = ", ".join(f"{job}={state}" for job, state in external.items())
            counts = format_counts(Counter(external.values())) or "(unavailable)"
            lines.append(one_line(f"EXTERNAL_STATES: {counts} | targets: {targets}"))
        progress = " | ".join(last_progress) if last_progress is not None else "(unavailable)"
        if throughput is not None:
            lines.append(f"SEC_PER_STEP: {one_line(throughput.measurement)}")
        lines.extend([f"LAST_PROGRESS: {one_line(progress)}", f"DETAIL: {one_line(message)}", f"STATUS: {status}"])
        if not args.verbose and sum(len(line) + 1 for line in lines) > SUMMARY_MAX_CHARS:
            if log is not None:
                for line in lines:
                    heartbeat(line)
            notice = "[Summary truncated. See --log-file for full details.]" if log is not None else (
                "[Summary truncated. Use --log-file to capture full details.]"
            )
            # Each field retains a share of the budget, including the final status.
            budget = SUMMARY_MAX_CHARS - len(notice) - len(lines) - 1
            for index, line in enumerate(lines):
                allowance = budget // (len(lines) - index)
                if len(line) > allowance:
                    lines[index] = line[:allowance - 3] + "..."
                budget -= len(lines[index])
            lines.insert(-1, notice)
        exit_code = {
            "completed": 0,
            "failed": 1,
            "timeout": 2,
            "stalled": 3,
            "ssh_error": 4,
            "core_ready": 5,
            "budget_exceeded": 6,
            "slow_throughput": 7,
        }[status]
        summary = "\n".join(lines)
        if args.notify_cmd:
            try:
                notify(args.notify_cmd, status, exit_code, summary)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                heartbeat(f"NOTIFY_FAILURE: {exc}")
        print(summary, flush=True)
        return exit_code

    budget_start = None
    budget_seconds = args.budget_hours * 3600.0 if args.budget_hours else None
    if args.budget_hours or args.state:
        try:
            budget_start = load_or_init_budget_start(args.state)
        except ProbeError as exc:
            return finish("failed", f"Budget state error: {exc}")

    while True:
        try:
            for job, (state, _) in slurm.items():
                if state == "completed":
                    continue
                probing = f"Slurm job {job}"
                state, counts, failure = slurm_state(args, job, heartbeat)
                slurm[job] = state, counts
                if failure:
                    return finish("failed", f"{failure}. Inspect the job logs.")
            for pid, state in pids.items():
                if state == "exited":
                    continue
                probing = f"PID {pid}"
                result = probe(args, f"LC_ALL=C kill -0 {pid}", allow_failure=True)
                if result.returncode == 0 or "Operation not permitted" in result.stderr:
                    pids[pid] = "alive"
                elif result.returncode == 1 and (not result.stderr.strip() or "No such process" in result.stderr):
                    pids[pid] = "exited"
                else:
                    raise ProbeError(
                        f"Unexpected kill -0 {pid} exit {result.returncode}: {result.stderr.strip()}"
                    )
                heartbeat(f"PID: {pid} {pids[pid]}")

            if args.status_cmd:
                probing = "external status command"
                external, failure = external_states(args, external, heartbeat)
                status_failures = 0
                if failure:
                    return finish("failed", f"{failure}. Inspect the job logs.")

            active_jobs = [job for job, (state, _) in slurm.items() if state == "running"]
            active_pids = [pid for pid, state in pids.items() if state == "alive"]
            active_external = [job for job, state in external.items() if state == "running"]
            incomplete = [state for state, _ in slurm.values() if state != "completed"]
            incomplete.extend(state for state in external.values() if state != "completed")
            all_done = not incomplete and not active_pids
            if all_done and not (pids and args.ready_cmd):
                detail = ("All monitored jobs completed or PIDs exited." if args.status_cmd else
                          "All monitored allocations completed or PIDs exited.")
                return finish("completed", detail)

            if args.ready_cmd:
                probing = "core readiness check"
                ready = probe(args, args.ready_cmd, allow_failure=True)
                if ready.returncode == 0:
                    detail = one_line(ready.stdout.strip()) or "Core readiness check passed."
                    suffix = "" if all_done else "; long-tail jobs left running"
                    return finish("core_ready", f"CORE_READY: {detail}. Advance mainline now{suffix}.")
                if ready.returncode in (126, 127):
                    return finish("failed", f"Ready command not executable/found (exit {ready.returncode}): {ready.stderr.strip()}")
                if all_done:
                    return finish("failed", "All monitored targets ended, but the readiness check did not pass; "
                                  "PID exit status is unknown. Inspect the job logs.")

            if budget_seconds is not None and (time.time() - budget_start) >= budget_seconds:
                elapsed_h = (time.time() - budget_start) / 3600.0
                return finish(
                    "budget_exceeded",
                    f"BUDGET_EXCEEDED: {elapsed_h:.2f}h >= {args.budget_hours:g}h cumulative wall budget. "
                    "Pause mechanical retries and escalate (demote to background / accelerate / cancel). Job left untouched.",
                )

            # Queued-only allocations (with no live PIDs) do not advance progress or count as stalled.
            if active_jobs or active_pids or active_external:
                active = ([f"Slurm job {job}" for job in active_jobs] + [f"PID {pid}" for pid in active_pids]
                          + [f"External job {job}" for job in active_external])
                probing = "progress for " + ", ".join(active)
                progress = progress_value(args)
                if progress is not None:
                    # The configured progress signal is shared. Newly active targets
                    # get their own baseline instead of inheriting another job's stall count.
                    unchanged = {
                        target: unchanged.get(target, -1) + 1 if progress == previous_progress else 0
                        for target in active
                    }
                    last_progress = previous_progress = progress
                    longest = max(unchanged.values())
                    heartbeat(f"PROGRESS: {' | '.join(progress)} | unchanged={longest}/{args.stall_checks}")
                    if throughput is not None:
                        try:
                            values = numeric_progress(progress[0])
                        except ValueError as exc:
                            return finish("failed", f"Invalid numeric --progress-cmd output: {exc}. "
                                          "Expected a number or key=number pairs for --max-sec-per-step.")
                        inactive_keys = (
                            {job for job, (state, _) in slurm.items() if state != "running"}
                            | {str(pid) for pid, state in pids.items() if state != "alive"}
                            | {job for job, state in external.items() if state != "running"}
                        )
                        active_values = {key: val for key, val in values.items() if key not in inactive_keys}
                        if active_values:
                            slow = throughput.observe(active_values, time.monotonic(), heartbeat)
                            if slow:
                                return finish("slow_throughput", slow)
                        else:
                            throughput.pause()
                    elif args.stall_checks and longest >= args.stall_checks:
                        stalled = ", ".join(target for target, count in unchanged.items() if count >= args.stall_checks)
                        return finish("stalled", f"Unchanged progress for {stalled} ({longest}/{args.stall_checks}). "
                                      "Check CPU/GPU contention, infinite loops or blocked I/O. Job left untouched.")
            else:
                previous_progress = None
                unchanged.clear()
                if throughput is not None:
                    throughput.pause()
            ssh_failures = 0
            probe_failures = 0
        except WatchTimeout:
            return finish("timeout", f"Watch deadline reached during a probe ({probing}); job state may be unknown; job left untouched.")
        except ProbeError as exc:
            previous_progress = None
            unchanged.clear()
            if throughput is not None:
                throughput.pause()
            if probing == "external status command":
                status_failures += 1
                heartbeat(f"PROBE_FAILURE: {status_failures}/{args.ssh_fail_limit} | {probing} | {exc}")
                if status_failures >= args.ssh_fail_limit:
                    return finish("ssh_error", f"External status probe failed ({probing}): {exc}; job state is unknown.")
            elif not exc.ssh_error:
                probe_failures += 1
                heartbeat(f"PROBE_FAILURE: {probe_failures}/{args.ssh_fail_limit} | {probing} | {exc}")
                if probe_failures >= args.ssh_fail_limit:
                    return finish("failed", f"Monitoring probe failed ({probing}): {exc}")
            else:
                ssh_failures += 1
                heartbeat(f"SSH_FAILURE: {ssh_failures}/{args.ssh_fail_limit} | {probing} | {exc}")
                if ssh_failures >= args.ssh_fail_limit:
                    return finish("ssh_error", f"SSH communication failed ({probing}): {exc}; job state is unknown. Check connectivity.")

        remaining = args.deadline - time.monotonic() if args.deadline is not None else args.poll
        if remaining <= 0:
            return finish("timeout", "Watch deadline reached; job left untouched. Resume watching if needed.")
        time.sleep(min(args.poll, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", help="SSH host (default: local)")
    parser.add_argument("--slurm", action="append", default=[], help="Slurm job or array IDs (repeat or comma-separate)")
    parser.add_argument("--pid", action="append", default=[], help="PIDs to monitor (repeat or comma-separate)")
    parser.add_argument("--status-cmd", help="External job status command emitting id|state[|detail] rows (default: local)")
    parser.add_argument("--status-remote", action="store_true", help="Run --status-cmd on --host when specified")
    parser.add_argument("--progress-cmd", help="Shell command that prints a stable progress value")
    parser.add_argument("--progress-file", help="Progress file measured in bytes (missing file counts as zero)")
    parser.add_argument("--max-sec-per-step", type=float, help="Numeric progress throughput limit in seconds per step (exit 7)")
    parser.add_argument("--warmup-steps", type=int, default=1, help="Step increments before measuring sustained throughput")
    parser.add_argument("--slow-window-steps", type=int, default=3, help="Steps per throughput window")
    parser.add_argument("--ready-cmd", help="Shell command returning exit 0 when core deliverables are ready (early wakeup, exit 5)")
    parser.add_argument("--notify-cmd", help="Local shell command invoked at exit with WATCH_STATUS, WATCH_EXIT_CODE and WATCH_SUMMARY")
    parser.add_argument("--budget-hours", type=float, default=0, help="Cumulative wall-clock budget in hours before escalation (exit 6; 0 = disabled)")
    parser.add_argument("--state", help="Optional JSON state path to persist cumulative budget start across watcher restarts")
    parser.add_argument("--poll", "--interval", dest="poll", type=float, default=30)
    parser.add_argument("--timeout", "--deadline", dest="timeout", type=float, default=1800, help="Watch deadline in seconds (0 = unlimited)")
    parser.add_argument("--stall-checks", "--stall-intervals", "--stall-polls", dest="stall_checks", type=int, default=3,
                        help="Unchanged progress intervals (0 = disabled; superseded by numeric throughput guard)")
    parser.add_argument("--ssh-fail-limit", type=int, default=3)
    parser.add_argument("--ssh-timeout", type=float, default=20, help="Hard timeout per probe in seconds")
    parser.add_argument("--verbose", action="store_true", help="Print polling heartbeats to stdout")
    parser.add_argument("--log-file", help="Append timestamped polling heartbeats to this file")
    args = parser.parse_args()
    args.slurm = list(dict.fromkeys(job.strip() for group in args.slurm for job in group.split(",")))
    if "" in args.slurm:
        parser.error("--slurm requires nonempty job IDs")
    try:
        args.pid = list(dict.fromkeys(int(pid) for group in args.pid for pid in group.split(",")))
    except ValueError:
        parser.error("--pid requires positive integers")
    if any(pid <= 0 for pid in args.pid):
        parser.error("--pid must be positive")
    if not args.slurm and not args.pid and not args.status_cmd:
        parser.error("specify --slurm, --pid or --status-cmd")
    if args.max_sec_per_step is not None:
        if not math.isfinite(args.max_sec_per_step) or args.max_sec_per_step <= 0:
            parser.error("--max-sec-per-step must be a positive finite number")
        if not args.progress_cmd:
            parser.error("--max-sec-per-step requires --progress-cmd")
    if args.warmup_steps < 0 or args.slow_window_steps <= 0:
        parser.error("--warmup-steps must be nonnegative and --slow-window-steps must be positive")
    if args.poll <= 0 or args.ssh_timeout <= 0 or args.ssh_fail_limit <= 0:
        parser.error("--poll, --ssh-timeout and --ssh-fail-limit must be positive")
    if args.timeout < 0 or args.stall_checks < 0 or args.budget_hours < 0:
        parser.error("--timeout, --stall-checks and --budget-hours must be nonnegative")
    if args.log_file:
        with open(args.log_file, "a", encoding="utf-8") as log:
            return watch(args, log)
    return watch(args)


if __name__ == "__main__":
    raise SystemExit(main())
