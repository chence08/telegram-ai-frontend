"""Cross-sender tests for the workstation's single shared session."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import group_tools
from test_group import VIDEO, button, message
from test_pinned_tools import BOUND, MODEL

from discovery import model_key
from group_mode import GroupBot, validate


class SharedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "offset"
        self.b = self.bot()
        self.s = self.b.shared

    def bot(self):
        with patch("group_mode.TG"):
            b = GroupBot(dict(BOUND, shared_group_id=-10), Mock(), self.path)
        self.addCleanup(b.http.close)
        b.catalog.models = [MODEL]
        b.username, b.bot_id = "testbot", 55
        return b

    def tap(self, suffix, uid, group=-10, markup=None):
        markup = markup or self.b.out.q[-1]["markup"]
        data = next(
            k["callback_data"]
            for row in markup["inline_keyboard"]
            for k in row
            if k["callback_data"].endswith(suffix)
        )
        update = button(data, uid, group)
        update["callback_query"]["message"]["reply_markup"] = markup
        self.b.handle(update)

    def take(self):
        member, job = self.b.jobs.get_nowait()
        self.assertIs(member, self.s)
        try:
            member.process(*job)
        finally:
            member.finish_job()
            self.b.jobs.task_done()

    def test_universal_select_and_buttons(self):
        self.b.catalog.models = [MODEL, VIDEO]
        self.b.handle(message("/model", 7))
        self.tap("pick:" + model_key(MODEL), 8)
        self.assertEqual(self.s.model(), MODEL)
        self.assertIn("Shared group settings", self.b.out.q[-1]["text"])
        self.tap("ui:thinking", 9)
        self.tap("ui:effort", 8)
        self.tap("ui:effort=max", 10)
        self.tap("ui:settings", 7)
        self.tap("ui:tools", 11)
        self.tap("ui:tool=browse", 9)
        self.assertFalse(self.s.ui.thinking)
        self.assertEqual(self.s.ui.effort(), "max")
        self.assertNotIn("browse", self.s.ui.allowed)
        self.assertFalse(self.b.members)
        fresh = self.bot().shared
        self.assertEqual(fresh.preferences(), self.s.preferences())
        self.assertFalse(fresh.ui.history)
        self.assertEqual(self.b.prefs_path.stat().st_mode & 0o777, 0o600)

    def test_sequential_context_and_second_user_new_chat(self):
        seen = []

        async def fake(r, model, cmd, text):
            seen.append((text, [x.copy() for x in r.history]))
            return "answer to " + text

        with patch.object(group_tools.GroupTools, "run", fake):
            self.b.handle(message("/ask first", 8))
            self.b.handle(message("follow up", 9, reply_to_message={"from": {"id": 55}}))
            self.assertEqual(self.b.jobs.qsize(), 2)
            self.take()
            self.assertTrue(self.s.busy)
            self.take()
            self.assertFalse(self.s.busy)
            self.assertEqual([x["content"] for x in seen[1][1]], ["first", "answer to first"])
            self.assertNotIn("first", self.b.prefs_path.read_text())
            self.b.handle(message("/new", 10))
            self.b.handle(message("/ask final", 8))
            self.take()
            self.assertEqual(seen[-1], ("final", []))

    def test_cancel_current_preserve_next(self):
        self.b.handle(message("/ask first", 8))
        self.b.handle(message("/ask second", 9))
        self.s.ui.begin(42)
        self.tap("ui:stop=" + self.s.ui.turn, 10)
        self.assertTrue(self.s.cancel.is_set())
        self.take()
        self.assertFalse(self.s.cancel.is_set())
        self.assertTrue(self.s.busy)
        with patch.object(group_tools.GroupTools, "run", return_value="ok"):
            self.take()
        self.assertEqual(self.s.ui.history[0]["content"], "second")

    def test_shared_media_card(self):
        self.b.catalog.models = [MODEL, VIDEO]
        self.b.handle(message("/model", 8))
        self.tap("pick:" + model_key(VIDEO), 9)
        self.addCleanup(self.s.studio.client.http.close)
        self.b.handle(message("/ask abstract blue sky", 10))
        c = next(iter(self.s.studio.cards.values()))
        self.tap(":lora", 11)
        self.tap(":strength:up", 12)
        self.tap(":pg:seed", 13)
        self.tap(":seed:type", 14)
        self.b.handle(message("/ask 4567", 15))
        self.assertEqual((c["lora"], c["strength"], c["seed"]), (True, 1.1, 4567))

    def test_group_guard_and_offline_selection(self):
        with self.assertRaises(ValueError):
            validate(dict(BOUND, shared_group_id=-11))
        self.b.handle(message("/settings", 8))
        markup = self.b.out.q[-1]["markup"]
        self.tap("ui:thinking", 8, -11, markup)
        self.b.handle(message("/thinking", 7, 7, "private"))
        self.b.handle(message("/ask foreign", 8, -11))
        self.assertTrue(self.s.ui.thinking)
        self.b.catalog.models = [dict(MODEL, base="http://127.0.0.1:9000/v1")]
        self.b.handle(message("/ask another", 9))
        self.assertTrue(self.b.jobs.empty())
        self.assertEqual(self.s.selected, model_key(MODEL))
