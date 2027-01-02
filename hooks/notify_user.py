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
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

# The installed hook may be a symlink into the repository.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import feishu_client as feishu
from feishu_client import load_config

STATE_DIR = feishu.AGY_HOME / "feishu_notify_state"
EVENT_TEMPLATES = {"question": "orange", "error": "red", "turn_done": "blue",
                   "codex_worker": "blue", "test": "blue"}


def state_file(conversation_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", conversation_id or "default")
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE_DIR.chmod(0o700)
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
            f.seek(max(0, size - 262144))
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


_URL_RE = re.compile(r"(?:https?|file)://[A-Za-z0-9\-._~:/?#@!$&'*+,;=%]+")
_ACTION_PROMPT_RE = re.compile(
    r"(?:"
    r"直接(?:报|回复)编号|报编号即可|回复编号|"
    r"请(?:你|您)?(?:拍板|选择|确认|回复|告知|决定|指示)|"
    r"回复\s*[A-Za-z0-9/、，, ]{1,12}\s*(?:即可|继续|开始|执行|启动)|"
    r"选\s*[A-Za-z0-9]\s*(?:还是|或)\s*[A-Za-z0-9]|"
    r"等待(?:你|您)的?(?:确认|回复|选择|决定|指示|拍板)|"
    r"\bplease\s+(?:confirm|choose|select|reply|let\s+me\s+know)\b|"
    r"\breply\s+with\s+(?:a\s+)?(?:number|option|choice)\b"
    r")",
    re.IGNORECASE,
)


def looks_like_question(text: str) -> bool:
    if not text:
        return False
    # Inspect the last ~900 chars where closing questions and numbered choice menus live.
    tail = _URL_RE.sub("", text[-900:])
    if ("？" in tail) or ("?" in tail):
        return True
    return bool(_ACTION_PROMPT_RE.search(tail))


def is_subagent_session(payload: Dict[str, Any]) -> bool:
    """Return True when the session transcript belongs to an internal subagent."""
    if str(payload.get("lastUserInput") or "").strip():
        return False
    transcript_path = str(payload.get("transcriptPath") or "")
    if not transcript_path or not os.path.isfile(transcript_path):
        return False
    try:
        with open(transcript_path, "rb") as f:
            head = f.read(524288).decode("utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for line in head[:10]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            # Handle rare >512 KiB first JSON line truncated mid-record.
            if ('"source": "SYSTEM"' in line or '"source":"SYSTEM"' in line or '"SYSTEM_MESSAGE"' in line) and (
                "<SYSTEM_MESSAGE>" in line or "sender=" in line
            ):
                return True
            continue
        if not isinstance(obj, dict):
            continue
        src = str(obj.get("source") or "").upper()
        typ = str(obj.get("type") or "").upper()
        content = str(obj.get("content") or "")
        if (src == "SYSTEM" or typ == "SYSTEM_MESSAGE") and ("<SYSTEM_MESSAGE>" in content or "sender=" in content):
            return True
        return False
    return False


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
                   conversation_id="", chat_id="", reply_to_message_id="", force_feishu=False,
                   bump_anchor=False):
    fs = cfg.get("feishu") or {}
    if (not cfg.get("enabled", True) or not fs.get("enabled") or
            (not force_feishu and not feishu.should_notify_feishu_event(cfg, event_type))):
        return {"ok": False, "error": "Feishu notification is disabled for this event"}
    if force_feishu and feishu.resolve_feishu_route(cfg, project, conversation_id) is None:
        return {"ok": False, "error": "Feishu route is muted"}
    target = feishu.resolve_feishu_route(cfg, project, conversation_id, chat_id)
    if target is None:
        return {"ok": False, "error": "Feishu route is muted"}
    template = EVENT_TEMPLATES[event_type]
    body = body.strip()
    mode = fs.get("mode")
    if mode is None:
        mode = "webhook" if fs.get("webhook_url") and not fs.get("app_id") else "app"
    if mode == "webhook":
        return feishu.send_webhook_card(fs.get("webhook_url", ""), fs.get("secret", ""),
                                       title, subtitle, body, template)
    if mode != "app":
        return {"ok": False, "error": "Unsupported Feishu notification mode"}
    if not target and not reply_to_message_id:
        return {"ok": False, "error": "No Feishu target configured"}
    commander = feishu.resolve_commander_info(project, conversation_id)
    delivery_mode = feishu.normalize_delivery_mode(fs.get("delivery_mode"))
    footer = feishu.commander_footer(commander.get("id"), conversation_id,
                                     threaded=delivery_mode != "stream" and event_type != "test") if conversation_id else ""
    try:
        domain = fs.get("domain", "feishu")
        token = feishu.get_tenant_access_token(fs.get("app_id"), fs.get("app_secret"), domain)
        if conversation_id and event_type != "test":
            return feishu.deliver_session_card(cfg, token, target, conversation_id, project,
                                               commander.get("id", ""), commander.get("title", ""),
                                               title, subtitle, body, template, event_type, footer,
                                               reply_to_message_id, force_feishu, bump_anchor=bump_anchor)
        safe_body, _ = feishu.make_anchor_summary(body, feishu.DEFAULT_MAX_BODY_CHARS,
                                                  feishu.MAX_CARD_BODY_BYTES, has_thread_detail=False)
        card = feishu.build_card(title, subtitle, safe_body, template, footer)
        result = feishu.reply_app_message(token, reply_to_message_id, card, "interactive", domain) if reply_to_message_id and event_type != "test" else {}
        if not result.get("ok"):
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
                chat_id="", skip_feishu=False, reply_to_message_id="", force_feishu=False,
                bump_anchor=False):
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
    if force_feishu or not skip_feishu:
        deliver_feishu(cfg, title, subtitle, body, event_type, project, conversation_id, chat_id,
                       reply_to_message_id, force_feishu, bump_anchor=bump_anchor)


def spawn_delivery(title, subtitle, body, event_type="turn_done", project="", conversation_id="",
                   skip_feishu=False, chat_id="", reply_to_message_id="", force_feishu=False,
                   bump_anchor=False):
    cmd = [sys.executable, str(Path(__file__).resolve()), "--deliver", "--title=" + title,
           "--subtitle=" + subtitle, "--event-type", event_type,
           "--project", project, "--conversation-id", conversation_id]
    body_file = None
    if len(body) > 1000:
        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        STATE_DIR.chmod(0o700)
        fd, name = tempfile.mkstemp(prefix=".deliver_body_", suffix=".txt", dir=STATE_DIR)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(body)
        except Exception:
            if os.path.exists(name):
                os.unlink(name)
            raise
        body_file = name
        cmd.extend(["--body-file", body_file])
    else:
        cmd.append("--body=" + body)
    if skip_feishu:
        cmd.append("--skip-feishu")
    if chat_id:
        cmd.extend(["--chat-id", chat_id])
    if reply_to_message_id:
        cmd.extend(["--reply-to-message-id", reply_to_message_id])
    if force_feishu:
        cmd.append("--force-feishu")
    if bump_anchor:
        cmd.append("--bump-anchor")
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        if body_file and os.path.exists(body_file):
            os.unlink(body_file)
        raise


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
    bridge_exec = bool(os.environ.get("AGY_FEISHU_BRIDGE_EXEC"))
    subagent = is_subagent_session(payload)
    if (event in ("PreInvocation", "PreToolUse", "Stop")
            and conversation_id not in ("", "default")
            and not bridge_exec
            and not subagent):
        agy_pid, ancestors = feishu.discover_ancestor_pids()
        if agy_pid:
            try:
                feishu.record_live_session(conversation_id, agy_pid, ancestors, project_root(payload))
            except OSError:
                pass  # An unavailable registry must not interrupt the TUI.
    if event == "PreInvocation":
        user_input = str(payload.get("lastUserInput") or "")
        path = state_file(state_id)
        with feishu.json_lock(path):
            st = feishu.read_json(path)
            if payload.get("invocationNum") == 0 or not st.get("started_at") or st.get("last_user_input") != user_input:
                feishu.atomic_write_json(path, {
                    **st, "started_at": time.time(), "last_user_input": user_input, "notified_ask_at": 0,
                })
        print("{}")
        return

    if event == "PreToolUse":
        tool_call = payload.get("toolCall") or {}
        if (cfg.get("enabled", True)
                and tool_call.get("name") == "ask_question"
                and (not subagent or cfg.get("notify_subagents", False))):
            project = project_root(payload)
            update_state(state_id, notified_ask_at=time.time())
            spawn_delivery(f"Agy 等待确认 · {commander_label(project, conversation_id)}",
                           "需要你做出选择", question_body(tool_call.get("args") or {}),
                           "question", project, conversation_id)
        print(json.dumps({"decision": "allow"}))
        return

    if event == "Stop":
        if subagent and not cfg.get("notify_subagents", False):
            print("{}")
            return
        reason = str(payload.get("terminationReason") or "")
        fully_idle = bool(payload.get("fullyIdle", True))
        now = time.time()
        enabled = bool(cfg.get("enabled", True)) and reason != "USER_CANCELED"
        err_text = str(payload.get("error") or "执行发生错误，请检查终端。") if reason == "ERROR" else ""
        reply = "" if (not enabled or reason == "ERROR") else extract_last_assistant_text(str(payload.get("transcriptPath") or ""))
        sig = (hashlib.sha256(f"ERROR\0{err_text}".encode("utf-8")).hexdigest()[:16] if reason == "ERROR"
               else hashlib.sha256(f"REPLY\0{reply}".encode("utf-8")).hexdigest()[:16] if reply else "")
        has_q = (bool(cfg.get("notify_on_question", True)) and looks_like_question(reply)) if (enabled and reason != "ERROR") else False
        min_turn = float(cfg.get("min_turn_seconds", 20))
        delivery = None

        # Stop fires when the agent hands control back to the user, even while
        # background watchers (e.g. watch_job.py) keep fullyIdle=False. Perform
        # state consumption and duplicate checks atomically under json_lock.
        path = state_file(state_id)
        with feishu.json_lock(path):
            st = feishu.read_json(path)
            changes = {"started_at": 0}
            if reason == "USER_CANCELED":
                changes.update(had_background_task=False, last_bg_sig="")
            elif not fully_idle:
                changes["had_background_task"] = True
                if sig:
                    changes["last_bg_sig"] = sig
            else:
                changes.update(had_background_task=False, last_bg_sig="")
            had_bg = bool(st.get("had_background_task"))
            last_bg_sig = str(st.get("last_bg_sig") or "")
            force_reply = False
            reply_options = {}
            if not bridge_exec:
                has_force = bool(st.get("feishu_force_reply_once")) and (now - float(st.get("feishu_force_reply_at") or 0) < 1800)
                if has_force:
                    changes.update(feishu_force_reply_once=False, feishu_reply_message_id="", feishu_reply_chat_id="")
                    if reason != "USER_CANCELED":
                        force_reply = True
                        reply_options = {"chat_id": str(st.get("feishu_reply_chat_id") or ""),
                                         "reply_to_message_id": str(st.get("feishu_reply_message_id") or ""),
                                         "force_feishu": True}
            started_at = float(st.get("started_at") or 0)
            elapsed = now - started_at if started_at > 0 else 0.0
            notified_ask_at = float(st.get("notified_ask_at") or 0)
            if enabled:
                skip_feishu = not force_reply and bridge_handled_turn(st, now)
                bg_note = "" if fully_idle else "后台任务运行中"
                duplicate = not force_reply and bool(sig) and started_at == 0 and st.get("last_stop_sig") == sig
                stale_bg = started_at == 0 and bool(sig) and last_bg_sig == sig
                bg_completed = had_bg and fully_idle and bool(reply) and not duplicate and not stale_bg
                if reason == "ERROR":
                    if not duplicate:
                        changes.update(last_stop_sig=sig, last_stop_at=now)
                        delivery = ("error", " · ".join(filter(None, ("ERROR", bg_note))), err_text, skip_feishu, reply_options)
                else:
                    ask_suppressed = has_q and now - notified_ask_at <= 10
                    if ask_suppressed and sig:
                        changes.update(last_stop_sig=sig, last_stop_at=now)
                    should_send = not duplicate and (
                        force_reply
                        or (has_q and not ask_suppressed)
                        or (not has_q and (elapsed >= min_turn or bg_completed))
                    )
                    if should_send:
                        if sig:
                            changes.update(last_stop_sig=sig, last_stop_at=now)
                        if bg_completed:
                            reply_options = {**reply_options, "bump_anchor": True}
                        duration = f"耗时 {int(elapsed)}s" if elapsed >= 1 else ""
                        if has_q:
                            subtitle = " · ".join(filter(None, ("等待你确认", bg_note)))
                        elif bg_completed:
                            subtitle = " · ".join(filter(None, ("后台任务完成", duration)))
                        else:
                            subtitle = " · ".join(filter(None, ("本轮完成", duration, bg_note)))
                        delivery = ("question" if has_q else "turn_done", subtitle,
                                    reply or "当前回合已完成，等待你的下一步指令。", skip_feishu, reply_options)
            feishu.atomic_write_json(path, {**st, **changes})

        if delivery is not None:
            event_type, subtitle, body_text, skip_feishu, reply_options = delivery
            project = project_root(payload)
            label = commander_label(project, conversation_id)
            title = (f"Agy 异常中断 · {label}" if event_type == "error"
                     else f"Agy 等待回复 · {label}" if event_type == "question"
                     else f"Agy 已完成 · {label}")
            spawn_delivery(title, subtitle, body_text, event_type, project, conversation_id, skip_feishu, **reply_options)
    print("{}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity user notification hook.")
    parser.add_argument("--test", action="store_true", help="Send a live test notification now")
    parser.add_argument("--test-feishu", action="store_true", help="Send a synchronous Feishu test card")
    parser.add_argument("--deliver", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--skip-feishu", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--reply-to-message-id", default="")
    parser.add_argument("--force-feishu", action="store_true")
    parser.add_argument("--bump-anchor", action="store_true")
    parser.add_argument("--title", default="")
    parser.add_argument("--subtitle", default="")
    parser.add_argument("--body", default="")
    parser.add_argument("--body-file", default="")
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
        body = args.body
        if args.body_file:
            body_path = Path(args.body_file)
            try:
                body = body_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                body = args.body
            finally:
                try:
                    if (not body_path.is_symlink() and body_path.name.startswith(".deliver_body_")
                            and body_path.parent.resolve() == STATE_DIR.resolve()):
                        os.unlink(body_path)
                except OSError:
                    pass
        deliver_now(args.title, args.subtitle, body, args.event_type, args.project,
                    args.conversation_id, args.chat_id, args.skip_feishu, args.reply_to_message_id,
                    args.force_feishu, bump_anchor=args.bump_anchor)
    else:
        handle_hook()
    return 0


if __name__ == "__main__":
    sys.exit(main())
