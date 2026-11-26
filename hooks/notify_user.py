#!/usr/bin/env python3
"""
notify_user.py — Antigravity lifecycle hook notifier (macOS native + Feishu Webhook).

Hooks wired in ~/.gemini/config/hooks.json:
  - PreInvocation:              records per-turn start time for elapsed-time threshold.
  - PreToolUse (ask_question):  notifies immediately with the question text.
  - Stop (fullyIdle):           notifies on ERROR, elapsed >= min_turn_seconds, or question in reply.

Manual test:
  python3 ~/.gemini/config/hooks/notify_user.py --test
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

CONFIG_PATH = Path.home() / ".gemini" / "config" / "notify.json"
STATE_DIR = Path("/tmp/agy-notify-state")
DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "min_turn_seconds": 20,
    "notify_on_question": True,
    "macos": {"enabled": True, "sound": "Glass", "activate_bundle_id": "com.microsoft.VSCode"},
    "feishu": {"enabled": False, "webhook_url": "", "secret": ""},
}


def load_config() -> Dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in ("enabled", "min_turn_seconds", "notify_on_question"):
                    if k in raw:
                        cfg[k] = raw[k]
                for section in ("macos", "feishu"):
                    if isinstance(raw.get(section), dict):
                        cfg[section].update(raw[section])
        except Exception:
            pass
    # Optional env override for Feishu webhook
    env_hook = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
    if env_hook and not cfg["feishu"].get("webhook_url"):
        cfg["feishu"]["webhook_url"] = env_hook
        cfg["feishu"]["enabled"] = True
    return cfg


def state_file(conversation_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", conversation_id or "default")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR / f"{safe}.json"


def load_state(conversation_id: str) -> Dict[str, Any]:
    path = state_file(conversation_id)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(conversation_id: str, data: Dict[str, Any]) -> None:
    path = state_file(conversation_id)
    try:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def project_label(payload: Dict[str, Any]) -> str:
    cwd = payload.get("cwd") or ""
    if not cwd:
        wps = payload.get("workspacePaths") or []
        if isinstance(wps, list) and wps:
            cwd = str(wps[0])
    return Path(cwd).name if cwd else "Antigravity"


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


def send_feishu(webhook_url: str, secret: str, title: str, subtitle: str, body: str) -> None:
    card: Dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": "orange" if "等待" in title or "异常" in title else "blue",
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": (f"**{subtitle}**\n" if subtitle else "") + body,
                }
            ],
        },
    }
    if secret:
        ts = str(int(time.time()))
        string_to_sign = f"{ts}\n{secret}".encode("utf-8")
        digest = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
        card["timestamp"] = ts
        card["sign"] = base64.b64encode(digest).decode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(card, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8):
        pass


def deliver_now(title: str, subtitle: str, body: str) -> None:
    cfg = load_config()
    if not cfg.get("enabled", True):
        return
    mac = cfg.get("macos") or {}
    if mac.get("enabled", True):
        try:
            send_macos(
                title,
                subtitle,
                body,
                str(mac.get("sound") or ""),
                str(mac.get("activate_bundle_id") or "com.microsoft.VSCode"),
            )
        except Exception:
            pass
    fs = cfg.get("feishu") or {}
    if fs.get("enabled") and fs.get("webhook_url"):
        try:
            send_feishu(str(fs["webhook_url"]), str(fs.get("secret") or ""), title, subtitle, body)
        except Exception:
            pass


def spawn_delivery(title: str, subtitle: str, body: str) -> None:
    subprocess.Popen(
        [sys.executable, __file__, "--deliver", "--title", title, "--subtitle", subtitle, "--body", body],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def handle_hook() -> None:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    event = str(payload.get("hookEventName") or "")
    conv_id = str(payload.get("conversationId") or "default")
    cfg = load_config()

    if event == "PreInvocation":
        st = load_state(conv_id)
        user_input = str(payload.get("lastUserInput") or "")
        inv_num = payload.get("invocationNum")
        # Record start timestamp on first invocation of a turn or new user input
        if inv_num == 1 or not st.get("started_at") or st.get("last_user_input") != user_input:
            st["started_at"] = time.time()
            st["last_user_input"] = user_input
            st["notified_ask_at"] = 0
            save_state(conv_id, st)
        print("{}")
        return

    if event == "PreToolUse":
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "")
        if cfg.get("enabled", True) and tool_name == "ask_question":
            args = tool_call.get("args") or {}
            questions = args.get("questions") or []
            q_text = ""
            if isinstance(questions, list) and questions and isinstance(questions[0], dict):
                q_text = str(questions[0].get("question") or "")
            proj = project_label(payload)
            st = load_state(conv_id)
            st["notified_ask_at"] = time.time()
            save_state(conv_id, st)
            spawn_delivery(
                f"Agy 等待确认 · {proj}",
                "需要你做出选择",
                clean_preview(q_text or "Agy 提出了一个问题，等你回复。"),
            )
        print(json.dumps({"decision": "allow"}))
        return

    if event == "Stop":
        reason = str(payload.get("terminationReason") or "")
        fully_idle = bool(payload.get("fullyIdle", True))
        st = load_state(conv_id)
        now = time.time()
        started_at = float(st.get("started_at") or 0)
        elapsed = (now - started_at) if started_at > 0 else 0.0
        notified_ask_at = float(st.get("notified_ask_at") or 0)

        # Reset turn start for the next user turn
        if fully_idle:
            st["started_at"] = 0
            save_state(conv_id, st)

        if cfg.get("enabled", True) and fully_idle and reason != "USER_CANCELED":
            proj = project_label(payload)
            if reason == "ERROR":
                err = clean_preview(str(payload.get("error") or "执行发生错误，请检查终端。"))
                spawn_delivery(f"Agy 异常中断 · {proj}", "ERROR", err)
            elif (now - notified_ask_at) > 10:
                reply = extract_last_assistant_text(str(payload.get("transcriptPath") or ""))
                has_q = bool(cfg.get("notify_on_question", True)) and looks_like_question(reply)
                min_sec = float(cfg.get("min_turn_seconds", 20))
                if elapsed >= min_sec or has_q:
                    dur_label = f"耗时 {int(elapsed)}s" if elapsed >= 1 else ""
                    subtitle = "等待你确认" if has_q else (f"本轮完成 · {dur_label}" if dur_label else "本轮完成")
                    body = clean_preview(reply or "当前回合已完成，等待你的下一步指令。")
                    title = f"Agy 等待回复 · {proj}" if has_q else f"Agy 已完成 · {proj}"
                    spawn_delivery(title, subtitle, body)
        print("{}")
        return

    print("{}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity user notification hook.")
    parser.add_argument("--test", action="store_true", help="Send a live test notification now")
    parser.add_argument("--deliver", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--title", default="")
    parser.add_argument("--subtitle", default="")
    parser.add_argument("--body", default="")
    args = parser.parse_args()

    if args.test:
        deliver_now("Agy 通知已启用", "macOS 原生提醒测试", "当需要你确认或耗时超过 20 秒时，会在这里弹窗提醒。")
        print("OK: test notification sent.")
        return
    if args.deliver:
        deliver_now(args.title, args.subtitle, args.body)
        return
    handle_hook()


if __name__ == "__main__":
    main()
