"""Synthetic Telegram updates only. Never use a real token or account in fixtures."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from group_mode import GroupBot, digest, enroll, validate

PENDING = dict(
    token="test",
    api_base="https://example.invalid",
    chat_id=7,
    group_id=0,
    group_only=True,
    bind_hash=digest("sample"),
    pair_code="",
    coding_tools=False,
    h3_lora="test.safetensors",
)
BIND = "/bind@TestBot sample"
CHAT = {"id": "a", "base": "http://127.0.0.1:8000/v1"}
VIDEO = {"id": "comfy:h3", "kind": "comfy", "base": "http://127.0.0.1:8188"}


def message(text, user=7, group=-10, kind="group", **extra):
    return {
        "message": {
            "chat": {"id": group, "type": kind},
            "message_id": 42,
            "text": text,
            "from": {"id": user, "is_bot": False},
            **extra,
        }
    }


def button(data, user=7, group=-10):
    return {
        "callback_query": {
            "message": message("", group=group)["message"],
            "id": "q",
            "from": {"id": user, "is_bot": False},
            "data": data,
        }
    }


class GroupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "group-offset"
        self.save = Mock()
        self.bot = self.new_bot(PENDING.copy())

    def new_bot(self, cfg):
        with patch("group_mode.TG"):
            b = GroupBot(cfg, self.save, self.path)
        self.addCleanup(b.http.close)
        b.username, b.bot_id = "testbot", 55
        b.catalog.models = [CHAT, VIDEO]
        return b

    def bind(self):
        self.bot.handle(message(BIND))
        self.assertEqual(self.bot.chat, -10)
        self.bot.out.q.clear()
        self.bot.out.fast.clear()

    def choose(self, user, index):
        b = self.bot
        b.handle(message("/model@TestBot", user))
        data = b.out.q[-1]["markup"]["inline_keyboard"][index][0]["callback_data"]
        b.handle(button(data, user))
        return b.members[user]

    def test_cli_enrollment_disables_tools_and_saves_only_digest(self):
        cfg = dict(PENDING, group_only=False, coding_tools=True, bind_hash="")
        with patch("group_mode.TG") as tg, patch("builtins.print") as output:
            tg.return_value.call.return_value = {"username": "TestBot", "can_join_groups": True}
            enroll(cfg, self.save)
            cmd = output.call_args.args[0]
        updated = self.save.call_args.args[0]
        self.assertTrue(updated["group_only"])
        self.assertFalse(updated["coding_tools"])
        self.assertEqual(updated["bind_hash"], digest(cmd.split()[1]))
        self.assertNotIn(cmd.split()[1], str(updated))

    def test_closed_until_explicit_owner_binding(self):
        for u in (
            message(BIND, 8),
            message(BIND, group=7, kind="private"),
            message(BIND, kind="channel"),
            message(BIND, kind="private"),
            message(BIND, sender_chat={"id": -10}),
            message(BIND, forward_origin={"type": "user"}),
            message(BIND, via_bot={"id": 9}),
            message("/bind@OtherBot sample"),
            message("/bind@TestBot other"),
            message("/model"),
            button("pick:sample"),
            {"edited_message": message(BIND)["message"]},
        ):
            self.bot.handle(u)
        self.save.assert_not_called()
        self.assertFalse(self.bot.chat or self.bot.members or self.bot.out.fast or self.bot.out.q)

    def test_owner_and_admin_share_one_binding(self):
        for first, second in ((7, 8), (8, 7)):
            with self.subTest(first=first):
                b = self.new_bot(dict(PENDING, bind_admin_ids=[8]))
                for update in (
                    message(BIND, user=9),
                    message("/bind@TestBot invalid", user=8),
                    message(BIND, user=8, kind="private", group=8),
                    message(BIND, user=8, sender_chat={"id": -10}),
                    message(BIND, user=8, forward_origin={"type": "user"}),
                ):
                    b.handle(update)
                self.assertFalse(b.chat or b.out.q)
                b.handle(message(BIND, user=first))
                self.assertEqual(b.chat, -10)
                self.assertEqual(b.cfg["chat_id"], 7)
                self.assertEqual(b.cfg["bind_hash"], "")
                self.assertEqual(b.cfg["bind_admin_ids"], [8])
                restored = self.new_bot(b.cfg)
                restored.handle(message(BIND, user=second, group=-20))
                restored.handle(message("/help", user=8, kind="private", group=8))
                restored.handle(message("/model", user=8, group=-20))
                self.assertEqual(restored.chat, -10)
                self.assertFalse(restored.members or restored.out.q)

    def test_invalid_binding_admin_configuration_fails_closed(self):
        for admins in (8, "8", [True], [0], [-10], [8, "9"], None):
            with self.subTest(admins=admins), self.assertRaises(ValueError):
                validate(dict(PENDING, bind_admin_ids=admins))

    def test_failed_save_stays_closed(self):
        self.save.side_effect = OSError
        with self.assertRaises(OSError):
            self.bot.handle(message(BIND))
        self.assertFalse(self.bot.chat or self.bot.out.q)
        self.assertTrue(self.bot.cfg["bind_hash"])

    def test_supergroup_restart_replay_and_other_chats(self):
        self.bot.handle(message(BIND, kind="supergroup"))
        config = self.save.call_args.args[0]
        self.assertEqual(config["bind_hash"], "")
        self.bot.state["offset"] = 123
        self.bot.save_state()
        b = self.new_bot(config)
        self.assertEqual(b.state, {"offset": 123})
        for u in (
            message(BIND, group=-99),
            message(BIND),
            message("/model", group=-99),
            message("/model", group=7, kind="private"),
            button("pick:x", group=-99),
            message("/model", kind="channel"),
            message("/model@OtherBot"),
            message("/cd"),
            message("/export"),
            message("!pwd"),
            message("ambient"),
            message("/ask hello", **{"from": {"id": 9, "is_bot": True}}),
            {"stopped_message_generation": {"chat": {"id": -10}}},
        ):
            b.handle(u)
        self.save.assert_called_once()
        self.assertFalse(b.members or b.out.fast or b.out.q)
        b.handle(message("/help", user=8, kind="supergroup"))
        self.assertEqual(len(b.out.q), 1)
        b.out._msg(b.out.q.popleft())
        self.assertEqual(b.tg.call.call_args.kwargs["chat_id"], -10)

    def test_private_or_malformed_config_cannot_start_group_runner(self):
        for changes in (
            dict(coding_tools=True),
            dict(group_id=7),
            dict(group_id=-7),
            dict(bind_hash=""),
            dict(chat_id=0),
            dict(group_only=False),
        ):
            with self.assertRaises(ValueError):
                validate(dict(PENDING, **changes))
        with self.assertRaises(ValueError):
            self.new_bot(dict(PENDING, group_only=False, bind_hash=""))

    def test_sender_owned_picker_cards_seed_and_cancel(self):
        self.bind()
        a = self.choose(8, 1)
        self.addCleanup(a.studio.client.http.close)
        b = self.choose(9, 0)
        self.bot.handle(message("/ask abstract waves", 8))
        card = next(iter(a.studio.cards.values()))

        def tap(suffix, user=8):
            self.bot.handle(button(f"{a.nonce}:c:{card['id']}:{suffix}", user))

        tap("lora", 9)
        tap("size:999999x999999")
        self.assertFalse(card["lora"])
        self.assertEqual(card["size"], [384, 256])
        tap("lora")
        tap("strength:up")
        tap("pg:seed")
        tap("seed:type")
        self.bot.handle(message("/ask 123456", 8))
        tap("go")
        self.assertTrue(a.busy)
        self.assertFalse(b.busy)
        _, (_, spec) = self.bot.jobs.get_nowait()
        self.assertEqual((spec["lora"], spec["strength"], spec["seed"]), (True, 1.1, 123456))
        self.bot.handle(message("/stop", 9))
        self.bot.handle(message("/stop", 8, group=-77))
        self.assertFalse(a.cancel.is_set())
        self.bot.handle(message("/stop", 8))
        self.assertTrue(a.cancel.is_set())

    def test_chat_is_stateless_tool_free_and_uses_selected_endpoint(self):
        self.bind()
        a = self.choose(9, 0)
        self.bot.handle(message("hello", 9, reply_to_message={"from": {"id": 55}}))
        self.bot.handle(message("/ask duplicate", 9))
        self.assertEqual(self.bot.jobs.qsize(), 1)
        _, job = self.bot.jobs.get_nowait()
        self.bot.catalog.models.reverse()
        with patch.object(self.bot.http, "post") as post:
            post.return_value.json.return_value = {
                "choices": [{"message": {"tool_calls": [{}], "content": "ok"}}]
            }
            a.process(*job)
            post.assert_called_once_with(
                CHAT["base"] + "/chat/completions",
                json={"model": "a", "messages": [{"role": "user", "content": "hello"}], "stream": False},
                timeout=300,
            )
            self.assertEqual(self.bot.out.q[-1]["reply_to"], 42)
            self.bot.catalog.models = [VIDEO]
            a.process(*job)
            post.assert_called_once()
