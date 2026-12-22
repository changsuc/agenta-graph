#!/usr/bin/env python3
"""
read_agy_session.py — Locate, search, summarize, slice, and incrementally read
Antigravity App (~/.gemini/antigravity) and agy CLI/TUI (~/.gemini/antigravity-cli)
session transcripts (`transcript.jsonl` + `conversation_summaries.db`).

Subcommands:
  list     List or search recent App and/or CLI conversations
  summary  Panoramic low-token summary (files, commands, steering history, tail turns)
  read     Incremental (--from-step) or turn-sliced (--turns / -t) conversation readout
  tools    Inspect executed commands and touched files
  send     Send a follow-up prompt to an existing agy CLI session (App -> CLI bridge)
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

DEFAULT_APP_HOME = Path(os.environ.get("AGY_APP_HOME") or (Path.home() / ".gemini" / "antigravity"))
DEFAULT_CLI_HOME = Path(
    os.environ.get("AGY_CLI_HOME")
    or os.environ.get("AGY_HOME")
    or (Path.home() / ".gemini" / "antigravity-cli")
)

DEFAULT_AGY_CANDIDATES = [
    os.environ.get("AGY_BIN", ""),
    shutil.which("agy") or "",
    "/opt/homebrew/bin/agy",
    "/usr/local/bin/agy",
]

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S | re.I)
STRIP_BLOCKS_RE = re.compile(
    r"<(?:CONTEXT_SUMMARY|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>[\s\S]*?</(?:CONTEXT_SUMMARY|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.I,
)
EXIT_CODE_RE = re.compile(r"Command exited with code (\d+)")


def source_homes(source: str = "all") -> List[Tuple[str, Path]]:
    if source == "app":
        return [("app", DEFAULT_APP_HOME)]
    if source == "cli":
        return [("cli", DEFAULT_CLI_HOME)]
    return [("app", DEFAULT_APP_HOME), ("cli", DEFAULT_CLI_HOME)]


def clean_user_text(raw: str) -> str:
    m = USER_REQ_RE.search(raw)
    text = m.group(1) if m else STRIP_BLOCKS_RE.sub("", raw)
    return re.sub(r"\s+", " ", text).strip()


def decode_arg_str(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded
        except Exception:
            pass
    return s


def load_summary_titles(home: Path) -> Dict[str, Tuple[str, str]]:
    """Return {conversation_id: (title, last_modified_time)} from conversation_summaries.db."""
    db = home / "conversation_summaries.db"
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


def scan_conversations(source: str = "all", query: str = "", include_content_search: bool = False) -> List[Dict[str, Any]]:
    q = (query or "").strip().lower()
    rows: List[Dict[str, Any]] = []
    for src_name, home in source_homes(source):
        brain = home / "brain"
        if not brain.is_dir():
            continue
        titles = load_summary_titles(home)
        for entry in brain.iterdir():
            if not entry.is_dir():
                continue
            tpath = entry / ".system_generated" / "logs" / "transcript.jsonl"
            if not tpath.is_file():
                continue
            try:
                mtime = tpath.stat().st_mtime
                size = tpath.stat().st_size
            except OSError:
                continue
            cid = entry.name
            title = titles.get(cid, ("", ""))[0]
            turns = 0
            matched = not q or q in cid.lower() or q in title.lower()
            if not title or include_content_search or not matched:
                try:
                    with tpath.open("r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            if not line.strip():
                                continue
                            if not matched and include_content_search and q in line.lower():
                                matched = True
                            if '"USER_INPUT"' not in line and '"user_input"' not in line:
                                continue
                            try:
                                ev = json.loads(line)
                            except Exception:
                                continue
                            if str(ev.get("type") or "").upper() == "USER_INPUT":
                                turns += 1
                                if not title:
                                    title = clean_user_text(str(ev.get("content") or ""))[:100]
                                    if not matched and q in title.lower():
                                        matched = True
                except OSError:
                    pass
            else:
                try:
                    with tpath.open("r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            if '"USER_INPUT"' in line or '"user_input"' in line:
                                try:
                                    ev = json.loads(line)
                                    if str(ev.get("type") or "").upper() == "USER_INPUT":
                                        turns += 1
                                except Exception:
                                    pass
                except OSError:
                    pass
            if matched:
                rows.append({
                    "source": src_name,
                    "home": home,
                    "id": cid,
                    "title": title or "(untitled)",
                    "turns": turns,
                    "mtime": mtime,
                    "size": size,
                    "transcript": tpath,
                })
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return rows


def resolve_target(target: str, source: str = "all", full: bool = False) -> Dict[str, Any]:
    raw = (target or "@latest").strip()
    # Direct path to a transcript.jsonl or brain directory
    p = Path(os.path.expanduser(raw))
    if p.is_file():
        src_name = "app" if "/antigravity/" in str(p) and "/antigravity-cli/" not in str(p) else "cli"
        cid = p.parent.parent.parent.name if p.parent.name == "logs" else p.stem
        return {"source": src_name, "id": cid, "title": "", "transcript": p}
    if p.is_dir() and (p / ".system_generated" / "logs" / "transcript.jsonl").is_file():
        tname = "transcript_full.jsonl" if full and (p / ".system_generated" / "logs" / "transcript_full.jsonl").is_file() else "transcript.jsonl"
        tpath = p / ".system_generated" / "logs" / tname
        src_name = "app" if "/antigravity/" in str(p) and "/antigravity-cli/" not in str(p) else "cli"
        return {"source": src_name, "id": p.name, "title": "", "transcript": tpath}

    eff_source = source
    if raw in ("@latest-app", "@app"):
        eff_source = "app"
        raw = "@latest"
    elif raw in ("@latest-cli", "@cli"):
        eff_source = "cli"
        raw = "@latest"

    # Fast exact UUID lookup
    if raw != "@latest":
        for src_name, home in source_homes(eff_source):
            log_dir = home / "brain" / raw / ".system_generated" / "logs"
            tname = "transcript_full.jsonl" if full and (log_dir / "transcript_full.jsonl").is_file() else "transcript.jsonl"
            tpath = log_dir / tname
            if tpath.is_file():
                titles = load_summary_titles(home)
                return {
                    "source": src_name,
                    "id": raw,
                    "title": titles.get(raw, ("", ""))[0],
                    "transcript": tpath,
                }

    rows = scan_conversations(eff_source)
    if not rows:
        sys.exit(f"ERROR: No Antigravity sessions found (source={eff_source}).")

    chosen: Optional[Dict[str, Any]] = None
    if raw == "@latest":
        chosen = rows[0]
    else:
        low = raw.lower()
        # 1. Exact ID or prefix match (>= 6 chars)
        if len(low) >= 6:
            prefix_hits = [r for r in rows if r["id"].lower().startswith(low)]
            if prefix_hits:
                chosen = prefix_hits[0]
        # 2. Title substring match
        if chosen is None:
            title_hits = [r for r in rows if low in r["title"].lower()]
            if title_hits:
                chosen = title_hits[0]
        # 3. Fallback full-text match
        if chosen is None:
            content_hits = scan_conversations(eff_source, query=raw, include_content_search=True)
            if content_hits:
                chosen = content_hits[0]

    if chosen is None:
        sys.exit(f"ERROR: No Antigravity session matched target '{target}' (source={eff_source}).")

    tpath = chosen["transcript"]
    if full:
        full_path = tpath.with_name("transcript_full.jsonl")
        if full_path.is_file():
            tpath = full_path
    return {
        "source": chosen["source"],
        "id": chosen["id"],
        "title": chosen["title"],
        "transcript": tpath,
    }


def parse_transcript(tpath: Path, from_step: int = 0) -> Dict[str, Any]:
    events: List[Dict[str, Any]] = []
    with tpath.open("r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                events.append(json.loads(raw))
            except Exception:
                continue

    file_tools = {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "write_to_file"}
    cmd_tools = {"run_command"}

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
        if idx < from_step:
            continue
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
            m = EXIT_CODE_RE.search(text)
            if m:
                pending_cmds.pop(0)["exit_code"] = int(m.group(1))

    return {
        "total_steps": len(events),
        "first_ts": first_ts,
        "last_ts": last_ts,
        "models": models,
        "turns": turns,
        "touched_files": touched_files,
        "commands": commands,
    }


def head_tail_truncate(text: str, cap: int) -> str:
    if cap <= 0 or len(text) <= cap:
        return text
    head = int(cap * 0.6)
    tail = max(1, cap - head)
    omitted = len(text) - head - tail
    return f"{text[:head]}\n... [truncated {omitted} chars] ...\n{text[-tail:]}"


def parse_turn_range(spec: str, total: int) -> Tuple[int, int]:
    m = re.fullmatch(r"\s*(\d+)(?:\s*[-:,]\s*(\d+))?\s*", spec)
    if not m:
        sys.exit(f"ERROR: Invalid --turns range '{spec}'. Use e.g. '3' or '2-5'.")
    start = max(1, int(m.group(1)))
    end = int(m.group(2)) if m.group(2) else start
    return start, min(total, max(start, end))


def cmd_list(args: argparse.Namespace) -> None:
    rows = scan_conversations(source=args.source, query=args.query or "", include_content_search=bool(args.query))
    if not rows:
        print(f"(no Antigravity sessions found for source={args.source}" + (f", query='{args.query}'" if args.query else "") + ")")
        return
    for r in rows[: args.limit]:
        ts = dt.datetime.fromtimestamp(r["mtime"]).strftime("%Y-%m-%d %H:%M:%S")
        kb = r["size"] / 1024.0
        print(f"[{r['source']:<3}] {r['id']} | {ts} | turns={r['turns']:<3d} | {kb:5.0f}KB | {r['title'][:96]}")


def cmd_summary(args: argparse.Namespace) -> None:
    meta = resolve_target(args.target, source=args.source, full=args.full)
    info = parse_transcript(meta["transcript"], from_step=0)
    title = meta["title"] or (info["turns"][0]["user"][:90] if info["turns"] else "(untitled)")

    print(f"# Antigravity Session Summary [{meta['source'].upper()}]: {title}")
    print(f"Conversation ID: {meta['id']} | Source: {meta['source']}")
    print(f"Transcript: {meta['transcript']}")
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
        print(f"- T{t['turn']:02d} (step={t['step']}): {t['user'][:240] or '(empty)'}")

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
            print(f"USER: {head_tail_truncate(t['user'], 1000)}")
        if t["tools"]:
            print(f"TOOLS ({len(t['tools'])}): {', '.join(t['tools'][:12])}" + (" ..." if len(t["tools"]) > 12 else ""))
        if t["reply"]:
            print(f"ASSISTANT:\n{head_tail_truncate(t['reply'], args.max_chars)}")

    print(f"\n--- [Cursor: total_steps={info['total_steps']} | Next incremental cmd: --from-step {info['total_steps']}] ---")


def cmd_read(args: argparse.Namespace) -> None:
    meta = resolve_target(args.target, source=args.source, full=args.full)
    info = parse_transcript(meta["transcript"], from_step=args.from_step)
    title = meta["title"] or (info["turns"][0]["user"][:90] if info["turns"] else "(untitled)")

    print(f"# Antigravity Session [{meta['source'].upper()}]: {title} ({meta['id']})")
    print(f"Transcript: {meta['transcript']} | Total steps: {info['total_steps']} | From step: {args.from_step}")

    turns = info["turns"]
    if not turns:
        print("(no new conversation turns since the specified step)")
        print(f"\n--- [Cursor: total_steps={info['total_steps']} | Next incremental cmd: --from-step {info['total_steps']}] ---")
        return

    if args.turns:
        lo, hi = parse_turn_range(args.turns, len(turns))
        selected = turns[lo - 1 : hi]
    elif args.tail > 0:
        selected = turns[-args.tail :]
    else:
        selected = turns

    for t in selected:
        print(f"\n[Turn {t['turn']} | step={t['step']} | ts={t['ts'] or '-'} | model={t['model'] or '-'}]")
        if t["user"]:
            u_cap = args.user_max_chars if args.user_max_chars > 0 else args.max_chars
            print(f"USER: {head_tail_truncate(t['user'], u_cap)}")
        if args.show_tools and t["tools"]:
            print(f"TOOLS ({len(t['tools'])}): {', '.join(t['tools'][:15])}" + (" ..." if len(t["tools"]) > 15 else ""))
        if args.show_tools and t["files"]:
            print(f"FILES: {', '.join(t['files'])}")
        if t["reply"]:
            print(f"ASSISTANT:\n{head_tail_truncate(t['reply'], args.max_chars)}")

    print(f"\n--- [Cursor: total_steps={info['total_steps']} | Next incremental cmd: --from-step {info['total_steps']}] ---")


def cmd_tools(args: argparse.Namespace) -> None:
    meta = resolve_target(args.target, source=args.source, full=args.full)
    info = parse_transcript(meta["transcript"], from_step=args.from_step)
    print(f"# Tools & Files [{meta['source'].upper()}]: {meta['id']} (from_step={args.from_step})")
    print(f"\n## Touched Files ({len(info['touched_files'])})")
    for fp in info["touched_files"]:
        print(f"- {fp}")
    if not info["touched_files"]:
        print("(none)")

    cmds = info["commands"]
    if args.only_failed:
        cmds = [c for c in cmds if c["exit_code"] not in (None, 0)]
    print(f"\n## Commands ({len(cmds)})")
    for c in cmds:
        code = f"exit={c['exit_code']}" if c["exit_code"] is not None else "exit=?"
        label = f" ({c['summary']})" if c["summary"] else ""
        print(f"- [T{c['turn']} step={c['step']} {code}]{label}: {c['cmd']}")
    if not cmds:
        print("(none)")
    print(f"\n--- [Cursor: total_steps={info['total_steps']} | Next incremental cmd: --from-step {info['total_steps']}] ---")


def find_agy_bin() -> str:
    for cand in DEFAULT_AGY_CANDIDATES:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    sys.exit("ERROR: Antigravity CLI (`agy`) not found. Set AGY_BIN or add `agy` to PATH.")


def cmd_send(args: argparse.Namespace) -> None:
    meta = resolve_target(args.target, source=args.source)
    if meta["source"] != "cli":
        sys.exit(
            f"ERROR: Target {meta['id']} is an Antigravity App (GUI) conversation.\n"
            "CLI cannot directly inject messages into an open App window; "
            "use `read_agy_session.py summary/read` to sync context from it instead."
        )
    prompt = (args.message or "").strip()
    if args.stdin:
        prompt = sys.stdin.read().strip()
    elif args.message_file:
        prompt = Path(args.message_file).read_text(encoding="utf-8").strip()
    if not prompt:
        sys.exit("ERROR: Provide a prompt via -m/--message, -f/--message-file, or --stdin.")

    agy = find_agy_bin()
    cmd = [agy, "-p", prompt, "--resume", meta["id"], "--output-format", "json"]
    if args.model:
        cmd += ["--model", args.model]
    if args.mode:
        cmd += ["--mode", args.mode]
    for d in args.add_dir or []:
        cmd += ["--add-dir", os.path.abspath(d)]

    cwd = os.path.abspath(args.project) if args.project else os.getcwd()
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=args.timeout if args.timeout > 0 else None)
    if proc.returncode != 0:
        sys.exit(f"ERROR: `agy --resume {meta['id']}` exited {proc.returncode}:\n{(proc.stderr or proc.stdout).strip()[:1000]}")
    try:
        res = json.loads(proc.stdout.strip().splitlines()[-1])
        print(f"CONVERSATION_ID: {res.get('conversation_id') or meta['id']}")
        print(f"STATUS: {res.get('status') or 'SUCCESS'}")
        print("=== AGY CLI RESPONSE ===")
        print(str(res.get("response") or "").strip())
    except Exception:
        print(proc.stdout.strip())


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Read, search, summarize, and bridge Antigravity App and agy CLI/TUI sessions."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List or search App and CLI conversations")
    p_list.add_argument("-s", "--source", choices=["all", "app", "cli"], default="all")
    p_list.add_argument("-q", "--query", help="Keyword filter on ID, title, or transcript text")
    p_list.add_argument("-n", "--limit", type=int, default=15)
    p_list.set_defaults(func=cmd_list)

    p_sum = sub.add_parser("summary", help="Panoramic low-token summary of an App or CLI session")
    p_sum.add_argument("target", nargs="?", default="@latest", help="UUID, prefix, keyword, @latest, @app, @cli, or path")
    p_sum.add_argument("-s", "--source", choices=["all", "app", "cli"], default="all")
    p_sum.add_argument("-t", "--tail", type=int, default=4, help="Full tail turns (default: 4, 0 = all)")
    p_sum.add_argument("-m", "--max-chars", type=int, default=6000, help="Max chars per reply (0 = unlimited)")
    p_sum.add_argument("--full", action="store_true", help="Prefer transcript_full.jsonl if present")
    p_sum.set_defaults(func=cmd_summary)

    p_read = sub.add_parser("read", help="Read full or incremental turns (USER_INPUT + PLANNER_RESPONSE)")
    p_read.add_argument("target", nargs="?", default="@latest", help="UUID, prefix, keyword, @latest, @app, @cli, or path")
    p_read.add_argument("-s", "--source", choices=["all", "app", "cli"], default="all")
    p_read.add_argument("--from-step", type=int, default=0, help="0-based step cursor for incremental reading")
    p_read.add_argument("--turns", help="1-based inclusive turn range (e.g. '3' or '2-5')")
    p_read.add_argument("-t", "--tail", type=int, default=0, help="Show only last N turns (0 = all since --from-step)")
    p_read.add_argument("-m", "--max-chars", type=int, default=8000, help="Max chars per reply (0 = unlimited)")
    p_read.add_argument("--user-max-chars", type=int, default=0, help="Optional cap for USER messages")
    p_read.add_argument("--show-tools", action="store_true", help="Include compact tool & file lists per turn")
    p_read.add_argument("--full", action="store_true", help="Prefer transcript_full.jsonl if present")
    p_read.set_defaults(func=cmd_read)

    p_tools = sub.add_parser("tools", help="Inspect executed commands and touched files")
    p_tools.add_argument("target", nargs="?", default="@latest")
    p_tools.add_argument("-s", "--source", choices=["all", "app", "cli"], default="all")
    p_tools.add_argument("--from-step", type=int, default=0)
    p_tools.add_argument("--only-failed", action="store_true")
    p_tools.add_argument("--full", action="store_true")
    p_tools.set_defaults(func=cmd_tools)

    p_send = sub.add_parser("send", help="Send a follow-up prompt to an existing agy CLI session (App -> CLI)")
    p_send.add_argument("target", help="CLI conversation UUID, prefix, keyword, or @cli")
    p_send.add_argument("-s", "--source", choices=["cli", "all"], default="cli")
    p_send.add_argument("-m", "--message", help="Follow-up prompt text")
    p_send.add_argument("-f", "--message-file", help="Read prompt from file")
    p_send.add_argument("--stdin", action="store_true", help="Read prompt from stdin")
    p_send.add_argument("--project", help="Working directory for agy --resume")
    p_send.add_argument("--model", help="Optional model override")
    p_send.add_argument("--mode", choices=["plan", "accept-edits", "auto"], help="Optional permission mode")
    p_send.add_argument("--add-dir", action="append", help="Extra directory to grant access")
    p_send.add_argument("--timeout", type=int, default=1800)
    p_send.set_defaults(func=cmd_send)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
