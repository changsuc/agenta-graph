#!/usr/bin/env python3
"""Search, slice, summarize, and incrementally read OpenAI Codex CLI session records."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

NOISE_PREFIXES = (
    "# AGENTS.md instructions",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<external_codex_apps_",
    "<turn_aborted>",
)

PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File:\s*(.+)$", re.MULTILINE)
EXIT_CODE_RE = re.compile(r"(?:Exit code|exit_code|returncode|Process exited with code)[:=\s]+(-?\d+)", re.IGNORECASE)
FENCED_BLOCK_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
JS_EXEC_CMD_RE = re.compile(r'exec_command\(\s*\{\s*cmd\s*:\s*("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')', re.DOTALL)
JS_WRITE_STDIN_RE = re.compile(r'write_stdin\(\s*\{[^}]*?chars\s*:\s*("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')', re.DOTALL)
ARTIFACT_PATH_RE = re.compile(
    r"(?:(?:/|\./|\.\./)[^\s`\"'()<>|;,]+?\.(?:jsonl|json|csv|tsv|extxyz|xyz|md|log|txt|py|sh|yaml|yml|toml|out|err)(?![A-Za-z0-9_.-])"
    r"|(?:/|\./)[^\s`\"'()<>|;,]*?SHA256SUMS\b"
    r"|\b[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.(?:jsonl|json|csv|tsv|extxyz|xyz|md)(?![A-Za-z0-9_.-]))"
)

# Safe single-call budget (~32 KB) so Antigravity's 46 KB tool output limit never blindly cuts the middle
SAFE_TOTAL_CHARS_BUDGET = 32000
DEFAULT_SINGLE_MSG_CAP = 12000
TIMELINE_KEYFRAME_THRESHOLD = 35
TIMELINE_RECENT_UNCONDENSED = 12


@dataclass
class ToolEvent:
    line_no: int
    call_id: str
    name: str
    kind: str  # "cmd" | "patch" | "other"
    summary: str
    files: list[str] = field(default_factory=list)
    exit_code: int | None = None
    output_snippet: str = ""


@dataclass
class MessageEvent:
    msg_index: int
    line_no: int
    role: str
    text: str
    preceding_tools: list[ToolEvent] = field(default_factory=list)


@dataclass
class RolloutData:
    path: Path
    total_lines: int
    messages: list[MessageEvent]
    tools: list[ToolEvent]
    touched_files: dict[str, str]  # path -> last action (Add/Update/Delete)


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()


def latest_state_db(base: Path) -> Path | None:
    dbs = sorted(base.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    return dbs[0] if dbs else None


def format_ts(epoch: int | None) -> str:
    if not epoch:
        return "unknown"
    return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def short_session_label(raw: str | None, fallback: str = "(untitled)", max_chars: int = 100) -> str:
    cleaned = " ".join((raw or "").strip().split())
    if not cleaned or cleaned.startswith("<send_user_message_question_reply>"):
        return fallback
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(1, max_chars - 3)].rstrip() + "..."


def query_threads(base: Path, keyword: str | None = None, limit: int = 10) -> list[dict]:
    db_path = latest_state_db(base)
    if not db_path:
        return []

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if keyword and keyword not in ("@latest", "latest"):
            like = f"%{keyword}%"
            rows = conn.execute(
                """
                SELECT id, title, name, cwd, rollout_path, updated_at, archived
                FROM threads
                WHERE title LIKE ? OR name LIKE ? OR cwd LIKE ? OR first_user_message LIKE ? OR id LIKE ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like, like, like, like, like, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, title, name, cwd, rollout_path, updated_at, archived
                FROM threads
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def find_rollout_files(base: Path, limit: int = 10) -> list[Path]:
    patterns = [
        str(base / "sessions" / "*" / "*" / "*" / "rollout-*.jsonl"),
        str(base / "archived_sessions" / "rollout-*.jsonl"),
    ]
    files: list[Path] = []
    for pat in patterns:
        files.extend(Path(p) for p in glob.glob(pat))
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files[:limit]


def resolve_target(base: Path, target_str: str) -> tuple[Path | None, dict | None]:
    if target_str in ("@latest", "latest"):
        rows = query_threads(base, keyword=None, limit=1)
        if rows and rows[0].get("rollout_path") and Path(rows[0]["rollout_path"]).exists():
            return Path(rows[0]["rollout_path"]), rows[0]
        files = find_rollout_files(base, limit=1)
        return (files[0], None) if files else (None, None)

    candidate = Path(target_str).expanduser()
    if candidate.exists() and candidate.is_file():
        rows = query_threads(base, keyword=candidate.stem, limit=1)
        meta = rows[0] if rows else None
        return candidate, meta

    rows = query_threads(base, keyword=target_str, limit=1)
    if rows and rows[0].get("rollout_path"):
        p = Path(rows[0]["rollout_path"])
        if p.exists():
            return p, rows[0]

    matches = [
        Path(p)
        for p in glob.glob(str(base / "sessions" / "*" / "*" / "*" / f"*{target_str}*.jsonl"))
        + glob.glob(str(base / "archived_sessions" / f"*{target_str}*.jsonl"))
    ]
    if matches:
        matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return matches[0], (rows[0] if rows else None)
    return None, None


def extract_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        return "\n".join(parts)
    return ""


def is_noise(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in NOISE_PREFIXES)


def _parse_patch_files(patch_text: str, touched: dict[str, str]) -> list[str]:
    files: list[str] = []
    for m in re.finditer(r"^\*\*\* (Update|Add|Delete) File:\s*(.+)$", patch_text, re.MULTILINE):
        action, fpath = m.group(1), m.group(2).strip()
        files.append(f"{action}:{fpath}")
        touched[fpath] = action
    return files


def _unquote_js_string(lit: str) -> str:
    try:
        if lit.startswith('"') and lit.endswith('"'):
            return json.loads(lit)
    except Exception:
        pass
    s = lit[1:-1] if len(lit) >= 2 else lit
    return s.replace("\\n", "\n").replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\")


def _extract_js_repl_commands(js_code: str) -> list[tuple[str, str]]:
    """Extract embedded exec_command / write_stdin shell snippets from js_repl calls."""
    extracted: list[tuple[str, str]] = []
    for m in JS_EXEC_CMD_RE.finditer(js_code):
        extracted.append(("exec_cmd", _unquote_js_string(m.group(1)).strip()))
    for m in JS_WRITE_STDIN_RE.finditer(js_code):
        chars = _unquote_js_string(m.group(1)).strip()
        if chars:
            extracted.append(("ssh/stdin", chars))
    return extracted


def _clean_cmd_preview(cmd_str: str, max_len: int = 160) -> str:
    # Filter out pure boilerplate shell setup lines when previewing multi-line stdin commands
    boilerplate = ("stty -echo", "export PS1=", "hostname", "pwd")
    meaningful = [
        ln.strip()
        for ln in cmd_str.strip().splitlines()
        if ln.strip() and not any(ln.strip().startswith(bp) for bp in boilerplate)
    ]
    if not meaningful:
        meaningful = [ln.strip() for ln in cmd_str.strip().splitlines() if ln.strip()]
    one_line = " ; ".join(meaningful)
    if len(one_line) > max_len:
        one_line = one_line[: max_len - 3] + "..."
    return one_line


def _parse_tool_call(line_no: int, payload: dict, touched: dict[str, str]) -> ToolEvent | None:
    ptype = payload.get("type", "")
    call_id = payload.get("call_id") or payload.get("id") or ""
    name = str(payload.get("name") or ptype)

    raw_args = payload.get("arguments") or payload.get("input") or payload.get("action") or ""
    args_dict: dict = {}
    args_str = ""
    if isinstance(raw_args, dict):
        args_dict = raw_args
        args_str = json.dumps(raw_args, ensure_ascii=False)
    elif isinstance(raw_args, str):
        args_str = raw_args
        if raw_args.lstrip().startswith("{"):
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, dict):
                    args_dict = parsed
            except json.JSONDecodeError:
                pass

    # 1. Detect apply_patch (direct or embedded)
    patch_source = args_str or str(args_dict.get("patch") or args_dict.get("input") or "")
    if name == "apply_patch" or "*** Begin Patch" in patch_source:
        files = _parse_patch_files(patch_source, touched)
        summary = f"apply_patch ({', '.join(files) if files else 'patch'})"
        return ToolEvent(line_no=line_no, call_id=call_id, name="apply_patch", kind="patch", summary=summary, files=files)

    # 2. Detect js_repl wrapping exec_command / write_stdin (common for remote SSH TcentDev workflows)
    if name == "js_repl" or "tools.exec_command(" in args_str or "tools.write_stdin(" in args_str:
        embedded = _extract_js_repl_commands(args_str)
        if embedded:
            parts: list[str] = []
            files_patched: list[str] = []
            for tag, cstr in embedded:
                if "*** Begin Patch" in cstr:
                    files_patched.extend(_parse_patch_files(cstr, touched))
                preview = _clean_cmd_preview(cstr, max_len=140)
                if preview:
                    parts.append(f"{tag}: {preview}")
            joined = " | ".join(parts)
            if len(joined) > 170:
                joined = joined[:167] + "..."
            kind = "patch" if files_patched else "cmd"
            return ToolEvent(line_no=line_no, call_id=call_id, name=name, kind=kind, summary=joined, files=files_patched)

    # 3. Detect direct write_stdin
    if name == "write_stdin" and isinstance(args_dict.get("chars"), str):
        chars = args_dict["chars"].strip()
        if not chars:
            return None  # Ignore empty polling write_stdin calls
        files_patched = _parse_patch_files(chars, touched) if "*** Begin Patch" in chars else []
        preview = _clean_cmd_preview(chars, max_len=150)
        return ToolEvent(
            line_no=line_no,
            call_id=call_id,
            name="write_stdin",
            kind="patch" if files_patched else "cmd",
            summary=f"stdin: {preview}",
            files=files_patched,
        )

    # 4. Detect direct shell/exec_command execution
    cmd_val = (
        args_dict.get("cmd")
        or args_dict.get("command")
        or (payload.get("action", {}) if isinstance(payload.get("action"), dict) else {}).get("command")
    )
    if cmd_val or name in ("shell", "exec_command", "local_shell_call", "container.exec", "bash"):
        if isinstance(cmd_val, list):
            cmd_str = (
                cmd_val[-1]
                if len(cmd_val) >= 3 and cmd_val[0] in ("bash", "sh", "zsh", "/bin/zsh", "/bin/bash")
                else " ".join(str(x) for x in cmd_val)
            )
        elif isinstance(cmd_val, str):
            cmd_str = cmd_val
        else:
            cmd_str = args_str
        cmd_one_line = _clean_cmd_preview(cmd_str, max_len=160)
        files_patched = _parse_patch_files(cmd_str, touched) if "*** Begin Patch" in cmd_str else []
        return ToolEvent(
            line_no=line_no,
            call_id=call_id,
            name=name,
            kind="patch" if files_patched else "cmd",
            summary=cmd_one_line,
            files=files_patched,
        )

    # 5. Other tool calls
    short_args = " ".join(args_str.strip().splitlines())
    if len(short_args) > 120:
        short_args = short_args[:117] + "..."
    return ToolEvent(line_no=line_no, call_id=call_id, name=name, kind="other", summary=f"{name}({short_args})")


def _attach_tool_output(payload: dict, call_map: dict[str, ToolEvent], last_tool: ToolEvent | None) -> None:
    call_id = payload.get("call_id") or payload.get("id") or ""
    target = call_map.get(call_id) or last_tool
    if not target:
        return
    raw_out = payload.get("output")
    out_str = ""
    exit_code: int | None = None
    if isinstance(raw_out, dict):
        exit_code = raw_out.get("exit_code") if isinstance(raw_out.get("exit_code"), int) else None
        out_str = str(raw_out.get("output") or raw_out.get("stdout") or raw_out.get("stderr") or "")
    elif isinstance(raw_out, str):
        out_str = raw_out
        if raw_out.lstrip().startswith("{"):
            try:
                parsed = json.loads(raw_out)
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("exit_code"), int):
                        exit_code = parsed["exit_code"]
                    elif isinstance(parsed.get("metadata"), dict) and isinstance(parsed["metadata"].get("exit_code"), int):
                        exit_code = parsed["metadata"]["exit_code"]
                    out_str = str(parsed.get("output") or raw_out)
            except json.JSONDecodeError:
                pass

    if exit_code is None and out_str:
        m = EXIT_CODE_RE.search(out_str[:500])
        if m:
            try:
                exit_code = int(m.group(1))
            except ValueError:
                pass

    if exit_code is not None:
        target.exit_code = exit_code
    if out_str:
        lines = [ln.strip() for ln in out_str.strip().splitlines() if ln.strip()]
        snippet = " | ".join(lines[-2:]) if lines else ""
        if len(snippet) > 180:
            snippet = snippet[:177] + "..."
        target.output_snippet = snippet


def parse_rollout_full(path: Path, include_noise: bool = False, from_line: int = 1) -> RolloutData:
    messages: list[MessageEvent] = []
    tools: list[ToolEvent] = []
    pending_tools: list[ToolEvent] = []
    call_map: dict[str, ToolEvent] = {}
    touched_files: dict[str, str] = {}
    total_lines = 0
    msg_index = 0

    with path.open("r", encoding="utf-8", errors="ignore") as f:
        for idx, raw in enumerate(f, start=1):
            total_lines = idx
            line = raw.strip()
            if not line.startswith("{"):
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue

            rec_type = record.get("type", "")
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else record
            ptype = payload.get("type", "") if isinstance(payload, dict) else ""

            if rec_type == "response_item" and ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                ev = _parse_tool_call(idx, payload, touched_files)
                if ev:
                    if idx >= from_line:
                        tools.append(ev)
                        pending_tools.append(ev)
                    if ev.call_id:
                        call_map[ev.call_id] = ev
                continue

            if rec_type == "response_item" and ptype in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                _attach_tool_output(payload, call_map, tools[-1] if tools else None)
                continue

            role = None
            content = None
            if rec_type == "response_item" and ptype == "message":
                role = payload.get("role")
                content = payload.get("content")
            elif record.get("role") in ("user", "assistant"):
                role = record.get("role")
                content = record.get("content") or record.get("text")

            if role not in ("user", "assistant"):
                continue

            text = extract_text(content)
            if not text:
                continue
            if not include_noise and role == "user" and is_noise(text):
                continue

            msg_index += 1
            if idx >= from_line:
                messages.append(
                    MessageEvent(
                        msg_index=msg_index,
                        line_no=idx,
                        role=role,
                        text=text,
                        preceding_tools=list(pending_tools),
                    )
                )
                pending_tools.clear()

    return RolloutData(
        path=path,
        total_lines=total_lines,
        messages=messages,
        tools=tools,
        touched_files=touched_files,
    )


def format_tool_line(t: ToolEvent) -> str:
    status = f" [exit={t.exit_code}]" if t.exit_code is not None else ""
    err = f" -> {t.output_snippet}" if (t.exit_code not in (None, 0) and t.output_snippet) else ""
    return f"  [L{t.line_no} | {t.kind.upper()}{status}] {t.summary}{err}"


def strip_code_and_logs_for_user_prompt(text: str) -> tuple[str, int]:
    """Preserve all natural-language user instructions while collapsing huge pasted code/log blocks."""
    collapsed_chars = 0

    def _repl(m: re.Match) -> str:
        nonlocal collapsed_chars
        block = m.group(0)
        if len(block) > 240:
            collapsed_chars += len(block)
            return f" [..code/log block ({len(block)} chars) omitted..] "
        return block

    cleaned = FENCED_BLOCK_RE.sub(_repl, text)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(cleaned) > 360 and len(lines) > 6:
        kept = lines[:2] + [f"[..{len(lines) - 4} lines omitted..]"] + lines[-2:]
        collapsed_chars += len(cleaned) - sum(len(x) for x in kept)
        cleaned = " | ".join(kept)
    else:
        cleaned = " ".join(lines)
    if len(cleaned) > 380:
        collapsed_chars += len(cleaned) - 380
        cleaned = cleaned[:200].rstrip() + " ... [middle omitted] ... " + cleaned[-160:].lstrip()
    return cleaned, collapsed_chars


def summarize_assistant_turn_for_timeline(m: MessageEvent) -> str:
    """Create a 1-line action + conclusion digest for an assistant turn."""
    patches = [f for t in m.preceding_tools if t.kind == "patch" for f in t.files]
    cmds = [t for t in m.preceding_tools if t.kind == "cmd"]
    failed = [t for t in cmds if t.exit_code not in (None, 0)]
    tool_tag_parts: list[str] = []
    if patches:
        tool_tag_parts.append(f"patched: {', '.join(patches[:2])}" + (f"+{len(patches)-2}" if len(patches) > 2 else ""))
    if cmds:
        fail_str = f", {len(failed)} FAILED" if failed else ""
        tool_tag_parts.append(f"{len(cmds)} cmds{fail_str}")
    tool_prefix = f"({'; '.join(tool_tag_parts)}) " if tool_tag_parts else ""

    paras = [p.strip().replace("\n", " ") for p in m.text.split("\n\n") if p.strip()]
    if not paras:
        snippet = ""
    elif len(paras) == 1:
        snippet = paras[0][:140] + ("..." if len(paras[0]) > 140 else "")
    else:
        first_p = paras[0][:75] + ("..." if len(paras[0]) > 75 else "")
        last_p = paras[-1][:85] + ("..." if len(paras[-1]) > 85 else "")
        snippet = f"{first_p} ==> {last_p}"
    return f"{tool_prefix}{snippet}"


def build_assistant_timeline_entries(
    earlier_msgs: list[MessageEvent],
) -> tuple[list[str], int, int]:
    """
    Build timeline lines for assistant turns prior to the tail.
    When total assistant turns <= TIMELINE_KEYFRAME_THRESHOLD (40), keep all of them.
    When > 40, extract stage-closing keyframes (the final assistant report before each next USER turn,
    plus any turn that applied patches) for older history, and keep the last TIMELINE_RECENT_UNCONDENSED (20)
    assistant turns uncondensed.
    Returns (lines, total_assistant_count, omitted_progress_count).
    """
    all_asst = [m for m in earlier_msgs if m.role == "assistant"]
    total_asst = len(all_asst)
    if total_asst <= TIMELINE_KEYFRAME_THRESHOLD:
        lines = [f"- `[#{m.msg_index:02d} | L{m.line_no}]` {summarize_assistant_turn_for_timeline(m)}" for m in all_asst]
        return lines, total_asst, 0

    # Identify the cutoff message index where the recent uncondensed window starts
    recent_cutoff_msg_idx = all_asst[-TIMELINE_RECENT_UNCONDENSED].msg_index

    # Group older messages into segments between USER turns
    lines: list[str] = []
    omitted_count = 0
    current_run: list[MessageEvent] = []

    def _flush_run(run: list[MessageEvent]) -> None:
        nonlocal omitted_count
        if not run:
            return
        if len(run) <= 2:
            for m in run:
                lines.append(f"- `[#{m.msg_index:02d} | L{m.line_no}]` {summarize_assistant_turn_for_timeline(m)}")
            return
        # In a long burst of assistant progress updates between two user turns:
        # Keep any turn with file patches, and ALWAYS keep the final closing turn(s) before the user speaks next.
        kept_indices: set[int] = {len(run) - 1}
        # If the very last message is super short (e.g. a 1-line link addendum), also keep the second-to-last
        if len(run[-1].text) < 120 and len(run) >= 2:
            kept_indices.add(len(run) - 2)
        for i, m in enumerate(run[:-1]):
            if any(t.kind == "patch" for t in m.preceding_tools):
                kept_indices.add(i)

        skipped_slice: list[MessageEvent] = []
        for i, m in enumerate(run):
            if i in kept_indices:
                if skipped_slice:
                    omitted_count += len(skipped_slice)
                    first_s, last_s = skipped_slice[0].msg_index, skipped_slice[-1].msg_index
                    lines.append(
                        f"  - *`[..{len(skipped_slice)} intermediate progress updates (#{first_s:02d}..#{last_s:02d}) omitted..]`*"
                    )
                    skipped_slice.clear()
                lines.append(f"- `[#{m.msg_index:02d} | L{m.line_no} | Stage Final]` {summarize_assistant_turn_for_timeline(m)}")
            else:
                skipped_slice.append(m)
        if skipped_slice:
            omitted_count += len(skipped_slice)
            first_s, last_s = skipped_slice[0].msg_index, skipped_slice[-1].msg_index
            lines.append(
                f"  - *`[..{len(skipped_slice)} intermediate progress updates (#{first_s:02d}..#{last_s:02d}) omitted..]`*"
            )

    for m in earlier_msgs:
        if m.msg_index >= recent_cutoff_msg_idx:
            break
        if m.role == "user":
            _flush_run(current_run)
            current_run.clear()
        elif m.role == "assistant":
            current_run.append(m)
    _flush_run(current_run)

    # Append the recent uncondensed assistant turns
    lines.append(f"- **--- Recent {TIMELINE_RECENT_UNCONDENSED} Assistant Turns (uncondensed) ---**")
    for m in all_asst[-TIMELINE_RECENT_UNCONDENSED:]:
        lines.append(f"- `[#{m.msg_index:02d} | L{m.line_no}]` {summarize_assistant_turn_for_timeline(m)}")

    return lines, total_asst, omitted_count


def smart_head_tail_truncate(
    text: str, cap: int, msg_index: int, chunk: int = 0, tail_ratio: float = 0.65
) -> tuple[str, bool, int]:
    """If chunk > 0, return that specific 1-based slice of size `cap`. Otherwise head+tail."""
    total_len = len(text)
    if cap <= 0 or total_len <= cap:
        return text, False, 0

    if chunk > 0:
        start = (chunk - 1) * cap
        end = min(total_len, chunk * cap)
        total_chunks = (total_len + cap - 1) // cap
        if start >= total_len:
            return f"[Chunk {chunk} out of range; message #{msg_index} has {total_chunks} chunks of {cap} chars.]", False, 0
        header = f"[Showing chunk {chunk}/{total_chunks} (chars {start}..{end} of {total_len}) for message #{msg_index}]\n"
        return header + text[start:end], False, 0

    tail = int(cap * tail_ratio)
    head = cap - tail
    omitted = total_len - cap
    total_chunks = (total_len + cap - 1) // cap
    notice = (
        f"\n\n... [⚠️ TRUNCATED {omitted} chars in the middle of #{msg_index} (total {total_len} chars). "
        f"To inspect middle segments, run: read <target> --msg {msg_index} -m {cap} --chunk 2 (1..{total_chunks})] ...\n\n"
    )
    return text[:head].rstrip() + notice + (text[-tail:].lstrip() if tail else ""), True, omitted


def print_long_session_diagnostics(notices: list[str]) -> None:
    if not notices:
        return
    print("================================================================================")
    print("⚠️ [LONG_SESSION_NOTICE] — MUST REPORT THIS TO THE USER:")
    for n in notices:
        print(f"  - {n}")
    print("================================================================================\n")


def print_cursor_footer(data: RolloutData) -> None:
    next_line = data.total_lines + 1
    last_msg = data.messages[-1].msg_index if data.messages else 0
    print(
        f"--- [Cursor: total_lines={data.total_lines}, last_msg=#{last_msg} | "
        f"Next incremental cmd: --from-line {next_line}] ---"
    )


def cmd_list(args: argparse.Namespace) -> int:
    base = codex_home()
    rows = query_threads(base, keyword=args.query, limit=args.limit)
    if rows:
        for row in rows:
            label = short_session_label(row.get("name") or row.get("title"))
            archived = " [archived]" if row.get("archived") else ""
            print(f"{row['id']} | {format_ts(row.get('updated_at'))}{archived} | {label}")
            print(f"  cwd: {row.get('cwd', '')}")
            print(f"  path: {row.get('rollout_path', '')}")
        return 0

    files = find_rollout_files(base, limit=args.limit)
    if not files:
        print("No Codex sessions found.", file=sys.stderr)
        return 1
    for p in files:
        print(p)
    return 0


def _select_messages(
    messages: list[MessageEvent],
    head: int,
    tail: int,
    msg_range: str | None,
) -> list[MessageEvent | None]:
    if not messages:
        return []
    if msg_range:
        m = re.match(r"^(\d+)(?:-(\d+))?$", msg_range.strip())
        if m:
            start_i = int(m.group(1))
            end_i = int(m.group(2) or start_i)
            return [msg for msg in messages if start_i <= msg.msg_index <= end_i]

    if head <= 0 and tail <= 0:
        return list(messages)

    n = len(messages)
    head_part = messages[:head] if head > 0 else []
    tail_part = messages[max(0, n - tail) :] if tail > 0 else []

    if head > 0 and tail > 0:
        if head + tail >= n:
            return list(messages)
        return [*head_part, None, *tail_part]
    if head > 0:
        return head_part
    return tail_part


def _extract_artifact_paths(data: RolloutData, messages: list[MessageEvent | None]) -> list[str]:
    priority_exts = (".csv", ".tsv", ".json", ".jsonl", ".extxyz", ".xyz", "SHA256SUMS")
    seen: dict[str, int] = {}

    def _scan(text: str) -> None:
        if not text:
            return
        for m in ARTIFACT_PATH_RE.finditer(text):
            if m.start() > 0 and text[m.start() - 1] in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.$:/":
                continue
            raw = m.group(0).rstrip(".,:;!?])}>")
            if len(raw) < 6 or raw.startswith(("http", "//")) or "://" in raw or any(ch in raw for ch in "*{}?$"):
                continue
            if raw.startswith("/") and raw.count("/") < 2:
                continue
            prio = 0 if any(raw.endswith(ext) for ext in priority_exts) else 1
            if raw not in seen or prio < seen[raw]:
                seen[raw] = prio

    for t in data.tools:
        _scan(t.summary)
        _scan(t.output_snippet)
    for item in messages:
        if item is not None:
            _scan(item.text)

    ordered = sorted(seen.keys(), key=lambda p: (seen[p], p))
    return ordered


def build_facts_digest(data: RolloutData, messages: list[MessageEvent | None]) -> str:
    lines: list[str] = ["=== TURN FACTS DIGEST (Ground Truth First) ==="]
    if data.touched_files:
        lines.append(f"- Touched files ({len(data.touched_files)}):")
        for fpath, action in list(data.touched_files.items())[:20]:
            lines.append(f"  - `{action}`: `{fpath}`")
        if len(data.touched_files) > 20:
            lines.append(f"  - ... ({len(data.touched_files) - 20} more)")
    else:
        lines.append("- Touched files: none")

    cmds = [t for t in data.tools if t.kind in ("cmd", "patch")]
    failed_cmds = [t for t in cmds if t.exit_code not in (None, 0)]
    lines.append(f"- Commands/patches executed: {len(cmds)} (non-zero exit: {len(failed_cmds)})")
    if failed_cmds:
        lines.append("  - Failed commands:")
        for t in failed_cmds[-8:]:
            lines.append("    " + format_tool_line(t))
        if len(failed_cmds) > 8:
            lines.append(f"    +{len(failed_cmds) - 8} more failed commands")
    recent_cmds = [t for t in cmds[-6:] if t.exit_code in (None, 0)]
    if recent_cmds:
        lines.append("  - Recent commands:")
        for t in recent_cmds:
            lines.append("    " + format_tool_line(t))

    artifacts = _extract_artifact_paths(data, messages)
    if artifacts:
        lines.append(f"- Referenced data/artifact paths ({len(artifacts)} — inspect raw files before trusting prose):")
        for ap in artifacts[:12]:
            lines.append(f"  - `{ap}`")
        if len(artifacts) > 12:
            lines.append(f"  - +{len(artifacts) - 12} more")

    lines.append("=== END TURN FACTS DIGEST ===")
    return "\n".join(lines)


def cmd_read(args: argparse.Namespace) -> int:
    base = codex_home()
    target, meta = resolve_target(base, args.target)
    if not target:
        print(f"Session not found: {args.target}", file=sys.stderr)
        return 1

    data = parse_rollout_full(target, include_noise=args.include_noise, from_line=args.from_line)
    label = short_session_label(meta.get("name") or meta.get("title"), fallback="") if meta else ""
    header = f"# Session: {label} ({meta['id']})" if (meta and label) else f"# Session File: {target}"
    print(header)
    if meta and meta.get("cwd"):
        print(f"# CWD: {meta['cwd']} | Updated: {format_ts(meta.get('updated_at'))}")
    print(f"# File: {target} (lines={data.total_lines}, from_line={args.from_line})\n")

    if not data.messages and not ((args.show_tools or args.facts_first or args.facts_only) and data.tools):
        if args.from_line > 1:
            print(f"[No new messages or tool events since line {args.from_line} (file has {data.total_lines} lines).]")
        else:
            print("(No user or assistant messages found.)")
        print_cursor_footer(data)
        return 0

    notices: list[str] = []
    effective_tail = args.tail
    if not (args.compact or args.facts_only) and args.from_line == 1 and args.head <= 0 and args.tail <= 0 and not args.msg and not args.all and len(data.messages) > 12:
        effective_tail = 12
        notices.append(
            f"Session has {len(data.messages)} messages ({data.total_lines} lines). "
            f"Auto-selected the last {effective_tail} messages to prevent context overflow (use `summary` for full timeline, or `--msg M-N` / `--all`)."
        )

    selected = _select_messages(data.messages, head=args.head, tail=effective_tail, msg_range=args.msg)

    if args.facts_only:
        print(build_facts_digest(data, selected))
        print()
        print(
            f"[Prose omitted by --facts-only ({len(data.messages)} message(s) in range). "
            f"Inspect raw artifact files first; re-run without --facts-only if prose is needed.]"
        )
        print_cursor_footer(data)
        return 0

    per_msg_cap = args.max_chars
    prose_messages = selected
    if args.compact:
        # Keep facts from the whole selected range, with only the latest assistant reply.
        assistant = [m for m in selected if m is not None and m.role == "assistant"]
        prose_messages = assistant[-1:] or selected[-1:]

    rendered_blocks: list[str] = []
    total_chars = 0
    for item in prose_messages:
        if item is None:
            rendered_blocks.append("... [intermediate messages omitted; use --msg M-N or summary to inspect] ...\n")
            continue
        lines_out: list[str] = []
        if args.show_tools and item.preceding_tools and not (args.compact and args.facts_first):
            lines_out.append(f"  [Tools before #{item.msg_index:02d}]:")
            for t in item.preceding_tools[-8:]:
                lines_out.append("  " + format_tool_line(t))
        if args.user_max_chars > 0 and item.role == "user" and len(item.text) > args.user_max_chars:
            collapsed = " ".join(item.text.strip().split())
            preview = collapsed[: args.user_max_chars].rstrip()
            text = f"{preview}... [user prompt echoed in rollout; {len(item.text) - len(preview)} chars omitted]"
            was_trunc, omitted_chars = False, 0
        else:
            text, was_trunc, omitted_chars = smart_head_tail_truncate(
                item.text, cap=per_msg_cap, msg_index=item.msg_index, chunk=args.chunk
            )
        if was_trunc and not args.compact:
            notices.append(
                f"Message #{item.msg_index:02d} ({item.role.upper()}, L{item.line_no}) was very long ({len(item.text)} chars); "
                f"kept the first 35% and last 65% of the character allowance, omitting {omitted_chars} middle chars. "
                f"Use `read \"{args.target}\" --msg {item.msg_index} -m {per_msg_cap} --chunk 2` to inspect the middle."
            )
        if args.facts_first and item.role == "assistant":
            lines_out.append(
                f"[#{item.msg_index:02d} | L{item.line_no} | ASSISTANT | CODEX_PROSE_UNVERIFIED — verify claims against raw data/commands above]:\n"
                f"{text}\n"
                f"[END_CODEX_PROSE #{item.msg_index:02d}]\n"
            )
        else:
            lines_out.append(f"[#{item.msg_index:02d} | L{item.line_no} | {item.role.upper()}]:\n{text}\n")
        block_str = "\n".join(lines_out)
        rendered_blocks.append(block_str)
        total_chars += len(block_str)

    if total_chars > SAFE_TOTAL_CHARS_BUDGET:
        notices.append(
            f"Total output is large ({total_chars} chars). If any middle section is truncated by the terminal tool, "
            f"narrow your query with `--msg M-N` or `-t 3`."
        )

    print_long_session_diagnostics(notices)
    if args.facts_first:
        print(build_facts_digest(data, selected))
        print()
    for b in rendered_blocks:
        print(b)
    print_cursor_footer(data)
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    base = codex_home()
    target, meta = resolve_target(base, args.target)
    if not target:
        print(f"Session not found: {args.target}", file=sys.stderr)
        return 1

    data = parse_rollout_full(target, include_noise=False, from_line=args.from_line)
    label = short_session_label(meta.get("name") or meta.get("title")) if meta else target.name
    print(f"# Codex Session Summary: {label}")
    if meta:
        print(f"- **ID**: `{meta.get('id')}` | **Updated**: {format_ts(meta.get('updated_at'))}")
        print(f"- **CWD**: `{meta.get('cwd')}`")
    print(f"- **File**: `{target}`")
    print(
        f"- **Stats (from line {args.from_line})**: {len(data.messages)} messages, "
        f"{len(data.tools)} tool calls, {len(data.touched_files)} touched files, {data.total_lines} total lines\n"
    )

    if not data.messages and not data.tools:
        print(f"[No new activity since line {args.from_line} (total lines: {data.total_lines}).]")
        print_cursor_footer(data)
        return 0

    notices: list[str] = []
    tail_n = max(1, args.tail)
    earlier_msgs = data.messages[:-tail_n] if len(data.messages) > tail_n else []
    timeline_lines, total_earlier_asst, omitted_progress = build_assistant_timeline_entries(earlier_msgs)

    if len(data.messages) > tail_n:
        if omitted_progress > 0:
            notices.append(
                f"Very long session ({len(data.messages)} messages, {data.total_lines} JSONL lines). "
                f"Preserved 100% of your user instructions below; condensed {total_earlier_asst} earlier assistant turns into "
                f"{total_earlier_asst - omitted_progress} stage-closing keyframes + last {TIMELINE_RECENT_UNCONDENSED} turns "
                f"(omitting {omitted_progress} routine mid-stage progress updates); showing latest {tail_n} messages in full."
            )
        else:
            notices.append(
                f"Session has {len(data.messages)} messages ({data.total_lines} JSONL lines). "
                f"All user instructions are preserved in full below, intermediate assistant turns ({total_earlier_asst} msgs) "
                f"are condensed into the Timeline Map, and the latest {tail_n} messages are shown in full."
            )

    user_msgs = [m for m in data.messages if m.role == "user"]
    formatted_user_prompts: list[str] = []
    collapsed_user_blocks = 0
    for m in user_msgs:
        cleaned, collapsed = strip_code_and_logs_for_user_prompt(m.text)
        if collapsed > 0:
            collapsed_user_blocks += 1
        formatted_user_prompts.append(f"- `[#{m.msg_index:02d} | L{m.line_no}]` {cleaned}")
    if collapsed_user_blocks > 0:
        notices.append(
            f"{collapsed_user_blocks} user message(s) contained large pasted code/log blocks that were collapsed in the User Prompts History "
            f"while preserving 100% of your natural-language instructions. Use `read \"{args.target}\" --msg <N> -m 0` if raw logs are needed."
        )

    recent_msgs = data.messages[-tail_n:] if data.messages else []
    per_msg_cap = args.max_chars
    rendered_recent: list[str] = []
    for m in recent_msgs:
        block_lines: list[str] = []
        if m.preceding_tools:
            block_lines.append(f"  [Tools before #{m.msg_index:02d}]:")
            for t in m.preceding_tools[-6:]:
                block_lines.append("  " + format_tool_line(t))
        txt, was_trunc, omitted_chars = smart_head_tail_truncate(m.text, cap=per_msg_cap, msg_index=m.msg_index)
        if was_trunc:
            notices.append(
                f"Tail message #{m.msg_index:02d} ({m.role.upper()}, L{m.line_no}) exceeded {per_msg_cap} chars (total {len(m.text)} chars); "
                f"kept the first 35% and last 65% of the character allowance, omitting {omitted_chars} middle chars. "
                f"Run `read \"{args.target}\" --msg {m.msg_index} -m {per_msg_cap} --chunk 2` to view the middle."
            )
        if getattr(args, "quarantine_prose", False) and m.role == "assistant":
            block_lines.append(
                f"\n[#{m.msg_index:02d} | L{m.line_no} | ASSISTANT | CODEX_PROSE_UNVERIFIED — verify claims against raw data/commands above]:\n"
                f"{txt}\n"
                f"[END_CODEX_PROSE #{m.msg_index:02d}]\n"
            )
        else:
            block_lines.append(f"\n[#{m.msg_index:02d} | L{m.line_no} | {m.role.upper()}]:\n{txt}\n")
        rendered_recent.append("\n".join(block_lines))

    print_long_session_diagnostics(notices)

    # 1. Touched files
    if data.touched_files:
        print("## 1. Touched Files")
        for fpath, action in list(data.touched_files.items())[:30]:
            print(f"- `{action}`: `{fpath}`")
        if len(data.touched_files) > 30:
            print(f"- ... ({len(data.touched_files) - 30} more files)")
        print()

    # 2. Failed or recent commands
    cmds = [t for t in data.tools if t.kind in ("cmd", "patch")]
    failed_cmds = [t for t in cmds if t.exit_code not in (None, 0)]
    if failed_cmds:
        print(f"## 2a. Failed Commands ({len(failed_cmds)})")
        for t in failed_cmds[-10:]:
            print(format_tool_line(t))
        print()
    if cmds:
        print(f"## 2b. Recent Commands & Actions (last {min(len(cmds), 10)} of {len(cmds)})")
        for t in cmds[-10:]:
            print(format_tool_line(t))
        print()

    # 3. Complete User Steering History
    if formatted_user_prompts:
        print(f"## 3. Complete User Steering History ({len(formatted_user_prompts)} turns, natural language preserved)")
        for line in formatted_user_prompts:
            print(line)
        print()

    # 4. Intermediate Session Timeline Map (Keyframes + Recent 20)
    if timeline_lines:
        print(
            f"## 4. Intermediate Assistant Timeline ({total_earlier_asst} turns before tail; "
            f"use `read \"{args.target}\" --msg M-N -m 0` to expand any turn)"
        )
        for line in timeline_lines:
            print(line)
        print()

    # 5. Full recent turns
    if rendered_recent:
        print(f"## 5. Latest {len(rendered_recent)} Messages in Full (cap={per_msg_cap} chars/msg)")
        for block in rendered_recent:
            print(block)

    print_cursor_footer(data)
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    base = codex_home()
    target, _ = resolve_target(base, args.target)
    if not target:
        print(f"Session not found: {args.target}", file=sys.stderr)
        return 1

    data = parse_rollout_full(target, include_noise=False, from_line=args.from_line)
    items = data.tools
    if args.type != "all":
        items = [t for t in items if t.kind == args.type]
    if args.only_failed:
        items = [t for t in items if t.exit_code not in (None, 0)]
    if args.tail > 0:
        items = items[-args.tail :]

    print(f"# Tool Events in {target.name} (showing {len(items)} of {len(data.tools)} since line {args.from_line})\n")
    for t in items:
        print(format_tool_line(t))
    print()
    print_cursor_footer(data)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Search, summarize, and incrementally read Codex CLI sessions.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List or search Codex sessions.")
    p_list.add_argument("-q", "--query", help="Filter by title, custom name, cwd, id, or first message.")
    p_list.add_argument("-n", "--limit", type=int, default=10, help="Maximum results to return.")
    p_list.set_defaults(func=cmd_list)

    p_sum = sub.add_parser(
        "summary",
        help="Panoramic overview: touched files, commands, all user instructions, assistant timeline, and full recent turns.",
    )
    p_sum.add_argument("target", nargs="?", default="@latest", help="Path, session ID, keyword, or @latest.")
    p_sum.add_argument("-t", "--tail", type=int, default=4, help="Number of latest messages to print in full (default: 4).")
    p_sum.add_argument(
        "-m",
        "--max-chars",
        type=int,
        default=DEFAULT_SINGLE_MSG_CAP,
        help=f"Head+tail cap per tail message (default: {DEFAULT_SINGLE_MSG_CAP}, 0 = unlimited).",
    )
    p_sum.add_argument("--from-line", type=int, default=1, help="Start reading from this 1-based JSONL line number.")
    p_sum.add_argument(
        "--quarantine-prose",
        action="store_true",
        help="Wrap assistant prose in [CODEX_PROSE_UNVERIFIED] boundaries to discourage anchoring on Codex framing.",
    )
    p_sum.set_defaults(func=cmd_summary)

    p_read = sub.add_parser("read", help="Read and slice a Codex session by path, id, keyword, or @latest.")
    p_read.add_argument("target", nargs="?", default="@latest", help="Path, session ID, keyword, or @latest.")
    p_read.add_argument("--head", type=int, default=0, help="Show first N messages (e.g., --head 1 to anchor initial goal).")
    p_read.add_argument("-t", "--tail", type=int, default=0, help="Show last N messages.")
    p_read.add_argument("--msg", help="Show specific message index or range, e.g., '5' or '5-8'.")
    p_read.add_argument("--all", action="store_true", help="Disable default 12-message tail cap when reading from line 1.")
    p_read.add_argument("--from-line", type=int, default=1, help="Start reading from this 1-based JSONL line number (stateless incremental).")
    p_read.add_argument(
        "-m",
        "--max-chars",
        type=int,
        default=DEFAULT_SINGLE_MSG_CAP,
        help=f"Max characters per message using head+tail preservation (default: {DEFAULT_SINGLE_MSG_CAP}, 0 = unlimited).",
    )
    p_read.add_argument(
        "--user-max-chars",
        type=int,
        default=0,
        help="Optional compact preview cap for USER messages (e.g. 240 to avoid re-echoing outgoing prompts).",
    )
    p_read.add_argument("--compact", action="store_true", help="Keep facts from the selected range and show only the latest assistant reply.")
    p_read.add_argument("--chunk", type=int, default=0, help="1-based chunk index to read middle segments of an oversized message.")
    p_read.add_argument("--show-tools", action="store_true", help="Show tool calls executed before each message.")
    p_read.add_argument(
        "--facts-first",
        action="store_true",
        help="Print a ground-truth Facts Digest (files, commands, data paths) first and wrap assistant prose as unverified.",
    )
    p_read.add_argument(
        "--facts-only",
        action="store_true",
        help="Print only the ground-truth Facts Digest (files, commands, data paths) and omit assistant prose completely.",
    )
    p_read.add_argument("--include-noise", action="store_true", help="Include injected instruction/context blocks.")
    p_read.set_defaults(func=cmd_read)

    p_tools = sub.add_parser("tools", help="Extract commands and file patches executed in a session.")
    p_tools.add_argument("target", nargs="?", default="@latest", help="Path, session ID, keyword, or @latest.")
    p_tools.add_argument("--type", choices=["all", "cmd", "patch", "other"], default="all", help="Filter tool type.")
    p_tools.add_argument("--only-failed", action="store_true", help="Only show commands with non-zero exit code.")
    p_tools.add_argument("-t", "--tail", type=int, default=30, help="Show last N tool events (0 for all).")
    p_tools.add_argument("--from-line", type=int, default=1, help="Start from this 1-based JSONL line number.")
    p_tools.set_defaults(func=cmd_tools)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
