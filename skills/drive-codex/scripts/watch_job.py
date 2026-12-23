#!/usr/bin/env python3
"""Watch a Slurm allocation or PID without modifying the monitored job."""

import argparse
from collections import Counter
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


def slurm_state(args):
    job = shlex.quote(args.slurm)
    result = probe(args, f'squeue -h -j {job} -o "%i|%T|%R"', allow_failure=True)
    if result.returncode and "Invalid job id specified" not in result.stderr:
        raise ProbeError(f"squeue exited {result.returncode}: {result.stderr.strip()}")
    queue = result.stdout.strip()
    if queue:
        print("SLURM_QUEUE: " + "; ".join(queue.splitlines()), flush=True)
        running = False
        for line in queue.splitlines():
            fields = line.split("|", 2)
            if len(fields) != 3:
                raise ProbeError(f"Unexpected squeue row: {line!r}")
            state = fields[1].strip()
            state = state.split()[0].rstrip("+") if state else "UNKNOWN"
            if state in FAILURE_STATES:
                print(f"SLURM_FAILURE: job={fields[0]} state={state} reason={fields[2]}", flush=True)
                return "failed"
            running = running or state in RUNNING_STATES
        return "running" if running else "queued"

    accounting = probe(args, f"sacct -n -P -j {job} --format=JobIDRaw,State,ExitCode").stdout
    rows = []
    for line in accounting.splitlines():
        if not line.strip():
            continue
        fields = line.split("|")
        if len(fields) < 3:
            raise ProbeError(f"Unexpected sacct row: {line!r}")
        job_id, state, exit_code = (field.strip() for field in fields[:3])
        # Job steps (.batch, .extern, .0) are not separate allocations.
        if not job_id or "." in job_id:
            continue
        state = state.split()[0].rstrip("+") if state else "UNKNOWN"
        rows.append((job_id, state, exit_code))
    if not rows:
        print("SLURM_ACCOUNTING: awaiting allocation records", flush=True)
        return "accounting"

    counts = Counter(state for _, state, _ in rows)
    print("SLURM_STATES: " + ", ".join(f"{state}={count}" for state, count in sorted(counts.items())), flush=True)
    for job_id, state, exit_code in rows:
        if state in FAILURE_STATES or (exit_code and exit_code != "0:0"):
            print(f"SLURM_FAILURE: job={job_id} state={state} exit={exit_code}", flush=True)
            return "failed"
    if all(state == "COMPLETED" and exit_code == "0:0" for _, state, exit_code in rows):
        return "completed"
    return "accounting"


def progress_value(args):
    values = []
    if args.progress_cmd:
        values.append(probe(args, args.progress_cmd).stdout.strip())
    if args.progress_file:
        path = shlex.quote(args.progress_file)
        values.append(probe(args, f"if [ -e {path} ]; then wc -c < {path}; else echo 0; fi").stdout.strip())
    return tuple(values) if values else None


def finish(status, message):
    print(f"DETAIL: {message}")
    print(f"STATUS: {status}", flush=True)
    return {"completed": 0, "failed": 1, "timeout": 2, "stalled": 3, "ssh_error": 4}[status]


def watch(args):
    args.deadline = time.monotonic() + args.timeout if args.timeout else None
    last_progress = None
    unchanged = 0
    ssh_failures = 0
    while True:
        try:
            slurm = slurm_state(args) if args.slurm else "completed"
            if slurm == "failed":
                return finish("failed", "Slurm reported a failed allocation. Inspect the job logs.")
            pid_alive = False
            if args.pid:
                result = probe(args, f"LC_ALL=C kill -0 {args.pid}", allow_failure=True)
                pid_alive = result.returncode == 0 or "Operation not permitted" in result.stderr
                print(f"PID: {args.pid} {'alive' if pid_alive else 'exited'}", flush=True)
            if slurm == "completed" and not pid_alive:
                return finish("completed", "Monitored allocation(s) completed or PID exited.")

            if slurm != "queued" and (slurm == "running" or pid_alive):
                progress = progress_value(args)
                if progress is not None:
                    unchanged = unchanged + 1 if progress == last_progress else 0
                    last_progress = progress
                    print(f"PROGRESS: {' | '.join(progress)} | unchanged={unchanged}/{args.stall_checks}", flush=True)
                    if args.stall_checks and unchanged >= args.stall_checks:
                        return finish("stalled", "Check CPU/GPU contention, infinite loops or blocked I/O. Job left untouched.")
            else:
                last_progress = None
                unchanged = 0
            ssh_failures = 0
        except WatchTimeout:
            return finish("timeout", "Watch deadline reached during a probe; job state may be unknown; job left untouched.")
        except ProbeError as exc:
            if not exc.ssh_error:
                return finish("failed", f"Monitoring probe failed: {exc}")
            ssh_failures += 1
            last_progress = None
            unchanged = 0
            print(f"SSH_FAILURE: {ssh_failures}/{args.ssh_fail_limit} | {exc}", flush=True)
            if ssh_failures >= args.ssh_fail_limit:
                return finish("ssh_error", "SSH communication failed; job state is unknown. Check connectivity.")

        remaining = args.deadline - time.monotonic() if args.deadline is not None else args.poll
        if remaining <= 0:
            return finish("timeout", "Watch deadline reached; job left untouched. Resume watching if needed.")
        time.sleep(min(args.poll, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", help="SSH host (default: local)")
    parser.add_argument("--slurm", help="Slurm job or array ID")
    parser.add_argument("--pid", type=int, help="PID to monitor")
    parser.add_argument("--progress-cmd", help="Shell command that prints a stable progress value")
    parser.add_argument("--progress-file", help="Progress file measured in bytes (missing file counts as zero)")
    parser.add_argument("--poll", type=float, default=30)
    parser.add_argument("--timeout", type=float, default=1800, help="Watch deadline in seconds (0 = unlimited)")
    parser.add_argument("--stall-checks", type=int, default=3, help="Unchanged progress intervals (0 = disabled)")
    parser.add_argument("--ssh-fail-limit", type=int, default=3)
    parser.add_argument("--ssh-timeout", type=float, default=20, help="Hard timeout per probe in seconds")
    args = parser.parse_args()
    if not args.slurm and args.pid is None:
        parser.error("specify --slurm or --pid")
    if args.pid is not None and args.pid <= 0:
        parser.error("--pid must be positive")
    if args.poll <= 0 or args.ssh_timeout <= 0 or args.ssh_fail_limit <= 0:
        parser.error("--poll, --ssh-timeout and --ssh-fail-limit must be positive")
    if args.timeout < 0 or args.stall_checks < 0:
        parser.error("--timeout and --stall-checks must be nonnegative")
    return watch(args)


if __name__ == "__main__":
    raise SystemExit(main())
