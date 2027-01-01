"""Offline tests for the Feishu notification and long-connection bridge."""

import asyncio
import copy
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "hooks"))
import feishu_client as client
import notify_user as notify
import feishu_bridge as bridge


class FeishuTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.cfg = copy.deepcopy(client.DEFAULT_CONFIG)
        self.cfg["feishu"].update(enabled=True, app_id="example-app", app_secret="example-secret",
                                  default_chat_id="example-chat")
        self.cfg["macos"]["enabled"] = False
        self.cfg["feishu"]["bindings"][f"project:{self.project}"] = {"enabled": True, "chat_id": ""}
        self.conv = "example-conversation"
        self.commander = {"id": "cmd-3", "title": "Research", "role": "main", "status": "active"}
        self.target = {"conversation_id": self.conv, "project_root": str(self.project),
                       "commander_id": "cmd-3", "commander_title": "Research"}
        self.workflow = self.project / ".agy-codex" / "workflow.json"
        self.workflow.parent.mkdir()
        self.write_workflow([dict(self.commander, conversation_id=self.conv)])
        for module, attr, value in (
            (client, "CONFIG_PATH", self.root / "notify.json"),
            (client, "TOKEN_CACHE_PATH", self.root / "token.json"),
            (client, "MESSAGE_MAP_PATH", self.root / "messages.json"),
            (client, "LIVE_SESSIONS_PATH", self.root / "live.json"),
            (client, "INBOX_DIR", self.root / "inbox"),
            (notify, "STATE_DIR", self.root / "state"),
            (bridge, "AGY_HOME", self.root / "agy"),
            (bridge, "STATUS_PATH", self.root / "status.json"),
            (bridge, "CHAT_TARGETS_PATH", self.root / "targets.json"),
        ):
            self.start_patch(patch.object(module, attr, value))
        self.start_patch(patch.dict(os.environ, {"FEISHU_WEBHOOK_URL": "", "AGY_FEISHU_BRIDGE_EXEC": ""}))
        self.network = self.start_patch(patch.object(client.request, "urlopen", side_effect=AssertionError("Network forbidden")))
        self.save_config()

    def start_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def save_config(self):
        client.atomic_write_json(client.CONFIG_PATH, self.cfg)

    def write_workflow(self, entries):
        client.atomic_write_json(self.workflow, {"commanders": entries})

    def assert_private(self, path):
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_config_defaults_merge_and_legacy_mode(self):
        self.assertEqual(client.load_config(), self.cfg)
        self.assertEqual(json.loads((REPO / "hooks" / "notify.example.json").read_text()), client.DEFAULT_CONFIG)
        client.atomic_write_json(client.CONFIG_PATH, {"feishu": {"enabled": True, "webhook_url": "https://example.invalid",
                                                                "notify_events": {"question": False}}})
        fs = client.load_config()["feishu"]
        self.assertEqual(fs["mode"], "webhook")
        self.assertEqual(fs["notify_events"], {"question": False, "error": True, "turn_done": True, "codex_worker": False})
        client.CONFIG_PATH.write_text("invalid", encoding="utf-8")
        self.assertEqual(client.load_config(), client.DEFAULT_CONFIG)
        with patch.dict(os.environ, {"FEISHU_WEBHOOK_URL": "https://example.invalid"}):
            self.assertEqual(client.load_config()["feishu"]["mode"], "webhook")
            self.assertTrue(client.load_config()["feishu"]["enabled"])
        client.atomic_write_json(client.CONFIG_PATH, {"feishu": {"webhook_url": "https://example.invalid", "app_id": "example-app"}})
        self.assertEqual(client.load_config()["feishu"]["mode"], "app")

    def test_routing_priority_and_muting(self):
        fs = self.cfg["feishu"]
        bindings = fs["bindings"]
        project_key = f"project:{self.project}"
        conversation_key = f"conversation:{self.conv}"
        route = lambda override="": client.resolve_feishu_route(self.cfg, str(self.project), self.conv, override)
        self.assertEqual(route(), "example-chat")
        bindings[project_key]["chat_id"] = "project-chat"
        self.assertEqual(route(), "project-chat")
        bindings[conversation_key] = {"enabled": True, "chat_id": "conversation-chat"}
        self.assertEqual(route(), "conversation-chat")
        bindings[project_key]["enabled"] = False
        self.assertEqual(route(), "conversation-chat")
        bindings[conversation_key]["chat_id"] = ""
        self.assertIsNone(route())
        bindings[conversation_key].update(enabled=False, chat_id="conversation-chat")
        self.assertIsNone(route())
        self.assertEqual(route("explicit-chat"), "explicit-chat")
        bindings[conversation_key]["enabled"] = True
        bindings[conversation_key]["chat_id"] = ""
        bindings[project_key]["enabled"] = True
        self.assertEqual(route(), "project-chat")

    def test_event_flags_and_commander_info(self):
        for event in ("question", "error", "turn_done", "test"):
            self.assertTrue(client.should_notify_feishu_event(self.cfg, event))
        self.assertFalse(client.should_notify_feishu_event(self.cfg, "codex_worker"))
        self.cfg["feishu"]["notify_events"]["error"] = False
        self.assertFalse(client.should_notify_feishu_event(self.cfg, "error"))
        self.cfg["enabled"] = False
        self.assertFalse(client.should_notify_feishu_event(self.cfg, "test"))
        self.assertEqual(client.resolve_commander_info(self.project, self.conv), self.commander)
        self.assertEqual(client.resolve_commander_info(self.project, "unknown"), {})
        self.workflow.write_text("invalid", encoding="utf-8")
        self.assertEqual(client.resolve_commander_info(self.project, self.conv), {})

    def test_token_cache_key_expiration_and_permissions(self):
        with patch.object(client, "_post_json", return_value={"code": 0, "tenant_access_token": "fake-token", "expire": 7200}) as post:
            self.assertEqual(client.get_tenant_access_token("example-app", "example-secret"), "fake-token")
            self.assertEqual(client.get_tenant_access_token("example-app", "example-secret"), "fake-token")
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args.args[0], "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal")
            self.assert_private(client.TOKEN_CACHE_PATH)
            client.get_tenant_access_token("example-app", "example-secret", "lark")
            self.assertEqual(post.call_count, 2)
            cache = client.read_json(client.TOKEN_CACHE_PATH)
            self.assertEqual(set(cache), {"feishu:example-app", "lark:example-app"})
            cache["feishu:example-app"]["expires_at"] = time.time() + 299
            client.atomic_write_json(client.TOKEN_CACHE_PATH, cache)
            client.get_tenant_access_token("example-app", "example-secret")
            self.assertEqual(post.call_count, 3)
        with self.assertRaises(ValueError):
            client.get_tenant_access_token("", "")
        with patch.object(client, "_post_json", return_value={"code": 123, "msg": "invalid app"}):
            with self.assertRaisesRegex(RuntimeError, "invalid app"):
                client.get_tenant_access_token("other", "example-secret")

    def test_post_json_http_shape_and_error(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"code":0}'
        self.network.side_effect = None
        self.network.return_value = response
        self.assertEqual(client._post_json("https://example.invalid", {"text": "hello"}, "fake-token"), {"code": 0})
        req = self.network.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer fake-token")
        self.assertEqual(json.loads(req.data), {"text": "hello"})
        response.read.return_value = b'invalid'
        with self.assertRaises(RuntimeError):
            client._post_json("https://example.invalid", {})

    def test_send_card_receive_id_types_and_reply(self):
        card = client.build_card("Title", "Subtitle", "Body", "red", "Footer")
        self.assertEqual(card["header"]["template"], "red")
        self.assertIn("Footer", json.dumps(card))
        success = {"code": 0, "data": {"message_id": "example-message"}}
        with patch.object(client, "_post_json", return_value=success) as post:
            for target, id_type, receive_id in (("example-chat", "chat_id", "example-chat"),
                                                 ("ou_example", "open_id", "ou_example"),
                                                 ("user:example", "user_id", "example")):
                with self.subTest(target=target):
                    self.assertEqual(client.send_app_card("fake-token", target, card, "lark"),
                                     {"ok": True, "message_id": "example-message"})
                    url, payload, token = post.call_args.args
                    self.assertEqual(url, f"https://open.larksuite.com/open-apis/im/v1/messages?receive_id_type={id_type}")
                    self.assertEqual(payload["receive_id"], receive_id)
                    self.assertEqual(payload["msg_type"], "interactive")
                    self.assertEqual(json.loads(payload["content"]), card)
                    self.assertEqual(token, "fake-token")
            client.reply_app_message("fake-token", "example-message", "Hello")
            url, payload, _ = post.call_args.args
            self.assertTrue(url.endswith("/example-message/reply"))
            self.assertEqual(json.loads(payload["content"]), {"text": "Hello"})
            client.reply_app_message("fake-token", "example-message", card, "interactive")
            self.assertEqual(json.loads(post.call_args.args[1]["content"]), card)
            post.return_value = {"code": 42, "msg": "denied"}
            self.assertIn("denied", client.send_app_card("fake-token", "example-chat", card)["error"])
            self.assertFalse(client.reply_app_message("fake-token", "example-message", "Hello")["ok"])
        self.assertFalse(client.send_app_card("fake-token", "user:", card)["ok"])

    def test_webhook_signed_payload_and_error(self):
        with patch.object(client, "_post_json", return_value={"StatusCode": 0}) as post:
            self.assertTrue(client.send_webhook_card("https://example.invalid", "example-secret", "Title", "Sub", "Body", "orange")["ok"])
            payload = post.call_args.args[1]
            self.assertIn("timestamp", payload)
            self.assertIn("sign", payload)
            self.assertEqual(payload["card"]["header"]["template"], "orange")
            post.return_value = {"code": 1, "msg": "bad signature"}
            self.assertFalse(client.send_webhook_card("https://example.invalid", "", "T", "S", "B")["ok"])
            self.assertNotIn("sign", post.call_args.args[1])

    def test_message_map_lru_and_private_permissions(self):
        client.atomic_write_json(client.MESSAGE_MAP_PATH, {str(i): {"conversation_id": str(i)} for i in range(500)})
        client.record_message_route("0", self.target)
        client.record_message_route("new", self.target)
        self.assertEqual(len(client.read_json(client.MESSAGE_MAP_PATH)), 500)
        self.assertEqual(client.lookup_message_route("0"), self.target)
        self.assertEqual(client.lookup_message_route("1"), {})
        self.assertEqual(client.lookup_message_route("new"), self.target)
        self.assert_private(client.MESSAGE_MAP_PATH)
        workers = [threading.Thread(target=client.record_message_route, args=(f"thread-{i}", self.target)) for i in range(10)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        for i in range(10):
            self.assertEqual(client.lookup_message_route(f"thread-{i}"), self.target)

    def test_discover_ancestor_pids_nearest_agy_and_failures(self):
        rows = {100: " 90 python3\n", 90: " 80 /opt/bin/agy\n", 80: " 70 agy\n",
                70: " 1 /bin/zsh\n", 1: " 0 launchd\n"}
        with patch.object(client.os, "getpid", return_value=100), \
             patch.object(client.subprocess, "run", side_effect=lambda args, **kwargs:
                          SimpleNamespace(stdout=rows[int(args[-1])])) as run:
            self.assertEqual(client.discover_ancestor_pids(), (90, [90, 80, 70, 1]))
            self.assertEqual(run.call_args_list[0].args[0], ["ps", "-o", "ppid=,comm=", "-p", "100"])
            self.assertEqual(client.discover_ancestor_pids(max_hops=1), (90, [90]))
            run.side_effect = OSError("ps unavailable")
            self.assertEqual(client.discover_ancestor_pids(), (None, []))
            run.side_effect = None
            run.return_value = SimpleNamespace(stdout="malformed")
            self.assertEqual(client.discover_ancestor_pids(), (None, []))

    def test_is_live_agy_pid_requires_matching_command(self):
        with patch.object(client.os, "kill") as kill, \
             patch.object(client.subprocess, "run", return_value=SimpleNamespace(stdout="/opt/bin/agy\n")) as run:
            self.assertTrue(client.is_live_agy_pid(123))
            kill.assert_called_once_with(123, 0)
            self.assertEqual(run.call_args.args[0], ["ps", "-p", "123", "-o", "comm="])
            for command in ("agy", "/bin/zsh", "agy-other"):
                run.return_value.stdout = command
                self.assertEqual(client.is_live_agy_pid(123), command == "agy")
            kill.side_effect = ProcessLookupError()
            run.reset_mock()
            self.assertFalse(client.is_live_agy_pid(123))
            run.assert_not_called()
            for invalid in (None, 0, -1, "123", True):
                self.assertFalse(client.is_live_agy_pid(invalid))

    def test_live_session_registry_lru_permissions_and_concurrent_writes(self):
        for i in range(100):
            client.record_live_session(str(i), i + 100, [i + 100, 50], str(self.project))
        client.record_live_session("0", 100, [100, 50], self.project)
        client.record_live_session("new", 999, [999, 50], self.project)
        self.assertEqual(len(client.read_json(client.LIVE_SESSIONS_PATH)), 100)
        self.assertEqual(client.lookup_live_session("1"), {})
        self.assertEqual(client.lookup_live_session("0")["ancestor_pids"], [100, 50])
        self.assertEqual(client.lookup_live_session("new")["project_root"], str(self.project))
        self.assert_private(client.LIVE_SESSIONS_PATH)
        self.assert_private(client.LIVE_SESSIONS_PATH.with_suffix(".json.lock"))
        workers = [threading.Thread(target=client.record_live_session,
                                    args=(f"thread-{i}", 2000 + i, [2000 + i, 50], self.project)) for i in range(10)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        for i in range(10):
            self.assertEqual(client.lookup_live_session(f"thread-{i}")["agy_pid"], 2000 + i)
        client.record_live_session("switched", 999, [999, 50], self.project)
        self.assertEqual(client.lookup_live_session("new"), {})
        self.assertEqual(client.lookup_live_session("switched")["agy_pid"], 999)

    def test_try_inject_success_and_failed_ack(self):
        client.record_live_session(self.conv, 123, [123, 456], self.project)
        for ok in (True, False):
            def acknowledge(_):
                paths = list(client.INBOX_DIR.glob("*.json"))
                self.assertEqual(len(paths), 1)
                request = client.read_json(paths[0])
                self.assertEqual(request["id"], paths[0].stem)
                self.assertEqual(request["conversation_id"], self.conv)
                self.assertEqual(request["agy_pid"], 123)
                self.assertEqual(request["ancestor_pids"], [123, 456])
                self.assertEqual(request["text"], "2\nContinue")
                self.assert_private(paths[0])
                self.assertEqual(stat.S_IMODE(client.INBOX_DIR.stat().st_mode), 0o700)
                paths[0].unlink()
                client.atomic_write_json(client.INBOX_DIR / f"{request['id']}.ack.json",
                                         {"ok": ok, "terminalName": "Commander", "error": "" if ok else "closed"})
            with patch.object(client, "is_live_agy_pid", return_value=True), \
                 patch.object(bridge.time, "sleep", side_effect=acknowledge):
                result = bridge.try_inject_live_terminal(self.conv, "2\nContinue")
            self.assertEqual(result, {"injected": ok, "terminal_name": "Commander", "error": "" if ok else "closed",
                                      "live_elsewhere": False})
            self.assertEqual(list(client.INBOX_DIR.iterdir()), [])

    def test_try_inject_timeout_and_dead_pid(self):
        client.record_live_session(self.conv, 123, [123, 456], self.project)
        with patch.object(client, "is_live_agy_pid", return_value=False):
            self.assertEqual(bridge.try_inject_live_terminal(self.conv, "Hello"),
                             {"injected": False, "live_elsewhere": False})
        self.assertFalse(client.INBOX_DIR.exists())
        with patch.object(client, "is_live_agy_pid", return_value=True):
            self.assertEqual(bridge.try_inject_live_terminal(self.conv, "Hello", timeout_sec=0.01),
                             {"injected": False, "live_elsewhere": True})
        self.assertEqual(list(client.INBOX_DIR.iterdir()), [])

    def test_notify_app_card_footer_and_map(self):
        with patch.object(client, "get_tenant_access_token", return_value="fake-token"), \
             patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "example-message"}) as send:
            result = notify.deliver_feishu(self.cfg, "Title", "Subtitle", "Body", "question", str(self.project), self.conv)
            self.assertTrue(result["ok"])
            card = send.call_args.args[2]
            self.assertEqual(card["header"]["template"], "orange")
            self.assertIn("cmd-3", card["elements"][-1]["elements"][0]["content"])
            self.assertEqual(client.lookup_message_route("example-message"), dict(self.target, chat_id="example-chat"))
            self.cfg["feishu"]["notify_events"]["error"] = False
            self.assertFalse(notify.deliver_feishu(self.cfg, "T", "S", "B", "error")["ok"])
            send.assert_called_once()

    def test_notify_legacy_webhook_and_muted_route(self):
        self.cfg["feishu"].update(mode="webhook", webhook_url="https://example.invalid")
        with patch.object(client, "send_webhook_card", return_value={"ok": True}) as send:
            self.assertTrue(notify.deliver_feishu(self.cfg, "T", "S", "B", "error")["ok"])
            self.assertEqual(send.call_args.args[-1], "red")
            self.cfg["feishu"]["bindings"][f"conversation:{self.conv}"] = {"enabled": False}
            self.assertFalse(notify.deliver_feishu(self.cfg, "T", "S", "B", "error", str(self.project), self.conv)["ok"])
            self.assertEqual(send.call_count, 1)

    def hook(self, event, **payload):
        values = {"hookEventName": event, "conversationId": self.conv, "cwd": str(self.project), **payload}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(values))), patch.object(sys, "stdout", io.StringIO()) as output:
            notify.handle_hook()
            return json.loads(output.getvalue())

    def test_hook_question_options_and_commander(self):
        with patch.object(notify, "spawn_delivery") as spawn:
            self.assertEqual(self.hook("PreToolUse", toolCall={"name": "ask_question", "args": {"questions": [
                {"question": "Which?", "options": [{"label": "One"}, "Two", "Three", "Four"]}]}}), {"decision": "allow"})
            title, _, body, event, project, conv = spawn.call_args.args
            self.assertIn("cmd-3 · Research", title)
            self.assertEqual(body, "Which?\n- One\n- Two\n- Three")
            self.assertEqual((event, project, conv), ("question", str(self.project), self.conv))
            self.assertGreater(notify.load_state(self.conv)["notified_ask_at"], 0)

    def test_live_hook_registration_and_bridge_guard(self):
        with patch.object(client, "discover_ancestor_pids", return_value=(123, [123, 456])) as discover, \
             patch.object(notify, "spawn_delivery"):
            for event in ("PreInvocation", "PreToolUse", "Stop"):
                self.hook(event)
                self.assertEqual(client.lookup_live_session(self.conv)["agy_pid"], 123)
                self.assertEqual(client.lookup_live_session(self.conv)["project_root"], str(self.project))
            self.assertEqual(discover.call_count, 3)
            with patch.dict(os.environ, {"AGY_FEISHU_BRIDGE_EXEC": "1"}):
                for event in ("PreInvocation", "PreToolUse", "Stop"):
                    self.hook(event)
            for conv in ("", "default"):
                self.hook("PreInvocation", conversationId=conv)
            self.assertEqual(discover.call_count, 3)

    def test_forced_stop_delivers_once_even_for_short_turn_and_disabled_event(self):
        self.cfg["feishu"]["notify_events"]["turn_done"] = False
        self.save_config()
        notify.update_state(self.conv, started_at=time.time(), feishu_force_reply_once=True,
                            feishu_force_reply_at=time.time(), feishu_reply_message_id="om_incoming",
                            feishu_reply_chat_id="incoming-chat", bridge_reply_at=time.time())
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="Done"):
            self.hook("Stop", fullyIdle=False)
            spawn.assert_not_called()
            self.assertTrue(notify.load_state(self.conv)["feishu_force_reply_once"])
            self.hook("Stop")
            self.assertEqual(spawn.call_args.args[2:4], ("Done", "turn_done"))
            self.assertFalse(spawn.call_args.args[-1])
            self.assertEqual(spawn.call_args.kwargs, {"chat_id": "incoming-chat", "reply_to_message_id": "om_incoming",
                                                     "force_feishu": True})
            self.hook("Stop")
            spawn.assert_called_once()
        state = notify.load_state(self.conv)
        self.assertFalse(state["feishu_force_reply_once"])
        self.assertEqual(state["feishu_reply_message_id"], "")
        self.assertEqual(state["feishu_reply_chat_id"], "")

    def test_force_reply_expiry_cancel_and_error(self):
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="Done"):
            notify.update_state(self.conv, feishu_force_reply_once=True, feishu_force_reply_at=time.time() - 1801)
            self.hook("Stop")
            spawn.assert_not_called()
            notify.update_state(self.conv, feishu_force_reply_once=True, feishu_force_reply_at=time.time(), feishu_reply_message_id="om_incoming")
            self.hook("Stop", terminationReason="USER_CANCELED")
            spawn.assert_not_called()
            self.assertFalse(notify.load_state(self.conv)["feishu_force_reply_once"])
            notify.update_state(self.conv, feishu_force_reply_once=True, feishu_force_reply_at=time.time(), feishu_reply_message_id="om_incoming")
            with patch.dict(os.environ, {"AGY_FEISHU_BRIDGE_EXEC": "1"}):
                self.hook("Stop")
            spawn.assert_not_called()
            self.hook("Stop", terminationReason="ERROR", error="Failed")
            self.assertEqual(spawn.call_args.args[3], "error")
            self.assertTrue(spawn.call_args.kwargs["force_feishu"])

    def test_deliver_cli_reply_force_and_fallback(self):
        self.cfg["macos"]["enabled"] = True
        self.cfg["feishu"]["notify_events"]["turn_done"] = False
        self.save_config()
        body = "First line\n" + "x" * 900
        args = ["notify_user.py", "--deliver", "--title", "Title", "--body", body, "--project", str(self.project),
                "--conversation-id", self.conv, "--chat-id", "other-chat", "--reply-to-message-id", "om_incoming", "--force-feishu"]
        with patch.object(sys, "argv", args), patch.object(notify, "send_macos") as mac, \
             patch.object(client, "get_tenant_access_token", return_value="fake-token"), \
             patch.object(client, "reply_app_message", return_value={"ok": True, "message_id": "om_reply"}) as reply, \
             patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "om_fallback"}) as send:
            self.assertEqual(notify.main(), 0)
            token, message, card, msg_type, domain = reply.call_args.args
            self.assertEqual((token, message, msg_type, domain), ("fake-token", "om_incoming", "interactive", "feishu"))
            self.assertEqual(len(card["elements"][0]["content"]), 800)
            self.assertTrue(card["elements"][0]["content"].startswith("First line\n"))
            self.assertEqual(len(mac.call_args.args[2]), 120)
            self.assertEqual(client.lookup_message_route("om_reply"), dict(self.target, chat_id="other-chat"))
            send.assert_not_called()
            reply.return_value = {"ok": False, "error": "denied"}
            self.assertEqual(notify.main(), 0)
            self.assertEqual(send.call_args.args[1], "other-chat")
            self.assertEqual(client.lookup_message_route("om_fallback"), dict(self.target, chat_id="other-chat"))
            for section, key in ((self.cfg, "enabled"), (self.cfg["feishu"], "enabled"),
                                 (self.cfg["feishu"]["bindings"][f"project:{self.project}"], "enabled")):
                section[key] = False
                self.save_config()
                self.assertEqual(notify.main(), 0)
                section[key] = True
            self.assertEqual(reply.call_count, 2)
            send.assert_called_once()
        with patch.object(notify.subprocess, "Popen") as popen:
            notify.spawn_delivery("Title", "Sub", "Body", chat_id="other-chat", reply_to_message_id="om_incoming", force_feishu=True)
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index("--reply-to-message-id") + 1], "om_incoming")
            self.assertEqual(command[command.index("--chat-id") + 1], "other-chat")
            self.assertIn("--force-feishu", command)

    def test_stop_event_classification_and_bridge_suppression(self):
        self.hook("PreInvocation", invocationNum=1, lastUserInput="Hello")
        self.assertGreater(notify.load_state(self.conv)["started_at"], 0)
        with patch.object(notify, "spawn_delivery") as spawn, patch.object(notify, "extract_last_assistant_text", return_value="Continue?"):
            self.hook("Stop")
            self.assertEqual(spawn.call_args.args[3], "question")
            self.assertIn("cmd-3", spawn.call_args.args[0])
            self.assertFalse(spawn.call_args.args[-1])
            notify.update_state(self.conv, bridge_reply_at=time.time())
            self.hook("Stop", terminationReason="ERROR", error="Problem")
            self.assertEqual(spawn.call_args.args[3], "error")
            self.assertTrue(spawn.call_args.args[-1])
        with patch.object(notify, "spawn_delivery") as spawn, patch.object(notify, "extract_last_assistant_text", return_value="Finished"):
            notify.update_state(self.conv, started_at=time.time() - 25, bridge_reply_at=time.time() - 30)
            self.hook("Stop")
            self.assertEqual(spawn.call_args.args[3], "turn_done")
            self.assertFalse(spawn.call_args.args[-1])
            notify.update_state(self.conv, started_at=time.time() - 25, bridge_running_until=time.time() + 100)
            self.hook("Stop")
            self.assertTrue(spawn.call_args.args[-1])
            self.hook("Stop", terminationReason="USER_CANCELED")
            self.assertEqual(spawn.call_count, 2)

    def test_skip_feishu_still_notifies_macos_and_cli_test(self):
        self.cfg["macos"]["enabled"] = True
        self.save_config()
        with patch.object(notify, "send_macos") as mac, patch.object(notify, "deliver_feishu") as send:
            notify.deliver_now("T", "S", "B", skip_feishu=True)
            mac.assert_called_once()
            send.assert_not_called()
            for result, code in (({"ok": True, "message_id": "example-message"}, 0), ({"ok": False, "error": "denied"}, 1)):
                send.return_value = result
                with patch.object(sys, "argv", ["notify_user.py", "--test-feishu", "--project", str(self.project),
                                                "--conversation-id", self.conv, "--chat-id", "override"]), \
                     patch.object(sys, "stdout", io.StringIO()) as output:
                    self.assertEqual(notify.main(), code)
                    self.assertEqual(json.loads(output.getvalue()), result)
                    self.assertEqual(send.call_args.args[-4:], ("test", str(self.project), self.conv, "override"))

    def test_discovery_from_bindings_and_recent_workspaces(self):
        self.write_workflow([dict(self.commander, conversation_id=self.conv),
                             {"id": "retired", "status": "retired", "conversation_id": "old"}])
        self.assertEqual(bridge.active_commanders(self.cfg), [self.target])
        self.cfg["feishu"]["bindings"] = {}
        bridge.AGY_HOME.mkdir()
        with sqlite3.connect(bridge.AGY_HOME / "conversation_summaries.db") as db:
            db.execute("CREATE TABLE conversation_summaries (workspace_uris TEXT)")
            db.execute("INSERT INTO conversation_summaries VALUES (?)", (json.dumps([self.project.as_uri(), "https://example.invalid"]),))
        self.assertEqual(bridge.active_commanders(self.cfg), [self.target])

    def test_reply_route_precedence_unique_binding(self):
        other = dict(self.target, conversation_id="other-conversation")
        self.cfg["feishu"]["bindings"][f"conversation:{self.conv}"] = {"enabled": True, "chat_id": "example-chat"}
        self.assertEqual(bridge.resolve_target(self.cfg, "example-chat"), self.target)
        self.cfg["feishu"]["bindings"]["conversation:another"] = {"enabled": True, "chat_id": "example-chat"}
        self.assertEqual(bridge.resolve_target(self.cfg, "example-chat"), {})
        bridge.pin_target("example-chat", other)
        self.assert_private(bridge.CHAT_TARGETS_PATH)
        client.record_message_route("root", self.target)
        client.record_message_route("parent", other)
        self.assertEqual(bridge.resolve_target(self.cfg, "example-chat", "parent", "root"), other)
        self.assertEqual(bridge.resolve_target(self.cfg, "example-chat", "unknown", "root"), self.target)
        self.assertEqual(bridge.resolve_target(self.cfg, "example-chat"), other)

    def event(self, text, event_id="event-1", message_id="message-1", sender_type="user", open_id="ou_example"):
        return {"header": {"event_id": event_id}, "event": {
            "sender": {"sender_type": sender_type, "sender_id": {"open_id": open_id}},
            "message": {"message_id": message_id, "chat_id": "example-chat", "message_type": "text",
                        "content": json.dumps({"text": text})}}}

    def handle(self, bot, text, **kwargs):
        event = self.event(text, **kwargs)["event"]
        bot.handle_message(event["message"], event["sender"])

    def test_callback_deduplication_and_bot_filter(self):
        bot = bridge.FeishuBridge(self.cfg)
        with patch.object(bridge.threading, "Thread") as thread:
            bot.on_message(self.event("Hello"))
            bot.on_message(self.event("Hello"))
            bot.on_message(self.event("Hello", event_id="event-2"))
            bot.on_message(self.event("Hello", message_id="message-2"))
            bot.on_message(self.event("Hello", event_id="event-3", message_id="message-3", sender_type="app"))
            thread.assert_called_once()
            thread.return_value.start.assert_called_once()
        for i in range(501):
            self.assertFalse(bot.duplicate(f"evt-{i}", f"msg-{i}"))
        self.assertEqual(len(bot.event_ids), 500)
        self.assertEqual(len(bot.message_ids), 500)
        self.assertTrue(bot.duplicate("evt-500", "msg-500"))
        self.assertFalse(bot.duplicate("evt-0", "msg-0"))

    def test_commands_and_authorization(self):
        bot = bridge.FeishuBridge(self.cfg)
        self.cfg["feishu"]["allowed_open_ids"] = ["ou_allowed"]
        self.save_config()
        with patch.object(bot, "reply", return_value={"ok": True, "message_id": "reply"}) as reply, patch.object(bot, "resume") as resume:
            self.handle(bot, "Hello")
            reply.assert_not_called()
            self.handle(bot, "@_user_1 /whoami")
            self.assertIn("ou_example", reply.call_args.args[1])
            self.assertIn("example-chat", reply.call_args.args[1])
            self.handle(bot, "/list", open_id="ou_allowed")
            self.assertIn("cmd-3 · Research · project · example-", reply.call_args.args[1])
            self.handle(bot, "/use cmd-3", open_id="ou_allowed")
            self.assertEqual(bridge.resolve_target(self.cfg, "example-chat"), self.target)
            self.handle(bot, "@_user_1继续执行", open_id="ou_allowed")
            resume.assert_called_once_with("message-1", "example-chat", self.target, "继续执行", self.cfg)
            self.handle(bot, "/help", open_id="ou_allowed")
            self.assertIn("/whoami", reply.call_args.args[1])
            self.handle(bot, "/use missing", open_id="ou_allowed")
            self.assertIn("/list", reply.call_args.args[1])
        self.assertEqual(client.read_json(bridge.STATUS_PATH)["messages_handled"], 6)

    def test_empty_allowlist_is_fail_closed_and_no_route_asks_for_target(self):
        bot = bridge.FeishuBridge(self.cfg)
        with patch.object(bot, "reply") as reply, patch.object(bot, "resume") as resume:
            self.handle(bot, "Hello")
            self.assertIn("Allowed Open IDs", reply.call_args.args[1])
            self.assertIn("ou_example", reply.call_args.args[1])
            resume.assert_not_called()
        self.cfg["feishu"]["allowed_open_ids"] = ["ou_example"]
        self.save_config()
        with patch.object(bot, "reply") as reply, patch.object(bot, "resume") as resume:
            self.handle(bot, "Hello")
            self.assertIn("/list", reply.call_args.args[1])
            resume.assert_not_called()

    def test_resume_success_question_error_and_busy(self):
        bot = bridge.FeishuBridge(self.cfg)
        self.cfg["feishu"]["bridge_timeout_seconds"] = 40
        def run(*args, **kwargs):
            self.assertGreater(notify.load_state(self.conv)["bridge_running_until"], time.time())
            self.assertEqual(kwargs["cwd"], str(self.project))
            self.assertEqual(kwargs["timeout"], 40)
            self.assertEqual(kwargs["env"]["AGY_FEISHU_BRIDGE_EXEC"], "1")
            self.assertEqual(args[0][1:], ["--resume", self.conv, "-p", "Hello", "--output-format", "json"])
            return SimpleNamespace(stdout=run.stdout, stderr=run.stderr, returncode=run.returncode)
        with patch.object(bot, "reply", side_effect=[{"ok": True, "message_id": "ack"}, {"ok": True, "message_id": "reply"}] * 3) as reply, \
             patch.object(bridge.subprocess, "run", side_effect=run) as execute, patch.object(bridge.shutil, "which", return_value="agy"):
            for stdout, stderr, rc, color in ((json.dumps({"response": "Done", "status": "SUCCESS"}), "", 0, "blue"),
                                              ("preamble\n" + json.dumps({"response": "Continue?"}), "", 0, "orange"),
                                              ("", "error details", 1, "red")):
                run.stdout, run.stderr, run.returncode = stdout, stderr, rc
                bot.resume("message", "example-chat", self.target, "Hello", self.cfg)
                self.assertIn("已转发", reply.call_args_list[-2].args[1])
                card = reply.call_args.args[1]
                self.assertEqual(card["header"]["template"], color)
                self.assertEqual(reply.call_args.args[-1], "interactive")
                self.assertEqual(client.lookup_message_route("reply"), dict(self.target, chat_id="example-chat"))
                state = notify.load_state(self.conv)
                self.assertEqual(state["bridge_running_until"], 0)
                self.assertLess(time.time() - state["bridge_reply_at"], 15)
                self.assertNotIn(self.conv, bot.busy)
            bot.busy.add(self.conv)
            reply.side_effect = None
            bot.resume("message", "example-chat", self.target, "Hello", self.cfg)
            self.assertIn("正在处理", reply.call_args.args[1])
            self.assertEqual(execute.call_count, 3)

    def test_resume_live_terminal_releases_busy_and_sets_reply_route(self):
        bot = bridge.FeishuBridge(self.cfg)
        with patch.object(bridge, "try_inject_live_terminal", return_value={"injected": True, "terminal_name": "Agy TUI"}) as inject, \
             patch.object(bridge.subprocess, "run") as run, \
             patch.object(bot, "reply", return_value={"ok": True, "message_id": "om_ack"}) as reply:
            bot.resume("om_incoming", "other-chat", self.target, "2", self.cfg)
            inject.assert_called_once_with(self.conv, "2")
            run.assert_not_called()
            self.assertIn("Agy TUI", reply.call_args.args[1])
            reply.assert_called_once()
        state = notify.load_state(self.conv)
        self.assertTrue(state["feishu_force_reply_once"])
        self.assertLess(time.time() - state["feishu_force_reply_at"], 1)
        self.assertEqual(state["feishu_reply_message_id"], "om_incoming")
        self.assertEqual(state["feishu_reply_chat_id"], "other-chat")
        self.assertEqual(state["bridge_running_until"], 0)
        self.assertEqual(client.lookup_message_route("om_ack"), dict(self.target, chat_id="other-chat"))
        self.assertNotIn(self.conv, bot.busy)

    def test_resume_live_elsewhere_fallback_footer(self):
        bot = bridge.FeishuBridge(self.cfg)
        with patch.object(bridge, "try_inject_live_terminal", return_value={"injected": False, "live_elsewhere": True}), \
             patch.object(bridge.subprocess, "run", return_value=SimpleNamespace(stdout="Done", stderr="", returncode=0)) as run, \
             patch.object(bot, "reply", return_value={"ok": True, "message_id": "om_reply"}) as reply:
            bot.resume("om_incoming", "example-chat", self.target, "Hello", self.cfg)
            self.assertEqual(run.call_args.kwargs["env"]["AGY_FEISHU_BRIDGE_EXEC"], "1")
            footer = reply.call_args.args[1]["elements"][-1]["elements"][0]["content"]
            self.assertIn(f"agy -r {self.conv[:8]} 同步", footer)
            self.assertNotIn(self.conv, bot.busy)

    def test_timeout_releases_busy_and_sends_error_card(self):
        bot = bridge.FeishuBridge(self.cfg)
        with patch.object(bot, "reply", return_value={"ok": True, "message_id": "reply"}) as reply, \
             patch.object(bridge.subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", 600)):
            bot.resume("message", "example-chat", self.target, "Hello", self.cfg)
            self.assertEqual(reply.call_args.args[1]["header"]["template"], "red")
            self.assertNotIn(self.conv, bot.busy)
            self.assertEqual(notify.load_state(self.conv)["bridge_running_until"], 0)

    def test_missing_sdk_status_and_status_cli(self):
        with patch.dict(sys.modules, {"lark_oapi": None}), patch.object(sys, "stderr", io.StringIO()) as errors:
            self.assertEqual(bridge.run_bridge(self.cfg), 1)
            self.assertIn("lark-oapi not installed", errors.getvalue())
        status = client.read_json(bridge.STATUS_PATH)
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["last_error"], "lark-oapi not installed")
        self.assert_private(bridge.STATUS_PATH)
        with patch.object(sys, "argv", ["feishu_bridge.py", "--status"]), patch.object(sys, "stdout", io.StringIO()) as output:
            self.assertEqual(bridge.main(), 0)
            self.assertEqual(json.loads(output.getvalue()), status)

    def test_sdk_handshake_status_transitions(self):
        states = []
        builder = Mock()
        builder.register_p2_im_message_receive_v1.return_value = builder
        builder.build.return_value = object()
        class FakeClient:
            def __init__(self, app_id, app_secret, **kwargs):
                self.kwargs = kwargs
            async def _connect(self):
                states.append(client.read_json(bridge.STATUS_PATH)["state"])
            async def _disconnect(self):
                pass
            def start(self):
                asyncio.run(self._connect())
                states.append(client.read_json(bridge.STATUS_PATH)["state"])
                asyncio.run(self._disconnect())
                states.append(client.read_json(bridge.STATUS_PATH)["state"])
                asyncio.run(self._connect())
                states.append(client.read_json(bridge.STATUS_PATH)["state"])
                raise KeyboardInterrupt
        sdk = SimpleNamespace(ws=SimpleNamespace(Client=FakeClient), LogLevel=SimpleNamespace(WARNING=30),
                              EventDispatcherHandler=SimpleNamespace(builder=Mock(return_value=builder)))
        with patch.dict(sys.modules, {"lark_oapi": sdk}):
            self.assertEqual(bridge.run_bridge(self.cfg), 0)
        self.assertEqual(states, ["starting", "connected", "starting", "starting", "connected"])
        self.assertEqual(client.read_json(bridge.STATUS_PATH)["state"], "stopped")
        builder.register_p2_im_message_receive_v1.assert_called_once()

    def test_install_symlink_and_copy_offline(self):
        for mode in ("--symlink", "--copy"):
            config = self.root / mode / "gemini"
            codex = self.root / mode / "codex"
            env = dict(os.environ, GEMINI_CONFIG_DIR=str(config), CODEX_HOME=str(codex))
            result = subprocess.run(["bash", str(REPO / "scripts" / "install.sh"), mode, "--skip-extension"],
                                    env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assert_private(config / "notify.json")
            for name in ("notify_user.py", "feishu_client.py", "feishu_bridge.py"):
                path = config / "hooks" / name
                self.assertTrue(path.is_file())
                self.assertEqual(path.is_symlink(), mode == "--symlink")
                if name != "feishu_client.py":
                    self.assertTrue(os.access(path, os.X_OK))
                    result = subprocess.run([sys.executable, str(path), "--help"], capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
