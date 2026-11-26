#!/usr/bin/env python3
"""
drive_codex.py — Drive OpenAI Codex Desktop sessions from Antigravity (Agy).

Capabilities:
  - list:     List Desktop-visible (source='vscode') Codex sessions.
  - send:     Queue a message to an existing Desktop session, wait for turn
              completion on its rollout JSONL, and print the incremental readout.
  - new:      Ask a Desktop Launcher session to create a brand-new standalone
              top-level Desktop session (source='vscode') in a target project
              directory via mcp__codex_app__create_thread, then return the new
              thread ID and its initial readout.
  - children: List subagent child threads spawned under a parent session.
"""

import argparse
import datetime as dt
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_LOCAL_READ_SESSION = _SKILLS_ROOT / "read-codex-session" / "scripts" / "read_session.py"
_LOCAL_WORKFLOW_GRAPH = _SKILLS_ROOT / "workflow-graph" / "scripts" / "workflow_graph.py"
READ_SESSION_SCRIPT = str(_LOCAL_READ_SESSION) if _LOCAL_READ_SESSION.is_file() else os.path.expanduser("~/.gemini/config/skills/read-codex-session/scripts/read_session.py")
WORKFLOW_GRAPH_SCRIPT = str(_LOCAL_WORKFLOW_GRAPH) if _LOCAL_WORKFLOW_GRAPH.is_file() else os.path.expanduser("~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py")
DEFAULT_CODEX_CANDIDATES = [
    os.environ.get("CODEX_BIN", ""),
    shutil.which("codex") or "",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def find_codex_bin() -> str:
    for cand in DEFAULT_CODEX_CANDIDATES:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    sys.exit("ERROR: codex binary not found. Set CODEX_BIN or install ChatGPT.app / codex CLI.")


def find_state_db() -> str:
    dbs = sorted(glob.glob(os.path.expanduser("~/.codex/state_*.sqlite")))
    if not dbs:
        sys.exit("ERROR: No ~/.codex/state_*.sqlite database found.")
    return dbs[-1]


def query_db(sql: str, params: Tuple = ()) -> List[Tuple]:
    db_path = find_state_db()
    con = sqlite3.connect(db_path, timeout=5)
    try:
        con.execute("PRAGMA query_only = ON")
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def git_info(cwd: str) -> Tuple[str, str]:
    if not cwd or not os.path.isdir(cwd):
        return "", ""
    try:
        b = subprocess.run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=2)
        h = subprocess.run(["git", "-C", cwd, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=2)
        return (b.stdout.strip() if b.returncode == 0 else ""), (h.stdout.strip() if h.returncode == 0 else "")
    except Exception:
        return "", ""


def append_graph_event(project_dir: str, event: Dict) -> Optional[str]:
    if not project_dir or not os.path.isdir(project_dir):
        return None
    ledger_dir = Path(project_dir) / ".agy-codex"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ledger_dir / "graph.jsonl"
    gb, gh = git_info(project_dir)
    record = {
        "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": os.path.abspath(project_dir),
        "git_branch": gb,
        "git_head": gh,
        **event,
    }
    with open(ledger_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return str(ledger_path)


def run_workflow_sync(args_list: List[str]) -> None:
    if not os.path.isfile(WORKFLOW_GRAPH_SCRIPT):
        return
    p = subprocess.run(["python3", WORKFLOW_GRAPH_SCRIPT] + args_list, capture_output=True, text=True)
    if p.returncode == 0:
        if p.stdout.strip():
            print(f"WORKFLOW: {p.stdout.strip()}")
    else:
        err = (p.stderr or p.stdout).strip()
        print(f"WORKFLOW_WARN: {err}", file=sys.stderr)


def auto_link_active_commander(project_dir: str, node_or_session_id: str) -> None:
    if not project_dir or not node_or_session_id:
        return
    wf_path = Path(project_dir) / ".agy-codex" / "workflow.json"
    if not wf_path.exists():
        return
    run_workflow_sync([
        "commander", "link",
        "--project", os.path.abspath(project_dir),
        "--id", "@active-main",
        "--manages", node_or_session_id,
    ])


def fmt_ts(ts: Optional[int]) -> str:
    if not ts:
        return "-"
    try:
        # Handle seconds vs milliseconds
        val = ts / 1000.0 if ts > 10_000_000_000 else float(ts)
        return dt.datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def resolve_desktop_thread(target: str, cwd_filter: Optional[str] = None) -> Dict[str, str]:
    """Resolve UUID, @latest, or title keyword to a Desktop (source='vscode') thread."""
    if UUID_RE.fullmatch(target.strip()):
        rows = query_db(
            "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads WHERE id = ?",
            (target.strip(),),
        )
        if not rows:
            sys.exit(f"ERROR: Thread ID not found in SQLite: {target}")
        r = rows[0]
        return {
            "id": r[0], "title": r[1] or "", "cwd": r[2] or "",
            "source": r[3] or "", "rollout_path": r[4] or "", "updated_at": fmt_ts(r[5]),
        }

    if target == "@latest":
        if cwd_filter:
            rows = query_db(
                "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
                "WHERE source = 'vscode' AND cwd = ? ORDER BY updated_at DESC LIMIT 1",
                (cwd_filter,),
            )
            if rows:
                r = rows[0]
                return {
                    "id": r[0], "title": r[1] or "", "cwd": r[2] or "",
                    "source": r[3] or "", "rollout_path": r[4] or "", "updated_at": fmt_ts(r[5]),
                }
        rows = query_db(
            "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
            "WHERE source = 'vscode' ORDER BY updated_at DESC LIMIT 1"
        )
        if not rows:
            sys.exit("ERROR: No Desktop (source='vscode') threads found.")
        r = rows[0]
        return {
            "id": r[0], "title": r[1] or "", "cwd": r[2] or "",
            "source": r[3] or "", "rollout_path": r[4] or "", "updated_at": fmt_ts(r[5]),
        }

    # Substring match on title (preferring source='vscode')
    if cwd_filter:
        rows = query_db(
            "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
            "WHERE source = 'vscode' AND cwd = ? AND title LIKE ? ORDER BY updated_at DESC LIMIT 5",
            (cwd_filter, f"%{target}%"),
        )
    else:
        rows = []
    if not rows:
        rows = query_db(
            "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
            "WHERE source = 'vscode' AND title LIKE ? ORDER BY updated_at DESC LIMIT 5",
            (f"%{target}%",),
        )
    if not rows:
        sys.exit(f"ERROR: No Desktop (source='vscode') thread matched keyword: {target!r}")
    r = rows[0]
    return {
        "id": r[0], "title": r[1] or "", "cwd": r[2] or "",
        "source": r[3] or "", "rollout_path": r[4] or "", "updated_at": fmt_ts(r[5]),
    }


def count_lines(path: str) -> int:
    if not path or not os.path.exists(path):
        return 0
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return sum(1 for _ in f)


def queue_thread_message(codex: str, tid: str, message: str, auto_open: bool = False) -> str:
    """Queue a message with `codex queue --resume`, surfacing stderr warnings."""
    p = subprocess.run(
        [codex, "queue", "--resume", "--thread", tid, "--message", message],
        capture_output=True, text=True,
    )
    if p.returncode != 0:
        sys.stderr.write((p.stdout or "") + "\n" + (p.stderr or "") + "\n")
        sys.exit(p.returncode)
    if p.stdout.strip():
        print(p.stdout.strip())
    warn = p.stderr.strip()
    if warn:
        print(f"QUEUE_WARN: {warn}", file=sys.stderr)
        if auto_open and sys.platform == "darwin":
            deep_link = f"codex://threads/{tid}"
            op = subprocess.run(["open", deep_link], capture_output=True, text=True)
            if op.returncode == 0:
                print(f"AUTO_OPEN: {deep_link}")
            else:
                print(f"AUTO_OPEN_WARN: failed to open {deep_link}: {(op.stderr or op.stdout).strip()}", file=sys.stderr)
    return warn


def wait_for_turn_complete(
    rollout_path: str,
    start_lines: int,
    timeout: int,
    poll: float = 1.5,
    start_timeout: Optional[float] = None,
) -> Tuple[bool, str, int]:
    """Wait until a task_complete or turn_aborted event appears after start_lines.

    If start_timeout is set and rollout_path shows zero new lines past start_timeout
    seconds, fail fast with status='not_started' instead of waiting the full timeout.
    """
    started_wait_at = time.time()
    deadline = started_wait_at + timeout
    last_count = start_lines
    saw_activity = False
    while time.time() < deadline:
        time.sleep(poll)
        if rollout_path and os.path.exists(rollout_path):
            with open(rollout_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            last_count = len(lines)
            if last_count > start_lines:
                saw_activity = True
                for ln in lines[start_lines:]:
                    try:
                        ev = json.loads(ln)
                    except Exception:
                        continue
                    if ev.get("type") == "event_msg":
                        ev_type = ev.get("payload", {}).get("type")
                        if ev_type in ("task_complete", "turn_aborted"):
                            return True, ev_type, last_count
        if (not saw_activity) and start_timeout is not None and start_timeout > 0:
            if (time.time() - started_wait_at) >= start_timeout:
                return False, "not_started", last_count
    return False, "timeout", last_count


def read_incremental(thread_id: str, from_line: int, show_tools: bool = True) -> str:
    if not os.path.isfile(READ_SESSION_SCRIPT):
        return f"(read_session.py not found at {READ_SESSION_SCRIPT})"
    cmd = ["python3", READ_SESSION_SCRIPT, "read", thread_id, "--from-line", str(from_line)]
    if show_tools:
        cmd.append("--show-tools")
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else (p.stdout + "\n" + p.stderr)


def load_text_arg(inline: Optional[str], file_path: Optional[str], use_stdin: bool, label: str) -> str:
    if inline is not None:
        return inline
    if file_path:
        return Path(file_path).read_text(encoding="utf-8")
    if use_stdin:
        return sys.stdin.read()
    sys.exit(f"ERROR: Must provide {label} via argument, file, or --stdin.")


def cmd_list(args: argparse.Namespace) -> None:
    clauses = ["source = 'vscode'"]
    params: List = []
    if args.cwd:
        clauses.append("cwd = ?")
        params.append(args.cwd)
    if args.query:
        clauses.append("title LIKE ?")
        params.append(f"%{args.query}%")
    where = " AND ".join(clauses)
    rows = query_db(
        f"SELECT id, updated_at, cwd, title FROM threads WHERE {where} ORDER BY updated_at DESC LIMIT ?",
        tuple(params + [args.limit]),
    )
    if not rows:
        print("No Desktop (source='vscode') threads found.")
        return
    for tid, upd, cwd, title in rows:
        short_title = (title or "(untitled)").replace("\n", " ")[:90]
        print(f"{tid} | {fmt_ts(upd)} | {cwd} | {short_title}")


def cmd_send(args: argparse.Namespace) -> None:
    codex = find_codex_bin()
    message = load_text_arg(args.message, args.message_file, args.stdin, "--message / --message-file / --stdin")
    thread = resolve_desktop_thread(args.target, cwd_filter=args.cwd)
    tid = thread["id"]
    rollout = thread["rollout_path"]
    start_lines = count_lines(rollout)

    warn = queue_thread_message(codex, tid, message, auto_open=args.auto_open)
    print(f"QUEUED -> thread={tid} | cwd={thread['cwd']} | start_line={start_lines}")
    if warn and not args.auto_open:
        print(f"HINT: If the session was evicted from Codex Desktop memory, wake it via: open \"codex://threads/{tid}\"", file=sys.stderr)

    append_graph_event(thread["cwd"], {
        "event": "turn_sent",
        "thread_id": tid,
        "parent_id": "agy-main",
        "branch": args.branch or tid[:8],
        "title": thread["title"][:80],
        "status": "running",
        "summary": message.strip().replace("\n", " ")[:160],
        "rollout_path": rollout,
    })
    auto_link_active_commander(thread["cwd"], tid)

    if args.no_wait:
        print(f"Next incremental read: --from-line {start_lines + 1}")
        return

    effective_start_timeout = args.start_timeout if (warn and args.start_timeout > 0) else None
    ok, status, total_lines = wait_for_turn_complete(
        rollout, start_lines, timeout=args.timeout, poll=args.poll, start_timeout=effective_start_timeout
    )
    if status == "not_started":
        print(f"STATUS: not_started | total_lines={total_lines} (new=0)")
        print(
            f"ERROR: Thread {tid} had no rollout activity within {effective_start_timeout}s after a queue --resume warning. "
            f"Open it in Codex Desktop to trigger the queued message: open \"codex://threads/{tid}\"",
            file=sys.stderr,
        )
        sys.exit(3)
    append_graph_event(thread["cwd"], {
        "event": "turn_done",
        "thread_id": tid,
        "parent_id": "agy-main",
        "branch": args.branch or tid[:8],
        "title": thread["title"][:80],
        "status": "done" if status == "task_complete" else status,
        "summary": f"lines {start_lines + 1}..{total_lines}",
        "rollout_path": rollout,
    })
    print(f"STATUS: {status} | total_lines={total_lines} (new={total_lines - start_lines})")
    print("=== INCREMENTAL OUTPUT ===")
    print(read_incremental(tid, start_lines + 1, show_tools=not args.no_tools))
    if not ok:
        sys.exit(2)


def cmd_new(args: argparse.Namespace) -> None:
    codex = find_codex_bin()
    prompt = load_text_arg(args.prompt, args.prompt_file, args.stdin, "--prompt / --prompt-file / --stdin")
    project_dir = os.path.abspath(args.project)
    launcher = resolve_desktop_thread(args.launcher, cwd_filter=project_dir if args.launcher == "@latest" else None)
    ltid = launcher["id"]
    lrollout = launcher["rollout_path"]
    start_lines = count_lines(lrollout)

    wait_clause = (
        "创建后不要等待该新会话执行结束，直接立刻返回新会话的 threadId 即可。"
        if args.no_wait_new
        else "创建后请调用 wait_threads 等待该新会话完成第一轮回复，再把新会话的 threadId 和回复摘要返回给我。"
    )
    title_clause = f"标题设为「{args.title}」，" if args.title else ""

    launcher_msg = (
        f"请通过 mcp__codex_app__list_projects 找到路径为 `{project_dir}` 的项目 projectId，"
        f"然后直接调用 mcp__codex_app__create_thread 在该项目下（使用 target={{type:\"project\", projectId:...}}，不要用 projectless）"
        f"新建一个独立的顶级 Codex 会话，{title_clause}"
        f"初始 prompt 原样发送以下内容：\n\n"
        f"<<<INITIAL_PROMPT>>>\n{prompt}\n<<<END_INITIAL_PROMPT>>>\n\n"
        f"{wait_clause}"
    )

    warn = queue_thread_message(codex, ltid, launcher_msg, auto_open=args.auto_open)
    print(f"LAUNCHER_QUEUED -> launcher={ltid} | project={project_dir}")
    if warn and not args.auto_open:
        print(f"HINT: If the launcher session was evicted from Codex Desktop memory, wake it via: open \"codex://threads/{ltid}\"", file=sys.stderr)
    effective_start_timeout = args.start_timeout if (warn and args.start_timeout > 0) else None
    ok, status, total_lines = wait_for_turn_complete(
        lrollout, start_lines, timeout=args.timeout, poll=args.poll, start_timeout=effective_start_timeout
    )
    print(f"LAUNCHER_STATUS: {status} | total_lines={total_lines}")
    if status == "not_started":
        print(
            f"ERROR: Launcher thread {ltid} had no rollout activity within {effective_start_timeout}s after a queue --resume warning. "
            f"Open it in Codex Desktop to trigger the queued message: open \"codex://threads/{ltid}\"",
            file=sys.stderr,
        )
        sys.exit(3)

    inc = read_incremental(ltid, start_lines + 1, show_tools=True)
    # Extract candidate new UUIDs (excluding launcher ID and project UUIDs)
    found_uuids = [u for u in UUID_RE.findall(inc) if u.lower() != ltid.lower()]
    new_thread = None
    for cand in reversed(found_uuids):
        rows = query_db(
            "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads WHERE id = ?",
            (cand,),
        )
        if rows:
            r = rows[0]
            new_thread = {
                "id": r[0], "title": r[1] or "", "cwd": r[2] or "",
                "source": r[3] or "", "rollout_path": r[4] or "", "updated_at": fmt_ts(r[5]),
            }
            break

    if not new_thread:
        print("=== LAUNCHER INCREMENTAL OUTPUT ===")
        print(inc)
        sys.exit("WARNING: Could not resolve newly created threadId in SQLite. Check launcher output above.")

    print(
        f"NEW_THREAD_ID: {new_thread['id']}\n"
        f"NEW_THREAD_CWD: {new_thread['cwd']}\n"
        f"NEW_THREAD_SOURCE: {new_thread['source']}\n"
        f"NEW_THREAD_ROLLOUT: {new_thread['rollout_path']}"
    )
    branch_name = args.branch or (args.title or new_thread["id"][:8])
    append_graph_event(project_dir, {
        "event": "spawn",
        "thread_id": new_thread["id"],
        "parent_id": "agy-main",
        "branch": branch_name,
        "title": args.title or new_thread["title"][:80],
        "status": "running" if args.no_wait_new else ("done" if ok else status),
        "summary": prompt.strip().replace("\n", " ")[:160],
        "rollout_path": new_thread["rollout_path"],
    })
    wf_path = Path(project_dir) / ".agy-codex" / "workflow.json"
    has_wf_args = any([
        args.workflow_node, args.workflow_from, args.workflow_stage,
        args.workflow_summary, args.workflow_outcome, args.workflow_kind != "session",
    ])
    if has_wf_args or wf_path.exists():
        wf_cmd = [
            "add-node",
            "--project", project_dir,
            "--id", args.workflow_node or f"s-{new_thread['id'][:8]}",
            "--kind", args.workflow_kind,
            "--title", args.title or new_thread["title"][:80],
            "--session-id", new_thread["id"],
        ]
        if args.workflow_stage:
            wf_cmd += ["--stage", args.workflow_stage]
        if args.workflow_summary:
            wf_cmd += ["--summary", args.workflow_summary]
        if args.workflow_outcome:
            wf_cmd += ["--outcome", args.workflow_outcome]
        if args.workflow_from:
            wf_cmd += ["--from"] + args.workflow_from
            wf_cmd += ["--edge-kind", args.workflow_edge]
            if args.workflow_edge_label:
                wf_cmd += ["--edge-label", args.workflow_edge_label]
        run_workflow_sync(wf_cmd)
        auto_link_active_commander(project_dir, args.workflow_node or f"s-{new_thread['id'][:8]}")
    if not args.no_wait_new:
        print("=== NEW THREAD READOUT ===")
        print(read_incremental(new_thread["id"], 1, show_tools=True))
    if not ok:
        sys.exit(2)


def cmd_mark(args: argparse.Namespace) -> None:
    thread = resolve_desktop_thread(args.target, cwd_filter=args.cwd)
    project_dir = os.path.abspath(args.project) if args.project else thread["cwd"]
    ledger = append_graph_event(project_dir, {
        "event": args.event,
        "thread_id": thread["id"],
        "parent_id": "agy-main",
        "branch": args.branch or thread["id"][:8],
        "title": thread["title"][:80],
        "status": args.status,
        "summary": args.summary or "",
        "rollout_path": thread["rollout_path"],
    })
    print(f"MARKED {args.event} ({args.status}) -> {thread['id']} in {ledger}")
    wf_path = Path(project_dir) / ".agy-codex" / "workflow.json"
    if args.event == "merge" and args.workflow_from:
        wf_cmd = [
            "merge",
            "--project", project_dir,
            "--title", args.workflow_merge_title or f"Merge -> {thread['title'][:40]}",
            "--from",
        ] + args.workflow_from
        if args.workflow_merge_id:
            wf_cmd += ["--id", args.workflow_merge_id]
        if args.summary:
            wf_cmd += ["--summary", args.summary]
        run_workflow_sync(wf_cmd)
    elif wf_path.exists():
        outcome_map = {
            ("in_progress", "in_progress"): "in_progress",
            ("merge", "merged"): "merged",
            ("audit", "rework"): "rework",
            ("park", "parked"): "parked",
            ("abandon", "abandoned"): "abandoned",
        }
        wf_outcome = outcome_map.get((args.event, args.status))
        if args.summary or wf_outcome:
            wf_cmd = ["update", "--project", project_dir, "--id", thread["id"]]
            if args.summary:
                wf_cmd += ["--summary", args.summary]
            if wf_outcome:
                wf_cmd += ["--outcome", wf_outcome]
            run_workflow_sync(wf_cmd)


def cmd_children(args: argparse.Namespace) -> None:
    parent = resolve_desktop_thread(args.parent, cwd_filter=args.cwd)
    pid = parent["id"]
    rows = query_db(
        "SELECT id, updated_at, source, rollout_path FROM threads WHERE source LIKE ? ORDER BY created_at DESC",
        (f"%{pid}%",),
    )
    if not rows:
        print(f"No child subagent threads found for parent {pid}.")
        return
    for cid, upd, src, rpath in rows:
        print(f"{cid} | {fmt_ts(upd)} | {rpath} | {src}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Drive OpenAI Codex Desktop sessions from Agy.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List Desktop-visible (source='vscode') Codex sessions")
    p_list.add_argument("-q", "--query", help="Filter by title substring")
    p_list.add_argument("--cwd", help="Filter by exact project directory")
    p_list.add_argument("-n", "--limit", type=int, default=15, help="Max results (default: 15)")
    p_list.set_defaults(func=cmd_list)

    p_send = sub.add_parser("send", help="Queue a message to an existing Desktop session and wait for completion")
    p_send.add_argument("target", help="Thread UUID, @latest, or title substring")
    p_send.add_argument("-m", "--message", help="Prompt text to send")
    p_send.add_argument("-f", "--message-file", help="Read prompt text from file")
    p_send.add_argument("--stdin", action="store_true", help="Read prompt text from stdin")
    p_send.add_argument("--cwd", help="Optional CWD filter when resolving @latest or keyword")
    p_send.add_argument("--no-wait", action="store_true", help="Queue asynchronously without waiting for completion")
    p_send.add_argument("--timeout", type=int, default=600, help="Wait timeout in seconds (default: 600)")
    p_send.add_argument("--start-timeout", type=int, default=20, help="Fast-fail seconds when queue --resume warns and no rollout activity starts (0 to disable, default: 20)")
    p_send.add_argument("--auto-open", action="store_true", help="On macOS, open codex://threads/<id> if queue --resume emits a warning")
    p_send.add_argument("--poll", type=float, default=1.5, help="Poll interval in seconds (default: 1.5)")
    p_send.add_argument("--no-tools", action="store_true", help="Hide tool calls in incremental readout")
    p_send.add_argument("--branch", help="Optional branch/lane name for graph.jsonl")
    p_send.set_defaults(func=cmd_send)

    p_new = sub.add_parser("new", help="Create a new standalone Desktop session in a project via a Launcher session")
    p_new.add_argument("--project", required=True, help="Target project directory (must exist in Codex Desktop projects)")
    p_new.add_argument("--title", help="Title for the new Desktop session")
    p_new.add_argument("--branch", help="Optional branch/lane name for graph.jsonl")
    p_new.add_argument("-p", "--prompt", help="Initial prompt for the new session")
    p_new.add_argument("-f", "--prompt-file", help="Read initial prompt from file")
    p_new.add_argument("--stdin", action="store_true", help="Read initial prompt from stdin")
    p_new.add_argument("--launcher", default="@latest", help="Launcher Desktop session (UUID, title keyword, or @latest)")
    p_new.add_argument("--no-wait-new", action="store_true", help="Return new threadId without waiting for its first turn")
    p_new.add_argument("--timeout", type=int, default=600, help="Wait timeout in seconds (default: 600)")
    p_new.add_argument("--start-timeout", type=int, default=20, help="Fast-fail seconds when launcher queue --resume warns and no rollout activity starts (0 to disable, default: 20)")
    p_new.add_argument("--auto-open", action="store_true", help="On macOS, open codex://threads/<launcher_id> if queue --resume emits a warning")
    p_new.add_argument("--poll", type=float, default=1.5, help="Poll interval in seconds (default: 1.5)")
    p_new.add_argument("--workflow-node", help="Optional logical node ID for .agy-codex/workflow.json")
    p_new.add_argument("--workflow-from", nargs="+", help="Upstream logical node ID(s) or session ID(s) in workflow.json")
    p_new.add_argument("--workflow-kind", default="session", choices=["plan", "session", "milestone", "ops"], help="Logical node kind")
    p_new.add_argument("--workflow-stage", help="Logical stage badge (e.g. Plan, S1, S2, Ops)")
    p_new.add_argument("--workflow-edge", default="flow", choices=["flow", "fork", "merge", "ref", "ops"], help="Incoming edge kind")
    p_new.add_argument("--workflow-edge-label", help="Optional edge label in workflow.json")
    p_new.add_argument("--workflow-outcome", choices=["in_progress", "merged", "rework", "parked", "abandoned"], help="Optional initial outcome in workflow.json")
    p_new.add_argument("--workflow-summary", help="Optional 1-sentence goal/conclusion for workflow.json")
    p_new.set_defaults(func=cmd_new)

    p_mark = sub.add_parser("mark", help="Record an audit/merge/abandon/park/in_progress/reset event in .agy-codex/graph.jsonl")
    p_mark.add_argument("target", help="Thread UUID, @latest, or title substring")
    p_mark.add_argument("--event", required=True, choices=["audit", "merge", "abandon", "park", "in_progress", "reset"], help="Event type")
    p_mark.add_argument("--status", required=True, choices=["pass", "rework", "merged", "abandoned", "parked", "in_progress", "clear"], help="Status verdict")
    p_mark.add_argument("--branch", help="Branch/lane name")
    p_mark.add_argument("--project", help="Project directory (defaults to thread CWD)")
    p_mark.add_argument("--cwd", help="Optional CWD filter")
    p_mark.add_argument("-s", "--summary", default="", help="Short audit/merge note")
    p_mark.add_argument("--workflow-merge-id", help="Logical merge node ID when recording a merge in workflow.json")
    p_mark.add_argument("--workflow-merge-title", help="Logical merge node title for workflow.json")
    p_mark.add_argument("--workflow-from", nargs="+", help="Upstream node ID(s) converging into this merge node")
    p_mark.set_defaults(func=cmd_mark)

    p_ch = sub.add_parser("children", help="List subagent child threads spawned by a parent session")
    p_ch.add_argument("parent", help="Parent thread UUID, @latest, or title substring")
    p_ch.add_argument("--cwd", help="Optional CWD filter")
    p_ch.set_defaults(func=cmd_children)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
