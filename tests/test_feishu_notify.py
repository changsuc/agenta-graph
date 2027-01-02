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
            (client, "AGY_HOME", self.root / "agy"),
            (client, "CONFIG_PATH", self.root / "notify.json"),
            (client, "TOKEN_CACHE_PATH", self.root / "token.json"),
            (client, "MESSAGE_MAP_PATH", self.root / "messages.json"),
            (client, "SESSION_THREADS_PATH", self.root / "session_threads.json"),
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
        self.assertEqual(fs["delivery_mode"], "thread")
        self.assertEqual(fs["notify_events"], {"question": False, "error": True, "turn_done": True, "codex_worker": False})
        client.CONFIG_PATH.write_text("invalid", encoding="utf-8")
        self.assertEqual(client.load_config(), client.DEFAULT_CONFIG)
        with patch.dict(os.environ, {"FEISHU_WEBHOOK_URL": "https://example.invalid"}):
            self.assertEqual(client.load_config()["feishu"]["mode"], "webhook")
            self.assertTrue(client.load_config()["feishu"]["enabled"])
        client.atomic_write_json(client.CONFIG_PATH, {"feishu": {"webhook_url": "https://example.invalid", "app_id": "example-app"}})
        self.assertEqual(client.load_config()["feishu"]["mode"], "app")
        for raw, expected in (("thread", "thread"), ("card_only", "card_only"), ("stream", "stream"),
                              ("invalid", "thread"), (None, "thread"), ([], "thread")):
            client.atomic_write_json(client.CONFIG_PATH, {"feishu": {"delivery_mode": raw}})
            self.assertEqual(client.load_config()["feishu"]["delivery_mode"], expected)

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
        self.assertEqual(card["config"], {"wide_screen_mode": True, "update_multi": True})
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

    def test_session_anchor_card_history_and_footer(self):
        history = [f"12:00 ✅ Event {i}" for i in range(7)]
        card = client.build_session_anchor_card("Title", "Sub", "Body", "orange", history, "Footer")
        self.assertEqual(card["config"], {"wide_screen_mode": True, "update_multi": True})
        self.assertEqual(card["header"]["template"], "orange")
        self.assertEqual(card["elements"], [
            {"tag": "markdown", "content": "**Sub**\nBody"},
            {"tag": "hr"},
            {"tag": "markdown", "content": "**最近动态**\n" + "\n".join(f"- {line}" for line in history[-5:])},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "Footer"}]},
        ])
        for single_history in (None, [], history[:1]):
            single = client.build_session_anchor_card("T", "", "B", history=single_history)
            self.assertEqual(single["elements"], [{"tag": "markdown", "content": "B"}])

    def test_update_app_card_http_patch(self):
        response = self.network.return_value.__enter__.return_value
        response.read.return_value = b'{"code":0,"data":{}}'
        self.network.side_effect = None
        card = client.build_card("Title", "Sub", "Body")
        self.assertEqual(client.update_app_card("fake-token", "message/id", card, "lark"),
                         {"ok": True, "message_id": "message/id"})
        req = self.network.call_args.args[0]
        self.assertEqual(req.get_method(), "PATCH")
        self.assertEqual(req.full_url, "https://open.larksuite.com/open-apis/im/v1/messages/message%2Fid")
        self.assertEqual(req.get_header("Authorization"), "Bearer fake-token")
        self.assertEqual(json.loads(json.loads(req.data)["content"]), card)
        self.assertEqual(set(json.loads(req.data)), {"content"})
        response.read.return_value = b'{"code":42,"msg":"expired"}'
        self.assertIn("expired", client.update_app_card("fake-token", "message/id", card)["error"])

    def test_threaded_reply_payload_and_fallback(self):
        success = {"code": 0, "data": {"message_id": "reply"}}
        rejected = {"code": 42, "msg": "thread unavailable"}
        with patch.object(client, "_post_json", return_value=success) as post:
            self.assertEqual(client.reply_app_message_threaded("fake-token", "root", "Hello"),
                             {"ok": True, "message_id": "reply"})
            post.assert_called_once()
            self.assertTrue(post.call_args.args[1]["reply_in_thread"])
            post.reset_mock()
            post.side_effect = [rejected, success]
            card = client.build_card("T", "S", "B")
            self.assertTrue(client.reply_app_message_threaded("fake-token", "root", card, "interactive", "lark")["ok"])
            first, second = [call.args for call in post.call_args_list]
            self.assertTrue(first[1]["reply_in_thread"])
            self.assertNotIn("reply_in_thread", second[1])
            self.assertEqual(first[0], second[0])
            self.assertEqual(json.loads(second[1]["content"]), card)
            post.reset_mock()
            post.side_effect = [rejected, rejected]
            self.assertFalse(client.reply_app_message_threaded("fake-token", "root", "Hello")["ok"])
            self.assertEqual(post.call_count, 2)

    def deliver_session(self, event_type="turn_done", body="Body", chat_id="example-chat", conversation_id=None,
                        reply_to_message_id="", force_feishu=False):
        return client.deliver_session_card(
            self.cfg, "fake-token", chat_id, conversation_id or self.conv, str(self.project),
            "cmd-3", "Research", "Title", "Subtitle", body, notify.EVENT_TEMPLATES[event_type],
            event_type, client.commander_footer("cmd-3", self.conv, threaded=True),
            reply_to_message_id, force_feishu)

    def test_session_thread_default_routine_urgent_and_recreate(self):
        self.cfg["feishu"].pop("delivery_mode")
        with patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "root"}) as send, \
             patch.object(client, "update_app_card", return_value={"ok": True, "message_id": "root"}) as update, \
             patch.object(client, "reply_app_message_threaded", return_value={"ok": True, "message_id": "thread-reply"}) as reply:
            first = self.deliver_session("question", "First?")
            self.assertEqual(first, {"ok": True, "root_message_id": "root", "message_id": "root"})
            send.assert_called_once()
            update.assert_not_called()
            reply.assert_not_called()
            root_route = dict(self.target, chat_id="example-chat")
            self.assertEqual(client.lookup_message_route("root"), root_route)
            self.assertIn("回复话题", send.call_args.args[2]["elements"][-1]["elements"][0]["content"])
            for event in ("turn_done", "codex_worker"):
                self.assertEqual(self.deliver_session(event)["message_id"], "root")
            self.assertEqual(update.call_count, 2)
            send.assert_called_once()
            reply.assert_not_called()
            for event, forced, explicit in (("question", False, ""), ("error", False, ""),
                                            ("turn_done", True, "user-reply")):
                result = self.deliver_session(event, body="x" * 99 + "\nextra", force_feishu=forced,
                                              reply_to_message_id=explicit)
                self.assertEqual(result, {"ok": True, "root_message_id": "root", "message_id": "thread-reply"})
                self.assertEqual(reply.call_args.args[1], "root")
                self.assertEqual(reply.call_args.args[3], "interactive")
                self.assertEqual(client.lookup_message_route("thread-reply"), root_route)
            self.assertEqual(reply.call_count, 3)
            self.assertEqual(update.call_count, 5)
            history = client.get_session_thread("example-chat", self.conv)["history"]
            self.assertEqual(len(history), 5)
            self.assertRegex(history[-1], r"^\d\d:\d\d ✅ 完成 · x+…$")
            self.assertEqual(len(history[-1].split(" · ")[1]), 80)
            self.assertEqual(update.call_args.args[2]["elements"][2]["content"].count("\n- "), 5)
            self.assertNotIn("First?", "\n".join(history))
            update.return_value = {"ok": False, "error": "message expired"}
            send.return_value = {"ok": True, "message_id": "new-root"}
            recreated = self.deliver_session()
            self.assertEqual(recreated, {"ok": True, "root_message_id": "new-root", "message_id": "new-root"})
            self.assertEqual(client.get_session_thread("example-chat", self.conv)["root_message_id"], "new-root")
            self.assertEqual(client.lookup_message_route("new-root"), root_route)
            self.assertEqual(client.lookup_message_route("root"), root_route)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(reply.call_count, 3)
            send.return_value = {"ok": False, "error": "send denied"}
            saved = client.get_session_thread("example-chat", self.conv)
            self.assertEqual(self.deliver_session(), {"ok": False, "error": "send denied"})
            self.assertEqual(client.get_session_thread("example-chat", self.conv), saved)

    def test_first_session_event_no_double_send_and_card_only_non_threaded(self):
        with patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "root"}) as send, \
             patch.object(client, "update_app_card", return_value={"ok": True}) as update, \
             patch.object(client, "reply_app_message_threaded", return_value={"ok": True, "message_id": "thread-reply"}) as threaded_reply, \
             patch.object(client, "reply_app_message", return_value={"ok": True, "message_id": "plain-reply"}) as plain_reply:
            # First event creates the root anchor without double-sending a reply.
            self.assertEqual(self.deliver_session("error", reply_to_message_id="incoming")["message_id"], "root")
            send.assert_called_once()
            threaded_reply.assert_not_called()
            plain_reply.assert_not_called()
            self.cfg["feishu"]["delivery_mode"] = "card_only"
            for event in ("question", "error", "turn_done", "codex_worker"):
                self.assertEqual(self.deliver_session(event)["message_id"], "root")
            self.assertEqual(update.call_count, 4)
            send.assert_called_once()
            threaded_reply.assert_not_called()
            plain_reply.assert_not_called()
            # Forced reply in card_only uses non-threaded reply_app_message (not threaded).
            self.assertEqual(self.deliver_session("turn_done", force_feishu=True,
                                                  reply_to_message_id="incoming")["message_id"], "plain-reply")
            self.assertEqual(plain_reply.call_args.args[1], "incoming")
            self.assertEqual(plain_reply.call_count, 1)
            threaded_reply.assert_not_called()
            self.assertEqual(update.call_count, 5)
            # Brand-new anchor in another chat does NOT double-send even with force_feishu.
            self.assertEqual(self.deliver_session("turn_done", chat_id="other-chat", force_feishu=True)["message_id"], "root")
            self.assertEqual(send.call_count, 2)
            self.assertEqual(plain_reply.call_count, 1)

    def test_stream_sends_standalone_or_legacy_reply(self):
        self.cfg["feishu"]["delivery_mode"] = "stream"
        with patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "standalone"}) as send, \
             patch.object(client, "reply_app_message", return_value={"ok": True, "message_id": "reply"}) as reply, \
             patch.object(client, "update_app_card") as update, patch.object(client, "reply_app_message_threaded") as threaded:
            for event in ("turn_done", "question", "error", "codex_worker"):
                self.assertEqual(self.deliver_session(event)["message_id"], "standalone")
            self.assertEqual(send.call_count, 4)
            self.assertEqual(self.deliver_session("turn_done", reply_to_message_id="incoming")["message_id"], "reply")
            self.assertEqual(reply.call_args.args[1], "incoming")
            self.assertEqual(client.lookup_message_route("reply"), dict(self.target, chat_id="example-chat"))
            reply.return_value = {"ok": False, "error": "denied"}
            self.assertEqual(self.deliver_session("error", reply_to_message_id="incoming")["message_id"], "standalone")
            self.assertEqual(send.call_count, 5)
            update.assert_not_called()
            threaded.assert_not_called()
            self.assertFalse(client.SESSION_THREADS_PATH.exists())

    def test_session_store_cap_isolation_and_concurrent_delivery(self):
        client.atomic_write_json(client.SESSION_THREADS_PATH, {
            f"chat::{i}": {"root_message_id": str(i), "history": []} for i in range(200)
        })
        client.save_session_thread("chat", "0", {"root_message_id": "updated", "history": []})
        client.save_session_thread("chat", "new", {"root_message_id": "new", "history": []})
        self.assertEqual(len(client.read_json(client.SESSION_THREADS_PATH)), 200)
        self.assertEqual(client.get_session_thread("chat", "1"), {})
        self.assertEqual(client.get_session_thread("chat", "0")["root_message_id"], "updated")
        self.assert_private(client.SESSION_THREADS_PATH)
        self.assert_private(client.SESSION_THREADS_PATH.with_suffix(".json.lock"))
        barrier = threading.Barrier(6)
        results = []

        def deliver(i):
            barrier.wait()
            results.append(self.deliver_session(body=f"Event {i}"))

        with patch.object(client, "send_app_card", side_effect=[
            {"ok": True, "message_id": "root"}, {"ok": True, "message_id": "other-root"},
            {"ok": True, "message_id": "other-conversation-root"}]) as send, \
             patch.object(client, "update_app_card", return_value={"ok": True}) as update:
            workers = [threading.Thread(target=deliver, args=(i,)) for i in range(6)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
            self.assertEqual(len(results), 6)
            self.assertTrue(all(result["root_message_id"] == "root" for result in results))
            send.assert_called_once()
            self.assertEqual(update.call_count, 5)
            history = client.get_session_thread("example-chat", self.conv)["history"]
            self.assertEqual(len(history), 5)
            self.assertEqual(len(set(history)), 5)
            self.assertEqual(self.deliver_session(chat_id="other-chat")["root_message_id"], "other-root")
            self.assertEqual(self.deliver_session(conversation_id="other-conversation")["root_message_id"],
                             "other-conversation-root")
            self.assertEqual(client.get_session_thread("example-chat", self.conv)["root_message_id"], "root")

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

    def test_notify_thread_forced_reply_and_direct_test_card(self):
        self.cfg["feishu"]["delivery_mode"] = "thread"
        self.cfg["feishu"]["notify_events"]["turn_done"] = False
        with patch.object(client, "get_tenant_access_token", return_value="fake-token"), \
             patch.object(client, "send_app_card", side_effect=[
                 {"ok": True, "message_id": "root"}, {"ok": True, "message_id": "test-card"}]) as send, \
             patch.object(client, "update_app_card", return_value={"ok": True}) as update, \
             patch.object(client, "reply_app_message_threaded", return_value={"ok": True, "message_id": "reply"}) as reply:
            result = notify.deliver_feishu(self.cfg, "T", "S", "First", "turn_done", str(self.project), self.conv,
                                           "other-chat", "incoming", force_feishu=True)
            self.assertEqual(result["root_message_id"], "root")
            self.assertEqual(result["message_id"], "root")
            self.assertEqual(send.call_args.args[1], "other-chat")
            reply.assert_not_called()
            result = notify.deliver_feishu(self.cfg, "T", "S", "Done", "turn_done", str(self.project), self.conv,
                                           "other-chat", "incoming", force_feishu=True)
            self.assertEqual(result["root_message_id"], "root")
            self.assertEqual(result["message_id"], "reply")
            self.assertEqual(reply.call_args.args[1], "root")
            self.assertEqual(client.lookup_message_route("reply"), dict(self.target, chat_id="other-chat"))
            result = notify.deliver_feishu(self.cfg, "T", "S", "Test", "test", str(self.project), self.conv,
                                           "other-chat")
            self.assertEqual(result, {"ok": True, "message_id": "test-card"})
            self.assertEqual(send.call_count, 2)
            update.assert_called_once()
            reply.assert_called_once()
            self.assertEqual(client.get_session_thread("other-chat", self.conv)["root_message_id"], "root")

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
            self.assertEqual(title, "project · Research")
            self.assertNotIn("cmd-3", title)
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
            # Even with fullyIdle=False (background watcher active), a Stop turn
            # delivers the forced Feishu reply once and marks background status.
            self.hook("Stop", fullyIdle=False)
            self.assertEqual(spawn.call_args.args[2:4], ("Done", "turn_done"))
            self.assertIn("后台任务运行中", spawn.call_args.args[1])
            self.assertFalse(spawn.call_args.args[-1])
            self.assertEqual(spawn.call_args.kwargs, {"chat_id": "incoming-chat", "reply_to_message_id": "om_incoming",
                                                     "force_feishu": True})
            # Subsequent Stop with started_at==0 and same reply does not double-send.
            self.hook("Stop")
            spawn.assert_called_once()
        state = notify.load_state(self.conv)
        self.assertFalse(state["feishu_force_reply_once"])
        self.assertEqual(state["feishu_reply_message_id"], "")
        self.assertEqual(state["feishu_reply_chat_id"], "")

    def test_stop_with_background_tasks_notifies_questions_errors_and_long_turns(self):
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="是否取消 24919？"):
            self.hook("PreInvocation", invocationNum=1, lastUserInput="check")
            self.hook("Stop", fullyIdle=False)
            self.assertEqual(spawn.call_count, 1)
            self.assertEqual(spawn.call_args.args[3], "question")
            self.assertIn("后台任务运行中", spawn.call_args.args[1])
            # Duplicate Stop with no new PreInvocation is suppressed.
            self.hook("Stop", fullyIdle=True)
            self.assertEqual(spawn.call_count, 1)
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="已提交监控"):
            # Short non-question turn with fullyIdle=False stays quiet.
            notify.update_state(self.conv, started_at=time.time() - 5)
            self.hook("Stop", fullyIdle=False)
            spawn.assert_not_called()
            # Long turn >= 20s with fullyIdle=False notifies turn_done.
            notify.update_state(self.conv, started_at=time.time() - 25)
            self.hook("Stop", fullyIdle=False)
            self.assertEqual(spawn.call_count, 1)
            self.assertEqual(spawn.call_args.args[3], "turn_done")
            self.assertIn("后台任务运行中", spawn.call_args.args[1])
            # Error with fullyIdle=False notifies error.
            self.hook("Stop", fullyIdle=False, terminationReason="ERROR", error="Boom")
            self.assertEqual(spawn.call_count, 2)
            self.assertEqual(spawn.call_args.args[3], "error")
            self.assertIn("后台任务运行中", spawn.call_args.args[1])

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
        self.cfg["feishu"]["delivery_mode"] = "stream"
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
            # 911-char body is no longer truncated at 800 chars.
            self.assertEqual(card["elements"][0]["content"], body)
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
            # Long bodies (> 1000 chars) pass via a private temp --body-file.
            long_body = "长正文\n" + "字" * 1500
            notify.spawn_delivery("Title", "Sub", long_body)
            long_cmd = popen.call_args.args[0]
            self.assertIn("--body-file", long_cmd)
            body_file = Path(long_cmd[long_cmd.index("--body-file") + 1])
            self.assert_private(body_file)
            self.assertEqual(body_file.read_text(encoding="utf-8"), long_body)
            with patch.object(sys, "argv", ["notify_user.py", "--deliver", "--body-file", str(body_file)]), \
                 patch.object(notify, "deliver_now") as deliver:
                self.assertEqual(notify.main(), 0)
                self.assertEqual(deliver.call_args.args[2], long_body)
            self.assertFalse(body_file.exists())

    def test_markdown_heading_conversion_summary_and_chunked_thread_delivery(self):
        md = "### C#\n```inline```\n### 标题一\n普通正文\n```python\n# code comment\nx = 1\n```\n## **已是粗体**"
        formatted = client.format_feishu_markdown(md)
        self.assertIn("**C#**", formatted)
        self.assertIn("```inline```", formatted)
        self.assertIn("**标题一**", formatted)
        self.assertIn("# code comment", formatted)
        self.assertIn("**已是粗体**", formatted)
        self.assertNotIn("****", formatted)
        # Anchor summary cut inside a code fence puts ellipsis BEFORE closing ``` and preserves note.
        fenced_long = "```python\n" + ("print('line')\n" * 60) + "```"
        summary, was_sum = client.make_anchor_summary(fenced_long, max_chars=240, has_thread_detail=True)
        self.assertTrue(was_sum)
        self.assertNotIn("```…", summary)
        self.assertIn("…\n```", summary)
        self.assertEqual(summary.count("```"), 2)
        self.assertIn("已折叠进话题回复", summary)
        # Long body (> 500 chars) on brand-new anchor puts summary on anchor and full text in thread.
        long_text = "### 结论\n" + ("这是一段很长的分析内容。\n" * 60)
        with patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "root"}) as send, \
             patch.object(client, "update_app_card", return_value={"ok": True}) as update, \
             patch.object(client, "reply_app_message_threaded", return_value={"ok": True, "message_id": "detail-1"}) as reply:
            res = self.deliver_session("turn_done", body=long_text)
            self.assertEqual(res, {"ok": True, "message_id": "detail-1", "root_message_id": "root"})
            send.assert_called_once()
            update.assert_not_called()
            reply.assert_called_once()
            anchor_md = send.call_args.args[2]["elements"][0]["content"]
            thread_md = reply.call_args.args[2]["elements"][0]["content"]
            self.assertIn("已折叠进话题回复", anchor_md)
            self.assertLess(len(anchor_md), 650)
            self.assertEqual(thread_md, "**Subtitle**\n" + client.format_feishu_markdown(long_text))
            self.assertEqual(client.lookup_message_route("detail-1"), dict(self.target, chat_id="example-chat"))
        # Multi-chunk body (> 4000 chars) with code fence splits cleanly across threaded cards.
        code_block = "```python\n" + ("print('hello world')\n" * 260) + "```"
        chunks = client.split_body_chunks(code_block, max_chars=2000, max_bytes=20000)
        self.assertGreaterEqual(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.encode("utf-8")), 20000)
            self.assertEqual(chunk.count("```") % 2, 0)
        with patch.object(client, "update_app_card", return_value={"ok": True}), \
             patch.object(client, "reply_app_message_threaded", side_effect=[
                 {"ok": True, "message_id": f"chunk-{i}"} for i in range(1, 10)]) as reply:
            self.cfg["feishu"]["max_body_chars"] = 2000
            res = self.deliver_session("question", body=code_block)
            self.assertTrue(res["ok"])
            self.assertEqual(reply.call_count, len(chunks))
            first_card = reply.call_args_list[0].args[2]
            last_card = reply.call_args_list[-1].args[2]
            self.assertIn(f"(1/{len(chunks)})", first_card["header"]["title"]["content"])
            self.assertIn(f"({len(chunks)}/{len(chunks)})", last_card["header"]["title"]["content"])
            self.assertIn("续见下条", first_card["elements"][-1]["elements"][0]["content"])
            self.assertIn("cmd-3", last_card["elements"][-1]["elements"][0]["content"])
            self.assertEqual(client.lookup_message_route(f"chunk-{len(chunks)}"),
                             dict(self.target, chat_id="example-chat"))
        # Thread fallback persists across all remaining chunks if root_id cannot be replied to.
        with patch.object(client, "update_app_card", return_value={"ok": True}), \
             patch.object(client, "reply_app_message_threaded", return_value={"ok": False, "error": "root gone"}) as th, \
             patch.object(client, "reply_app_message", side_effect=[
                 {"ok": True, "message_id": f"fb-{i}"} for i in range(1, 10)]) as fb:
            res = self.deliver_session("question", body=code_block, reply_to_message_id="incoming-msg")
            self.assertTrue(res["ok"])
            self.assertEqual(th.call_count, 1)
            self.assertEqual(fb.call_count, len(chunks))
            self.assertTrue(all(c.args[1] == "incoming-msg" for c in fb.call_args_list))

    def test_body_file_only_unlinks_owned_temp_files_and_ask_suppressed_dedup(self):
        external = self.root / "keep_me.txt"
        external.write_text("important", encoding="utf-8")
        with patch.object(sys, "argv", ["notify_user.py", "--deliver", "--body-file", str(external)]), \
             patch.object(notify, "deliver_now") as deliver:
            self.assertEqual(notify.main(), 0)
            self.assertEqual(deliver.call_args.args[2], "important")
        self.assertTrue(external.exists())
        # Question suppressed by recent ask_question records sig so delayed Stop does not re-notify.
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="选哪一个？"):
            notify.update_state(self.conv, started_at=time.time() - 3, notified_ask_at=time.time())
            self.hook("Stop", fullyIdle=False)
            spawn.assert_not_called()
            notify.update_state(self.conv, notified_ask_at=time.time() - 30)
            self.hook("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL")
            spawn.assert_not_called()

    def test_extract_last_assistant_text_handles_large_jsonl_entries(self):
        transcript = self.root / "transcript.jsonl"
        big_reply = "长回复开头\n" + ("测" * 20000) + "\n结尾？"
        entry = {"type": "PLANNER_RESPONSE", "content": big_reply, "thinking": "x" * 20000}
        transcript.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertGreater(transcript.stat().st_size, 32768)
        self.assertEqual(notify.extract_last_assistant_text(str(transcript)), big_reply)

    def test_stop_event_classification_and_bridge_suppression(self):
        self.hook("PreInvocation", invocationNum=1, lastUserInput="Hello")
        self.assertGreater(notify.load_state(self.conv)["started_at"], 0)
        with patch.object(notify, "spawn_delivery") as spawn, patch.object(notify, "extract_last_assistant_text", return_value="Continue?"):
            self.hook("Stop")
            self.assertEqual(spawn.call_args.args[3], "question")
            self.assertEqual(spawn.call_args.args[0], "project · Research")
            self.assertNotIn("cmd-3", spawn.call_args.args[0])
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

    def test_group_unmentioned_chatter_ignored_while_topic_reply_works_without_mention(self):
        self.cfg["feishu"]["allowed_open_ids"] = ["ou_example"]
        self.save_config()
        client.record_message_route("root-card", self.target)
        bot = bridge.FeishuBridge(self.cfg)
        with patch.object(bot, "reply", return_value={"ok": True, "message_id": "r"}) as reply, \
             patch.object(bot, "resume") as resume:
            # Top-level unmentioned group chatter -> silently ignored
            ev1 = self.event("随口聊一句")["event"]
            ev1["message"]["chat_type"] = "group"
            bot.handle_message(ev1["message"], ev1["sender"])
            reply.assert_not_called()
            resume.assert_not_called()
            # Unmentioned reply inside a known Commander topic -> routed directly!
            ev2 = self.event("继续执行", message_id="m2")["event"]
            ev2["message"].update(chat_type="group", root_id="root-card")
            bot.handle_message(ev2["message"], ev2["sender"])
            resume.assert_called_once_with("m2", "example-chat", self.target, "继续执行", self.cfg)
            # Top-level mentioned group message -> handled (asks for target if none pinned)
            ev3 = self.event("@_user_1 收到", message_id="m3")["event"]
            ev3["message"]["chat_type"] = "group"
            bot.handle_message(ev3["message"], ev3["sender"])
            self.assertIn("/list", reply.call_args.args[1])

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
        self.cfg["feishu"]["delivery_mode"] = "stream"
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
                self.assertEqual(card["header"]["title"]["content"], "project · Research")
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
            self.assertTrue(reply.call_args.kwargs["threaded"])
        state = notify.load_state(self.conv)
        self.assertTrue(state["feishu_force_reply_once"])
        self.assertLess(time.time() - state["feishu_force_reply_at"], 1)
        self.assertEqual(state["feishu_reply_message_id"], "om_incoming")
        self.assertEqual(state["feishu_reply_chat_id"], "other-chat")
        self.assertEqual(state["bridge_running_until"], 0)
        self.assertEqual(client.lookup_message_route("om_ack"), dict(self.target, chat_id="other-chat"))
        self.assertNotIn(self.conv, bot.busy)

    def test_resume_live_elsewhere_fallback_footer(self):
        self.cfg["feishu"]["delivery_mode"] = "stream"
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
        self.cfg["feishu"]["delivery_mode"] = "stream"
        bot = bridge.FeishuBridge(self.cfg)
        with patch.object(bot, "reply", return_value={"ok": True, "message_id": "reply"}) as reply, \
             patch.object(bridge.subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", 600)):
            bot.resume("message", "example-chat", self.target, "Hello", self.cfg)
            self.assertEqual(reply.call_args.args[1]["header"]["template"], "red")
            self.assertNotIn(self.conv, bot.busy)
            self.assertEqual(notify.load_state(self.conv)["bridge_running_until"], 0)

    def test_bridge_reply_threaded_default_and_explicit_override(self):
        bot = bridge.FeishuBridge(self.cfg)
        success = {"ok": True, "message_id": "ack"}
        with patch.object(client, "get_tenant_access_token", return_value="fake-token"), \
             patch.object(client, "reply_app_message_threaded", return_value=success) as threaded, \
             patch.object(client, "reply_app_message", return_value=success) as ordinary:
            self.assertEqual(bot.reply("incoming", "Hello"), success)
            threaded.assert_called_once_with("fake-token", "incoming", "Hello", "text", "feishu")
            ordinary.assert_not_called()
            self.assertEqual(bot.reply("incoming", "Hello", threaded=False), success)
            ordinary.assert_called_once_with("fake-token", "incoming", "Hello", "text", "feishu")
            self.cfg["feishu"]["delivery_mode"] = "stream"
            bot.reply("incoming", "Hello")
            self.assertEqual(ordinary.call_count, 2)
            bot.reply("incoming", "Hello", threaded=True)
            self.assertEqual(threaded.call_count, 2)

    def test_bridge_topic_routing_ack_and_headless_result(self):
        self.cfg["feishu"]["allowed_open_ids"] = ["ou_example"]
        self.save_config()
        # An unrecognized parent may be another user's topic message. Its root
        # must take precedence over a different pinned Commander in the chat.
        bridge.pin_target("example-chat", dict(self.target, conversation_id="wrong-conversation"))
        bot = bridge.FeishuBridge(self.cfg)
        with patch.object(client, "get_tenant_access_token", return_value="fake-token"), \
             patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "root"}) as send, \
             patch.object(client, "update_app_card", return_value={"ok": True}) as update, \
             patch.object(client, "reply_app_message_threaded", side_effect=[
                 {"ok": True, "message_id": "ack"}, {"ok": True, "message_id": "result"}]) as threaded, \
             patch.object(client, "reply_app_message", side_effect=[
                 {"ok": True, "message_id": "card-only-ack"}, {"ok": True, "message_id": "card-only-result"}]) as ordinary, \
             patch.object(bridge, "try_inject_live_terminal", return_value={"injected": False}), \
             patch.object(bridge.subprocess, "run", return_value=SimpleNamespace(stdout="Done", stderr="", returncode=0)) as execute:
            self.assertTrue(self.deliver_session()["ok"])
            event = self.event("Continue")["event"]
            event["message"].update(parent_id="other-user-message", root_id="root")
            bot.handle_message(event["message"], event["sender"])
            self.assertEqual(execute.call_args.args[0][2], self.conv)
            send.assert_called_once()
            update.assert_called_once()
            self.assertEqual(update.call_args.args[1], "root")
            ack, result = [call.args for call in threaded.call_args_list]
            self.assertEqual(ack[1], "message-1")
            self.assertIn("已转发", ack[2])
            self.assertEqual(result[1], "root")
            self.assertEqual(result[3], "interactive")
            self.assertIn("Done", result[2]["elements"][0]["content"])
            for msg in ("root", "ack", "result"):
                self.assertEqual(client.lookup_message_route(msg), dict(self.target, chat_id="example-chat"))
            self.assertEqual(len(client.get_session_thread("example-chat", self.conv)["history"]), 2)
            ordinary.assert_not_called()
            self.cfg["feishu"]["delivery_mode"] = "card_only"
            self.save_config()
            event["message"].update(message_id="message-2")
            bot.handle_message(event["message"], event["sender"])
            self.assertEqual(execute.call_count, 2)
            self.assertEqual(update.call_count, 2)
            # In card_only mode, neither ack nor result spawns a thread; both use ordinary reply_app_message.
            self.assertEqual(threaded.call_count, 2)
            self.assertEqual(ordinary.call_count, 2)
            self.assertEqual(ordinary.call_args.args[1], "message-2")
            self.assertEqual(client.lookup_message_route("card-only-result"), dict(self.target, chat_id="example-chat"))
            send.assert_called_once()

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

    def test_preinvocation_zero_indexed_preserves_timer_across_tool_calls(self):
        self.hook("PreInvocation", invocationNum=0, lastUserInput="2")
        original = time.time() - 25
        notify.update_state(self.conv, started_at=original)
        # Follow-up model calls in the same turn (invocationNum=1, 2) must NOT reset started_at.
        self.hook("PreInvocation", invocationNum=1, lastUserInput="2")
        self.hook("PreInvocation", invocationNum=2, lastUserInput="2")
        self.assertAlmostEqual(notify.load_state(self.conv)["started_at"], original, places=3)
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="合并发布完成。"):
            self.hook("Stop")
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.args[3], "turn_done")
        # Next turn's invocationNum=0 sets a fresh started_at.
        self.hook("PreInvocation", invocationNum=0, lastUserInput="2")
        self.assertGreater(notify.load_state(self.conv)["started_at"], original + 20)

    def test_background_task_completion_notifies_even_for_short_summary_and_bumps_anchor(self):
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="已派出后台发布工程师。"):
            notify.update_state(self.conv, started_at=time.time() - 5)
            self.hook("Stop", fullyIdle=False)
            spawn.assert_not_called()
            self.assertTrue(notify.load_state(self.conv)["had_background_task"])
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="仍在正常推进中。"):
            notify.update_state(self.conv, started_at=time.time() - 6)
            self.hook("Stop", fullyIdle=False)
            spawn.assert_not_called()
            self.assertTrue(notify.load_state(self.conv)["had_background_task"])
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="v1.5.0 已发版收官，集群空闲。"):
            notify.update_state(self.conv, started_at=time.time() - 4)
            self.hook("Stop", fullyIdle=True)
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.args[3], "turn_done")
            self.assertIn("后台任务完成", spawn.call_args.args[1])
            self.assertEqual(spawn.call_args.kwargs, {"bump_anchor": True})
            self.assertFalse(notify.load_state(self.conv)["had_background_task"])
        # Short fullyIdle=False followed by bare fullyIdle=True with SAME stale reply (no new turn) must NOT fire!
        with patch.object(notify, "spawn_delivery") as spawn, \
             patch.object(notify, "extract_last_assistant_text", return_value="已提交后台任务。"):
            notify.update_state(self.conv, started_at=time.time() - 3)
            self.hook("Stop", fullyIdle=False)
            spawn.assert_not_called()
            self.assertTrue(notify.load_state(self.conv)["had_background_task"])
            self.hook("Stop", fullyIdle=True)
            spawn.assert_not_called()
            self.assertFalse(notify.load_state(self.conv)["had_background_task"])
        # USER_CANCELED clears had_background_task without notifying.
        notify.update_state(self.conv, had_background_task=True)
        with patch.object(notify, "spawn_delivery") as spawn:
            self.hook("Stop", terminationReason="USER_CANCELED", fullyIdle=False)
            spawn.assert_not_called()
            self.assertFalse(notify.load_state(self.conv)["had_background_task"])
        # CLI --deliver --bump-anchor forwards bump_anchor=True.
        with patch.object(sys, "argv", ["notify_user.py", "--deliver", "--title", "T", "--body", "B", "--bump-anchor"]), \
             patch.object(notify, "deliver_now") as deliver:
            self.assertEqual(notify.main(), 0)
            self.assertTrue(deliver.call_args.kwargs["bump_anchor"])

    def test_looks_like_question_extended_prompts_window_and_url_exclusion(self):
        menu_prompt = (
            "一屏落盘状态\n" + ("细节说明。\n" * 40)
            + "下一步随时可以切回科研主线（按优先级列出，直接报编号即可）：\n"
            + "1. todo-64 Stage 27 激发态（" + "说明" * 60 + "）。\n"
            + "2. todo-74 Layer L2 金属动力学（" + "说明" * 60 + "）。\n"
            + "3. 启动专项 P2 探索（" + "说明" * 60 + "）。"
        )
        self.assertTrue(notify.looks_like_question(menu_prompt))
        self.assertTrue(notify.looks_like_question("请拍板选择后续路线：\n- 选项 A\n- 选项 B"))
        self.assertTrue(notify.looks_like_question("回复 1/2/3 即可继续。"))
        self.assertTrue(notify.looks_like_question("等待你的确认后继续执行。"))
        self.assertTrue(notify.looks_like_question("见 [报告](https://example.com/r?id=1)，是否需要合并？"))
        self.assertTrue(notify.looks_like_question("Please confirm which branch to merge."))
        # Question mark > 400 chars before long options list still matches inside 900-char window.
        long_options = "你倾向哪一个方案？\n" + ("1. 方案详情" + "字" * 200 + "\n") * 2
        self.assertGreater(len(long_options), 420)
        self.assertTrue(notify.looks_like_question(long_options))
        # URLs with '?' and plain numbered summaries must NOT trigger false positives.
        plain_summary = (
            "本轮已完成全部收口：\n"
            "1. 提交代码至 https://example.com/repo?tab=commits&id=42。\n"
            "2. 验证文件 file:///tmp/report.md?line=10 全绿。\n"
            "3. 远端集群无残留作业。"
        )
        self.assertFalse(notify.looks_like_question(plain_summary))
        self.assertFalse(notify.looks_like_question("发版工程师仍在正常推进，马上返回。"))

    def test_subagent_transcript_suppressed_and_does_not_evict_parent_live_session(self):
        sub_transcript = self.root / "subagent.jsonl"
        sub_transcript.write_text(
            json.dumps({
                "step_index": 0,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "content": "The following is a <SYSTEM_MESSAGE>...\n<SYSTEM_MESSAGE>\n[Message] sender=parent-123 content=Audit diff",
            }, ensure_ascii=False) + "\n"
            + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Audit done?"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        user_transcript = self.root / "commander.jsonl"
        user_transcript.write_text(
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>hi</USER_REQUEST>"}) + "\n"
            + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Need input?"}) + "\n",
            encoding="utf-8",
        )
        # Register parent Commander live session first.
        client.record_live_session("parent-123", 777, [777, 100], str(self.project))
        with patch.object(client, "discover_ancestor_pids", return_value=(777, [777, 100])), \
             patch.object(notify, "spawn_delivery") as spawn:
            self.hook("PreInvocation", conversationId="sub-1", lastUserInput="", transcriptPath=str(sub_transcript))
            self.hook("PreToolUse", conversationId="sub-1", lastUserInput="", transcriptPath=str(sub_transcript),
                      toolCall={"name": "ask_question", "args": {"question": "Pick?"}})
            self.hook("Stop", conversationId="sub-1", lastUserInput="", transcriptPath=str(sub_transcript))
            self.hook("Stop", conversationId="sub-1", lastUserInput="", transcriptPath=str(sub_transcript),
                      terminationReason="ERROR", error="boom")
            spawn.assert_not_called()
        # Large (>20 KiB) subagent first line is still detected cleanly without truncation bypass.
        big_sub = self.root / "big_subagent.jsonl"
        big_sub.write_text(
            json.dumps({
                "step_index": 0,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "content": "<SYSTEM_MESSAGE>\n[Message] sender=parent-123 content=" + ("x" * 24000),
            }) + "\n",
            encoding="utf-8",
        )
        self.assertTrue(notify.is_subagent_session({"transcriptPath": str(big_sub), "lastUserInput": ""}))
        # Parent live session must NOT have been evicted by the subagent sharing PID 777.
        self.assertEqual(client.lookup_live_session("parent-123")["agy_pid"], 777)
        self.assertEqual(client.lookup_live_session("sub-1"), {})
        # Explicit opt-in notifies subagents; non-empty lastUserInput or USER_EXPLICIT always notifies.
        self.cfg["notify_subagents"] = True
        self.save_config()
        with patch.object(notify, "spawn_delivery") as spawn:
            self.hook("Stop", conversationId="sub-1", lastUserInput="", transcriptPath=str(sub_transcript))
            spawn.assert_called_once()
        self.cfg["notify_subagents"] = False
        self.save_config()
        with patch.object(notify, "spawn_delivery") as spawn:
            self.hook("Stop", conversationId="cmd-user", lastUserInput="hi", transcriptPath=str(user_transcript))
            spawn.assert_called_once()

    def test_stale_or_buried_anchor_bumps_with_mention_and_question_preserves_tail(self):
        self.cfg["feishu"]["allowed_open_ids"] = ["ou_user123"]
        long_q = (
            "### 总体裁决\nStage 2B 三臂决战已全部完赛并触发终局 RED 止损。\n\n"
            + ("中间详细评测与消融对比数据说明段落。\n" * 60)
            + "\n### 下一步决策\n请你拍板选择后续路线：\n"
            + "- 选项 A：启动 V2 物理骨架。\n"
            + "- 选项 B：直接收窄 V1 声称。\n你倾向选 A 还是 B？"
        )
        # 1. Brand-new long question card preserves both opening & closing question and mentions user once.
        with patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "root-1"}) as send, \
             patch.object(client, "update_app_card", return_value={"ok": True}) as update, \
             patch.object(client, "reply_app_message_threaded", return_value={"ok": True, "message_id": "th-1"}) as reply:
            res = self.deliver_session("question", body=long_q)
            self.assertEqual(res["root_message_id"], "root-1")
            send.assert_called_once()
            update.assert_not_called()
            reply.assert_called_once()
            anchor_md = send.call_args.args[2]["elements"][0]["content"]
            thread_md = reply.call_args.args[2]["elements"][0]["content"]
            self.assertIn("<at id=ou_user123></at>", anchor_md)
            self.assertIn("总体裁决", anchor_md)
            self.assertIn("你倾向选 A 还是 B？", anchor_md)
            self.assertIn("已折叠进话题回复", anchor_md)
            # Do not double-mention in the immediate detail thread under a brand-new anchor.
            self.assertNotIn("<at id=ou_user123></at>", thread_md)
            # 2. Rapid follow-up question on the same unburied anchor patches in-place and mentions in thread reply.
            res2 = self.deliver_session("question", body="需要现在 push 吗？")
            self.assertEqual(res2["root_message_id"], "root-1")
            update.assert_called_once()
            self.assertIn("<at id=ou_user123></at>", reply.call_args.args[2]["elements"][0]["content"])
        # 3. Another session posts a newer anchor in the same group chat -> buries root-1.
        with patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "other-root"}):
            self.deliver_session("turn_done", conversation_id="other-conv", body="Other session update")
        # Default (anchor_bump_enabled=False): NEVER spawns a new top-level topic when buried or stale;
        # urgent questions and bg_completed patch root-1 in place and reply inside the same thread.
        entry = client.get_session_thread("example-chat", self.conv)
        entry["anchor_created_at"] = time.time() - 700
        client.save_session_thread("example-chat", self.conv, entry)
        with patch.object(client, "send_app_card", return_value={"ok": True, "message_id": "unexpected-root"}) as send, \
             patch.object(client, "update_app_card", return_value={"ok": True}) as update, \
             patch.object(client, "reply_app_message_threaded", side_effect=[
                 {"ok": True, "message_id": "th-q"}, {"ok": True, "message_id": "th-bg"}]) as reply:
            routine = self.deliver_session("turn_done", body="普通进度汇报")
            self.assertEqual(routine["root_message_id"], "root-1")
            send.assert_not_called()
            reply.assert_not_called()
            q_same = client.deliver_session_card(
                self.cfg, "tok", "example-chat", self.conv, str(self.project), "cmd-3", "Research",
                "Title", "等待你确认", "请确认是否继续？", "orange", "question", "Footer", bump_anchor=False)
            self.assertEqual(q_same["root_message_id"], "root-1")
            self.assertEqual(q_same["message_id"], "th-q")
            self.assertEqual(reply.call_args.args[1], "root-1")
            self.assertEqual(reply.call_args.args[2]["header"]["title"]["content"], "等待你确认 · 请确认是否继续？")
            self.assertNotIn("Title", reply.call_args.args[2]["header"]["title"]["content"])
            self.assertIn("<at id=ou_user123></at>", reply.call_args.args[2]["elements"][0]["content"])
            bg_same = client.deliver_session_card(
                self.cfg, "tok", "example-chat", self.conv, str(self.project), "cmd-3", "Research",
                "Title", "后台任务完成", "- [报告](file:///tmp/a.md) **全部测试通过**。", "blue", "turn_done", "Footer", bump_anchor=True)
            self.assertEqual(bg_same["root_message_id"], "root-1")
            self.assertEqual(bg_same["message_id"], "th-bg")
            self.assertEqual(reply.call_args.args[1], "root-1")
            self.assertEqual(reply.call_args.args[2]["header"]["title"]["content"], "后台任务完成 · 报告 全部测试通过。")
            self.assertNotIn("<at id=", reply.call_args.args[2]["elements"][0]["content"])
            send.assert_not_called()
            self.assertEqual(update.call_count, 3)
            self.assertEqual(reply.call_count, 2)
        # 4. Opt-in anchor_bump_enabled=True still bumps to a fresh root card when buried or stale.
        self.cfg["feishu"]["anchor_bump_enabled"] = True
        with patch.object(client, "send_app_card", side_effect=[
            {"ok": True, "message_id": "root-2"}, {"ok": True, "message_id": "root-3"}]) as send, \
             patch.object(client, "update_app_card", return_value={"ok": True}) as update, \
             patch.object(client, "reply_app_message_threaded", return_value={"ok": True, "message_id": "th-2"}) as reply:
            routine = self.deliver_session("turn_done", body="普通进度汇报")
            self.assertEqual(routine["root_message_id"], "root-1")
            update.assert_called_once()
            send.assert_not_called()
            bumped = client.deliver_session_card(
                self.cfg, "tok", "example-chat", self.conv, str(self.project), "cmd-3", "Research",
                "Title", "Sub", "请确认是否继续？", "orange", "question", "Footer", bump_anchor=False)
            self.assertEqual(bumped["root_message_id"], "root-2")
            self.assertEqual(send.call_count, 1)
            self.assertIn("<at id=ou_user123></at>", send.call_args.args[2]["elements"][0]["content"])
            reply.assert_not_called()
            # Old root-1 route remains routable.
            self.assertEqual(client.lookup_message_route("root-1")["conversation_id"], self.conv)
            # Stale anchor (>= anchor_bump_seconds) with bump_anchor=True bumps even for turn_done (no @mention).
            entry = client.get_session_thread("example-chat", self.conv)
            entry["anchor_created_at"] = time.time() - 700
            client.save_session_thread("example-chat", self.conv, entry)
            bg_done = client.deliver_session_card(
                self.cfg, "tok", "example-chat", self.conv, str(self.project), "cmd-3", "Research",
                "Title", "后台任务完成", "全部测试通过。", "blue", "turn_done", "Footer", bump_anchor=True)
            self.assertEqual(bg_done["root_message_id"], "root-3")
            self.assertEqual(send.call_count, 2)
            self.assertNotIn("<at id=", send.call_args.args[2]["elements"][0]["content"])
        self.cfg["feishu"].pop("anchor_bump_enabled", None)
        # 5. DM chat (ou_...) and mention_on_urgent=False omit <at>.
        self.assertEqual(client.urgent_mention_prefix(self.cfg, "ou_direct", "question"), "")
        self.cfg["feishu"]["mention_on_urgent"] = False
        self.assertEqual(client.urgent_mention_prefix(self.cfg, "example-chat", "question"), "")
        # 6. preserve_tail code-fence balancing when excerpt cuts mid-codeblock before a second fenced block.
        fenced_q = (
            "### 结论\n前面是概览。\n```python\n"
            + ("print('middle line')\n" * 40)
            + "```\n接下来是说明与命令：\n```bash\necho ok\n```\n请确认是否执行？"
        )
        fenced_sum, was_fsum = client.make_anchor_summary(fenced_q, max_chars=420, max_bytes=2000,
                                                          has_thread_detail=True, preserve_tail=True)
        self.assertTrue(was_fsum)
        self.assertEqual(fenced_sum.count("```") % 2, 0)
        self.assertIn("请确认是否执行？", fenced_sum)
        self.assertLessEqual(len(fenced_sum), 420)
        # Tiny max_chars falls back cleanly to head-only within bounds.
        tiny_sum, was_tsum = client.make_anchor_summary(fenced_q, max_chars=120, max_bytes=400,
                                                        has_thread_detail=True, preserve_tail=True)
        self.assertTrue(was_tsum)
        self.assertLessEqual(len(tiny_sum), 120)

    def test_session_title_format_project_first_without_cmd_id_and_db_fallback(self):
        # 1. Registered commander: "<project> · <title>" with no "Agy ..." prefix and no "cmd-N".
        self.assertEqual(notify.commander_label(str(self.project), self.conv), "project · Research")
        self.assertNotIn("cmd-3", notify.commander_label(str(self.project), self.conv))
        # 2. Unregistered session falls back to CLI conversation_summaries.db title.
        client.AGY_HOME.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(client.AGY_HOME / "conversation_summaries.db") as db:
            db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT)")
            db.execute("INSERT INTO conversation_summaries VALUES (?, ?)", ("adhoc-conv", "large  protein\ntest"))
        self.assertEqual(notify.commander_label(str(self.project), "adhoc-conv"), "project · large protein test")
        # 3. Commander with empty title also falls back to DB title; otherwise project name only.
        self.write_workflow([{"id": "cmd-9", "title": "", "role": "main", "status": "active", "conversation_id": "adhoc-conv"}])
        self.assertEqual(notify.commander_label(str(self.project), "adhoc-conv"), "project · large protein test")
        self.assertEqual(notify.commander_label(str(self.project), "unknown-conv"), "project")
        self.assertEqual(notify.commander_label("", "adhoc-conv"), "Antigravity · large protein test")
        self.assertEqual(notify.commander_label("", "unknown-conv"), "Antigravity")
        # 4. In-thread reply title strips markdown noise, truncates long text, and falls back cleanly.
        self.assertEqual(client._thread_reply_title("本轮完成", "```python\nprint('ok')\n```", "proj"), "本轮完成 · print('ok')")
        long_title = client._thread_reply_title("等待确认", "很长的正文内容" * 10, "proj")
        self.assertTrue(long_title.startswith("等待确认 · ") and long_title.endswith("…"))
        self.assertLessEqual(len(long_title), 45)
        self.assertEqual(client._thread_reply_title("", "", "proj · title"), "proj · title")


if __name__ == "__main__":
    unittest.main()
