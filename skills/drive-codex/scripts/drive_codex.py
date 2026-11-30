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
_LOCAL_DRIVE_AGY = _SKILLS_ROOT / "drive-agy" / "scripts" / "drive_agy.py"
READ_SESSION_SCRIPT = str(_LOCAL_READ_SESSION) if _LOCAL_READ_SESSION.is_file() else os.path.expanduser("~/.gemini/config/skills/read-codex-session/scripts/read_session.py")
WORKFLOW_GRAPH_SCRIPT = str(_LOCAL_WORKFLOW_GRAPH) if _LOCAL_WORKFLOW_GRAPH.is_file() else os.path.expanduser("~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py")
DRIVE_AGY_SCRIPT = str(_LOCAL_DRIVE_AGY) if _LOCAL_DRIVE_AGY.is_file() else os.path.expanduser("~/.gemini/config/skills/drive-agy/scripts/drive_agy.py")
DEFAULT_CODEX_CANDIDATES = [
    os.environ.get("CODEX_BIN", ""),
    shutil.which("codex") or "",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
THINKING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
CODEX_CONFIG_PATH = os.path.expanduser("~/.codex/config.toml")
CODEX_MODELS_CACHE_PATHS = [
    os.path.expanduser("~/.codex/models_cache.codex_work_desktop.json"),
    os.path.expanduser("~/.codex/models_cache.json"),
]


def read_codex_defaults() -> Dict[str, str]:
    """Read top-level default model and model_reasoning_effort from ~/.codex/config.toml."""
    defaults: Dict[str, str] = {}
    if not os.path.isfile(CODEX_CONFIG_PATH):
        return defaults
    try:
        with open(CODEX_CONFIG_PATH, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("["):
                    break
                m = re.match(r'^(model|model_reasoning_effort)\s*=\s*"([^"]*)"', line)
                if m:
                    defaults[m.group(1)] = m.group(2)
    except Exception:
        pass
    return defaults


def read_available_models() -> List[Dict]:
    """Load cached Codex models and supported reasoning levels from ~/.codex/models_cache*.json."""
    for path in CODEX_MODELS_CACHE_PATHS:
        if not os.path.isfile(path):
            continue
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        models = data.get("models") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        out: List[Dict] = []
        for item in models or []:
            if not isinstance(item, dict):
                continue
            slug = item.get("slug") or item.get("id") or item.get("model") or ""
            if not slug:
                continue
            levels = item.get("supported_reasoning_levels") or item.get("reasoning_efforts") or []
            efforts = [
                lv.get("effort") if isinstance(lv, dict) else str(lv)
                for lv in levels
                if (lv.get("effort") if isinstance(lv, dict) else lv)
            ]
            out.append({
                "slug": str(slug),
                "display_name": str(item.get("display_name") or item.get("name") or slug),
                "efforts": efforts,
                "context_window": item.get("context_window"),
            })
        if out:
            return out
    return []


def extract_thread_model_effort(rollout_path: str) -> Tuple[Optional[str], Optional[str]]:
    """Extract the latest model and reasoning effort from a rollout's turn_context events."""
    if not rollout_path or not os.path.isfile(rollout_path):
        return None, None
    model: Optional[str] = None
    effort: Optional[str] = None
    try:
        with open(rollout_path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                if '"turn_context"' not in raw:
                    continue
                try:
                    ev = json.loads(raw)
                except Exception:
                    continue
                if ev.get("type") != "turn_context":
                    continue
                pl = ev.get("payload") or {}
                if pl.get("model"):
                    model = str(pl["model"])
                if pl.get("effort"):
                    effort = str(pl["effort"])
                collab = pl.get("collaboration_mode") or {}
                if isinstance(collab, dict):
                    settings = collab.get("settings") or {}
                    if isinstance(settings, dict):
                        if settings.get("model"):
                            model = str(settings["model"])
                        if settings.get("reasoning_effort"):
                            effort = str(settings["reasoning_effort"])
    except Exception:
        pass
    return model, effort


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


QUESTION_REPLY_RE = re.compile(
    r"<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>",
    re.S,
)


def extract_pending_questions(rollout_path: str, after_line: int = 0) -> List[Dict]:
    """Scan a rollout JSONL and return unanswered request_user_input* questions.

    Matches each request_user_input(_async) call against any subsequent
    <send_user_message_question_reply> user message (whether clicked manually in
    Codex Desktop or sent via `drive_codex.py reply`). If `after_line > 0`, only
    returns unanswered questions whose function_call appeared strictly after
    `after_line` (1-indexed line number).
    """
    if not rollout_path or not os.path.exists(rollout_path):
        return []
    asked: List[Dict] = []
    answered_item_ids = set()
    answered_call_ids = set()

    with open(rollout_path, "r", encoding="utf-8", errors="replace") as f:
        for line_no, raw in enumerate(f, 1):
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            ev_type = ev.get("type")
            payload = ev.get("payload") or {}
            if ev_type == "response_item":
                ptype = payload.get("type")
                if ptype == "function_call" and payload.get("name") in ("request_user_input_async", "request_user_input"):
                    tool_name = payload.get("name")
                    call_id = payload.get("call_id") or ""
                    raw_args = payload.get("arguments") or "{}"
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except Exception:
                        parsed_args = {}
                    qlist = parsed_args.get("questions") or []
                    if not isinstance(qlist, list):
                        qlist = []
                    for idx, q in enumerate(qlist):
                        if not isinstance(q, dict):
                            continue
                        qtext = q.get("title") or q.get("question") or q.get("prompt") or ""
                        opts = q.get("options") or []
                        q_item_id = json.dumps([tool_name, call_id, idx], ensure_ascii=False, separators=(",", ":"))
                        asked.append({
                            "tool_name": tool_name,
                            "call_id": call_id,
                            "index": idx,
                            "question_item_id": q_item_id,
                            "question": qtext,
                            "options": opts,
                            "line_no": line_no,
                            "timestamp": ev.get("timestamp") or "",
                        })
                elif ptype == "message" and payload.get("role") == "user":
                    for part in payload.get("content") or []:
                        text = part.get("text") or ""
                        for m in QUESTION_REPLY_RE.finditer(text):
                            try:
                                items = json.loads(m.group(1))
                            except Exception:
                                continue
                            if isinstance(items, list):
                                for it in items:
                                    if isinstance(it, dict):
                                        qid = it.get("questionItemId")
                                        if qid:
                                            answered_item_ids.add(qid)
                                            try:
                                                qmeta = json.loads(qid)
                                                if isinstance(qmeta, list) and len(qmeta) >= 2:
                                                    answered_call_ids.add(qmeta[1])
                                            except Exception:
                                                pass

    pending = []
    for q in asked:
        if q["question_item_id"] in answered_item_ids:
            continue
        if q["line_no"] <= after_line:
            continue
        pending.append(q)
    return pending


def format_pending_questions(thread: Dict[str, str], questions: List[Dict]) -> str:
    lines = []
    for q in questions:
        lines.append(
            f"PENDING_QUESTION | thread={thread['id']} | title={thread['title'][:60]} | "
            f"call_id={q['call_id']} | index={q['index']} | line={q['line_no']}"
        )
        lines.append(f"  Question: {q['question']}")
        if q["options"]:
            for i, opt in enumerate(q["options"], 1):
                lines.append(f"  Option {i}: {opt}")
        lines.append(
            f"  Reply cmd: python3 {os.path.abspath(__file__)} reply {thread['id']} "
            f"--call-id {q['call_id']} --index {q['index']} --auto-open --answer \"<chosen_answer>\""
        )
    return "\n".join(lines)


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
    stop_on_question: bool = True,
) -> Tuple[bool, str, int]:
    """Wait until task_complete, turn_aborted, or an unanswered question appears after start_lines.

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
                if stop_on_question:
                    pending = extract_pending_questions(rollout_path, after_line=start_lines)
                    if pending:
                        return True, "pending_question", last_count
        if (not saw_activity) and start_timeout is not None and start_timeout > 0:
            if (time.time() - started_wait_at) >= start_timeout:
                return False, "not_started", last_count
    return False, "timeout", last_count


def read_incremental(
    thread_id: str,
    from_line: int,
    show_tools: bool = True,
    facts_first: bool = True,
    facts_only: bool = False,
) -> str:
    if not os.path.isfile(READ_SESSION_SCRIPT):
        return f"(read_session.py not found at {READ_SESSION_SCRIPT})"
    cmd = ["python3", READ_SESSION_SCRIPT, "read", thread_id, "--from-line", str(from_line)]
    if show_tools:
        cmd.append("--show-tools")
    if facts_only:
        cmd.append("--facts-only")
    elif facts_first:
        cmd.append("--facts-first")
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


def cmd_models(args: argparse.Namespace) -> None:
    defaults = read_codex_defaults()
    models = read_available_models()
    if args.json:
        print(json.dumps({"defaults": defaults, "models": models}, ensure_ascii=False, indent=2))
        return
    print(f"DEFAULT_MODEL: {defaults.get('model') or '(unset)'}")
    print(f"DEFAULT_THINKING: {defaults.get('model_reasoning_effort') or '(unset)'}")
    if not models:
        print("No cached models found in ~/.codex/models_cache*.json.")
        return
    print("AVAILABLE_MODELS:")
    for item in models:
        effs = ", ".join(item["efforts"]) if item["efforts"] else "-"
        marker = " *" if item["slug"] == defaults.get("model") else ""
        print(f"  {item['slug']}{marker} | {item['display_name']} | thinking=[{effs}]")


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
        rollout,
        start_lines,
        timeout=args.timeout,
        poll=args.poll,
        start_timeout=effective_start_timeout,
        stop_on_question=not args.ignore_questions,
    )
    if status == "not_started":
        print(f"STATUS: not_started | total_lines={total_lines} (new=0)")
        print(
            f"ERROR: Thread {tid} had no rollout activity within {effective_start_timeout}s after a queue --resume warning. "
            f"Open it in Codex Desktop to trigger the queued message: open \"codex://threads/{tid}\"",
            file=sys.stderr,
        )
        sys.exit(3)
    if status == "pending_question":
        pending = extract_pending_questions(rollout, after_line=start_lines)
        append_graph_event(thread["cwd"], {
            "event": "question_pending",
            "thread_id": tid,
            "parent_id": "agy-main",
            "branch": args.branch or tid[:8],
            "title": thread["title"][:80],
            "status": "pending_question",
            "summary": pending[0]["question"][:160] if pending else "",
            "rollout_path": rollout,
        })
        print(f"STATUS: pending_question | total_lines={total_lines} (new={total_lines - start_lines})")
        print("=== PENDING QUESTIONS ===")
        print(format_pending_questions(thread, pending))
        print("=== INCREMENTAL OUTPUT ===")
        print(read_incremental(tid, start_lines + 1, show_tools=not args.no_tools, facts_only=getattr(args, "facts_only", False)))
        return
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
    print(read_incremental(tid, start_lines + 1, show_tools=not args.no_tools, facts_only=getattr(args, "facts_only", False)))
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
    req_model = (getattr(args, "model", None) or "").strip() or None
    req_thinking = (getattr(args, "thinking", None) or "").strip() or None
    create_extra_parts = []
    if req_model:
        create_extra_parts.append(f"model={json.dumps(req_model, ensure_ascii=False)}")
    if req_thinking:
        create_extra_parts.append(f"thinking={json.dumps(req_thinking, ensure_ascii=False)}")
    model_clause = (
        f"调用 create_thread 时必须显式传入参数 {', '.join(create_extra_parts)}，"
        if create_extra_parts else ""
    )

    launcher_msg = (
        f"请通过 mcp__codex_app__list_projects 找到路径为 `{project_dir}` 的项目 projectId，"
        f"然后直接调用 mcp__codex_app__create_thread 在该项目下（使用 target={{type:\"project\", projectId:...}}，不要用 projectless）"
        f"新建一个独立的顶级 Codex 会话，{title_clause}{model_clause}"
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

    actual_model, actual_effort = extract_thread_model_effort(new_thread["rollout_path"])
    effective_model = actual_model or req_model
    effective_effort = actual_effort or req_thinking
    print(
        f"NEW_THREAD_ID: {new_thread['id']}\n"
        f"NEW_THREAD_CWD: {new_thread['cwd']}\n"
        f"NEW_THREAD_SOURCE: {new_thread['source']}\n"
        f"NEW_THREAD_ROLLOUT: {new_thread['rollout_path']}"
        + (f"\nNEW_THREAD_MODEL: {effective_model}" if effective_model else "")
        + (f"\nNEW_THREAD_THINKING: {effective_effort}" if effective_effort else "")
    )
    if req_model and actual_model and actual_model != req_model:
        print(f"MODEL_WARN: requested model={req_model!r} but rollout recorded model={actual_model!r}", file=sys.stderr)
    if req_thinking and actual_effort and actual_effort != req_thinking:
        print(f"THINKING_WARN: requested thinking={req_thinking!r} but rollout recorded effort={actual_effort!r}", file=sys.stderr)
    branch_name = args.branch or (args.title or new_thread["id"][:8])
    spawn_event = {
        "event": "spawn",
        "thread_id": new_thread["id"],
        "parent_id": "agy-main",
        "branch": branch_name,
        "title": args.title or new_thread["title"][:80],
        "status": "running" if args.no_wait_new else ("done" if ok else status),
        "summary": prompt.strip().replace("\n", " ")[:160],
        "rollout_path": new_thread["rollout_path"],
    }
    if effective_model:
        spawn_event["model"] = effective_model
    if effective_effort:
        spawn_event["thinking"] = effective_effort
    append_graph_event(project_dir, spawn_event)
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
        if effective_model:
            wf_cmd += ["--model", effective_model]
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
        if args.event == "audit" and (args.verdict or args.auditor_session or args.reviewer or args.summary):
            verdict = args.verdict or (args.status if args.status in ("pass", "rework") else "pass")
            aud_cmd = [
                "audit",
                "--project", project_dir,
                "--node", args.workflow_node or thread["id"],
                "--verdict", verdict,
                "--summary", args.summary or f"Audit verdict: {verdict}",
                "--reviewer", args.reviewer or "agy-blind",
            ]
            if args.auditor_model:
                aud_cmd += ["--model", args.auditor_model]
            if args.auditor_session:
                aud_cmd += ["--session-id", args.auditor_session]
            run_workflow_sync(aud_cmd)
            if wf_outcome:
                run_workflow_sync(["update", "--project", project_dir, "--id", args.workflow_node or thread["id"], "--outcome", wf_outcome])
        elif args.summary or wf_outcome:
            wf_cmd = ["update", "--project", project_dir, "--id", args.workflow_node or thread["id"]]
            if args.summary:
                wf_cmd += ["--summary", args.summary]
            if wf_outcome:
                wf_cmd += ["--outcome", wf_outcome]
            run_workflow_sync(wf_cmd)


def resolve_watch_threads(project_dir: Optional[str], targets: Optional[List[str]]) -> List[Dict[str, str]]:
    """Resolve explicit target threads, or active project threads (workflow in_progress + recent)."""
    seen = set()
    threads: List[Dict[str, str]] = []
    abs_proj = os.path.abspath(project_dir) if project_dir else None

    if targets:
        for t in targets:
            th = resolve_desktop_thread(t, cwd_filter=abs_proj)
            if th["id"] not in seen:
                seen.add(th["id"])
                threads.append(th)
        return threads

    if abs_proj:
        wf_path = Path(abs_proj) / ".agy-codex" / "workflow.json"
        if wf_path.exists():
            try:
                wf = json.loads(wf_path.read_text(encoding="utf-8"))
                for node in wf.get("nodes") or []:
                    if node.get("outcome") == "in_progress" and node.get("session_id"):
                        sid = node["session_id"]
                        if sid not in seen:
                            try:
                                th = resolve_desktop_thread(sid, cwd_filter=abs_proj)
                                seen.add(th["id"])
                                threads.append(th)
                            except SystemExit:
                                pass
            except Exception:
                pass
        rows = query_db(
            "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
            "WHERE source = 'vscode' AND cwd = ? ORDER BY updated_at DESC LIMIT 8",
            (abs_proj,),
        )
    else:
        rows = query_db(
            "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
            "WHERE source = 'vscode' ORDER BY updated_at DESC LIMIT 8"
        )
    for r in rows:
        if r[0] not in seen:
            seen.add(r[0])
            threads.append({
                "id": r[0], "title": r[1] or "", "cwd": r[2] or "",
                "source": r[3] or "", "rollout_path": r[4] or "", "updated_at": fmt_ts(r[5]),
            })
    return threads


def cmd_pending(args: argparse.Namespace) -> None:
    targets = [args.target] if args.target else None
    threads = resolve_watch_threads(args.project, targets)
    all_pending = []
    for th in threads:
        qs = extract_pending_questions(th["rollout_path"])
        for q in qs:
            all_pending.append({"thread": th, **q})

    if args.json:
        out = [
            {
                "thread_id": item["thread"]["id"],
                "title": item["thread"]["title"],
                "cwd": item["thread"]["cwd"],
                "call_id": item["call_id"],
                "tool_name": item["tool_name"],
                "index": item["index"],
                "question_item_id": item["question_item_id"],
                "question": item["question"],
                "options": item["options"],
                "line_no": item["line_no"],
                "timestamp": item["timestamp"],
            }
            for item in all_pending
        ]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    if not all_pending:
        print(f"No pending questions across {len(threads)} checked thread(s).")
        return
    by_tid: Dict[str, Tuple[Dict[str, str], List[Dict]]] = {}
    for item in all_pending:
        tid = item["thread"]["id"]
        if tid not in by_tid:
            by_tid[tid] = (item["thread"], [])
        by_tid[tid][1].append(item)
    for th, qs in by_tid.values():
        print(format_pending_questions(th, qs))


def cmd_reply(args: argparse.Namespace) -> None:
    codex = find_codex_bin()
    thread = resolve_desktop_thread(args.target, cwd_filter=args.cwd)
    tid = thread["id"]
    rollout = thread["rollout_path"]
    pending = extract_pending_questions(rollout)

    selected = None
    if args.call_id:
        for q in pending:
            if q["call_id"] == args.call_id and q["index"] == args.index:
                selected = q
                break
        if not selected:
            print(
                f"ALREADY_ANSWERED: thread={tid} call_id={args.call_id} index={args.index} "
                f"(already answered manually or not found; skipping duplicate reply)."
            )
            return
    else:
        if not pending:
            print(f"ALREADY_ANSWERED: thread={tid} has no pending unanswered questions (skipping).")
            return
        if len(pending) > 1:
            print(format_pending_questions(thread, pending), file=sys.stderr)
            sys.exit("ERROR: Multiple pending questions found; pass --call-id (and --index if needed).")
        selected = pending[0]

    answer = load_text_arg(args.answer, args.answer_file, args.stdin, "--answer / --answer-file / --stdin").strip()
    payload_items = [{
        "questionItemId": selected["question_item_id"],
        "question": selected["question"],
        "answer": answer,
    }]
    reply_msg = (
        "<send_user_message_question_reply>\n"
        + json.dumps(payload_items, ensure_ascii=False)
        + "\n</send_user_message_question_reply>"
    )

    start_lines = count_lines(rollout)
    warn = queue_thread_message(codex, tid, reply_msg, auto_open=args.auto_open)
    print(
        f"REPLIED -> thread={tid} | call_id={selected['call_id']} | index={selected['index']} | "
        f"answer={answer!r} | start_line={start_lines}"
    )
    if warn and not args.auto_open:
        print(f"HINT: If the session was evicted from Codex Desktop memory, wake it via: open \"codex://threads/{tid}\"", file=sys.stderr)

    append_graph_event(thread["cwd"], {
        "event": "question_replied",
        "thread_id": tid,
        "parent_id": "agy-main",
        "branch": args.branch or tid[:8],
        "title": thread["title"][:80],
        "status": "running",
        "call_id": selected["call_id"],
        "question_item_id": selected["question_item_id"],
        "summary": f"Q: {selected['question'][:80]} -> A: {answer[:60]}",
        "rollout_path": rollout,
    })

    if args.no_wait:
        print(f"Next incremental read: --from-line {start_lines + 1}")
        return

    effective_start_timeout = args.start_timeout if (warn and args.start_timeout > 0) else None
    ok, status, total_lines = wait_for_turn_complete(
        rollout,
        start_lines,
        timeout=args.timeout,
        poll=args.poll,
        start_timeout=effective_start_timeout,
        stop_on_question=True,
    )
    if status == "not_started":
        print(f"STATUS: not_started | total_lines={total_lines} (new=0)")
        sys.exit(3)
    if status == "pending_question":
        new_pending = extract_pending_questions(rollout, after_line=start_lines)
        print(f"STATUS: pending_question | total_lines={total_lines} (new={total_lines - start_lines})")
        print("=== PENDING QUESTIONS ===")
        print(format_pending_questions(thread, new_pending))
        return
    print(f"STATUS: {status} | total_lines={total_lines} (new={total_lines - start_lines})")
    print("=== INCREMENTAL OUTPUT ===")
    print(read_incremental(tid, start_lines + 1, show_tools=not args.no_tools, facts_only=getattr(args, "facts_only", False)))
    if not ok:
        sys.exit(2)


def cmd_watch(args: argparse.Namespace) -> None:
    """Watch active Codex threads and exit immediately on an unanswered question or turn completion."""
    wanted_events = {e.strip() for e in args.events.split(",") if e.strip()}
    ignore_call_ids = set(args.ignore_call_ids or [])
    threads = resolve_watch_threads(args.project, args.threads)
    if not threads:
        sys.exit("ERROR: No Desktop threads resolved to watch.")

    # Auto-ignore call_ids already replied to via `drive_codex.py reply` (recorded in graph.jsonl)
    for th in threads:
        ledger = Path(th["cwd"]) / ".agy-codex" / "graph.jsonl"
        if ledger.exists():
            try:
                for raw in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
                    rec = json.loads(raw)
                    if rec.get("event") == "question_replied" and rec.get("call_id"):
                        ignore_call_ids.add(rec["call_id"])
            except Exception:
                pass

    def active_pending(rollout_path: str) -> List[Dict]:
        return [q for q in extract_pending_questions(rollout_path) if q["call_id"] not in ignore_call_ids]

    # 1. Immediate check for already-pending unanswered questions
    if "question" in wanted_events:
        for th in threads:
            qs = active_pending(th["rollout_path"])
            if qs:
                print(f"EVENT: pending_question | thread={th['id']} | title={th['title'][:60]}")
                print(format_pending_questions(th, qs))
                return

    # 2. Snapshot current line counts and poll for new events
    baselines = {th["id"]: count_lines(th["rollout_path"]) for th in threads}
    print(
        f"WATCHING {len(threads)} thread(s) for events={sorted(wanted_events)} "
        f"(poll={args.poll}s, timeout={args.timeout}s, ignored_calls={len(ignore_call_ids)}): "
        + ", ".join(f"{th['id'][:8]}@L{baselines[th['id']]}" for th in threads),
        flush=True,
    )

    deadline = time.time() + args.timeout
    while time.time() < deadline:
        time.sleep(args.poll)
        for th in threads:
            tid = th["id"]
            rollout = th["rollout_path"]
            base = baselines[tid]
            if not rollout or not os.path.exists(rollout):
                continue
            with open(rollout, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            total = len(lines)
            if total <= base:
                continue
            if "question" in wanted_events:
                qs = active_pending(rollout)
                if qs:
                    print(f"EVENT: pending_question | thread={tid} | title={th['title'][:60]} | total_lines={total}")
                    print(format_pending_questions(th, qs))
                    return
            if "complete" in wanted_events:
                for ln in lines[base:]:
                    try:
                        ev = json.loads(ln)
                    except Exception:
                        continue
                    if ev.get("type") == "event_msg":
                        ev_type = ev.get("payload", {}).get("type")
                        if ev_type in ("task_complete", "turn_aborted"):
                            print(f"EVENT: {ev_type} | thread={tid} | title={th['title'][:60]} | total_lines={total} (new={total - base})")
                            print("=== INCREMENTAL OUTPUT ===")
                            print(read_incremental(tid, base + 1, show_tools=not args.no_tools, facts_only=getattr(args, "facts_only", False)))
                            return
    print(f"EVENT: timeout after {args.timeout}s across {len(threads)} thread(s).")
    sys.exit(2)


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


def build_review_prompt(
    project_dir: str,
    focus: str,
    proposal_text: str,
    agy_summary: str,
    files: List[str],
) -> str:
    sections = [
        "请对以下由 Agy (Gemini) 完成或起草的方案/改动做一次**只读独立复核**（不要修改任何文件，不要提交 commit）。",
        "",
        "## 审查原则（必须遵守）",
        "1. **先核对真实代码再下结论**：检查项目里的实际文件、`git status`、`git diff` 和测试情况，重点抓 Gemini 容易漏掉的问题（如过度乐观的完成声明、边缘分支未处理、副本未同步、保存时丢字段、或者为小工具做过度设计）。",
        "2. **按项目实际规模评判**：结合当前单人/小规模科研与本地工具的使用场景，不要用大厂多人分布式数据库的标准吹毛求疵。",
        "3. **用大白话直接说重点**：禁止律师式免责声明，禁止堆砌生造工程黑话；每个问题直接说清楚「具体在哪、会出什么真实后果、最小怎么修」。",
        "",
        "## 输出结构（3 段即可）",
        "1. **一句话结论**（可直接放行 / 修完几个点可放行 / 建议推倒重来）。",
        "2. **必须先修的真实问题**（按严重度列举，每条附具体文件路径与原因；没有就直说没有）。",
        "3. **过度设计或可删减部分 + 最小下一步**（直接给出删减/简化的建议）。",
    ]
    if focus:
        sections += ["", "## 本次重点核查目标", focus]
    if files:
        sections += ["", "## 建议优先查看的文件", *[f"- `{fp}`" for fp in files]]
    if agy_summary:
        sections += ["", "## Agy 会话摘要（来自 drive_agy.py summary）", agy_summary]
    if proposal_text:
        sections += ["", "## 待复核方案 / 说明", proposal_text]
    sections += ["", f"目标项目目录：`{os.path.abspath(project_dir)}`"]
    return "\n".join(sections).strip() + "\n"


def cmd_review(args: argparse.Namespace) -> None:
    project_dir = os.path.abspath(args.project)
    proposal_text = ""
    if args.stdin:
        proposal_text = sys.stdin.read().strip()
    elif args.proposal_file:
        proposal_text = Path(args.proposal_file).read_text(encoding="utf-8").strip()
    elif args.proposal:
        proposal_text = args.proposal.strip()

    agy_summary = ""
    if args.agy_conversation:
        if not os.path.isfile(DRIVE_AGY_SCRIPT):
            sys.exit(f"ERROR: drive_agy.py not found at {DRIVE_AGY_SCRIPT}")
        proc = subprocess.run(
            [
                sys.executable,
                DRIVE_AGY_SCRIPT,
                "summary",
                args.agy_conversation.strip(),
                "-t",
                str(args.agy_tail),
                "--max-chars",
                "1600",
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            sys.exit(f"ERROR: Failed to summarize Agy conversation {args.agy_conversation}: {proc.stderr.strip() or proc.stdout.strip()}")
        agy_summary = proc.stdout.strip()

    if not proposal_text and not agy_summary and not args.focus:
        sys.exit("ERROR: Provide at least one of --agy-conversation, --proposal / --proposal-file / --stdin, or --focus.")

    prompt = build_review_prompt(
        project_dir=project_dir,
        focus=(args.focus or "").strip(),
        proposal_text=proposal_text,
        agy_summary=agy_summary,
        files=args.files or [],
    )
    if args.dry_run:
        print(prompt)
        return

    if args.thread:
        if args.model or args.thinking:
            print(
                "WARN: --model / --thinking only apply when creating a new thread; "
                "`codex queue` reuses the existing thread's model and reasoning effort.",
                file=sys.stderr,
            )
        send_args = argparse.Namespace(
            target=args.thread,
            message=prompt,
            message_file=None,
            stdin=False,
            cwd=project_dir,
            no_wait=args.no_wait,
            timeout=args.timeout,
            start_timeout=args.start_timeout,
            auto_open=args.auto_open,
            poll=args.poll,
            no_tools=args.no_tools,
            ignore_questions=False,
            branch=args.branch,
        )
        cmd_send(send_args)
    else:
        title = args.title or f"独立复核：{(args.focus or args.agy_conversation or 'Agy 方案')[:48]}"
        new_args = argparse.Namespace(
            project=project_dir,
            title=title,
            model=args.model,
            thinking=args.thinking,
            branch=args.branch,
            prompt=prompt,
            prompt_file=None,
            stdin=False,
            launcher=args.launcher,
            no_wait_new=args.no_wait,
            timeout=args.timeout,
            start_timeout=args.start_timeout,
            auto_open=args.auto_open,
            poll=args.poll,
            workflow_node=args.workflow_node,
            workflow_from=args.workflow_from,
            workflow_kind=args.workflow_kind,
            workflow_stage=args.workflow_stage,
            workflow_edge=args.workflow_edge,
            workflow_edge_label=args.workflow_edge_label or "跨模型复核",
            workflow_outcome=args.workflow_outcome,
            workflow_summary=args.workflow_summary or f"Codex 只读独立复核：{title}",
        )
        cmd_new(new_args)


def main() -> None:
    parser = argparse.ArgumentParser(description="Drive OpenAI Codex Desktop sessions from Agy.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_models = sub.add_parser("models", help="Show default model/thinking from ~/.codex/config.toml and available cached Codex models")
    p_models.add_argument("--json", action="store_true", help="Output as JSON")
    p_models.set_defaults(func=cmd_models)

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
    p_send.add_argument("--facts-only", action="store_true", help="Return only ground-truth Facts Digest (files, commands, data paths) and omit Codex prose")
    p_send.add_argument("--ignore-questions", action="store_true", help="Keep waiting even if Codex emits request_user_input_async")
    p_send.add_argument("--branch", help="Optional branch/lane name for graph.jsonl")
    p_send.set_defaults(func=cmd_send)

    p_new = sub.add_parser("new", help="Create a new standalone Desktop session in a project via a Launcher session")
    p_new.add_argument("--project", required=True, help="Target project directory (must exist in Codex Desktop projects)")
    p_new.add_argument("--title", help="Title for the new Desktop session")
    p_new.add_argument("-m", "--model", help="Optional model slug for create_thread (e.g. gpt-6.2-sol, gpt-6.2-astra, gpt-6.1-terra)")
    p_new.add_argument("--thinking", "--effort", dest="thinking", choices=THINKING_LEVELS, help="Optional reasoning effort for create_thread")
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
    p_mark.add_argument("--workflow-node", help="Explicit workflow node ID (defaults to bound session thread ID)")
    p_mark.add_argument("--verdict", choices=["pass", "caution", "rework", "override"], help="Auxiliary blind-audit verdict attached to workflow node")
    p_mark.add_argument("--reviewer", help="Auxiliary reviewer label (default: agy-blind)")
    p_mark.add_argument("--auditor-model", help="Optional reviewer model identifier")
    p_mark.add_argument("--auditor-session", help="Optional stateless auditor conversation/subagent ID")
    p_mark.add_argument("--workflow-merge-id", help="Logical merge node ID when recording a merge in workflow.json")
    p_mark.add_argument("--workflow-merge-title", help="Logical merge node title for workflow.json")
    p_mark.add_argument("--workflow-from", nargs="+", help="Upstream node ID(s) converging into this merge node")
    p_mark.set_defaults(func=cmd_mark)

    p_ch = sub.add_parser("children", help="List subagent child threads spawned by a parent session")
    p_ch.add_argument("parent", help="Parent thread UUID, @latest, or title substring")
    p_ch.add_argument("--cwd", help="Optional CWD filter")
    p_ch.set_defaults(func=cmd_children)

    p_pend = sub.add_parser("pending", help="List unanswered request_user_input* questions across active Desktop sessions")
    p_pend.add_argument("--project", help="Project directory (checks workflow in_progress + recent project threads)")
    p_pend.add_argument("--target", help="Optional single thread UUID, @latest, or title substring")
    p_pend.add_argument("--json", action="store_true", help="Output pending questions as JSON")
    p_pend.set_defaults(func=cmd_pending)

    p_reply = sub.add_parser("reply", help="Answer a pending request_user_input* question as Commander (skips safely if already answered manually)")
    p_reply.add_argument("target", help="Thread UUID, @latest, or title substring")
    p_reply.add_argument("-a", "--answer", help="Answer text to send")
    p_reply.add_argument("-f", "--answer-file", help="Read answer text from file")
    p_reply.add_argument("--stdin", action="store_true", help="Read answer text from stdin")
    p_reply.add_argument("--call-id", help="Specific request_user_input call_id (optional when only 1 question is pending)")
    p_reply.add_argument("--index", type=int, default=0, help="Question index within the call (default: 0)")
    p_reply.add_argument("--cwd", help="Optional CWD filter")
    p_reply.add_argument("--no-wait", action="store_true", help="Queue reply asynchronously without waiting")
    p_reply.add_argument("--timeout", type=int, default=600, help="Wait timeout in seconds (default: 600)")
    p_reply.add_argument("--start-timeout", type=int, default=20, help="Fast-fail seconds on queue --resume warning (default: 20)")
    p_reply.add_argument("--auto-open", action="store_true", help="On macOS, open codex://threads/<id> if queue --resume warns")
    p_reply.add_argument("--poll", type=float, default=1.5, help="Poll interval in seconds (default: 1.5)")
    p_reply.add_argument("--no-tools", action="store_true", help="Hide tool calls in incremental readout")
    p_reply.add_argument("--facts-only", action="store_true", help="Return only ground-truth Facts Digest and omit Codex prose")
    p_reply.add_argument("--branch", help="Optional branch/lane name for graph.jsonl")
    p_reply.set_defaults(func=cmd_reply)

    p_watch = sub.add_parser("watch", help="Watch active Desktop sessions and exit immediately on an unanswered question or turn completion")
    p_watch.add_argument("--project", help="Project directory (watches workflow in_progress + recent project threads)")
    p_watch.add_argument("--threads", nargs="+", help="Explicit thread UUIDs, keywords, or @latest to watch")
    p_watch.add_argument("--events", default="question,complete", help="Comma-separated events to wake on: question,complete (default: question,complete)")
    p_watch.add_argument("--poll", type=float, default=3.0, help="Poll interval in seconds (default: 3.0)")
    p_watch.add_argument("--timeout", type=int, default=3600, help="Max watch duration in seconds (default: 3600)")
    p_watch.add_argument("--ignore-call-ids", nargs="+", help="Question call_ids to ignore (e.g. already replied in follow-up queue)")
    p_watch.add_argument("--no-tools", action="store_true", help="Hide tool calls in incremental readout")
    p_watch.add_argument("--facts-only", action="store_true", help="Return only ground-truth Facts Digest on completion and omit Codex prose")
    p_watch.set_defaults(func=cmd_watch)

    p_rev = sub.add_parser("review", help="Dispatch a risk-triggered read-only Codex independent review of an Agy session or proposal")
    p_rev.add_argument("--project", required=True, help="Target project directory")
    p_rev.add_argument("--agy-conversation", help="Optional Agy conversation ID (auto-summarized via drive_agy.py summary)")
    p_rev.add_argument("--agy-tail", type=int, default=3, help="Trailing Agy turns to include in summary (default: 3)")
    p_rev.add_argument("-p", "--proposal", help="Proposal/plan text to review")
    p_rev.add_argument("-f", "--proposal-file", help="Read proposal/plan text from file")
    p_rev.add_argument("--stdin", action="store_true", help="Read proposal/plan text from stdin")
    p_rev.add_argument("--focus", help="Specific risk or question Codex should verify")
    p_rev.add_argument("--files", nargs="+", help="Key files for Codex to inspect first")
    p_rev.add_argument("--thread", help="Reuse an existing Codex thread instead of spawning a new standalone review session")
    p_rev.add_argument("--title", help="Title when spawning a new Codex review session")
    p_rev.add_argument("-m", "--model", help="Optional model slug when spawning a new Codex review session")
    p_rev.add_argument("--thinking", "--effort", dest="thinking", choices=THINKING_LEVELS, help="Optional reasoning effort when spawning a new Codex review session")
    p_rev.add_argument("--branch", help="Optional branch/lane name for graph.jsonl")
    p_rev.add_argument("--launcher", default="@latest", help="Launcher Desktop session when spawning a new review session")
    p_rev.add_argument("--no-wait", action="store_true", help="Return immediately without waiting for Codex's review")
    p_rev.add_argument("--timeout", type=int, default=600)
    p_rev.add_argument("--start-timeout", type=int, default=30)
    p_rev.add_argument("--auto-open", action="store_true", help="Auto-open codex://threads/<id> on macOS if queue --resume warns")
    p_rev.add_argument("--poll", type=float, default=1.5)
    p_rev.add_argument("--no-tools", action="store_true")
    p_rev.add_argument("--dry-run", action="store_true", help="Print the generated review prompt without sending to Codex")
    p_rev.add_argument("--workflow-node", help="Optional logical node ID for workflow.json")
    p_rev.add_argument("--workflow-from", nargs="+", help="Upstream logical node ID(s) in workflow.json")
    p_rev.add_argument("--workflow-kind", default="session", choices=["plan", "session", "milestone", "ops"])
    p_rev.add_argument("--workflow-stage")
    p_rev.add_argument("--workflow-edge", default="flow", choices=["flow", "fork", "merge", "ref", "ops"])
    p_rev.add_argument("--workflow-edge-label")
    p_rev.add_argument("--workflow-outcome", choices=["in_progress", "merged", "rework", "parked", "abandoned"])
    p_rev.add_argument("--workflow-summary")
    p_rev.set_defaults(func=cmd_review)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
