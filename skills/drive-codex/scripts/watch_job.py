#!/usr/bin/env python3
"""Watch Slurm allocations and PIDs without modifying monitored jobs."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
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
SUMMARY_MAX_CHARS = 1500


class ProbeError(Exception):
    def __init__(self, message, ssh_error=False):
        super().__init__(message)
        self.ssh_error = ssh_error


class WatchTimeout(Exception):
    pass


def probe(args, command, allow_failure=False):
    if args.host:
        argv = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
            "--", args.host, command,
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
        raise ProbeError(f"Probe {command!r}: {exc}", ssh_error=bool(args.host)) from exc
    except OSError as exc:
        raise ProbeError(f"Probe {command!r}: {exc}", ssh_error=bool(args.host)) from exc
    if args.host and result.returncode == 255:
        raise ProbeError(f"SSH to {args.host}: {result.stderr.strip() or 'exit 255'}", ssh_error=True)
    if result.returncode and not allow_failure:
        raise ProbeError(f"Probe {command!r} exited {result.returncode}: {result.stderr.strip()}")
    return result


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


def watch(args, log=None):
    started = time.monotonic()
    args.deadline = started + args.timeout if args.timeout else None
    slurm = {job: ("unknown", Counter({"UNKNOWN": 1})) for job in args.slurm}
    pids = {pid: "unknown" for pid in args.pid}
    last_progress = None
    previous_progress = None
    unchanged = {}
    ssh_failures = 0
    probe_failures = 0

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
        progress = " | ".join(last_progress) if last_progress is not None else "(unavailable)"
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
        print("\n".join(lines), flush=True)
        return {
            "completed": 0,
            "failed": 1,
            "timeout": 2,
            "stalled": 3,
            "ssh_error": 4,
            "core_ready": 5,
            "budget_exceeded": 6,
        }[status]

    if args.budget_hours:
        try:
            budget_start = load_or_init_budget_start(args.state)
        except ProbeError as exc:
            return finish("failed", f"Budget state error: {exc}")
        budget_seconds = args.budget_hours * 3600.0
    else:
        budget_start = None
        budget_seconds = None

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

            active_jobs = [job for job, (state, _) in slurm.items() if state == "running"]
            active_pids = [pid for pid, state in pids.items() if state == "alive"]
            incomplete = [state for state, _ in slurm.values() if state != "completed"]
            if not incomplete and not active_pids:
                return finish("completed", "All monitored allocations completed or PIDs exited.")

            if args.ready_cmd:
                probing = "core readiness check"
                ready = probe(args, args.ready_cmd, allow_failure=True)
                if ready.returncode == 0:
                    detail = one_line(ready.stdout.strip()) or "Core readiness check passed."
                    return finish("core_ready", f"CORE_READY: {detail}. Advance mainline now; long-tail jobs left running.")
                if ready.returncode in (126, 127):
                    return finish("failed", f"Ready command not executable/found (exit {ready.returncode}): {ready.stderr.strip()}")

            if budget_seconds is not None and (time.time() - budget_start) >= budget_seconds:
                elapsed_h = (time.time() - budget_start) / 3600.0
                return finish(
                    "budget_exceeded",
                    f"BUDGET_EXCEEDED: {elapsed_h:.2f}h >= {args.budget_hours:g}h cumulative wall budget. "
                    "Pause mechanical retries and escalate (demote to background / accelerate / cancel). Job left untouched.",
                )

            # Queued-only allocations (with no live PIDs) do not advance progress or count as stalled.
            if active_jobs or active_pids:
                active = [f"Slurm job {job}" for job in active_jobs] + [f"PID {pid}" for pid in active_pids]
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
                    if args.stall_checks and longest >= args.stall_checks:
                        stalled = ", ".join(target for target, count in unchanged.items() if count >= args.stall_checks)
                        return finish("stalled", f"Unchanged progress for {stalled} ({longest}/{args.stall_checks}). "
                                      "Check CPU/GPU contention, infinite loops or blocked I/O. Job left untouched.")
            else:
                previous_progress = None
                unchanged.clear()
            ssh_failures = 0
            probe_failures = 0
        except WatchTimeout:
            return finish("timeout", f"Watch deadline reached during a probe ({probing}); job state may be unknown; job left untouched.")
        except ProbeError as exc:
            if not exc.ssh_error:
                probe_failures += 1
                previous_progress = None
                unchanged.clear()
                heartbeat(f"PROBE_FAILURE: {probe_failures}/{args.ssh_fail_limit} | {probing} | {exc}")
                if probe_failures >= args.ssh_fail_limit:
                    return finish("failed", f"Monitoring probe failed ({probing}): {exc}")
            else:
                ssh_failures += 1
                previous_progress = None
                unchanged.clear()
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
    parser.add_argument("--progress-cmd", help="Shell command that prints a stable progress value")
    parser.add_argument("--progress-file", help="Progress file measured in bytes (missing file counts as zero)")
    parser.add_argument("--ready-cmd", help="Shell command returning exit 0 when core deliverables are ready (early wakeup, exit 5)")
    parser.add_argument("--budget-hours", type=float, default=0, help="Cumulative wall-clock budget in hours before escalation (exit 6; 0 = disabled)")
    parser.add_argument("--state", help="Optional JSON state path to persist cumulative budget start across watcher restarts")
    parser.add_argument("--poll", "--interval", dest="poll", type=float, default=30)
    parser.add_argument("--timeout", "--deadline", dest="timeout", type=float, default=1800, help="Watch deadline in seconds (0 = unlimited)")
    parser.add_argument("--stall-checks", "--stall-intervals", dest="stall_checks", type=int, default=3, help="Unchanged progress intervals (0 = disabled)")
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
    if not args.slurm and not args.pid:
        parser.error("specify --slurm or --pid")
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
