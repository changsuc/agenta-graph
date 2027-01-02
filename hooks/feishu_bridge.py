#!/usr/bin/env python3
"""Receive Feishu app messages over WebSocket and resume local Agy Commanders."""

import argparse
from collections import OrderedDict
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import unquote, urlparse
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import feishu_client as feishu
import notify_user

AGY_HOME = feishu.AGY_HOME
STATUS_PATH = AGY_HOME / "feishu_bridge_status.json"
CHAT_TARGETS_PATH = AGY_HOME / "feishu_chat_targets.json"
HELP_TEXT = ("回复 Commander 卡片即可继续对话。\n/list 或 /status：列出活跃 Commander\n"
             "/use <id 或会话 ID 前缀>：设置当前聊天的默认目标\n/whoami：查看你的 open_id 和 chat_id\n/help：显示帮助")


def status_snapshot(domain="feishu", state="stopped"):
    return {"state": state, "pid": os.getpid(), "updated_at": time.time(), "domain": domain,
            "last_error": "", "messages_handled": 0}


def find_project(path):
    """Find the enclosing workflow root for a local workspace URI or path."""
    if not isinstance(path, str) or not path:
        return None
    if path.startswith("file:"):
        uri = urlparse(path)
        if uri.netloc not in ("", "localhost"):
            return None
        path = unquote(uri.path)
    if not Path(path).is_absolute():
        return None
    try:
        candidate = Path(path).resolve()
        for directory in (candidate, *candidate.parents):
            if (directory / ".agy-codex" / "workflow.json").is_file():
                return str(directory)
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def discover_projects(cfg):
    bindings = cfg.get("feishu", {}).get("bindings") or {}
    paths = [key[len("project:"):] for key in bindings if key.startswith("project:")]
    # The CLI's recent conversations store workspace_uris as JSON arrays of local file URIs.
    db = AGY_HOME / "conversation_summaries.db"
    if db.is_file():
        try:
            with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1) as connection:
                for (raw,) in connection.execute("SELECT DISTINCT workspace_uris FROM conversation_summaries"):
                    try:
                        uris = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if isinstance(uris, list):
                        paths.extend(uri for uri in uris if isinstance(uri, str))
        except sqlite3.Error:
            pass
    return sorted({root for path in paths if (root := find_project(path))})


def active_commanders(cfg):
    commanders = []
    for project in discover_projects(cfg):
        workflow = feishu.read_json(Path(project) / ".agy-codex" / "workflow.json")
        entries = workflow.get("commanders")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and entry.get("status") == "active" and entry.get("conversation_id"):
                commanders.append({"conversation_id": entry["conversation_id"], "project_root": project,
                                   "commander_id": entry.get("id", ""), "commander_title": entry.get("title", "")})
    return commanders


def pin_target(chat_id, target):
    with feishu.json_lock(CHAT_TARGETS_PATH):
        targets = feishu.read_json(CHAT_TARGETS_PATH)
        targets[chat_id] = target
        feishu.atomic_write_json(CHAT_TARGETS_PATH, targets)


def valid_target(target):
    return isinstance(target, dict) and bool(target.get("conversation_id") and target.get("project_root"))


def resolve_target(cfg, chat_id, parent_id="", root_id=""):
    for message_id in (parent_id, root_id):
        if message_id:
            route = feishu.lookup_message_route(message_id)
            if valid_target(route):
                return route
    pinned = feishu.read_json(CHAT_TARGETS_PATH).get(chat_id)
    if valid_target(pinned):
        return pinned
    bindings = cfg.get("feishu", {}).get("bindings") or {}
    matches = [key[len("conversation:"):] for key, binding in bindings.items()
               if key.startswith("conversation:") and isinstance(binding, dict)
               and binding.get("enabled") is not False and binding.get("chat_id") == chat_id]
    if len(matches) == 1:
        targets = [target for target in active_commanders(cfg) if target["conversation_id"] == matches[0]]
        if len(targets) == 1:
            return targets[0]
    return {}


def field(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def has_mention(message):
    if field(message, "mentions"):
        return True
    try:
        content = json.loads(field(message, "content", ""))
        raw = content.get("text", "") if isinstance(content, dict) else ""
        return bool(isinstance(raw, str) and re.search(r"@_user_\d+(?![0-9A-Za-z_])", raw))
    except (ValueError, TypeError):
        return False


def message_text(message):
    if field(message, "message_type") != "text":
        return ""
    try:
        content = json.loads(field(message, "content", ""))
        text = content.get("text", "") if isinstance(content, dict) else ""
        return re.sub(r"@_user_\d+(?![0-9A-Za-z_])", "", text).strip() if isinstance(text, str) else ""
    except (ValueError, TypeError):
        return ""


def parse_agy_output(stdout, stderr, returncode):
    """Handle both a JSON response and JSON preceded by CLI diagnostic lines."""
    stdout = stdout.strip()
    data = None
    for candidate in (stdout, *reversed(stdout.splitlines())):
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict) and any(key in parsed for key in ("response", "status", "error")):
            data = parsed
            break
    failed = returncode != 0
    if data is not None:
        status = str(data.get("status") or "SUCCESS").upper()
        failed = failed or status != "SUCCESS" or bool(data.get("error"))
        response = data.get("response") or data.get("error")
        if isinstance(response, str) and response.strip():
            return response.strip(), failed
    fallback = (stderr.strip() or stdout) if failed else (stdout or stderr.strip())
    return fallback or ("执行失败。" if failed else "当前回合已完成。"), failed


def try_inject_live_terminal(conversation_id, text, timeout_sec=3.0):
    live = feishu.lookup_live_session(conversation_id)
    agy_pid = live.get("agy_pid")
    ancestor_pids = live.get("ancestor_pids")
    if not ancestor_pids or not feishu.is_live_agy_pid(agy_pid):
        return {"injected": False, "live_elsewhere": False}

    req_id = uuid.uuid4().hex
    request_path = feishu.INBOX_DIR / f"{req_id}.json"
    ack_path = feishu.INBOX_DIR / f"{req_id}.ack.json"
    try:
        feishu.INBOX_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        feishu.INBOX_DIR.chmod(0o700)
        feishu.atomic_write_json(request_path, {"id": req_id, "conversation_id": conversation_id,
                                               "agy_pid": agy_pid, "ancestor_pids": ancestor_pids,
                                               "text": text, "created_at": time.time()})
    except OSError:
        return {"injected": False, "live_elsewhere": True}

    def consume_ack():
        ack = feishu.read_json(ack_path)
        ack_path.unlink(missing_ok=True)
        return {"injected": bool(ack.get("ok")), "terminal_name": ack.get("terminalName", ""),
                "error": ack.get("error", ""), "live_elsewhere": False}

    deadline = time.monotonic() + timeout_sec
    while True:
        if ack_path.is_file():
            return consume_ack()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
    try:
        request_path.unlink()
    except FileNotFoundError:
        # Another VS Code window already claimed the request (renamed to .claimed);
        # wait a short grace window for its ack to avoid double execution.
        grace_deadline = time.monotonic() + 1.5
        while True:
            if ack_path.is_file():
                return consume_ack()
            remaining = grace_deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
    except OSError:
        pass
    return {"injected": False, "live_elsewhere": True}


class FeishuBridge:
    def __init__(self, cfg):
        self.config = cfg
        self.fs = cfg["feishu"]
        self.domain = self.fs.get("domain", "feishu")
        self.status = status_snapshot(self.domain, "starting")
        self.status_lock = threading.Lock()
        self.event_lock = threading.Lock()
        self.event_ids = OrderedDict()
        self.message_ids = OrderedDict()
        self.busy_lock = threading.Lock()
        self.busy = set()

    def write_status(self, state=None, last_error=None, handled=False):
        with self.status_lock:
            if self.status["state"] == "stopped" and state is None:
                return
            if state is not None:
                self.status["state"] = state
            if last_error is not None:
                self.status["last_error"] = last_error
            if handled:
                self.status["messages_handled"] += 1
            self.status["updated_at"] = time.time()
            feishu.atomic_write_json(STATUS_PATH, self.status)

    def duplicate(self, event_id, message_id):
        with self.event_lock:
            seen = False
            for cache, key in ((self.event_ids, event_id), (self.message_ids, message_id)):
                if key:
                    seen = seen or key in cache
                    cache[key] = None
                    cache.move_to_end(key)
                    if len(cache) > 500:
                        cache.popitem(last=False)
            return seen

    def on_message(self, data):
        """SDK callback: deduplicate, then hand off all I/O to a worker thread."""
        event = field(data, "event")
        message = field(event, "message")
        sender = field(event, "sender")
        message_id = field(message, "message_id")
        if not message_id or field(sender, "sender_type") != "user":
            return
        event_id = field(field(data, "header"), "event_id")
        if self.duplicate(event_id, message_id):
            return
        threading.Thread(target=self.handle_message, args=(message, sender), daemon=True).start()

    def reply(self, message_id, content, msg_type="text", threaded=None):
        try:
            token = feishu.get_tenant_access_token(self.fs.get("app_id"), self.fs.get("app_secret"), self.domain)
            if threaded is None:
                threaded = feishu.normalize_delivery_mode(self.fs.get("delivery_mode")) == "thread"
            send = feishu.reply_app_message_threaded if threaded else feishu.reply_app_message
            result = send(token, message_id, content, msg_type, self.domain)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            result = {"ok": False, "error": str(exc)}
        if not result.get("ok"):
            self.write_status(last_error=str(result.get("error") or "Feishu reply failed"))
        return result

    def handle_message(self, message, sender):
        message_id = field(message, "message_id")
        chat_id = field(message, "chat_id", "")
        open_id = field(field(sender, "sender_id"), "open_id", "")
        text = message_text(message)
        if not text:
            return
        try:
            # Reload routing and authorization so changes take effect without a restart.
            cfg = feishu.load_config()
            if not cfg.get("enabled", True) or not cfg["feishu"].get("enabled") or cfg["feishu"].get("mode") != "app":
                return
            allowed = cfg["feishu"].get("allowed_open_ids") or []
            threaded = feishu.normalize_delivery_mode(cfg["feishu"].get("delivery_mode")) == "thread"
            command, _, argument = text.partition(" ")
            command = command.lower()
            if command == "/whoami":
                self.reply(message_id, f"你的 open_id：{open_id}\n当前 chat_id：{chat_id}", threaded=threaded)
            elif command == "/help":
                self.reply(message_id, HELP_TEXT, threaded=threaded)
            elif not allowed:
                self.reply(
                    message_id,
                    f"为保证本地会话安全，请先将你的 open_id（{open_id}）加入插件设置中的 Allowed Open IDs 白名单后再发送指令。",
                    threaded=threaded,
                )
            elif open_id not in allowed:
                if field(message, "chat_type", "") == "p2p":
                    self.reply(
                        message_id,
                        f"⚠️ 你的 open_id（{open_id}）不在允许回复的白名单中。\n请确认白名单里填的是 ou_...（个人 open_id），而不是 oc_...（会话 chat_id）。",
                        threaded=threaded,
                    )
                return
            elif command in ("/status", "/list"):
                targets = active_commanders(cfg)
                lines = [f"{t['commander_id']} · {t['commander_title']} · {Path(t['project_root']).name} · "
                         f"{t['conversation_id'][:8]}" for t in targets]
                self.reply(message_id, "\n".join(lines) if lines else "没有找到活跃的 Commander。", threaded=threaded)
            elif command == "/use":
                self.use_target(cfg, message_id, chat_id, argument.strip(), threaded=threaded)
            else:
                parent_id = field(message, "parent_id")
                root_id = field(message, "root_id")
                in_thread_route = any(
                    valid_target(feishu.lookup_message_route(mid))
                    for mid in (parent_id, root_id) if mid
                )
                if field(message, "chat_type", "") == "group" and not in_thread_route and not has_mention(message):
                    return
                target = resolve_target(cfg, chat_id, parent_id, root_id)
                if not target:
                    self.reply(message_id, "请直接回复某个 Commander 卡片，或使用 /list 后运行 /use <id> 选择目标。", threaded=threaded)
                else:
                    self.resume(message_id, chat_id, target, text, cfg)
            self.write_status(handled=True)
        except Exception as exc:
            self.write_status(last_error=f"Message handling failed: {exc}")

    def use_target(self, cfg, message_id, chat_id, argument, threaded=None):
        targets = active_commanders(cfg)
        exact = [t for t in targets if argument in (t["commander_id"], t["conversation_id"])]
        matches = exact or [t for t in targets if argument and
                            (t["commander_id"].startswith(argument) or t["conversation_id"].startswith(argument))]
        if len(matches) != 1:
            self.reply(message_id, "目标不唯一或不存在。请使用 /list 查看 Commander，并指定唯一的会话 ID 前缀。", threaded=threaded)
            return
        target = matches[0]
        pin_target(chat_id, target)
        self.reply(message_id, f"已选择 {target['commander_id']} · {target['commander_title']} · "
                   f"{Path(target['project_root']).name}", threaded=threaded)

    def resume(self, message_id, chat_id, target, text, cfg):
        conversation_id = target["conversation_id"]
        fs = cfg["feishu"]
        delivery_mode = feishu.normalize_delivery_mode(fs.get("delivery_mode"))
        threaded = delivery_mode == "thread"
        with self.busy_lock:
            busy = conversation_id in self.busy
            if not busy:
                self.busy.add(conversation_id)
        if busy:
            self.reply(message_id, "⏳ 该 Commander 正在处理上一条消息，请稍后再试", threaded=threaded)
            return
        try:
            project = target["project_root"]
            title = target.get("commander_title") or target.get("commander_id") or conversation_id[:8]
            route = {**target, "chat_id": chat_id}
            notify_user.update_state(conversation_id, feishu_force_reply_once=True, feishu_force_reply_at=time.time(),
                                     feishu_reply_message_id=message_id, feishu_reply_chat_id=chat_id,
                                     bridge_running_until=0)
            inject = try_inject_live_terminal(conversation_id, text)
            if inject["injected"]:
                ack = self.reply(message_id, f"⚡ 已实时输入本机 VS Code 终端（{inject['terminal_name'] or 'agy'}），执行中，完成后自动回传结果…",
                                 threaded=threaded)
                if ack.get("ok"):
                    feishu.record_message_route(ack["message_id"], route)
                return
            state_path = notify_user.state_file(conversation_id)
            with feishu.json_lock(state_path):
                cur_state = feishu.read_json(state_path)
                if cur_state.get("feishu_reply_message_id") == message_id:
                    cur_state.update(feishu_force_reply_once=False, feishu_reply_message_id="", feishu_reply_chat_id="")
                    feishu.atomic_write_json(state_path, cur_state)
            ack = self.reply(message_id, f"⏳ 已转发给 {Path(project).name} · {title}，处理中...", threaded=threaded)
            if ack.get("ok"):
                feishu.record_message_route(ack["message_id"], route)
            try:
                timeout = float(cfg["feishu"].get("bridge_timeout_seconds", 600))
            except (TypeError, ValueError):
                timeout = 600
            if not math.isfinite(timeout) or timeout <= 0:
                timeout = 600
            # The running marker covers Stop hooks during long CLI turns. The
            # timestamp covers hooks arriving immediately after the CLI returns.
            started = time.time()
            notify_user.update_state(conversation_id, bridge_reply_at=started, bridge_running_until=started + timeout + 15)
            try:
                executable = shutil.which("agy") or "/opt/homebrew/bin/agy"
                result = subprocess.run([executable, "--resume", conversation_id, "-p", text, "--output-format", "json"],
                                        cwd=project, capture_output=True, text=True, errors="replace", timeout=timeout,
                                        env={**os.environ, "AGY_FEISHU_BRIDGE_EXEC": "1"})
                response, failed = parse_agy_output(result.stdout, result.stderr, result.returncode)
            except subprocess.TimeoutExpired:
                response, failed = f"执行超时（{timeout:g}s），请稍后重试。", True
            except OSError as exc:
                response, failed = f"无法运行 agy：{exc}", True
            finally:
                notify_user.update_state(conversation_id, bridge_reply_at=time.time(), bridge_running_until=0)
            event_type = "error" if failed else "question" if notify_user.looks_like_question(response) else "turn_done"
            template = notify_user.EVENT_TEMPLATES[event_type]
            footer = feishu.commander_footer(target.get("commander_id"), conversation_id, threaded=delivery_mode != "stream")
            if inject.get("live_elsewhere"):
                footer += f"\n⚠️ 检测到该会话在其他终端打开，回电脑后请重新 agy -r {conversation_id[:8]} 同步"
            card_title = feishu.format_session_title(project, conversation_id, target.get("commander_title", ""))
            subtitle = "异常中断" if failed else ("等待你确认" if event_type == "question" else "本轮完成")
            if delivery_mode == "stream":
                chunk_limit = feishu._positive_int(fs.get("max_body_chars"), feishu.DEFAULT_MAX_BODY_CHARS, 400, 8000)
                chunks = feishu.split_body_chunks(response, chunk_limit, feishu.MAX_CARD_BODY_BYTES)
                target_id = message_id
                token = None
                for idx, chunk in enumerate(chunks, 1):
                    card = feishu._chunk_card(card_title, subtitle, chunk, idx, len(chunks), template, footer)
                    reply = self.reply(target_id, card, "interactive", threaded=False) if target_id else {}
                    if not reply.get("ok"):
                        try:
                            if token is None:
                                token = feishu.get_tenant_access_token(fs.get("app_id"), fs.get("app_secret"), self.domain)
                            reply = feishu.send_app_card(token, chat_id, card, self.domain)
                        except (OSError, RuntimeError, ValueError, KeyError) as exc:
                            reply = {"ok": False, "error": str(exc)}
                        if not reply.get("ok"):
                            self.write_status(last_error=str(reply.get("error") or "Feishu stream delivery failed"))
                            break
                    feishu.record_message_route(reply["message_id"], route)
                    if idx == 1:
                        target_id = reply["message_id"]
            else:
                try:
                    token = feishu.get_tenant_access_token(fs.get("app_id"), fs.get("app_secret"), self.domain)
                    reply = feishu.deliver_session_card(
                        cfg, token, chat_id, conversation_id, project, target.get("commander_id", ""),
                        target.get("commander_title", ""), card_title, subtitle, response, template,
                        event_type, footer, reply_to_message_id=message_id, force_feishu=True)
                except (OSError, RuntimeError, ValueError, KeyError) as exc:
                    reply = {"ok": False, "error": str(exc)}
                if not reply.get("ok"):
                    self.write_status(last_error=str(reply.get("error") or "Feishu session delivery failed"))
        finally:
            with self.busy_lock:
                self.busy.discard(conversation_id)


def run_bridge(cfg):
    bridge = FeishuBridge(cfg)
    bridge.write_status("starting")
    try:
        import lark_oapi as lark
    except ImportError:
        bridge.write_status("error", "lark-oapi not installed")
        print("lark-oapi not installed; install it with python3 -m pip install lark-oapi", file=sys.stderr)
        return 1
    try:
        fs = cfg["feishu"]
        if not cfg.get("enabled", True) or not fs.get("enabled") or fs.get("mode") != "app":
            raise ValueError("Feishu app mode is disabled")
        if not fs.get("app_id") or not fs.get("app_secret"):
            raise ValueError("Feishu app_id and app_secret are required")
        handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(bridge.on_message).build()

        class StatusClient(lark.ws.Client):
            # The SDK's start() blocks indefinitely. Its connection coroutine
            # completes only after a successful handshake (also on reconnect).
            async def _connect(self):
                try:
                    await super()._connect()
                except Exception as exc:
                    bridge.write_status("error", f"WebSocket connection failed: {type(exc).__name__}")
                    raise
                bridge.write_status("connected", "")

            async def _disconnect(self):
                try:
                    await super()._disconnect()
                finally:
                    bridge.write_status("starting")

        client = StatusClient(fs["app_id"], fs["app_secret"], event_handler=handler,
                              domain=feishu.api_base(bridge.domain), log_level=lark.LogLevel.WARNING)
        client.start()
    except (KeyboardInterrupt, SystemExit):
        bridge.write_status("stopped", "")
        return 0
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ValueError) else f"Feishu bridge failed: {type(exc).__name__}"
        bridge.write_status("error", detail)
        print(detail, file=sys.stderr)
        return 1
    bridge.write_status("stopped", "")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", action="store_true", help="Print the last bridge status")
    args = parser.parse_args()
    if args.status:
        print(json.dumps(feishu.read_json(STATUS_PATH) or status_snapshot(state="stopped"), ensure_ascii=False))
        return 0

    def stop_bridge(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_bridge)
    return run_bridge(feishu.load_config())


if __name__ == "__main__":
    sys.exit(main())
