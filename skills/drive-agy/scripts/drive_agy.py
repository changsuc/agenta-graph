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
    model: str = "",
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
        **({"model": model} if model else {}),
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
    model: Optional[str] = None,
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
    if model:
        cmd += ["--model", model]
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


def decode_arg_str(value: Any) -> str:
    """Unwrap JSON-encoded string values emitted in Agy transcript tool_calls[].args."""
    if value is None:
        return ""
    if isinstance(value, str):
        s = value.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                decoded = json.loads(s)
                if isinstance(decoded, str):
                    return decoded.strip()
            except Exception:
                pass
        return s
    return str(value).strip()


def parse_agy_transcript(tpath: Path) -> Dict[str, Any]:
    """Parse an Agy transcript.jsonl into structured turns, touched files, commands, and models."""
    events: List[Dict[str, Any]] = []
    with tpath.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                continue

    file_tools = {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content"}
    cmd_tools = {"run_command", "shell", "shell_command", "exec_command"}
    exit_re = re.compile(r"Command exited with code (\d+)")

    turns: List[Dict[str, Any]] = []
    touched_files: List[str] = []
    touched_seen = set()
    commands: List[Dict[str, Any]] = []
    pending_cmds: List[Dict[str, Any]] = []
    models: List[str] = []
    first_ts = ""
    last_ts = ""
    current: Optional[Dict[str, Any]] = None

    for idx, ev in enumerate(events):
        ts = str(ev.get("created_at") or ev.get("timestamp") or "")
        if ts:
            if not first_ts:
                first_ts = ts
            last_ts = ts
        etype = str(ev.get("type") or "").upper()
        if etype == "USER_INPUT":
            current = {
                "turn": len(turns) + 1,
                "step": idx,
                "ts": ts,
                "user": clean_user_text(str(ev.get("content") or "")),
                "tools": [],
                "files": [],
                "reply": "",
                "model": "",
            }
            turns.append(current)
        elif etype == "PLANNER_RESPONSE":
            if current is None:
                current = {
                    "turn": len(turns) + 1,
                    "step": idx,
                    "ts": ts,
                    "user": "",
                    "tools": [],
                    "files": [],
                    "reply": "",
                    "model": "",
                }
                turns.append(current)
            model = str(ev.get("model") or "")
            if model:
                current["model"] = model
                if model not in models:
                    models.append(model)
            for tc in ev.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                if name:
                    current["tools"].append(name)
                raw_args = tc.get("args") if tc.get("args") is not None else tc.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        args_obj = json.loads(raw_args)
                    except Exception:
                        args_obj = {}
                elif isinstance(raw_args, dict):
                    args_obj = raw_args
                else:
                    args_obj = {}
                if name in file_tools:
                    fpath = decode_arg_str(args_obj.get("Path") or args_obj.get("TargetFile") or args_obj.get("path"))
                    if fpath:
                        if fpath not in current["files"]:
                            current["files"].append(fpath)
                        if fpath not in touched_seen:
                            touched_seen.add(fpath)
                            touched_files.append(fpath)
                elif name in cmd_tools:
                    cmdline = decode_arg_str(args_obj.get("CommandLine") or args_obj.get("cmd") or args_obj.get("command"))
                    summary = decode_arg_str(args_obj.get("toolSummary"))
                    entry = {
                        "turn": current["turn"],
                        "step": idx,
                        "summary": summary,
                        "cmd": re.sub(r"\s+", " ", cmdline)[:180],
                        "exit_code": None,
                    }
                    commands.append(entry)
                    pending_cmds.append(entry)
            content = str(ev.get("content") or ev.get("response") or "").strip()
            if content:
                current["reply"] = content
        elif etype == "GENERIC" and pending_cmds:
            text = str(ev.get("content") or "")
            m = exit_re.search(text)
            if m:
                code = int(m.group(1))
                pending_cmds.pop(0)["exit_code"] = code

    return {
        "total_steps": len(events),
        "first_ts": first_ts,
        "last_ts": last_ts,
        "models": models,
        "turns": turns,
        "touched_files": touched_files,
        "commands": commands,
    }


def cmd_list(args: argparse.Namespace) -> None:
    if not AGY_BRAIN_ROOT.is_dir():
        print("(no Agy brain directory found)")
        return
    titles = load_summary_titles()
    query = (args.query or "").strip().lower()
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
        matched = not query or query in cid.lower() or query in title.lower()
        try:
            with tpath.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    if not matched and query in line.lower():
                        matched = True
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if str(ev.get("type") or "").upper() == "USER_INPUT":
                        turns += 1
                        if not title:
                            title = clean_user_text(str(ev.get("content") or ""))[:90]
                            if not matched and query in title.lower():
                                matched = True
        except OSError:
            pass
        if matched:
            rows.append((mtime, cid, turns, title or "(untitled)"))
    rows.sort(key=lambda r: r[0], reverse=True)
    if not rows:
        print(f"(no Agy conversations matching '{args.query}')" if query else "(no Agy conversations found)")
        return
    for mtime, cid, turns, title in rows[: args.limit]:
        ts = dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{cid} | {ts} | turns={turns:<2d} | {title[:100]}")


def cmd_summary(args: argparse.Namespace) -> None:
    cid = args.conversation_id.strip()
    tpath = transcript_path_for(cid)
    if not tpath.is_file():
        sys.exit(f"ERROR: Transcript not found: {tpath}")
    info = parse_agy_transcript(tpath)
    titles = load_summary_titles()
    title = titles.get(cid, ("", ""))[0] or (info["turns"][0]["user"][:90] if info["turns"] else "(untitled)")

    print(f"# Agy Session Summary: {title}")
    print(f"Conversation ID: {cid}")
    print(f"Transcript: {tpath}")
    print(
        f"Steps: {info['total_steps']} | Turns: {len(info['turns'])} | "
        f"Models: {', '.join(info['models']) or '-'} | "
        f"Span: {info['first_ts'] or '?'} -> {info['last_ts'] or '?'}"
    )

    print(f"\n## Touched Files ({len(info['touched_files'])})")
    if info["touched_files"]:
        for fp in info["touched_files"]:
            print(f"- {fp}")
    else:
        print("(none)")

    failed_cmds = [c for c in info["commands"] if c["exit_code"] not in (None, 0)]
    recent_cmds = info["commands"][-8:]
    print(f"\n## Commands (total={len(info['commands'])}, failed={len(failed_cmds)})")
    if failed_cmds:
        print("Failed:")
        for c in failed_cmds[-8:]:
            label = f" ({c['summary']})" if c["summary"] else ""
            print(f"- [T{c['turn']} exit={c['exit_code']}]{label}: {c['cmd']}")
    if recent_cmds:
        print("Recent:")
        for c in recent_cmds:
            code = f"exit={c['exit_code']}" if c["exit_code"] is not None else "exit=?"
            label = f" ({c['summary']})" if c["summary"] else ""
            print(f"- [T{c['turn']} {code}]{label}: {c['cmd']}")
    elif not failed_cmds:
        print("(none)")

    print(f"\n## Complete User Steering History ({len(info['turns'])} turns)")
    for t in info["turns"]:
        print(f"- T{t['turn']:02d}: {t['user'][:200] or '(empty)'}")

    tail_n = max(1, args.tail) if args.tail > 0 else len(info["turns"])
    earlier = info["turns"][:-tail_n] if len(info["turns"]) > tail_n else []
    tail_turns = info["turns"][-tail_n:] if info["turns"] else []

    if earlier:
        print(f"\n## Intermediate Assistant Timeline (T1..T{earlier[-1]['turn']})")
        for t in earlier:
            first_line = next((ln.strip() for ln in t["reply"].splitlines() if ln.strip()), "(no text reply)")
            tools_part = f"tools={len(t['tools'])}" if t["tools"] else "tools=0"
            files_part = f", files={len(t['files'])}" if t["files"] else ""
            print(f"- T{t['turn']:02d} [{tools_part}{files_part}]: {first_line[:180]}")

    print(f"\n## Last {len(tail_turns)} Turn(s) in Full")
    for t in tail_turns:
        print(f"\n[Turn {t['turn']} | step={t['step']} | model={t['model'] or '-'}]")
        if t["user"]:
            print(f"USER: {t['user'][:500]}")
        if t["tools"]:
            print(f"TOOLS ({len(t['tools'])}): {', '.join(t['tools'][:12])}" + (" ..." if len(t["tools"]) > 12 else ""))
        if t["reply"]:
            reply = t["reply"]
            if args.max_chars > 0 and len(reply) > args.max_chars:
                reply = reply[: args.max_chars] + f"\n... (truncated, total {len(t['reply'])} chars)"
            print(f"ASSISTANT:\n{reply}")

    print(f"\n--- [Cursor: total_steps={info['total_steps']} | Next incremental cmd: --from-step {info['total_steps']}] ---")


def cmd_models(args: argparse.Namespace) -> None:
    agy = find_agy_bin()
    proc = subprocess.run([agy, "models"], text=True)
    if proc.returncode != 0:
        sys.exit(proc.returncode)


def detect_latest_model(conversation_id: str) -> str:
    tpath = transcript_path_for(conversation_id)
    if not tpath.is_file():
        return ""
    try:
        info = parse_agy_transcript(tpath)
        return info["models"][-1] if info["models"] else ""
    except Exception:
        return ""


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
    model = detect_latest_model(cid) or (args.model or "")
    summary = args.workflow_summary or (response.splitlines()[0][:180] if response else "")

    append_graph_event(project_dir, "spawn", cid, title=title, status="running", summary=prompt[:240], branch=args.branch or "", model=model)
    append_graph_event(project_dir, "turn_done", cid, title=title, status="done" if status == "SUCCESS" else "aborted", summary=summary, model=model)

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
            model=model or None,
        )

    print(f"NEW_CONVERSATION_ID: {cid}")
    print(f"AGENT: agy")
    if model:
        print(f"MODEL: {model}")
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
    p_list.add_argument("-q", "--query", help="Filter by keyword in title, ID, or transcript")
    p_list.add_argument("-n", "--limit", type=int, default=15)
    p_list.set_defaults(func=cmd_list)

    p_models = sub.add_parser("models", help="List available Agy models (Gemini, Claude Opus/Sonnet, GPT-OSS, etc.)")
    p_models.set_defaults(func=cmd_models)

    p_sum = sub.add_parser("summary", help="Structured low-token summary (files, failed cmds, steering history, tail turns)")
    p_sum.add_argument("conversation_id")
    p_sum.add_argument("-t", "--tail", type=int, default=4, help="Number of trailing turns to show in full (default: 4)")
    p_sum.add_argument("--max-chars", type=int, default=2500, help="Max chars per assistant reply in tail (0 for unlimited)")
    p_sum.set_defaults(func=cmd_summary)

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
