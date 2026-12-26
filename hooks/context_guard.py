#!/usr/bin/env python3
"""Fail-open Antigravity PreToolUse context guard (stdin/stdout protojson)."""

import json
import os
from pathlib import Path
import re
import shlex
import signal
import sys
import time


DEFAULT_SSH_GUARD = {
    "enabled": True,
    "max_calls": 3,
    "window_seconds": 900,
    "state_file": "/tmp/agy_context_guard_state.json",
    "status_hint": "Use an aggregate status script (e.g. cluster_status.py) or a separate Ops Sub-Cmd.",
}


def load_config():
    path = Path(os.environ.get("AGY_CONTEXT_GUARD_CONFIG", "~/.gemini/config/context_guard.json")).expanduser()
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return {}


def deny(reason):
    if not isinstance(reason, str):
        raise ValueError("A deny reason must be a string")
    return {"decision": "deny", "reason": reason}


def shell_commands(command):
    """Yield shell command segments without interpreting quoted arguments."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    words = []
    for word in lexer:
        if word and all(char in "();&|\n" for char in word):
            if words:
                yield words
                words = []
        else:
            words.append(word)
    if words:
        yield words


def executable(words):
    """Recognize simple shell commands, including assignments and control prefixes."""
    for index, word in enumerate(words):
        if word in {"if", "then", "elif", "else", "while", "until", "do", "!", "command", "exec", "env", "time", "nohup"}:
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word):
            continue
        program = os.path.basename(word)
        if program in {"timeout", "gtimeout"}:
            cursor = index + 1
            while cursor < len(words):
                token = words[cursor]
                if token == "--":
                    cursor += 1
                    break
                if token in {"-k", "-s", "--kill-after", "--signal"}:
                    cursor += 2
                    continue
                if token.startswith("-"):
                    cursor += 1
                    continue
                break
            if cursor < len(words) and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", words[cursor]):
                return executable(words[cursor + 1:])
        return program
    return ""


def is_polling_loop(segments):
    loops = []
    for words in segments:
        for word in words:
            if word in {"do", "then", "else", "elif", "if", "!"}:
                continue
            if word in {"while", "until", "for", "select"}:
                loops.append(word)
            elif word == "done" and loops:
                loops.pop()
            break
        program = executable(words)
        if "while" in loops and program == "sleep":
            return True
        if program in {"ssh", "sh", "bash", "zsh", "dash", "ksh"}:
            # Quoted remote commands and shell -c scripts are separate shell input.
            for word in words[1:]:
                if re.search(r"\bwhile\b", word) and is_polling_loop(shell_commands(word)):
                    return True
        elif re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", program) and "-c" in words:
            code = words[words.index("-c") + 1]
            if re.search(r"(?ms)^\s*while\b.*?\bsleep\s*\(", code):
                return True
    return False


SSH_CONTROL_RE = re.compile(
    r"\b(?:sbatch|scancel|scontrol|nohup|mkdir|rm|mv|cp|chmod|chown|rsync|scp|git|systemctl|kill|pkill|tar|unzip)\b"
)


def is_ssh_control_segment(words):
    """Return True if an ssh segment performs submission/cancellation/mutation rather than read-only polling."""
    if executable(words) != "ssh":
        return False
    remote_text = " ".join(words[1:])
    return bool(SSH_CONTROL_RE.search(remote_text))


def is_subagent(payload, transcript_path, conversation_id):
    root_id = payload.get("rootConversationId")
    if isinstance(root_id, str) and root_id and isinstance(conversation_id, str) and conversation_id:
        return root_id != conversation_id
    if not transcript_path:
        return False
    transcript = Path(transcript_path).expanduser().absolute()
    try:
        with transcript.open(encoding="utf-8") as stream:
            first_line = stream.readline()
        if first_line and json.loads(first_line).get("type") != "USER_INPUT":
            return True
    except FileNotFoundError:
        pass

    for parent in transcript.parents:
        database = parent / "conversation_summaries.db"
        if not database.is_file():
            continue
        # Agy versions may expose different subsets of the nesting metadata.
        import sqlite3

        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)
        try:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_summaries)")}
            predicates = {
                "non_top_level": "non_top_level = 1",
                "nesting_depth": "nesting_depth > 0",
                "parent_conversation_id": "parent_conversation_id <> ''",
            }
            checks = [predicate for name, predicate in predicates.items() if name in columns]
            if not checks:
                return False
            return connection.execute(
                "SELECT 1 FROM conversation_summaries WHERE conversation_id = ? AND ("
                + " OR ".join(checks) + ") LIMIT 1", (conversation_id,)
            ).fetchone() is not None
        finally:
            connection.close()
    return False


def record_ssh_call(path, conversation_id, window_seconds, max_calls):
    """Update a sliding window under a short, bounded inter-process lock.

    Returns True if the call is allowed and recorded, or False if the window
    is already at/above max_calls (denied retries do not extend the window).
    """
    import fcntl
    import tempfile

    path = Path(path).expanduser()
    lock_path = path.with_name(path.name + ".lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as lock:
        deadline = time.monotonic() + 0.050
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.001)

        try:
            with path.open(encoding="utf-8") as stream:
                state = json.load(stream)
            if not isinstance(state, dict):
                state = {}
        except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
            state = {}
        now = time.time()
        cutoff = now - window_seconds
        active = {}
        for cid, timestamps in state.items():
            if not isinstance(cid, str) or not isinstance(timestamps, list):
                continue
            recent = [
                float(stamp) for stamp in timestamps
                if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and cutoff < stamp <= now
            ]
            if recent:
                active[cid] = recent
        calls = active.setdefault(conversation_id, [])
        allowed = len(calls) < max_calls
        if allowed:
            calls.append(now)

        # Atomic replacement keeps readers from seeing partial JSON after a crash.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(active, stream, separators=(",", ":"))
                stream.close()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        return allowed


def evaluate(payload):
    tool = payload["toolCall"]
    name, args = tool["name"], tool["args"]
    if name == "read_file" and args.get("Path", "").lower().endswith(".pdf"):
        options = args.get("DocumentOptions", {})
        if options is None:
            options = {}
        layers = options.get("ContentLayers")
        start_page = options.get("StartPage")
        end_page = options.get("EndPage")
        single_page = isinstance(start_page, int) and isinstance(end_page, int) and start_page == end_page
        both_layers = isinstance(layers, list) and set(layers) == {"page_image", "page_text"}
        if "ContentLayers" not in options or (both_layers and not single_page):
            return {"decision": "allow", "overwrite": {
                **args, "DocumentOptions": {**options, "ContentLayers": ["page_text"]},
            }}
        return {}
    if name != "run_command":
        return {}

    command = args.get("CommandLine", args.get("command", args.get("cmd")))
    if not isinstance(command, str):
        return {}
    if "# guard:allow" in command or os.environ.get("AGY_CONTEXT_GUARD_BYPASS") == "1":
        return {}
    config = load_config()
    for rule in config.get("command_denies", []):
        if re.search(rule["pattern"], command) and not (
            rule.get("exclude_pattern") and re.search(rule["exclude_pattern"], command)
        ):
            return deny(rule["reason"])

    segments = list(shell_commands(command))
    uses_watcher = any(os.path.basename(word) == "watch_job.py" for words in segments for word in words)
    if not uses_watcher and is_polling_loop(segments):
        return deny("Use watch_job.py instead of a while/sleep polling loop.")

    ssh_guard = {**DEFAULT_SSH_GUARD, **config.get("ssh_guard", {})}
    # Managed scripts, rsync, scp, git, and mutating/control SSH (sbatch/scancel/nohup) are exempt.
    ssh_segments = [words for words in segments if executable(words) == "ssh"]
    if not ssh_guard["enabled"] or not ssh_segments or all(is_ssh_control_segment(words) for words in ssh_segments):
        return {}
    conversation_id = payload["conversationId"]
    if not isinstance(conversation_id, str) or not conversation_id:
        return {}
    if is_subagent(payload, payload.get("transcriptPath"), conversation_id):
        return {}
    max_calls = ssh_guard["max_calls"]
    window_seconds = ssh_guard["window_seconds"]
    if max_calls < 0 or window_seconds <= 0:
        raise ValueError("Invalid SSH guard window")
    if not record_ssh_call(ssh_guard["state_file"], conversation_id, window_seconds, max_calls):
        return deny(
            f"Main-Cmd bare SSH limit exceeded ({max_calls} calls per {window_seconds}s). "
            f"{ssh_guard['status_hint']} For one-off troubleshooting, append '# guard:allow' to the command."
        )
    return {}


def main():
    def timed_out(_signum, _frame):
        raise TimeoutError("Context guard evaluation deadline exceeded")

    try:
        # Bound local I/O and even pathological machine-local regexes. The
        # remaining process startup/shutdown time is outside this timer.
        signal.signal(signal.SIGALRM, timed_out)
        signal.setitimer(signal.ITIMER_REAL, 0.150)
        try:
            response = json.dumps(evaluate(json.load(sys.stdin)), allow_nan=False)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except Exception:
        response = "{}"
    print(response)


if __name__ == "__main__":
    main()
