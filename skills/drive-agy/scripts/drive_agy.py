#!/usr/bin/env python3
"""
drive_agy.py — Launch, steer, read, and map standalone Agy (Gemini) sessions
and native Antigravity subagents into <project>/.agy-codex/workflow.json.

Subcommands:
  list               List recent Agy conversations from ~/.gemini/antigravity-cli/brain
  new                Start a brand-new standalone Agy CLI session and register it in workflow.json
  send               Send a follow-up prompt to an existing Agy conversation via `agy --resume`
  register-subagent  Register a native invoke_subagent conversationId into workflow.json & graph.jsonl
  read               Compact incremental readout of an Agy transcript.jsonl
  mark               Record an outcome (in_progress/audit/merge/park/abandon) in graph.jsonl & workflow.json
"""

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_LOCAL_WORKFLOW_GRAPH = _SKILLS_ROOT / "workflow-graph" / "scripts" / "workflow_graph.py"
WORKFLOW_GRAPH_SCRIPT = (
    str(_LOCAL_WORKFLOW_GRAPH)
    if _LOCAL_WORKFLOW_GRAPH.is_file()
    else os.path.expanduser("~/.gemini/config/skills/workflow-graph/scripts/workflow_graph.py")
)

DEFAULT_AGY_CANDIDATES = [
    os.environ.get("AGY_BIN", ""),
    shutil.which("agy") or "",
    "/opt/homebrew/bin/agy",
    "/usr/local/bin/agy",
]

AGY_HOME = Path(os.environ.get("AGY_HOME") or (Path.home() / ".gemini" / "antigravity-cli"))
AGY_BRAIN_ROOT = AGY_HOME / "brain"

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S | re.I)
STRIP_BLOCKS_RE = re.compile(
    r"<(?:CONTEXT_SUMMARY|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>[\s\S]*?</(?:CONTEXT_SUMMARY|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.I,
)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def find_agy_bin() -> str:
    for cand in DEFAULT_AGY_CANDIDATES:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    sys.exit("ERROR: Antigravity CLI (`agy`) not found. Set AGY_BIN or add `agy` to PATH.")


def transcript_path_for(conversation_id: str) -> Path:
    return AGY_BRAIN_ROOT / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


def clean_user_text(raw: str) -> str:
    m = USER_REQ_RE.search(raw)
    text = m.group(1) if m else STRIP_BLOCKS_RE.sub("", raw)
    return re.sub(r"\s+", " ", text).strip()


def load_summary_titles() -> Dict[str, Tuple[str, str]]:
    """Return {conversation_id: (title, last_modified_time)} from conversation_summaries.db if readable."""
    db = AGY_HOME / "conversation_summaries.db"
    result: Dict[str, Tuple[str, str]] = {}
    if not db.is_file():
        return result
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        try:
            for cid, title, mtime in con.execute(
                "SELECT conversation_id, title, last_modified_time FROM conversation_summaries"
            ):
                if cid:
                    result[str(cid)] = (str(title or "").strip(), str(mtime or "").strip())
        finally:
            con.close()
    except Exception:
        pass
    return result


def read_prompt_arg(text: Optional[str], file_path: Optional[str], use_stdin: bool) -> str:
    if use_stdin:
        return sys.stdin.read().strip()
    if file_path:
        return Path(file_path).read_text(encoding="utf-8").strip()
    if text:
        return text.strip()
    sys.exit("ERROR: Provide a prompt via -p/-m, -f <file>, or --stdin.")


def append_graph_event(
    project_dir: str,
    event: str,
    conversation_id: str,
    title: str = "",
    status: str = "",
    summary: str = "",
    branch: str = "",
) -> Path:
    ledger = Path(os.path.abspath(project_dir)) / ".agy-codex" / "graph.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": now_iso(),
        "project": os.path.abspath(project_dir),
        "git_branch": "",
        "git_head": "",
        "event": event,
        "thread_id": conversation_id,
        "agent": "agy",
        "parent_id": "agy-main",
        "branch": branch or conversation_id[:8],
        "title": (title or "")[:120],
        "status": status,
        "summary": (summary or "")[:500],
        "rollout_path": str(transcript_path_for(conversation_id)),
    }
    with ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return ledger


def sync_workflow_node(
    project_dir: str,
    conversation_id: str,
    title: str,
    node_id: Optional[str] = None,
    from_nodes: Optional[List[str]] = None,
    kind: str = "session",
    stage: Optional[str] = None,
    edge_kind: str = "flow",
    edge_label: Optional[str] = None,
    outcome: Optional[str] = None,
    summary: Optional[str] = None,
) -> Optional[str]:
    if not os.path.isfile(WORKFLOW_GRAPH_SCRIPT):
        return None
    nid = node_id or f"agy-{conversation_id[:8]}"
    cmd = [
        sys.executable,
        WORKFLOW_GRAPH_SCRIPT,
        "add-node",
        "--project", os.path.abspath(project_dir),
        "--id", nid,
        "--kind", kind,
        "--agent", "agy",
        "--title", title,
        "--session-id", conversation_id,
    ]
    if stage:
        cmd += ["--stage", stage]
    if outcome:
        cmd += ["--outcome", outcome]
    if summary:
        cmd += ["--summary", summary]
    if from_nodes:
        cmd += ["--from", *from_nodes, "--edge-kind", edge_kind]
        if edge_label:
            cmd += ["--edge-label", edge_label]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"WORKFLOW_WARN: {proc.stderr.strip() or proc.stdout.strip()}", file=sys.stderr)
        return None
    if proc.stdout.strip():
        print(f"WORKFLOW: {proc.stdout.strip()}")

    # Link to active main commander if present
    link_proc = subprocess.run(
        [
            sys.executable,
            WORKFLOW_GRAPH_SCRIPT,
            "commander", "link",
            "--project", os.path.abspath(project_dir),
            "--id", "@active-main",
            "--manages", nid,
        ],
        capture_output=True,
        text=True,
    )
    if link_proc.returncode == 0 and link_proc.stdout.strip() and not link_proc.stdout.strip().startswith("("):
        print(f"WORKFLOW: {link_proc.stdout.strip()}")
    return nid


def run_agy_print(
    project_dir: str,
    prompt: str,
    resume_id: Optional[str] = None,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    mode: Optional[str] = None,
    dangerously_skip_permissions: bool = False,
    add_dirs: Optional[List[str]] = None,
    timeout: int = 600,
) -> Dict[str, Any]:
    agy = find_agy_bin()
    cmd = [agy]
    if resume_id:
        cmd += ["--resume", resume_id]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if mode:
        cmd += ["--mode", mode]
    if dangerously_skip_permissions:
        cmd += ["--dangerously-skip-permissions"]
    for extra_dir in (add_dirs or []):
        cmd += ["--add-dir", os.path.abspath(extra_dir)]
    cmd += ["-p", prompt, "--output-format", "json"]

    proc = subprocess.run(
        cmd,
        cwd=os.path.abspath(project_dir),
        capture_output=True,
        text=True,
        timeout=timeout if timeout > 0 else None,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        sys.exit(f"ERROR: agy exited with code {proc.returncode}: {detail[:800]}")

    raw = proc.stdout.strip()
    # Parse last JSON object if any preamble appeared
    parsed: Optional[Dict[str, Any]] = None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
    if not isinstance(parsed, dict) or not parsed.get("conversation_id"):
        sys.exit(f"ERROR: Could not parse JSON output from agy CLI:\n{raw[:800]}")
    return parsed


def cmd_list(args: argparse.Namespace) -> None:
    if not AGY_BRAIN_ROOT.is_dir():
        print("(no Agy brain directory found)")
        return
    titles = load_summary_titles()
    rows: List[Tuple[float, str, int, str]] = []
    for entry in AGY_BRAIN_ROOT.iterdir():
        if not entry.is_dir():
            continue
        tpath = entry / ".system_generated" / "logs" / "transcript.jsonl"
        if not tpath.is_file():
            continue
        mtime = tpath.stat().st_mtime
        cid = entry.name
        title = titles.get(cid, ("", ""))[0]
        turns = 0
        try:
            with tpath.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if str(ev.get("type") or "").upper() == "USER_INPUT":
                        turns += 1
                        if not title:
                            title = clean_user_text(str(ev.get("content") or ""))[:90]
        except OSError:
            pass
        rows.append((mtime, cid, turns, title or "(untitled)"))
    rows.sort(key=lambda r: r[0], reverse=True)
    for mtime, cid, turns, title in rows[: args.limit]:
        ts = dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{cid} | {ts} | turns={turns:<2d} | {title[:100]}")


def cmd_new(args: argparse.Namespace) -> None:
    project_dir = os.path.abspath(args.project)
    if not os.path.isdir(project_dir):
        sys.exit(f"ERROR: Project directory does not exist: {project_dir}")
    prompt = read_prompt_arg(args.prompt, args.prompt_file, args.stdin)
    title = (args.title or clean_user_text(prompt)[:80] or "Agy session").strip()

    res = run_agy_print(
        project_dir=project_dir,
        prompt=prompt,
        model=args.model,
        effort=args.effort,
        mode=args.mode,
        dangerously_skip_permissions=args.dangerously_skip_permissions,
        add_dirs=args.add_dir,
        timeout=args.timeout,
    )
    cid = str(res["conversation_id"])
    status = str(res.get("status") or "SUCCESS")
    response = str(res.get("response") or "").strip()
    dur = res.get("duration_seconds")
    summary = args.workflow_summary or (response.splitlines()[0][:180] if response else "")

    append_graph_event(project_dir, "spawn", cid, title=title, status="running", summary=prompt[:240], branch=args.branch or "")
    append_graph_event(project_dir, "turn_done", cid, title=title, status="done" if status == "SUCCESS" else "aborted", summary=summary)

    if not args.no_workflow:
        sync_workflow_node(
            project_dir=project_dir,
            conversation_id=cid,
            title=title,
            node_id=args.workflow_node,
            from_nodes=args.workflow_from,
            kind=args.workflow_kind,
            stage=args.workflow_stage,
            edge_kind=args.workflow_edge,
            edge_label=args.workflow_edge_label,
            outcome=args.workflow_outcome,
            summary=summary or None,
        )

    print(f"NEW_CONVERSATION_ID: {cid}")
    print(f"AGENT: agy")
    print(f"STATUS: {status}")
    if dur is not None:
        print(f"DURATION_SECONDS: {dur:.2f}" if isinstance(dur, (int, float)) else f"DURATION_SECONDS: {dur}")
    print(f"TRANSCRIPT_PATH: {transcript_path_for(cid)}")
    print(f"RESUME_CMD: agy --resume {cid}")
    print("=== AGY RESPONSE ===")
    print(response)


def cmd_send(args: argparse.Namespace) -> None:
    project_dir = os.path.abspath(args.project)
    prompt = read_prompt_arg(args.message, args.message_file, args.stdin)
    cid = args.conversation_id.strip()

    if os.path.isdir(project_dir):
        append_graph_event(project_dir, "turn_sent", cid, status="running", summary=prompt[:240])

    res = run_agy_print(
        project_dir=project_dir,
        prompt=prompt,
        resume_id=cid,
        model=args.model,
        effort=args.effort,
        mode=args.mode,
        dangerously_skip_permissions=args.dangerously_skip_permissions,
        add_dirs=args.add_dir,
        timeout=args.timeout,
    )
    status = str(res.get("status") or "SUCCESS")
    response = str(res.get("response") or "").strip()
    dur = res.get("duration_seconds")
    if os.path.isdir(project_dir):
        append_graph_event(
            project_dir,
            "turn_done",
            cid,
            status="done" if status == "SUCCESS" else "aborted",
            summary=response.splitlines()[0][:240] if response else "",
        )
    print(f"CONVERSATION_ID: {cid}")
    print(f"STATUS: {status}")
    if dur is not None:
        print(f"DURATION_SECONDS: {dur:.2f}" if isinstance(dur, (int, float)) else f"DURATION_SECONDS: {dur}")
    print("=== AGY RESPONSE ===")
    print(response)


def cmd_register_subagent(args: argparse.Namespace) -> None:
    project_dir = os.path.abspath(args.project)
    cid = args.conversation_id.strip()
    title = args.title.strip()
    append_graph_event(project_dir, "spawn", cid, title=title, status="running", summary=args.workflow_summary or title)
    sync_workflow_node(
        project_dir=project_dir,
        conversation_id=cid,
        title=title,
        node_id=args.workflow_node,
        from_nodes=args.workflow_from,
        kind=args.workflow_kind,
        stage=args.workflow_stage,
        edge_kind=args.workflow_edge,
        edge_label=args.workflow_edge_label,
        outcome=args.workflow_outcome,
        summary=args.workflow_summary,
    )
    print(f"REGISTERED_SUBAGENT: {cid} | transcript={transcript_path_for(cid)}")


def cmd_read(args: argparse.Namespace) -> None:
    cid = args.conversation_id.strip()
    tpath = transcript_path_for(cid)
    if not tpath.is_file():
        sys.exit(f"ERROR: Transcript not found: {tpath}")
    events: List[Dict[str, Any]] = []
    with tpath.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                continue
    total = len(events)
    start = max(0, args.from_step)
    turns: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for idx, ev in enumerate(events):
        if idx < start:
            continue
        etype = str(ev.get("type") or "").upper()
        if etype == "USER_INPUT":
            current = {
                "step": idx,
                "user": clean_user_text(str(ev.get("content") or "")),
                "tools": [],
                "reply": "",
                "model": "",
            }
            turns.append(current)
        elif etype == "PLANNER_RESPONSE":
            if current is None:
                current = {"step": idx, "user": "", "tools": [], "reply": "", "model": ""}
                turns.append(current)
            if ev.get("model"):
                current["model"] = str(ev["model"])
            for tc in ev.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("name"):
                    current["tools"].append(str(tc["name"]))
            content = str(ev.get("content") or ev.get("response") or "").strip()
            if content:
                current["reply"] = content

    shown = turns[-args.tail :] if args.tail > 0 else turns
    print(f"# Agy Session: {cid} | total_steps={total} | turns_in_slice={len(turns)}")
    for i, t in enumerate(shown, 1):
        print(f"\n[Turn {i} | step={t['step']} | model={t['model'] or '-'}]")
        if t["user"]:
            print(f"USER: {t['user'][:400]}")
        if t["tools"]:
            print(f"TOOLS ({len(t['tools'])}): {', '.join(t['tools'][:12])}" + (" ..." if len(t["tools"]) > 12 else ""))
        if t["reply"]:
            reply = t["reply"]
            if args.max_chars > 0 and len(reply) > args.max_chars:
                reply = reply[: args.max_chars] + f"\n... (truncated, total {len(t['reply'])} chars)"
            print(f"ASSISTANT:\n{reply}")
    print(f"\n--- [Cursor: total_steps={total} | Next incremental cmd: --from-step {total}] ---")


def cmd_mark(args: argparse.Namespace) -> None:
    project_dir = os.path.abspath(args.project)
    cid = args.conversation_id.strip()
    append_graph_event(project_dir, args.event, cid, status=args.status, summary=args.summary or "")
    outcome_map = {
        "in_progress": "in_progress",
        "merge": "merged",
        "park": "parked",
        "abandon": "abandoned",
        "audit": "rework" if args.status == "rework" else None,
    }
    outcome = outcome_map.get(args.event)
    if os.path.isfile(WORKFLOW_GRAPH_SCRIPT):
        cmd = [
            sys.executable,
            WORKFLOW_GRAPH_SCRIPT,
            "update",
            "--project", project_dir,
            "--id", args.node_id or cid,
        ]
        if outcome:
            cmd += ["--outcome", outcome]
        if args.summary:
            cmd += ["--summary", args.summary]
        if len(cmd) > 6:
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode == 0 and proc.stdout.strip():
                print(f"WORKFLOW: {proc.stdout.strip()}")
            elif proc.returncode != 0:
                print(f"WORKFLOW_WARN: {proc.stderr.strip() or proc.stdout.strip()}", file=sys.stderr)
    print(f"MARKED {cid} -> event={args.event} status={args.status}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Drive standalone Agy (Gemini) sessions and map them into workflow.json.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List recent Agy conversations")
    p_list.add_argument("-n", "--limit", type=int, default=15)
    p_list.set_defaults(func=cmd_list)

    p_new = sub.add_parser("new", help="Start a brand-new standalone Agy CLI session")
    p_new.add_argument("--project", required=True)
    p_new.add_argument("--title", help="Node / session title")
    p_new.add_argument("--branch", help="Optional branch label for graph.jsonl")
    p_new.add_argument("-p", "--prompt", help="Initial prompt")
    p_new.add_argument("-f", "--prompt-file", help="Read initial prompt from file")
    p_new.add_argument("--stdin", action="store_true", help="Read initial prompt from stdin")
    p_new.add_argument("--model", help="Optional Gemini model override")
    p_new.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    p_new.add_argument("--mode", choices=("accept-edits", "auto", "plan"), default="accept-edits")
    p_new.add_argument("--dangerously-skip-permissions", action="store_true")
    p_new.add_argument("--add-dir", action="append", help="Extra directory to add to workspace")
    p_new.add_argument("--timeout", type=int, default=600)
    p_new.add_argument("--no-workflow", action="store_true", help="Do not auto-register in workflow.json")
    p_new.add_argument("--workflow-node")
    p_new.add_argument("--workflow-from", nargs="+")
    p_new.add_argument("--workflow-kind", default="session", choices=("plan", "session", "milestone", "ops"))
    p_new.add_argument("--workflow-stage")
    p_new.add_argument("--workflow-edge", default="flow", choices=("flow", "fork", "merge", "ref", "ops"))
    p_new.add_argument("--workflow-edge-label")
    p_new.add_argument("--workflow-outcome", choices=("in_progress", "merged", "rework", "parked", "abandoned"))
    p_new.add_argument("--workflow-summary")
    p_new.set_defaults(func=cmd_new)

    p_send = sub.add_parser("send", help="Send a follow-up prompt to an existing Agy conversation")
    p_send.add_argument("conversation_id")
    p_send.add_argument("--project", required=True)
    p_send.add_argument("-m", "--message")
    p_send.add_argument("-f", "--message-file")
    p_send.add_argument("--stdin", action="store_true")
    p_send.add_argument("--model")
    p_send.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    p_send.add_argument("--mode", choices=("accept-edits", "auto", "plan"))
    p_send.add_argument("--dangerously-skip-permissions", action="store_true")
    p_send.add_argument("--add-dir", action="append")
    p_send.add_argument("--timeout", type=int, default=600)
    p_send.set_defaults(func=cmd_send)

    p_reg = sub.add_parser("register-subagent", help="Register a native invoke_subagent conversationId on Workflow Map")
    p_reg.add_argument("--project", required=True)
    p_reg.add_argument("--conversation-id", required=True)
    p_reg.add_argument("--title", required=True)
    p_reg.add_argument("--workflow-node")
    p_reg.add_argument("--workflow-from", nargs="+")
    p_reg.add_argument("--workflow-kind", default="session", choices=("plan", "session", "milestone", "ops"))
    p_reg.add_argument("--workflow-stage")
    p_reg.add_argument("--workflow-edge", default="flow", choices=("flow", "fork", "merge", "ref", "ops"))
    p_reg.add_argument("--workflow-edge-label")
    p_reg.add_argument("--workflow-outcome", default="in_progress", choices=("in_progress", "merged", "rework", "parked", "abandoned"))
    p_reg.add_argument("--workflow-summary")
    p_reg.set_defaults(func=cmd_register_subagent)

    p_read = sub.add_parser("read", help="Compact readout of an Agy transcript.jsonl")
    p_read.add_argument("conversation_id")
    p_read.add_argument("--from-step", type=int, default=0)
    p_read.add_argument("-t", "--tail", type=int, default=4, help="Show last N turns (0 for all)")
    p_read.add_argument("--max-chars", type=int, default=2000)
    p_read.set_defaults(func=cmd_read)

    p_mark = sub.add_parser("mark", help="Record Agy session outcome in graph.jsonl and workflow.json")
    p_mark.add_argument("conversation_id")
    p_mark.add_argument("--project", required=True)
    p_mark.add_argument("--node-id", help="Optional workflow node ID if different from session_id match")
    p_mark.add_argument("--event", required=True, choices=("in_progress", "audit", "merge", "park", "abandon"))
    p_mark.add_argument("--status", required=True)
    p_mark.add_argument("-s", "--summary")
    p_mark.set_defaults(func=cmd_mark)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
