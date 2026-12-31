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
import contextlib
import datetime as dt
import glob
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
COMPACT_PROSE_CHARS = 1500
COMPACT_READOUT_CHARS = 3000
COMPACT_STDOUT_CHARS = 4000
NO_POPUP_PROTOCOL_NOTE = (
    "[指挥官协作约定] 本会话由外部指挥官通过 codex queue 驱动。"
    "遇到需要确认的越界改动、方案歧义、权限或高风险决策时，请不要调用 "
    "`request_user_input_async` 或 `request_user_input` 弹窗（外部队列无法在运行中 steer 弹窗，会导致回复阻塞）；"
    "请先完成当前无歧义工作后直接结束本轮回复，并在回复末尾用清晰选项列出待确认问题，等待下一轮消息继续执行。"
)
COMPUTE_DISPATCH_CONTRACT = (
    "[Compute Dispatch Contract]\n"
    "Check live capacity and compute remotely only; launch small independent batches (<=4 jobs) or mature recipes directly without serial piloting—for larger (>=5) or dependency-chained batches on an unverified (cluster, env, solver) path, run 1 representative pilot first (inspect at ~15 min, never auto-kill on that timer or pass on status/load alone; verify logged step, non-empty checkpoint, and measured sec/step), then launch siblings directly with full-job wall-times and no pilot cutoff.\n"
    "Separate P0 mainline from P1/P2 background sweeps; give heavy compute and remote commands hard full-job wall-time limits and observable progress, monitoring with watch_job.py (--status-cmd for external orchestrators, --ready-cmd for early mainline wakeup, --max-sec-per-step for slowdown detection, --budget-hours/--state for cumulative budget escalation).\n"
    "For work over 5 minutes, launch detached with atomic checkpoints and immediately end this turn with JobID/PID, log and checkpoint paths, measured sec/step and ETA (or ETA=unknown), and a status command; put the JobID/PID, log and checkpoint paths in the final 5 lines of the reply."
)
CODEX_CONFIG_PATH = os.path.expanduser("~/.codex/config.toml")


def inject_no_popup_protocol(prompt: str, allow_async_questions: bool = False) -> str:
    """Append the no-popup collaboration note to newly spawned Codex worker prompts unless opted out."""
    if allow_async_questions:
        return prompt
    if "request_user_input_async" in prompt or "[指挥官协作约定]" in prompt:
        return prompt
    return prompt.rstrip() + "\n\n" + NO_POPUP_PROTOCOL_NOTE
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


def auto_link_active_commander(project_dir: str, node_or_session_id: str, commander_id: Optional[str] = None) -> None:
    if not project_dir or not node_or_session_id:
        return
    wf_path = Path(project_dir) / ".agy-codex" / "workflow.json"
    if not wf_path.exists():
        return
    keep_existing = False
    if not commander_id:
        caller = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        registered = None
        if caller:
            try:
                data = json.loads(wf_path.read_text(encoding="utf-8"))
                registered = next((c for c in (data.get("commanders") or []) if c.get("conversation_id") == caller and c.get("status") == "active"), None)
            except (OSError, ValueError) as exc:
                print(f"WORKFLOW_WARN: Could not resolve caller: {exc}", file=sys.stderr)
        commander_id = caller if registered else "@active-main"
        keep_existing = not registered or registered.get("role") == "main"
    run_workflow_sync([
        "commander", "link",
        "--project", os.path.abspath(project_dir),
        "--id", commander_id,
        "--manages", node_or_session_id,
        "--existing-nodes-only",
    ] + (["--keep-existing-active"] if keep_existing else []))


def print_parallel_candidates(project_dir: str, node_id: str, session_id: str) -> None:
    meta = Path(project_dir) / ".agy-codex"
    try:
        workflow = json.loads((meta / "workflow.json").read_text(encoding="utf-8")) if (meta / "workflow.json").exists() else {}
        todos = json.loads((meta / "todo.json").read_text(encoding="utf-8")) if (meta / "todo.json").exists() else {}
    except (OSError, ValueError) as exc:
        print(f"WORKFLOW_WARN: Could not read parallel candidates: {exc}", file=sys.stderr)
        return

    nodes = workflow.get("nodes", [])
    edges = [e for e in workflow.get("edges", []) if e.get("kind") not in ("ref", "ops")]
    # The current branch and its downstream dependencies cannot advance independently.
    excluded = {node_id} | {n["id"] for n in nodes if n.get("session_id") == session_id}
    while True:
        downstream = {e["to"] for e in edges if e["from"] in excluded}
        if downstream <= excluded:
            break
        excluded.update(downstream)

    candidates = []
    represented = set()
    blocked = set()
    for item in todos.get("items", []):
        linked = item.get("workflow_node_id")
        if item.get("status") == "blocked" and linked:
            blocked.add(linked)
        if item.get("status") not in ("todo", "doing") or linked in excluded or item.get("session_id") == session_id:
            continue
        candidates.append(f"todo {item['id']} [{item['status']}]: {item['title']}")
        if linked:
            represented.add(linked)

    non_leaves = {e["from"] for e in edges}
    for node in nodes:
        nid = node["id"]
        if nid in excluded or nid in represented or nid in blocked or node.get("status") in ("blocked", "done"):
            continue
        outcome = node.get("outcome")
        if outcome in ("in_progress", "rework") or (not outcome and nid not in non_leaves):
            candidates.append(f"node {nid} [{outcome or 'unresolved'}]: {node['title']}")
    if candidates:
        print("NEXT_PARALLEL_CANDIDATES:")
        for candidate in candidates[:5]:
            print("  - " + " ".join(candidate.split())[:180])


def fmt_ts(ts: Optional[int]) -> str:
    if not ts:
        return "-"
    try:
        # Handle seconds vs milliseconds
        val = ts / 1000.0 if ts > 10_000_000_000 else float(ts)
        return dt.datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def resolve_desktop_thread(
    target: str,
    cwd_filter: Optional[str] = None,
    sources: Tuple[str, ...] = ("vscode", "exec"),
) -> Dict[str, str]:
    """Resolve UUID, @latest, or title keyword to a Codex thread (vscode or exec)."""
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

    src_placeholders = ",".join("?" for _ in sources)
    src_clause = f"source IN ({src_placeholders})"

    if target == "@latest":
        if cwd_filter:
            rows = query_db(
                f"SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
                f"WHERE {src_clause} AND cwd = ? ORDER BY updated_at DESC LIMIT 1",
                (*sources, cwd_filter),
            )
            if rows:
                r = rows[0]
                return {
                    "id": r[0], "title": r[1] or "", "cwd": r[2] or "",
                    "source": r[3] or "", "rollout_path": r[4] or "", "updated_at": fmt_ts(r[5]),
                }
        rows = query_db(
            f"SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
            f"WHERE {src_clause} ORDER BY updated_at DESC LIMIT 1",
            sources,
        )
        if not rows:
            sys.exit(f"ERROR: No Codex threads found for sources={sources}.")
        r = rows[0]
        return {
            "id": r[0], "title": r[1] or "", "cwd": r[2] or "",
            "source": r[3] or "", "rollout_path": r[4] or "", "updated_at": fmt_ts(r[5]),
        }

    # Substring match on title
    if cwd_filter:
        rows = query_db(
            f"SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
            f"WHERE {src_clause} AND cwd = ? AND title LIKE ? ORDER BY updated_at DESC LIMIT 5",
            (*sources, cwd_filter, f"%{target}%"),
        )
    else:
        rows = []
    if not rows:
        rows = query_db(
            f"SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
            f"WHERE {src_clause} AND title LIKE ? ORDER BY updated_at DESC LIMIT 5",
            (*sources, f"%{target}%"),
        )
    if not rows:
        sys.exit(f"ERROR: No Codex thread matched keyword: {target!r}")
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


def is_turn_active(rollout_path: str) -> bool:
    """Return True if rollout_path shows an active in-flight turn (last lifecycle event is task_started)."""
    if not rollout_path or not os.path.exists(rollout_path):
        return False
    last_state: Optional[str] = None
    with open(rollout_path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            if '"event_msg"' not in raw:
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            if ev.get("type") != "event_msg":
                continue
            ev_type = (ev.get("payload") or {}).get("type")
            if ev_type in ("task_started", "task_complete", "turn_aborted"):
                last_state = ev_type
    return last_state == "task_started"


def extract_answered_question_item_ids(rollout_path: str, after_line: int = 0) -> set:
    """Return all questionItemId strings answered in user messages strictly after `after_line`."""
    answered = set()
    if not rollout_path or not os.path.exists(rollout_path):
        return answered
    with open(rollout_path, "r", encoding="utf-8", errors="replace") as f:
        for line_no, raw in enumerate(f, 1):
            if line_no <= after_line:
                continue
            if "send_user_message_question_reply" not in raw:
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            if ev.get("type") != "response_item":
                continue
            payload = ev.get("payload") or {}
            if payload.get("type") != "message" or payload.get("role") != "user":
                continue
            for part in payload.get("content") or []:
                text = part.get("text") or ""
                for m in QUESTION_REPLY_RE.finditer(text):
                    try:
                        items = json.loads(m.group(1))
                    except Exception:
                        continue
                    if isinstance(items, list):
                        for it in items:
                            if isinstance(it, dict) and it.get("questionItemId"):
                                answered.add(it["questionItemId"])
    return answered


def wait_for_reply_delivery(
    rollout_path: str,
    question_item_ids: List[str],
    after_line: int = 0,
    timeout: float = 6.0,
    poll: float = 0.5,
) -> bool:
    """Poll rollout_path briefly to confirm all question_item_ids actually landed in the rollout."""
    needed = set(question_item_ids)
    if not needed:
        return True
    deadline = time.time() + max(0.0, timeout)
    while True:
        landed = extract_answered_question_item_ids(rollout_path, after_line=after_line)
        if needed.issubset(landed):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(min(poll, max(0.05, deadline - time.time())))


def load_queued_question_ids(project_dir: str, thread_id: Optional[str] = None) -> Tuple[set, set]:
    """Return (queued_item_ids, queued_call_ids) recorded as queued-but-not-verified in graph.jsonl."""
    queued_item_ids = set()
    queued_call_ids = set()
    if not project_dir:
        return queued_item_ids, queued_call_ids
    ledger = Path(project_dir) / ".agy-codex" / "graph.jsonl"
    if not ledger.exists():
        return queued_item_ids, queued_call_ids
    try:
        for raw in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(raw)
            except Exception:
                continue
            if thread_id and rec.get("thread_id") != thread_id:
                continue
            ev = rec.get("event")
            is_queued_rec = ev == "question_reply_queued" or (
                ev == "question_replied" and rec.get("delivered") is not True
            )
            if not is_queued_rec:
                continue
            if rec.get("call_id"):
                queued_call_ids.add(rec["call_id"])
            if rec.get("question_item_id"):
                queued_item_ids.add(rec["question_item_id"])
            for qid in rec.get("question_item_ids") or []:
                if isinstance(qid, str):
                    queued_item_ids.add(qid)
    except Exception:
        pass
    return queued_item_ids, queued_call_ids


def safe_thread_title(title: str) -> str:
    cleaned = (title or "").strip()
    if cleaned.startswith("<send_user_message_question_reply>"):
        return ""
    return cleaned[:80]


def build_question_reply_message(pairs: List[Tuple[Dict, str]]) -> str:
    """Serialize one or more (question, answer) pairs in Codex Desktop UI's exact compact JSON format."""
    payload_items = [
        {
            "questionItemId": q["question_item_id"],
            "question": q["question"],
            "answer": ans.strip(),
        }
        for q, ans in pairs
    ]
    return (
        "<send_user_message_question_reply>\n"
        + json.dumps(payload_items, ensure_ascii=False, separators=(",", ":"))
        + "\n</send_user_message_question_reply>"
    )


def format_pending_questions(
    thread: Dict[str, str],
    questions: List[Dict],
    queued_item_ids: Optional[set] = None,
) -> str:
    queued_set = queued_item_ids or set()
    lines = []
    by_call: Dict[str, List[Dict]] = {}
    for q in questions:
        by_call.setdefault(q["call_id"], []).append(q)
    for q in questions:
        q_state = " [QUEUED_MID_TURN]" if q["question_item_id"] in queued_set else ""
        lines.append(
            f"PENDING_QUESTION{q_state} | thread={thread['id']} | title={safe_thread_title(thread['title'])[:60]} | "
            f"call_id={q['call_id']} | index={q['index']} | line={q['line_no']}"
        )
        lines.append(f"  Question: {q['question']}")
        if q["options"]:
            for i, opt in enumerate(q["options"], 1):
                lines.append(f"  Option {i}: {opt}")
        if q["question_item_id"] in queued_set:
            lines.append(
                f"  Queued note: Reply already in Follow-up Queue; wait for turn end or click '↪ 引导' in Codex Desktop "
                f"(open \"codex://threads/{thread['id']}\")."
            )
        else:
            lines.append(
                f"  Reply cmd: python3 {os.path.abspath(__file__)} reply {thread['id']} "
                f"--call-id {q['call_id']} --index {q['index']} --auto-open --answer \"<chosen_answer>\""
            )
    for cid, grp in by_call.items():
        if len(grp) > 1 and any(q["question_item_id"] not in queued_set for q in grp):
            placeholders = " ".join(f'"<answer_{q["index"]}>"' for q in grp)
            lines.append(
                f"  Batch reply cmd (call_id={cid}): python3 {os.path.abspath(__file__)} reply {thread['id']} "
                f"--call-id {cid} --auto-open --answers {placeholders}"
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


def compact_readout(output: str, thread_id: str, from_line: int) -> str:
    """Bound the entire compact readout, preserving the latest reply and cursor."""
    hint = f"Full readout: read_session.py read {thread_id} --from-line {from_line} -m 0 --all\n"
    output = output.rstrip("\n") + "\n"
    budget = COMPACT_READOUT_CHARS - len(hint)
    if len(output) > budget:
        notice = "\n[Compact readout truncated. See full readout command below.]\n"
        facts, boundary, remainder = output.partition("=== END TURN FACTS DIGEST ===\n")
        facts_budget = budget - len(notice) - len(boundary) - len(remainder)
        if boundary and facts_budget >= 200:
            output = facts[:facts_budget].rstrip() + notice + boundary + remainder
        else:
            # Fallback for long headers, diagnostics, or readouts without a facts digest.
            allowance = budget - len(notice)
            tail = int(allowance * 0.65)
            output = output[:allowance - tail] + notice + output[-tail:]
    return output + hint


class CompactStdout:
    """Stream command status immediately while reserving a bounded exit tail."""

    def __init__(self, stream):
        self.stream = stream
        self.tail_budget = 500
        self.remaining = COMPACT_STDOUT_CHARS - self.tail_budget
        self.tail = ""
        self.overflow = False

    def write(self, value):
        head = value[:self.remaining]
        if head:
            self.stream.write(head)
            self.remaining -= len(head)
        self.tail += value[len(head):]
        if len(self.tail) > self.tail_budget:
            self.overflow = True
            self.tail = self.tail[-self.tail_budget:]
        return len(value)

    def flush(self):
        self.stream.flush()

    def finish(self):
        if self.overflow:
            notice = "\n[Output truncated. Use read_session.py or drive_codex.py pending for full details.]\n"
            self.stream.write(notice + self.tail[-(self.tail_budget - len(notice)):])
        else:
            self.stream.write(self.tail)
        self.stream.flush()


def read_incremental(
    thread_id: str,
    from_line: int,
    show_tools: bool = True,
    facts_first: bool = True,
    facts_only: bool = False,
    user_max_chars: int = 240,
    full_prose: bool = False,
) -> str:
    if not os.path.isfile(READ_SESSION_SCRIPT):
        return f"(read_session.py not found at {READ_SESSION_SCRIPT})"
    cmd = ["python3", READ_SESSION_SCRIPT, "read", thread_id, "--from-line", str(from_line)]
    if user_max_chars > 0:
        cmd.extend(["--user-max-chars", str(user_max_chars)])
    if show_tools:
        cmd.append("--show-tools")
    if facts_only:
        cmd.append("--facts-only")
    else:
        if facts_first:
            cmd.append("--facts-first")
        if full_prose:
            cmd.extend(["-m", "0", "--all"])
        else:
            cmd.extend(["-m", str(COMPACT_PROSE_CHARS), "--compact"])
    p = subprocess.run(cmd, capture_output=True, text=True)
    output = p.stdout + "\n" + p.stderr if p.returncode != 0 else p.stdout
    if not full_prose and not facts_only:
        return compact_readout(output, thread_id, from_line)
    return output


def watch_command(thread_id: str, from_line: int, args: argparse.Namespace) -> str:
    cmd = f"drive_codex.py watch {thread_id} --from-line {from_line}"
    if getattr(args, "facts_only", False):
        cmd += " --facts-only"
    elif getattr(args, "full_prose", False):
        cmd += " --full-prose"
    return cmd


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


def build_exec_new_cmd(
    codex: str,
    project_dir: str,
    model: Optional[str] = None,
    thinking: Optional[str] = None,
    sandbox: str = "auto",
) -> List[str]:
    """Build a `codex exec --json` command that reads the initial prompt from stdin."""
    cmd = [codex, "exec", "--json", "--skip-git-repo-check", "-C", project_dir]
    if sandbox == "read-only":
        cmd += ["-s", "read-only"]
    elif sandbox == "workspace-write":
        cmd += ["-s", "workspace-write"]
    elif sandbox == "danger-full-access":
        cmd += ["--dangerously-bypass-approvals-and-sandbox"]
    else:
        cmd += ["--approve-for-me"]
    if model:
        cmd += ["-m", model]
    if thinking:
        cmd += ["-c", f"model_reasoning_effort={json.dumps(thinking)}"]
    cmd.append("-")
    return cmd


def build_exec_resume_cmd(
    codex: str,
    thread_id: str,
    model: Optional[str] = None,
    thinking: Optional[str] = None,
) -> List[str]:
    """Build a `codex exec resume --json` command that reads the follow-up prompt from stdin."""
    cmd = [codex, "exec", "resume", "--json", "--skip-git-repo-check"]
    if model:
        cmd += ["-m", model]
    if thinking:
        cmd += ["-c", f"model_reasoning_effort={json.dumps(thinking)}"]
    cmd += [thread_id, "-"]
    return cmd


def _parse_thread_id_from_jsonl(text: str) -> Optional[str]:
    for raw in text.splitlines():
        if '"thread.started"' not in raw:
            continue
        try:
            ev = json.loads(raw)
        except Exception:
            continue
        if ev.get("type") == "thread.started" and ev.get("thread_id"):
            return str(ev["thread_id"])
    return None


def _exec_log_path(project_dir: str, prefix: str) -> Path:
    base = Path(project_dir) / ".agy-codex" / "exec_logs"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except Exception:
        base = Path("/tmp") / "agy_codex_exec_logs"
        base.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return base / f"{prefix}_{stamp}_{uuid.uuid4().hex[:8]}.jsonl"


def _terminate_process_group(pid: int, grace: float = 3.0) -> None:
    """Send SIGTERM then SIGKILL to a detached process group without hanging on inherited pipes."""
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            return
    deadline = time.monotonic() + max(0.2, grace)
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except Exception:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass


def _extract_exec_error_tail(log_path: Path, max_chars: int = 800) -> str:
    """Return non-JSON stderr/error lines (or raw tail) from an exec log file."""
    if not log_path.exists():
        return ""
    raw = log_path.read_text(encoding="utf-8", errors="replace")
    non_json: List[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("{") and s.endswith("}"):
            try:
                ev = json.loads(s)
                if isinstance(ev, dict) and ev.get("type") in ("error", "turn.failed"):
                    non_json.append(s)
                continue
            except Exception:
                pass
        non_json.append(line)
    text = "\n".join(non_json).strip() or raw.strip()
    return text[-max_chars:]


def run_codex_exec_sync(
    cmd: List[str],
    prompt: str,
    cwd: str,
    timeout: int = 1800,
    idle_timeout: int = 600,
    kill_on_timeout: bool = False,
    project_dir: Optional[str] = None,
    prefix: str = "exec",
    rollout_path: str = "",
    poll: float = 1.0,
) -> Dict[str, Any]:
    """Run `codex exec` / `codex exec resume` in a detached process group and monitor its log/rollout stream.

    - Redirects stdout/stderr to a log file (eliminating pipe-EOF hangs on timeout/kill).
    - Tracks real activity (exec log + rollout file growth): only kills on true stall (`idle_timeout`).
    - On wall-clock `timeout`, leaves an actively working process running in the background by default
      (`status="still_running"`) unless `kill_on_timeout=True`.
    """
    log_path = _exec_log_path(project_dir or cwd, prefix)
    prompt_path = log_path.with_suffix(".prompt.txt")
    prompt_path.write_text(prompt, encoding="utf-8")
    with open(prompt_path, "r", encoding="utf-8") as fin, open(log_path, "w", encoding="utf-8") as fout:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=fin,
            stdout=fout,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    started = time.monotonic()
    last_activity = started
    last_log_size = 0
    last_rollout_size = os.path.getsize(rollout_path) if (rollout_path and os.path.exists(rollout_path)) else 0
    tid: Optional[str] = None
    active_rollout = rollout_path
    sleep_step = max(0.1, min(1.0, float(poll or 1.0)))

    while True:
        now = time.monotonic()
        if log_path.exists():
            try:
                cur_log_size = log_path.stat().st_size
            except OSError:
                cur_log_size = last_log_size
            if cur_log_size != last_log_size:
                last_log_size = cur_log_size
                last_activity = now
                if not tid:
                    tid = _parse_thread_id_from_jsonl(log_path.read_text(encoding="utf-8", errors="replace"))
                    if tid and not active_rollout:
                        info = lookup_thread_in_db(tid, retries=1, delay=0.0)
                        if info and info.get("rollout_path"):
                            active_rollout = info["rollout_path"]
                            if os.path.exists(active_rollout):
                                last_rollout_size = os.path.getsize(active_rollout)

        if active_rollout and os.path.exists(active_rollout):
            try:
                cur_r_size = os.path.getsize(active_rollout)
            except OSError:
                cur_r_size = last_rollout_size
            if cur_r_size != last_rollout_size:
                last_rollout_size = cur_r_size
                last_activity = now

        rc = proc.poll()
        if rc is not None:
            if not tid and log_path.exists():
                tid = _parse_thread_id_from_jsonl(log_path.read_text(encoding="utf-8", errors="replace"))
            err = _extract_exec_error_tail(log_path) if rc != 0 else ""
            return {
                "thread_id": tid,
                "returncode": rc,
                "status": "done" if rc == 0 else f"exec_error({rc})",
                "pid": proc.pid,
                "exec_log": str(log_path),
                "stderr": err,
            }

        if idle_timeout > 0 and (now - last_activity) >= idle_timeout:
            _terminate_process_group(proc.pid)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            if not tid and log_path.exists():
                tid = _parse_thread_id_from_jsonl(log_path.read_text(encoding="utf-8", errors="replace"))
            return {
                "thread_id": tid,
                "returncode": 124,
                "status": "idle_timeout",
                "pid": proc.pid,
                "exec_log": str(log_path),
                "stderr": f"No output or rollout activity for {idle_timeout}s; terminated process group {proc.pid}.",
            }

        if timeout > 0 and (now - started) >= timeout:
            if not tid and log_path.exists():
                tid = _parse_thread_id_from_jsonl(log_path.read_text(encoding="utf-8", errors="replace"))
            if kill_on_timeout:
                _terminate_process_group(proc.pid)
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
                return {
                    "thread_id": tid,
                    "returncode": 124,
                    "status": "timeout",
                    "pid": proc.pid,
                    "exec_log": str(log_path),
                    "stderr": f"Exceeded wall-clock timeout {timeout}s; terminated process group {proc.pid}.",
                }
            return {
                "thread_id": tid,
                "returncode": 124,
                "status": "still_running",
                "pid": proc.pid,
                "exec_log": str(log_path),
                "stderr": "",
            }

        time.sleep(0.25 if (now - started) < 10.0 else sleep_step)


def spawn_codex_exec_detached(
    cmd: List[str],
    prompt: str,
    cwd: str,
    project_dir: str,
    prefix: str = "exec",
    wait_for_thread_id: bool = True,
    start_timeout: float = 20.0,
) -> Tuple[Optional[str], int, str]:
    """Spawn `codex exec` detached (start_new_session=True) and optionally wait briefly for thread.started."""
    log_path = _exec_log_path(project_dir, prefix)
    prompt_path = log_path.with_suffix(".prompt.txt")
    prompt_path.write_text(prompt, encoding="utf-8")
    with open(prompt_path, "r", encoding="utf-8") as fin, open(log_path, "w", encoding="utf-8") as fout:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=fin,
            stdout=fout,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    tid: Optional[str] = None
    if wait_for_thread_id:
        deadline = time.time() + max(1.0, start_timeout)
        while time.time() < deadline:
            if log_path.exists():
                tid = _parse_thread_id_from_jsonl(log_path.read_text(encoding="utf-8", errors="replace"))
                if tid:
                    break
            if proc.poll() is not None:
                if log_path.exists():
                    tid = _parse_thread_id_from_jsonl(log_path.read_text(encoding="utf-8", errors="replace"))
                break
            time.sleep(0.25)
    return tid, proc.pid, str(log_path)


def lookup_thread_in_db(tid: str, retries: int = 8, delay: float = 0.25) -> Optional[Dict[str, str]]:
    for _ in range(max(1, retries)):
        rows = query_db(
            "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads WHERE id = ?",
            (tid,),
        )
        if rows:
            r = rows[0]
            return {
                "id": r[0], "title": r[1] or "", "cwd": r[2] or "",
                "source": r[3] or "", "rollout_path": r[4] or "", "updated_at": fmt_ts(r[5]),
            }
        time.sleep(delay)
    return None


def cmd_list(args: argparse.Namespace) -> None:
    src_mode = getattr(args, "source", "all") or "all"
    if src_mode == "vscode":
        clauses = ["source = 'vscode'"]
    elif src_mode == "exec":
        clauses = ["source = 'exec'"]
    else:
        clauses = ["source IN ('vscode', 'exec')"]
    params: List = []
    if args.cwd:
        clauses.append("cwd = ?")
        params.append(args.cwd)
    if args.query:
        clauses.append("title LIKE ?")
        params.append(f"%{args.query}%")
    where = " AND ".join(clauses)
    rows = query_db(
        f"SELECT id, updated_at, source, cwd, title FROM threads WHERE {where} ORDER BY updated_at DESC LIMIT ?",
        tuple(params + [args.limit]),
    )
    if not rows:
        print(f"No Codex threads found (source={src_mode}).")
        return
    for tid, upd, src, cwd, title in rows:
        short_title = (title or "(untitled)").replace("\n", " ")[:90]
        print(f"{tid} | {fmt_ts(upd)} | {src:<6} | {cwd} | {short_title}")


def cmd_send(args: argparse.Namespace) -> None:
    codex = find_codex_bin()
    message = load_text_arg(args.message, args.message_file, args.stdin, "--message / --message-file / --stdin")
    if getattr(args, "compute", False):
        args.no_wait = True
        message += "\n\n" + COMPUTE_DISPATCH_CONTRACT
    thread = resolve_desktop_thread(args.target, cwd_filter=args.cwd)
    tid = thread["id"]
    rollout = thread["rollout_path"]
    start_lines = count_lines(rollout)
    req_model = (getattr(args, "model", None) or "").strip() or None
    req_thinking = (getattr(args, "thinking", None) or "").strip() or None

    if thread["source"] == "exec":
        cwd = thread["cwd"] or os.getcwd()
        cmd = build_exec_resume_cmd(codex, tid, model=req_model, thinking=req_thinking)
        append_graph_event(cwd, {
            "event": "turn_sent",
            "thread_id": tid,
            "parent_id": "agy-main",
            "branch": args.branch or tid[:8],
            "title": safe_thread_title(thread["title"]),
            "status": "running",
            "source": "exec",
            "summary": message.strip().replace("\n", " ")[:160],
            "rollout_path": rollout,
            **({"model": req_model} if req_model else {}),
            **({"thinking": req_thinking} if req_thinking else {}),
        })
        auto_link_active_commander(cwd, tid, getattr(args, "commander", None))
        if args.no_wait:
            _, pid, exec_log = spawn_codex_exec_detached(
                cmd, message, cwd=cwd, project_dir=cwd, prefix=f"resume_{tid[:8]}", wait_for_thread_id=False
            )
            print(f"EXEC_RESUMED_DETACHED -> thread={tid} | pid={pid} | cwd={cwd} | start_line={start_lines}")
            print(f"EXEC_LOG: {exec_log}")
            print(f"Next incremental read: --from-line {start_lines + 1}")
            print(f"WATCH_CMD: {watch_command(tid, start_lines + 1, args)}")
            return

        res = run_codex_exec_sync(
            cmd,
            message,
            cwd=cwd,
            timeout=args.timeout,
            idle_timeout=getattr(args, "idle_timeout", 600),
            kill_on_timeout=getattr(args, "kill_on_timeout", False),
            project_dir=cwd,
            prefix=f"resume_{tid[:8]}",
            rollout_path=rollout,
            poll=getattr(args, "poll", 1.0),
        )
        rc = res["returncode"]
        err = res["stderr"]
        exec_pid = res["pid"]
        exec_log = res["exec_log"]
        total_lines = count_lines(rollout)
        if rc == 0:
            status = "task_complete"
            ledger_status = "done"
        elif res["status"] == "still_running":
            status = "still_running"
            ledger_status = "running"
        else:
            status = res["status"]
            ledger_status = status
        if err and rc != 0:
            print(f"EXEC_STDERR: {err[:600]}", file=sys.stderr)
        if status == "still_running":
            print(
                f"STILL_RUNNING: thread={tid} | pid={exec_pid} | exec_log={exec_log} "
                f"(still active after {args.timeout}s; left running in background — "
                f"resume waiting via: {watch_command(tid, start_lines + 1, args)})",
                file=sys.stderr,
            )
        else:
            append_graph_event(cwd, {
                "event": "turn_done",
                "thread_id": tid,
                "parent_id": "agy-main",
                "branch": args.branch or tid[:8],
                "title": safe_thread_title(thread["title"]),
                "status": ledger_status,
                "source": "exec",
                "summary": f"lines {start_lines + 1}..{total_lines}",
                "rollout_path": rollout,
                "pid": exec_pid,
                "exec_log": exec_log,
            })
        print(f"STATUS: {status} | total_lines={total_lines} (new={total_lines - start_lines})")
        print("=== INCREMENTAL OUTPUT ===")
        print(read_incremental(
            tid, start_lines + 1,
            show_tools=not args.no_tools,
            facts_only=getattr(args, "facts_only", False),
            full_prose=getattr(args, "full_prose", False),
        ))
        if rc != 0:
            sys.exit(2 if rc == 124 else rc)
        return

    if req_model or req_thinking:
        print(
            "WARN: --model / --thinking only apply to exec threads on `send`; "
            "`codex queue` reuses the existing Desktop (vscode) thread's model and reasoning effort.",
            file=sys.stderr,
        )

    warn = queue_thread_message(codex, tid, message, auto_open=args.auto_open)
    print(f"QUEUED -> thread={tid} | cwd={thread['cwd']} | start_line={start_lines}")
    if warn and not args.auto_open:
        print(f"HINT: If the session was evicted from Codex Desktop memory, wake it via: open \"codex://threads/{tid}\"", file=sys.stderr)

    append_graph_event(thread["cwd"], {
        "event": "turn_sent",
        "thread_id": tid,
        "parent_id": "agy-main",
        "branch": args.branch or tid[:8],
        "title": safe_thread_title(thread["title"]),
        "status": "running",
        "summary": message.strip().replace("\n", " ")[:160],
        "rollout_path": rollout,
    })
    auto_link_active_commander(thread["cwd"], tid, getattr(args, "commander", None))

    if args.no_wait:
        print(f"Next incremental read: --from-line {start_lines + 1}")
        print(f"WATCH_CMD: {watch_command(tid, start_lines + 1, args)}")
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
        print(read_incremental(
            tid, start_lines + 1,
            show_tools=not args.no_tools,
            facts_only=getattr(args, "facts_only", False),
            full_prose=getattr(args, "full_prose", False),
        ))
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
    print(read_incremental(
        tid, start_lines + 1,
        show_tools=not args.no_tools,
        facts_only=getattr(args, "facts_only", False),
        full_prose=getattr(args, "full_prose", False),
    ))
    if not ok:
        sys.exit(2)


def cmd_new(args: argparse.Namespace) -> None:
    codex = find_codex_bin()
    raw_prompt = load_text_arg(args.prompt, args.prompt_file, args.stdin, "--prompt / --prompt-file / --stdin")
    compute = getattr(args, "compute", False)
    if compute:
        args.no_wait_new = True
        if args.workflow_outcome is None:
            args.workflow_outcome = "in_progress"
    project_dir = os.path.abspath(args.project)
    req_model = (getattr(args, "model", None) or "").strip() or None
    req_thinking = (getattr(args, "thinking", None) or "").strip() or None
    use_desktop = getattr(args, "desktop", False)

    if not use_desktop:
        if compute:
            raw_prompt += "\n\n" + COMPUTE_DISPATCH_CONTRACT
        sandbox = getattr(args, "sandbox", "auto") or "auto"
        cmd = build_exec_new_cmd(codex, project_dir, model=req_model, thinking=req_thinking, sandbox=sandbox)
        exec_log = None
        exec_pid = None
        rc = 0
        err = ""
        if args.no_wait_new:
            new_tid, exec_pid, exec_log = spawn_codex_exec_detached(
                cmd,
                raw_prompt,
                cwd=project_dir,
                project_dir=project_dir,
                prefix="exec",
                wait_for_thread_id=True,
                start_timeout=max(10.0, float(args.start_timeout or 20)),
            )
            if not new_tid:
                log_tail = ""
                if exec_log and os.path.isfile(exec_log):
                    log_tail = Path(exec_log).read_text(encoding="utf-8", errors="replace")[-1200:]
                sys.exit(f"ERROR: Could not capture thread_id from detached `codex exec` (pid={exec_pid}, log={exec_log}).\n{log_tail}")
            ok = True
            status = "running"
        else:
            res = run_codex_exec_sync(
                cmd,
                raw_prompt,
                cwd=project_dir,
                timeout=args.timeout,
                idle_timeout=getattr(args, "idle_timeout", 600),
                kill_on_timeout=getattr(args, "kill_on_timeout", False),
                project_dir=project_dir,
                prefix="exec",
                poll=getattr(args, "poll", 1.0),
            )
            new_tid = res["thread_id"]
            rc = res["returncode"]
            err = res["stderr"]
            exec_pid = res["pid"]
            exec_log = res["exec_log"]
            if err and rc != 0:
                print(f"EXEC_STDERR: {err[:800]}", file=sys.stderr)
            if not new_tid:
                sys.exit(f"ERROR: `codex exec` exited with code {rc} without emitting thread.started (log={exec_log}).\n{err[:800]}")
            ok = rc == 0
            if res["status"] == "still_running":
                status = "running"
                print(
                    f"STILL_RUNNING: thread={new_tid} | pid={exec_pid} | exec_log={exec_log} "
                    f"(still active after {args.timeout}s; left running in background — "
                    f"resume waiting via: {watch_command(new_tid, 1, args)})",
                    file=sys.stderr,
                )
            else:
                status = res["status"]

        new_thread = lookup_thread_in_db(new_tid) or {
            "id": new_tid,
            "title": args.title or "",
            "cwd": project_dir,
            "source": "exec",
            "rollout_path": "",
            "updated_at": "-",
        }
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
            + (f"\nNEW_THREAD_PID: {exec_pid}" if exec_pid else "")
            + (f"\nNEW_THREAD_EXEC_LOG: {exec_log}" if exec_log else "")
        )
        branch_name = args.branch or (args.title or new_thread["id"][:8])
        spawn_event = {
            "event": "spawn",
            "thread_id": new_thread["id"],
            "parent_id": "agy-main",
            "branch": branch_name,
            "title": args.title or new_thread["title"][:80],
            "status": status,
            "source": new_thread["source"],
            "summary": raw_prompt.strip().replace("\n", " ")[:160],
            "rollout_path": new_thread["rollout_path"],
        }
        if effective_model:
            spawn_event["model"] = effective_model
        if effective_effort:
            spawn_event["thinking"] = effective_effort
        if exec_pid:
            spawn_event["pid"] = exec_pid
        if exec_log:
            spawn_event["exec_log"] = exec_log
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
                "--title", args.title or new_thread["title"][:80] or new_thread["id"][:8],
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
            auto_link_active_commander(project_dir, args.workflow_node or f"s-{new_thread['id'][:8]}", getattr(args, "commander", None))
        if args.no_wait_new:
            print(f"WATCH_CMD: {watch_command(new_tid, 1, args)}")
            print_parallel_candidates(project_dir, args.workflow_node or f"s-{new_tid[:8]}", new_tid)
        if not args.no_wait_new:
            print("=== NEW THREAD READOUT ===")
            print(read_incremental(
                new_thread["id"], 1,
                show_tools=not getattr(args, "no_tools", False),
                facts_only=getattr(args, "facts_only", False),
                full_prose=getattr(args, "full_prose", False),
            ))
        if not ok:
            sys.exit(2 if rc == 124 else rc)
        return

    # Legacy/optional Desktop-visible path (--desktop): spawn via Desktop Launcher (source='vscode')
    prompt = inject_no_popup_protocol(
        raw_prompt,
        allow_async_questions=getattr(args, "allow_async_questions", False),
    )
    if compute:
        prompt += "\n\n" + COMPUTE_DISPATCH_CONTRACT
    launcher = resolve_desktop_thread(
        args.launcher,
        cwd_filter=project_dir if args.launcher == "@latest" else None,
        sources=("vscode",),
    )
    ltid = launcher["id"]
    lrollout = launcher["rollout_path"]
    start_lines = count_lines(lrollout)

    wait_clause = (
        "创建后不要等待该新会话执行结束，直接立刻返回新会话的 threadId 即可。"
        if args.no_wait_new
        else "创建后请调用 wait_threads 等待该新会话完成第一轮回复，再把新会话的 threadId 和回复摘要返回给我。"
    )
    title_clause = f"标题设为「{args.title}」，" if args.title else ""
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

    # The Launcher readout is internal: keep it intact for thread resolution.
    inc = read_incremental(ltid, start_lines + 1, show_tools=True, full_prose=True)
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
        if not (getattr(args, "full_prose", False) or getattr(args, "facts_only", False)):
            print(compact_readout(inc, ltid, start_lines + 1))
        else:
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
        "summary": raw_prompt.strip().replace("\n", " ")[:160],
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
        auto_link_active_commander(project_dir, args.workflow_node or f"s-{new_thread['id'][:8]}", getattr(args, "commander", None))
    if args.no_wait_new:
        print(f"WATCH_CMD: {watch_command(new_thread['id'], 1, args)}")
        print_parallel_candidates(project_dir, args.workflow_node or f"s-{new_thread['id'][:8]}", new_thread["id"])
    if not args.no_wait_new:
        print("=== NEW THREAD READOUT ===")
        print(read_incremental(
            new_thread["id"], 1,
            show_tools=not args.no_tools,
            facts_only=getattr(args, "facts_only", False),
            full_prose=getattr(args, "full_prose", False),
        ))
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
            "WHERE source IN ('vscode', 'exec') AND cwd = ? ORDER BY updated_at DESC LIMIT 8",
            (abs_proj,),
        )
    else:
        rows = query_db(
            "SELECT id, title, cwd, source, rollout_path, updated_at FROM threads "
            "WHERE source IN ('vscode', 'exec') ORDER BY updated_at DESC LIMIT 8"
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
    queued_by_tid: Dict[str, set] = {}
    active_by_tid: Dict[str, bool] = {}
    for th in threads:
        q_items, _ = load_queued_question_ids(th["cwd"], thread_id=th["id"])
        queued_by_tid[th["id"]] = q_items
        active_by_tid[th["id"]] = is_turn_active(th["rollout_path"])
        qs = extract_pending_questions(th["rollout_path"])
        for q in qs:
            all_pending.append({
                "thread": th,
                "queued_mid_turn": q["question_item_id"] in q_items,
                "turn_active": active_by_tid[th["id"]],
                **q,
            })

    if args.json:
        out = [
            {
                "thread_id": item["thread"]["id"],
                "title": safe_thread_title(item["thread"]["title"]),
                "cwd": item["thread"]["cwd"],
                "call_id": item["call_id"],
                "tool_name": item["tool_name"],
                "index": item["index"],
                "question_item_id": item["question_item_id"],
                "question": item["question"],
                "options": item["options"],
                "line_no": item["line_no"],
                "timestamp": item["timestamp"],
                "turn_active": item["turn_active"],
                "queued_mid_turn": item["queued_mid_turn"],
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
    for tid, (th, qs) in by_tid.items():
        print(format_pending_questions(th, qs, queued_item_ids=queued_by_tid.get(tid)))


def resolve_reply_pairs(
    thread: Dict[str, str],
    pending: List[Dict],
    args: argparse.Namespace,
) -> Optional[List[Tuple[Dict, str]]]:
    """Resolve one or multiple (question, answer) pairs for a single call_id."""
    tid = thread["id"]
    answers_list = getattr(args, "answers", None)
    answers_json = getattr(args, "answers_json", None)

    if answers_list is not None or answers_json is not None:
        if args.call_id:
            call_questions = [q for q in pending if q["call_id"] == args.call_id]
        else:
            call_ids = list(dict.fromkeys(q["call_id"] for q in pending))
            if not call_ids:
                print(f"ALREADY_ANSWERED: thread={tid} has no pending unanswered questions (skipping).")
                return None
            if len(call_ids) > 1:
                print(format_pending_questions(thread, pending), file=sys.stderr)
                sys.exit("ERROR: Multiple pending question calls found; pass --call-id with --answers / --answers-json.")
            call_questions = [q for q in pending if q["call_id"] == call_ids[0]]
        if not call_questions:
            print(
                f"ALREADY_ANSWERED: thread={tid} call_id={args.call_id} "
                f"(already answered manually or not found; skipping duplicate reply)."
            )
            return None
        call_questions.sort(key=lambda q: q["index"])
        if answers_json is not None:
            try:
                parsed = json.loads(answers_json)
            except Exception as exc:
                sys.exit(f"ERROR: Invalid --answers-json: {exc}")
            pairs: List[Tuple[Dict, str]] = []
            if isinstance(parsed, dict):
                by_idx = {q["index"]: q for q in call_questions}
                for k, v in parsed.items():
                    try:
                        idx = int(k)
                    except Exception:
                        sys.exit(f"ERROR: Non-integer question index in --answers-json: {k!r}")
                    if idx in by_idx:
                        pairs.append((by_idx[idx], str(v).strip()))
                if not pairs:
                    print(f"ALREADY_ANSWERED: thread={tid} call_id={call_questions[0]['call_id']} (no matching pending indices).")
                    return None
                pairs.sort(key=lambda pair: pair[0]["index"])
                return pairs
            if isinstance(parsed, list):
                answers_list = [str(v) for v in parsed]
            else:
                sys.exit("ERROR: --answers-json must be a JSON object {index: answer} or JSON list of answers.")

        if len(answers_list) != len(call_questions):
            sys.exit(
                f"ERROR: Expected {len(call_questions)} answer(s) for call_id={call_questions[0]['call_id']} "
                f"(indices {[q['index'] for q in call_questions]}), got {len(answers_list)}."
            )
        return [(q, a.strip()) for q, a in zip(call_questions, answers_list)]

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
            return None
    else:
        if not pending:
            print(f"ALREADY_ANSWERED: thread={tid} has no pending unanswered questions (skipping).")
            return None
        if len(pending) > 1:
            print(format_pending_questions(thread, pending), file=sys.stderr)
            sys.exit("ERROR: Multiple pending questions found; pass --call-id (and --index or --answers).")
        selected = pending[0]

    answer = load_text_arg(args.answer, args.answer_file, args.stdin, "--answer / --answer-file / --stdin").strip()
    return [(selected, answer)]


def cmd_reply(args: argparse.Namespace) -> None:
    codex = find_codex_bin()
    thread = resolve_desktop_thread(args.target, cwd_filter=args.cwd)
    tid = thread["id"]
    rollout = thread["rollout_path"]
    pending = extract_pending_questions(rollout)
    pairs = resolve_reply_pairs(thread, pending, args)
    if not pairs:
        return

    target_item_ids = [q["question_item_id"] for q, _ in pairs]
    call_id = pairs[0][0]["call_id"]
    indices = [q["index"] for q, _ in pairs]
    queued_items, _ = load_queued_question_ids(thread["cwd"], thread_id=tid)
    if not getattr(args, "force", False) and set(target_item_ids).issubset(queued_items):
        print(
            f"ALREADY_QUEUED_MID_TURN: thread={tid} call_id={call_id} indices={indices} "
            f"(reply already in Follow-up Queue; pass --force to re-queue)."
        )
        print(
            f"ACTION: Wait for the current turn to finish (auto-dequeue) or click '↪ 引导' (Steer) in Codex Desktop: "
            f"open \"codex://threads/{tid}\"",
            file=sys.stderr,
        )
        sys.exit(4)

    reply_msg = build_question_reply_message(pairs)
    turn_was_active = is_turn_active(rollout)
    start_lines = count_lines(rollout)
    warn = queue_thread_message(codex, tid, reply_msg, auto_open=args.auto_open)
    if warn and not args.auto_open:
        print(f"HINT: If the session was evicted from Codex Desktop memory, wake it via: open \"codex://threads/{tid}\"", file=sys.stderr)

    delivery_timeout = getattr(args, "delivery_timeout", 6.0)
    should_verify = delivery_timeout > 0
    delivered = (
        wait_for_reply_delivery(
            rollout,
            target_item_ids,
            after_line=start_lines,
            timeout=delivery_timeout,
            poll=min(0.5, args.poll),
        )
        if should_verify
        else False
    )
    summary_text = "; ".join(f"Q[{q['index']}]: {q['question'][:50]} -> A: {ans[:40]}" for q, ans in pairs)[:160]
    title_clean = safe_thread_title(thread["title"])

    if not delivered and is_turn_active(rollout):
        append_graph_event(thread["cwd"], {
            "event": "question_reply_queued",
            "thread_id": tid,
            "parent_id": "agy-main",
            "branch": args.branch or tid[:8],
            "title": title_clean,
            "status": "queued_mid_turn",
            "delivered": False,
            "call_id": call_id,
            "question_item_id": target_item_ids[0],
            "question_item_ids": target_item_ids,
            "summary": summary_text,
            "rollout_path": rollout,
        })
        total_now = count_lines(rollout)
        print(
            f"QUEUED_MID_TURN -> thread={tid} | call_id={call_id} | indices={indices} | "
            f"delivered=false | start_line={start_lines}"
        )
        print(f"STATUS: queued_mid_turn | total_lines={total_now} (new={total_now - start_lines})")
        print(
            f"WARN: Reply is sitting in Codex Desktop's Follow-up Queue because thread {tid} is still mid-turn "
            f"(`codex queue` cannot steer an active turn).",
            file=sys.stderr,
        )
        print(
            f"ACTION: Either wait for the current turn to complete (auto-dequeue), or click '↪ 引导' (Steer) in Codex Desktop: "
            f"open \"codex://threads/{tid}\"",
            file=sys.stderr,
        )
        if args.auto_open and not warn and sys.platform == "darwin":
            deep_link = f"codex://threads/{tid}"
            op = subprocess.run(["open", deep_link], capture_output=True, text=True)
            if op.returncode == 0:
                print(f"AUTO_OPEN: {deep_link}")
        sys.exit(4)

    if delivered:
        print(
            f"REPLIED -> thread={tid} | call_id={call_id} | indices={indices} | "
            f"delivered=true | start_line={start_lines}"
        )
        append_graph_event(thread["cwd"], {
            "event": "question_replied",
            "thread_id": tid,
            "parent_id": "agy-main",
            "branch": args.branch or tid[:8],
            "title": title_clean,
            "status": "running",
            "delivered": True,
            "call_id": call_id,
            "question_item_id": target_item_ids[0],
            "question_item_ids": target_item_ids,
            "summary": summary_text,
            "rollout_path": rollout,
        })
    else:
        print(
            f"QUEUED -> thread={tid} | call_id={call_id} | indices={indices} | "
            f"delivered=pending | start_line={start_lines}"
        )
        if args.no_wait:
            append_graph_event(thread["cwd"], {
                "event": "question_reply_queued",
                "thread_id": tid,
                "parent_id": "agy-main",
                "branch": args.branch or tid[:8],
                "title": title_clean,
                "status": "queued",
                "delivered": False,
                "call_id": call_id,
                "question_item_id": target_item_ids[0],
                "question_item_ids": target_item_ids,
                "summary": summary_text,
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
    if not delivered and set(target_item_ids).issubset(extract_answered_question_item_ids(rollout, after_line=start_lines)):
        append_graph_event(thread["cwd"], {
            "event": "question_replied",
            "thread_id": tid,
            "parent_id": "agy-main",
            "branch": args.branch or tid[:8],
            "title": title_clean,
            "status": "done" if status == "task_complete" else status,
            "delivered": True,
            "call_id": call_id,
            "question_item_id": target_item_ids[0],
            "question_item_ids": target_item_ids,
            "summary": summary_text,
            "rollout_path": rollout,
        })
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
    print(read_incremental(
        tid, start_lines + 1,
        show_tools=not args.no_tools,
        facts_only=getattr(args, "facts_only", False),
        full_prose=getattr(args, "full_prose", False),
    ))
    if not ok:
        sys.exit(2)


def cmd_watch(args: argparse.Namespace) -> None:
    """Watch active Codex threads and exit immediately on an unanswered question or turn completion."""
    wanted_events = {e.strip() for e in args.events.split(",") if e.strip()}
    ignore_call_ids = set(args.ignore_call_ids or [])
    target = getattr(args, "target", None)
    from_line = getattr(args, "from_line", 0)
    if target and args.threads:
        sys.exit("ERROR: Use either target or --threads.")
    if from_line < 0:
        sys.exit("ERROR: --from-line must be nonnegative.")
    threads = resolve_watch_threads(args.project, [target] if target else args.threads)
    if not threads:
        sys.exit("ERROR: No Desktop threads resolved to watch.")

    # Take the baseline before checking questions so completion cannot slip between checks.
    baselines = {
        th["id"]: from_line - 1 if from_line else count_lines(th["rollout_path"])
        for th in threads
    }
    # Separate truly unanswered questions from replies already sitting in Follow-up Queue mid-turn
    queued_item_ids_by_tid: Dict[str, set] = {}
    queued_mid_turn_calls = set()
    for th in threads:
        q_items, q_calls = load_queued_question_ids(th["cwd"], thread_id=th["id"])
        queued_item_ids_by_tid[th["id"]] = q_items
        # Only report queued_mid_turn calls that are still pending in the rollout
        still_pending = extract_pending_questions(th["rollout_path"])
        for q in still_pending:
            if q["question_item_id"] in q_items or q["call_id"] in q_calls:
                queued_mid_turn_calls.add(q["call_id"])

    def active_pending(th: Dict[str, str]) -> List[Dict]:
        q_items = queued_item_ids_by_tid.get(th["id"], set())
        return [
            q for q in extract_pending_questions(th["rollout_path"], after_line=max(0, from_line - 1))
            if q["call_id"] not in ignore_call_ids and q["question_item_id"] not in q_items
        ]

    # 1. Immediate check for already-pending unanswered questions
    if "question" in wanted_events:
        for th in threads:
            qs = active_pending(th)
            if qs:
                print(f"EVENT: pending_question | thread={th['id']} | title={safe_thread_title(th['title'])[:60]}")
                print(format_pending_questions(th, qs, queued_item_ids=queued_item_ids_by_tid.get(th["id"])))
                return

    # 2. Scan existing lines immediately, then poll for new events.
    queued_info = f", queued_mid_turn_calls={sorted(queued_mid_turn_calls)}" if queued_mid_turn_calls else ""
    print(
        f"WATCHING {len(threads)} thread(s) for events={sorted(wanted_events)} "
        f"(poll={args.poll}s, timeout={args.timeout}s, ignored_calls={len(ignore_call_ids)}{queued_info}): "
        + ", ".join(f"{th['id'][:8]}@L{baselines[th['id']]}" for th in threads),
        flush=True,
    )

    deadline = time.monotonic() + args.timeout
    while True:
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
                qs = active_pending(th)
                if qs:
                    print(f"EVENT: pending_question | thread={tid} | title={safe_thread_title(th['title'])[:60]} | total_lines={total}")
                    print(format_pending_questions(th, qs, queued_item_ids=queued_item_ids_by_tid.get(tid)))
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
                            print(read_incremental(
                                tid, base + 1,
                                show_tools=not args.no_tools,
                                facts_only=getattr(args, "facts_only", False),
                                full_prose=getattr(args, "full_prose", False),
                            ))
                            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(args.poll, remaining))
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
        send_args = argparse.Namespace(
            target=args.thread,
            message=prompt,
            message_file=None,
            stdin=False,
            cwd=project_dir,
            model=args.model,
            thinking=args.thinking,
            no_wait=args.no_wait,
            timeout=args.timeout,
            idle_timeout=args.idle_timeout,
            kill_on_timeout=args.kill_on_timeout,
            start_timeout=args.start_timeout,
            auto_open=args.auto_open,
            poll=args.poll,
            no_tools=args.no_tools,
            facts_only=False,
            full_prose=True,
            ignore_questions=False,
            branch=args.branch,
            commander=getattr(args, "commander", None),
        )
        cmd_send(send_args)
    else:
        title = args.title or f"独立复核：{(args.focus or args.agy_conversation or 'Agy 方案')[:48]}"
        new_args = argparse.Namespace(
            project=project_dir,
            title=title,
            model=args.model,
            thinking=args.thinking,
            desktop=getattr(args, "desktop", False),
            sandbox="read-only",
            branch=args.branch,
            prompt=prompt,
            prompt_file=None,
            stdin=False,
            launcher=args.launcher,
            no_wait_new=args.no_wait,
            allow_async_questions=getattr(args, "allow_async_questions", False),
            timeout=args.timeout,
            idle_timeout=args.idle_timeout,
            kill_on_timeout=args.kill_on_timeout,
            start_timeout=args.start_timeout,
            auto_open=args.auto_open,
            poll=args.poll,
            no_tools=args.no_tools,
            facts_only=False,
            full_prose=True,
            workflow_node=args.workflow_node,
            workflow_from=args.workflow_from,
            workflow_kind=args.workflow_kind,
            workflow_stage=args.workflow_stage,
            workflow_edge=args.workflow_edge,
            workflow_edge_label=args.workflow_edge_label or "跨模型复核",
            workflow_outcome=args.workflow_outcome,
            workflow_summary=args.workflow_summary or f"Codex 只读独立复核：{title}",
            commander=getattr(args, "commander", None),
        )
        cmd_new(new_args)


def main() -> None:
    parser = argparse.ArgumentParser(description="Drive OpenAI Codex Desktop sessions from Agy.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_models = sub.add_parser("models", help="Show default model/thinking from ~/.codex/config.toml and available cached Codex models")
    p_models.add_argument("--json", action="store_true", help="Output as JSON")
    p_models.set_defaults(func=cmd_models)

    p_list = sub.add_parser("list", help="List Codex sessions (vscode and exec)")
    p_list.add_argument("-q", "--query", help="Filter by title substring")
    p_list.add_argument("--cwd", help="Filter by exact project directory")
    p_list.add_argument("--source", default="all", choices=["all", "vscode", "exec"], help="Filter by thread source (default: all)")
    p_list.add_argument("-n", "--limit", type=int, default=15, help="Max results (default: 15)")
    p_list.set_defaults(func=cmd_list)

    p_send = sub.add_parser("send", help="Send a prompt to an existing Codex session (auto-routes: exec -> codex exec resume, vscode -> codex queue)")
    p_send.add_argument("target", help="Thread UUID, @latest, or title substring")
    p_send.add_argument("-m", "--message", help="Prompt text to send")
    p_send.add_argument("-f", "--message-file", help="Read prompt text from file")
    p_send.add_argument("--stdin", action="store_true", help="Read prompt text from stdin")
    p_send.add_argument("--model", help="Optional model override when resuming an exec thread")
    p_send.add_argument("--thinking", "--effort", dest="thinking", choices=THINKING_LEVELS, help="Optional reasoning effort override when resuming an exec thread")
    p_send.add_argument("--cwd", help="Optional CWD filter when resolving @latest or keyword")
    p_send.add_argument("--no-wait", action="store_true", help="Queue asynchronously without waiting for completion")
    p_send.add_argument("--compute", action="store_true", help="Dispatch compute asynchronously with the compute contract")
    p_send.add_argument("--commander", help="Owning commander ID or conversation ID")
    p_send.add_argument("--timeout", type=int, default=1800, help="Wall-clock wait timeout in seconds (default: 1800; 0 = unlimited)")
    p_send.add_argument("--idle-timeout", type=int, default=600, help="Kill exec only if completely silent for this many seconds (default: 600; 0 = disabled)")
    p_send.add_argument("--kill-on-timeout", action="store_true", help="Terminate exec process group on wall-clock --timeout instead of leaving it running")
    p_send.add_argument("--start-timeout", type=int, default=20, help="Fast-fail seconds when queue --resume warns and no rollout activity starts (0 to disable, default: 20)")
    p_send.add_argument("--auto-open", action="store_true", help="On macOS, open codex://threads/<id> if queue --resume emits a warning")
    p_send.add_argument("--poll", type=float, default=1.5, help="Poll interval in seconds (default: 1.5)")
    p_send.add_argument("--no-tools", action="store_true", help="Hide tool calls in incremental readout")
    p_send.add_argument("--facts-only", action="store_true", help="Return only ground-truth Facts Digest (files, commands, data paths) and omit Codex prose")
    p_send.add_argument("--full-prose", action="store_true", help="Read all assistant prose without the compact character cap")
    p_send.add_argument("--ignore-questions", action="store_true", help="Keep waiting even if Codex emits request_user_input_async")
    p_send.add_argument("--branch", help="Optional branch/lane name for graph.jsonl")
    p_send.set_defaults(func=cmd_send)

    p_new = sub.add_parser("new", help="Create a new standalone Codex session (default: direct `codex exec`; pass --desktop for Desktop-visible Launcher mode)")
    p_new.add_argument("--project", required=True, help="Target project directory")
    p_new.add_argument("--title", help="Title for the new session (recorded in workflow.json and graph.jsonl)")
    p_new.add_argument("-m", "--model", help="Optional model slug (e.g. gpt-6.2-sol, gpt-6.2-astra, gpt-6.1-terra)")
    p_new.add_argument("--thinking", "--effort", dest="thinking", choices=THINKING_LEVELS, help="Optional reasoning effort")
    p_new.add_argument("--desktop", action="store_true", help="Spawn a Codex Desktop-visible (source='vscode') session via Launcher instead of direct `codex exec`")
    p_new.add_argument("--sandbox", default="auto", choices=["auto", "read-only", "workspace-write", "danger-full-access"], help="Sandbox mode for `codex exec` (default: auto -> --approve-for-me)")
    p_new.add_argument("--no-tools", action="store_true", help="Hide tool calls in incremental readout")
    p_new.add_argument("--facts-only", action="store_true", help="Return only ground-truth Facts Digest and omit Codex prose")
    p_new.add_argument("--full-prose", action="store_true", help="Read all assistant prose without the compact character cap")
    p_new.add_argument("--branch", help="Optional branch/lane name for graph.jsonl")
    p_new.add_argument("-p", "--prompt", help="Initial prompt for the new session")
    p_new.add_argument("-f", "--prompt-file", help="Read initial prompt from file")
    p_new.add_argument("--stdin", action="store_true", help="Read initial prompt from stdin")
    p_new.add_argument("--launcher", default="@latest", help="Launcher Desktop session (UUID, title keyword, or @latest)")
    p_new.add_argument("--no-wait-new", action="store_true", help="Return new threadId without waiting for its first turn")
    p_new.add_argument("--compute", action="store_true", help="Dispatch compute asynchronously with an in-progress workflow outcome by default")
    p_new.add_argument("--commander", help="Owning commander ID or conversation ID")
    p_new.add_argument("--allow-async-questions", action="store_true", help="Do not inject the no-popup convention into the initial prompt")
    p_new.add_argument("--timeout", type=int, default=1800, help="Wall-clock wait timeout in seconds (default: 1800; 0 = unlimited)")
    p_new.add_argument("--idle-timeout", type=int, default=600, help="Kill exec only if completely silent for this many seconds (default: 600; 0 = disabled)")
    p_new.add_argument("--kill-on-timeout", action="store_true", help="Terminate exec process group on wall-clock --timeout instead of leaving it running")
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

    p_reply = sub.add_parser("reply", help="Answer a pending request_user_input* question as Commander (verifies rollout delivery; exits 4 if queued mid-turn)")
    p_reply.add_argument("target", help="Thread UUID, @latest, or title substring")
    p_reply.add_argument("-a", "--answer", help="Answer text to send (for a single question)")
    p_reply.add_argument("-f", "--answer-file", help="Read single answer text from file")
    p_reply.add_argument("--stdin", action="store_true", help="Read single answer text from stdin")
    p_reply.add_argument("--answers", nargs="+", help="Batch answers aligned by index (0, 1, ...) for a multi-question call_id in one compact message")
    p_reply.add_argument("--answers-json", help="Batch answers as JSON object {\"0\": \"...\", \"1\": \"...\"} or JSON list for a call_id")
    p_reply.add_argument("--call-id", help="Specific request_user_input call_id (optional when only 1 question/call is pending)")
    p_reply.add_argument("--index", type=int, default=0, help="Question index within the call (default: 0)")
    p_reply.add_argument("--cwd", help="Optional CWD filter")
    p_reply.add_argument("--no-wait", action="store_true", help="Return without waiting for turn completion after delivery check")
    p_reply.add_argument("--delivery-timeout", type=float, default=6.0, help="Seconds to verify reply actually landed in rollout (0 to skip, default: 6.0)")
    p_reply.add_argument("--force", action="store_true", help="Re-queue even if this question was already recorded as queued_mid_turn")
    p_reply.add_argument("--timeout", type=int, default=1800, help="Wait timeout in seconds (default: 1800)")
    p_reply.add_argument("--start-timeout", type=int, default=20, help="Fast-fail seconds on queue --resume warning (default: 20)")
    p_reply.add_argument("--auto-open", action="store_true", help="On macOS, open codex://threads/<id> if queue --resume warns or reply is queued mid-turn")
    p_reply.add_argument("--poll", type=float, default=1.5, help="Poll interval in seconds (default: 1.5)")
    p_reply.add_argument("--no-tools", action="store_true", help="Hide tool calls in incremental readout")
    p_reply.add_argument("--facts-only", action="store_true", help="Return only ground-truth Facts Digest and omit Codex prose")
    p_reply.add_argument("--full-prose", action="store_true", help="Read all assistant prose without the compact character cap")
    p_reply.add_argument("--branch", help="Optional branch/lane name for graph.jsonl")
    p_reply.set_defaults(func=cmd_reply)

    p_watch = sub.add_parser("watch", help="Watch active Desktop sessions and exit immediately on an unanswered question or turn completion")
    p_watch.add_argument("target", nargs="?", help="Thread UUID, keyword, or @latest")
    p_watch.add_argument("--from-line", type=int, default=0, help="First 1-based rollout line to scan (0 = current end)")
    p_watch.add_argument("--project", help="Project directory (watches workflow in_progress + recent project threads)")
    p_watch.add_argument("--threads", nargs="+", help="Explicit thread UUIDs, keywords, or @latest to watch")
    p_watch.add_argument("--events", default="question,complete", help="Comma-separated events to wake on: question,complete (default: question,complete)")
    p_watch.add_argument("--poll", type=float, default=3.0, help="Poll interval in seconds (default: 3.0)")
    p_watch.add_argument("--timeout", type=int, default=3600, help="Max watch duration in seconds (default: 3600)")
    p_watch.add_argument("--ignore-call-ids", nargs="+", help="Question call_ids to ignore (e.g. already replied in follow-up queue)")
    p_watch.add_argument("--no-tools", action="store_true", help="Hide tool calls in incremental readout")
    p_watch.add_argument("--facts-only", action="store_true", help="Return only ground-truth Facts Digest on completion and omit Codex prose")
    p_watch.add_argument("--full-prose", action="store_true", help="Read all assistant prose without the compact character cap")
    p_watch.set_defaults(func=cmd_watch)

    p_rev = sub.add_parser("review", help="Dispatch a risk-triggered read-only Codex independent review of an Agy session or proposal")
    p_rev.add_argument("--project", required=True, help="Target project directory")
    p_rev.add_argument("--commander", help="Owning commander ID or conversation ID")
    p_rev.add_argument("--agy-conversation", help="Optional Agy conversation ID (auto-summarized via drive_agy.py summary)")
    p_rev.add_argument("--agy-tail", type=int, default=3, help="Trailing Agy turns to include in summary (default: 3)")
    p_rev.add_argument("-p", "--proposal", help="Proposal/plan text to review")
    p_rev.add_argument("-f", "--proposal-file", help="Read proposal/plan text from file")
    p_rev.add_argument("--stdin", action="store_true", help="Read proposal/plan text from stdin")
    p_rev.add_argument("--focus", help="Specific risk or question Codex should verify")
    p_rev.add_argument("--files", nargs="+", help="Key files for Codex to inspect first")
    p_rev.add_argument("--thread", help="Reuse an existing Codex thread instead of spawning a new standalone review session")
    p_rev.add_argument("--title", help="Title when spawning a new Codex review session")
    p_rev.add_argument("-m", "--model", help="Optional model slug when spawning or resuming an exec review session")
    p_rev.add_argument("--thinking", "--effort", dest="thinking", choices=THINKING_LEVELS, help="Optional reasoning effort when spawning or resuming an exec review session")
    p_rev.add_argument("--desktop", action="store_true", help="Spawn a Desktop-visible (source='vscode') review session via Launcher instead of read-only `codex exec`")
    p_rev.add_argument("--branch", help="Optional branch/lane name for graph.jsonl")
    p_rev.add_argument("--launcher", default="@latest", help="Launcher Desktop session when spawning a new review session")
    p_rev.add_argument("--no-wait", action="store_true", help="Return immediately without waiting for Codex's review")
    p_rev.add_argument("--allow-async-questions", action="store_true", help="Do not inject the no-popup convention when spawning a new review session")
    p_rev.add_argument("--timeout", type=int, default=1800, help="Wall-clock wait timeout in seconds (default: 1800; 0 = unlimited)")
    p_rev.add_argument("--idle-timeout", type=int, default=600, help="Kill exec only if completely silent for this many seconds (default: 600; 0 = disabled)")
    p_rev.add_argument("--kill-on-timeout", action="store_true", help="Terminate exec process group on wall-clock --timeout instead of leaving it running")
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
    if args.cmd in {"watch", "send", "new"} and not (args.full_prose or args.facts_only):
        output = CompactStdout(sys.stdout)
        try:
            with contextlib.redirect_stdout(output):
                args.func(args)
        finally:
            output.finish()
    else:
        args.func(args)


if __name__ == "__main__":
    main()
