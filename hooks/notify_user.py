#!/usr/bin/env python3
"""
notify_user.py — Antigravity lifecycle hook notifier (macOS native + Feishu app/webhook).

Hooks wired in ~/.gemini/config/hooks.json:
  - PreInvocation:              records per-turn start time for elapsed-time threshold.
  - PreToolUse (ask_question):  notifies immediately with the question text.
  - Stop (fullyIdle):           notifies on ERROR, elapsed >= min_turn_seconds, or question in reply.

Manual test:
  python3 ~/.gemini/config/hooks/notify_user.py --test
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

# The installed hook may be a symlink into the repository.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import feishu_client as feishu
from feishu_client import load_config

STATE_DIR = Path("/tmp/agy-notify-state")
EVENT_TEMPLATES = {"question": "orange", "error": "red", "turn_done": "blue",
                   "codex_worker": "blue", "test": "blue"}


def state_file(conversation_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", conversation_id or "default")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR / f"{safe}.json"


def load_state(conversation_id: str) -> Dict[str, Any]:
    return feishu.read_json(state_file(conversation_id))


def update_state(conversation_id: str, **changes) -> None:
    path = state_file(conversation_id)
    with feishu.json_lock(path):
        state = feishu.read_json(path)
        state.update(changes)
        feishu.atomic_write_json(path, state)


def project_root(payload: Dict[str, Any]) -> str:
    paths = [payload.get("cwd")]
    if isinstance(payload.get("workspacePaths"), list):
        paths.extend(payload["workspacePaths"])
    candidates = [Path(p).expanduser().resolve() for p in paths if isinstance(p, str) and p]
    for candidate in candidates:
        for directory in (candidate, *candidate.parents):
            if (directory / ".agy-codex" / "workflow.json").is_file():
                return str(directory)
    return str(candidates[0]) if candidates else ""


def commander_label(project, conversation_id):
    commander = feishu.resolve_commander_info(project, conversation_id)
    project_name = Path(project).name if project else "Antigravity"
    identity = " · ".join(str(commander[key]) for key in ("id", "title") if commander.get(key))
    return " · ".join(filter(None, (project_name, identity)))


def extract_last_assistant_text(transcript_path: str) -> str:
    if not transcript_path or not os.path.isfile(transcript_path):
        return ""
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 32768))
            tail = f.read().decode("utf-8", errors="replace").splitlines()
    except Exception:
        return ""

    for line in reversed(tail):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        # Handle common Antigravity transcript shapes
        for key in ("response", "text", "message", "content", "assistantMessage"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                role = str(obj.get("role") or obj.get("type") or "").lower()
                if not role or "assistant" in role or "model" in role or "planner" in role:
                    return val.strip()
        # Nested plannerResponse / response
        for container_key in ("plannerResponse", "payload", "data"):
            sub = obj.get(container_key)
            if isinstance(sub, dict):
                for key in ("response", "modifiedResponse", "text", "message"):
                    val = sub.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    return ""


def clean_preview(text: str, limit: int = 120) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def looks_like_question(text: str) -> bool:
    if not text:
        return False
    # Inspect the last ~400 chars where closing questions live
    tail = text[-400:]
    return ("？" in tail) or ("?" in tail)


def find_terminal_notifier() -> Optional[str]:
    for cand in (
        shutil.which("terminal-notifier"),
        "/opt/homebrew/bin/terminal-notifier",
        "/usr/local/bin/terminal-notifier",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def send_macos(title: str, subtitle: str, body: str, sound: str, activate_bundle_id: str = "com.microsoft.VSCode") -> None:
    tn = find_terminal_notifier()
    if tn:
        cmd = [tn, "-title", title, "-message", body or title]
        if subtitle:
            cmd += ["-subtitle", subtitle]
        if sound:
            cmd += ["-sound", sound]
        if activate_bundle_id:
            cmd += ["-activate", activate_bundle_id]
        subprocess.run(cmd, capture_output=True, timeout=5)
        return

    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")

    script = f'display notification "{esc(body)}" with title "{esc(title)}"'
    if subtitle:
        script += f' subtitle "{esc(subtitle)}"'
    if sound:
        script += f' sound name "{esc(sound)}"'
    subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)


def deliver_feishu(cfg, title, subtitle, body, event_type="turn_done", project="",
                   conversation_id="", chat_id=""):
    if not feishu.should_notify_feishu_event(cfg, event_type):
        return {"ok": False, "error": "Feishu notification is disabled for this event"}
    fs = cfg["feishu"]
    target = feishu.resolve_feishu_route(cfg, project, conversation_id, chat_id)
    if target is None:
        return {"ok": False, "error": "Feishu route is muted"}
    template = EVENT_TEMPLATES[event_type]
    mode = fs.get("mode")
    if mode is None:
        mode = "webhook" if fs.get("webhook_url") and not fs.get("app_id") else "app"
    if mode == "webhook":
        return feishu.send_webhook_card(fs.get("webhook_url", ""), fs.get("secret", ""),
                                       title, subtitle, body, template)
    if mode != "app":
        return {"ok": False, "error": "Unsupported Feishu notification mode"}
    if not target:
        return {"ok": False, "error": "No Feishu target configured"}
    commander = feishu.resolve_commander_info(project, conversation_id)
    footer = feishu.commander_footer(commander.get("id"), conversation_id) if conversation_id else ""
    card = feishu.build_card(title, subtitle, body, template, footer)
    try:
        domain = fs.get("domain", "feishu")
        token = feishu.get_tenant_access_token(fs.get("app_id"), fs.get("app_secret"), domain)
        result = feishu.send_app_card(token, target, card, domain)
        if result.get("ok") and conversation_id:
            feishu.record_message_route(result["message_id"], {
                "conversation_id": conversation_id, "project_root": project,
                "commander_id": commander.get("id", ""), "commander_title": commander.get("title", ""),
                "chat_id": target,
            })
        return result
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}


def deliver_now(title, subtitle, body, event_type="turn_done", project="", conversation_id="",
                chat_id="", skip_feishu=False):
    cfg = load_config()
    if not cfg.get("enabled", True):
        return
    mac = cfg.get("macos") or {}
    if mac.get("enabled", True):
        try:
            send_macos(title, subtitle, clean_preview(body), str(mac.get("sound") or ""),
                       str(mac.get("activate_bundle_id") or "com.microsoft.VSCode"))
        except Exception:
            pass
    if not skip_feishu:
        deliver_feishu(cfg, title, subtitle, body, event_type, project, conversation_id, chat_id)


def spawn_delivery(title, subtitle, body, event_type="turn_done", project="", conversation_id="",
                   skip_feishu=False):
    cmd = [sys.executable, str(Path(__file__).resolve()), "--deliver", "--title=" + title,
           "--subtitle=" + subtitle, "--body=" + body, "--event-type", event_type,
           "--project", project, "--conversation-id", conversation_id]
    if skip_feishu:
        cmd.append("--skip-feishu")
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def question_body(args):
    questions = args.get("questions") or []
    question = questions[0] if isinstance(questions, list) and questions and isinstance(questions[0], dict) else args
    lines = [str(question.get("question") or "Agy 提出了一个问题，等你回复。")]
    options = question.get("options") or args.get("options") or []
    if isinstance(options, list):
        for option in options[:3]:
            label = (option.get("label") or option.get("text") or option.get("title")
                     if isinstance(option, dict) else option)
            if label:
                lines.append(f"- {label}")
    return "\n".join(lines)


def bridge_handled_turn(state, now):
    reply_at = float(state.get("bridge_reply_at") or 0)
    running_until = float(state.get("bridge_running_until") or 0)
    return 0 <= now - reply_at <= 15 or now < running_until


def handle_hook() -> None:
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    event = str(payload.get("hookEventName") or "")
    conversation_id = str(payload.get("conversationId") or "")
    state_id = conversation_id or "default"
    cfg = load_config()
    if event == "PreInvocation":
        st = load_state(state_id)
        user_input = str(payload.get("lastUserInput") or "")
        if payload.get("invocationNum") == 1 or not st.get("started_at") or st.get("last_user_input") != user_input:
            update_state(state_id, started_at=time.time(), last_user_input=user_input, notified_ask_at=0)
        print("{}")
        return

    if event == "PreToolUse":
        tool_call = payload.get("toolCall") or {}
        if cfg.get("enabled", True) and tool_call.get("name") == "ask_question":
            project = project_root(payload)
            update_state(state_id, notified_ask_at=time.time())
            spawn_delivery(f"Agy 等待确认 · {commander_label(project, conversation_id)}",
                           "需要你做出选择", question_body(tool_call.get("args") or {}),
                           "question", project, conversation_id)
        print(json.dumps({"decision": "allow"}))
        return

    if event == "Stop":
        reason = str(payload.get("terminationReason") or "")
        fully_idle = bool(payload.get("fullyIdle", True))
        st = load_state(state_id)
        now = time.time()
        started_at = float(st.get("started_at") or 0)
        elapsed = now - started_at if started_at > 0 else 0.0
        notified_ask_at = float(st.get("notified_ask_at") or 0)
        if fully_idle:
            update_state(state_id, started_at=0)

        if cfg.get("enabled", True) and fully_idle and reason != "USER_CANCELED":
            project = project_root(payload)
            label = commander_label(project, conversation_id)
            skip_feishu = bridge_handled_turn(st, now)
            if reason == "ERROR":
                spawn_delivery(f"Agy 异常中断 · {label}", "ERROR",
                               str(payload.get("error") or "执行发生错误，请检查终端。"),
                               "error", project, conversation_id, skip_feishu)
            else:
                reply = extract_last_assistant_text(str(payload.get("transcriptPath") or ""))
                has_q = bool(cfg.get("notify_on_question", True)) and looks_like_question(reply)
                # Avoid a duplicate question immediately after ask_question,
                # while still reporting a completed turn if the reply is final.
                if (has_q and now - notified_ask_at > 10) or (not has_q and elapsed >= float(cfg.get("min_turn_seconds", 20))):
                    duration = f"耗时 {int(elapsed)}s" if elapsed >= 1 else ""
                    subtitle = "等待你确认" if has_q else " · ".join(filter(None, ("本轮完成", duration)))
                    title = f"Agy 等待回复 · {label}" if has_q else f"Agy 已完成 · {label}"
                    spawn_delivery(title, subtitle, reply or "当前回合已完成，等待你的下一步指令。",
                                   "question" if has_q else "turn_done", project, conversation_id, skip_feishu)
    print("{}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity user notification hook.")
    parser.add_argument("--test", action="store_true", help="Send a live test notification now")
    parser.add_argument("--test-feishu", action="store_true", help="Send a synchronous Feishu test card")
    parser.add_argument("--deliver", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--skip-feishu", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--title", default="")
    parser.add_argument("--subtitle", default="")
    parser.add_argument("--body", default="")
    parser.add_argument("--event-type", choices=EVENT_TEMPLATES, default="turn_done")
    parser.add_argument("--project", default="")
    parser.add_argument("--conversation-id", default="")
    parser.add_argument("--chat-id", default="")
    args = parser.parse_args()

    if args.test_feishu:
        label = commander_label(args.project, args.conversation_id)
        result = deliver_feishu(load_config(), f"Agy 通知测试 · {label}", "Feishu",
                                "通知连接测试成功。", "test", args.project, args.conversation_id, args.chat_id)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1
    if args.test:
        deliver_now("Agy 通知已启用", "macOS 原生提醒测试", "当需要你确认或耗时超过 20 秒时，会在这里弹窗提醒。", "test")
        print("OK: test notification sent.")
        return 0
    if args.deliver:
        deliver_now(args.title, args.subtitle, args.body, args.event_type, args.project,
                    args.conversation_id, args.chat_id, args.skip_feishu)
    else:
        handle_hook()
    return 0


if __name__ == "__main__":
    sys.exit(main())
