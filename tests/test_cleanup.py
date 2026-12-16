"""Exercise local chat deletion using synthetic updates, speech and Telegram delivery."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import group_tools
from test_group import button, message
from test_group_voice import note
from test_pinned_tools import BOUND, MODEL

from group_mode import GroupBot
from telegram_io import TGError


class CleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch("group_mode.TG"):
            self.bot = GroupBot(
                dict(BOUND, shared_group_id=-10, voice_enabled=True), Mock(), Path(tmp.name) / "offset"
            )
        self.addCleanup(self.bot.http.close)
        self.bot.catalog.models = [MODEL]
        self.bot.username, self.bot.bot_id = "testbot", 55
        self.bot.tg.download.return_value = b"OggS synthetic input"
        self.member = self.bot.shared
        self.ui = self.member.ui
        self.out = self.bot.out

    def take(self):
        member, job = self.bot.jobs.get_nowait()
        try:
            member.process(*job)
        finally:
            member.finish_job()
            self.bot.jobs.task_done()

    def tap(self, action, group=-10, markup=None):
        markup = markup or self.out.q[-1]["markup"]
        control = next(
            key["callback_data"]
            for row in markup["inline_keyboard"]
            for key in row
            if key["callback_data"].endswith(":ui:" + action)
        )
        update = button(control, user=9, group=group)
        update["callback_query"]["message"]["reply_markup"] = markup
        self.bot.handle(update)

    def voice_turn(self, transcript="private-transcript", result="private-answer"):
        async def respond(runner, model, command, text):
            runner.ui.progress("Working", thought="private-reasoning", force=True)
            return result

        with (
            patch("group_voice.transcribe", return_value=(transcript, "en")),
            patch("group_voice.synthesize", return_value=b"OggS " + transcript.encode()),
            patch.object(group_tools.GroupTools, "run", respond),
        ):
            self.bot.handle(note())
            self.take()

    def test_delete_drops_transcript_retry_preview_export_and_split_reply(self):
        self.voice_turn(result="private-answer " * 900)
        sid = self.ui.current
        prefs = self.member.preferences()
        self.assertGreater(sum(bool(op.get("part")) for op in self.out.q), 1)
        self.assertEqual(self.out.q[-1]["method"], "sendVoice")
        self.assertIsNotNone(self.ui.last_job)
        self.tap("reason=" + self.ui.turn + ".0", markup=self.out.q[-2]["markup"])
        self.assertIn("private-reasoning", self.out.q[-1]["text"])
        self.bot.handle(message("/export"))
        self.tap("confirm=" + sid)
        self.assertTrue(any(op.get("method") == "sendDocument" for op in self.out.q))
        self.bot.handle(message("/chats"))
        picker = self.out.q[-1]
        self.bot.handle(message("/delete@TestBot"))
        self.assertIsNot(self.out.q[-1], picker)
        self.assertIn("private-transcript", repr(self.out.q[-1]["markup"]))
        self.tap("del=" + sid)
        self.assertNotIn(sid, self.ui.chats)
        self.assertFalse(self.ui.history)
        self.assertFalse(self.ui.thought)
        self.assertIsNone(self.ui.last_job)
        self.assertIsNone(self.ui.live)
        self.assertEqual(self.member.preferences(), prefs)
        self.assertNotIn("private-", repr(self.out.q))
        self.assertNotIn("private-", self.bot.prefs_path.read_text())
        self.bot.handle(message("/retry"))
        self.assertTrue(self.bot.jobs.empty())
        self.assertFalse(any(op["op"] == "delete" for op in self.out.q))
        self.bot.tg.call.assert_not_called()

    def test_delete_older_chat_preserves_current_voice_turn_and_rejects_foreign_group(self):
        self.voice_turn()
        old = self.ui.current
        self.bot.handle(message("/new"))
        self.voice_turn("retained-note", "retained-answer")
        current = self.ui.current
        retry = self.ui.last_job
        size = len(self.out.q)
        self.bot.handle(message("/delete", group=-11))
        self.assertEqual(len(self.out.q), size)
        self.bot.handle(message("/delete"))
        self.tap("del=" + old, group=-11)
        self.assertIn(old, self.ui.chats)
        self.tap("del=" + old)
        self.assertNotIn(old, self.ui.chats)
        self.assertEqual(current, self.ui.current)
        self.assertEqual(self.ui.history[0]["content"], "retained-note")
        self.assertEqual(self.ui.last_job, retry)
        self.assertNotIn("private-transcript", repr(self.out.q))
        self.assertNotIn("private-answer", repr(self.out.q))
        self.assertIn(b"OggS retained-note", [op.get("data") for op in self.out.q])

    def test_delete_skips_all_waiting_voice_work_then_accepts_fresh_prompt(self):
        sid = self.ui.current
        self.bot.handle(note())
        self.bot.handle(note(user=9))
        self.assertEqual(self.member.pending, 2)
        self.bot.handle(message("/delete"))
        self.tap("del=" + sid)
        self.take()
        self.assertTrue(self.member.cancel.is_set())
        self.take()
        self.assertFalse(self.member.cancel.is_set())
        self.assertFalse(self.member.busy)
        self.assertNotIn(sid, self.ui.chats)
        self.bot.tg.download.assert_not_called()
        self.voice_turn("fresh-question", "fresh-answer")
        self.assertEqual([turn["content"] for turn in self.ui.history], ["fresh-question", "fresh-answer"])

    def test_delete_while_synthesizing_revokes_the_whole_turn(self):
        sid = self.ui.current

        def interrupt(result, lang, cancel):
            self.bot.handle(message("/delete"))
            self.tap("del=" + sid)
            return b"OggS private-audio"

        with (
            patch("group_voice.transcribe", return_value=("private-transcript", "en")),
            patch("group_voice.synthesize", side_effect=interrupt) as synthesize,
            patch.object(group_tools.GroupTools, "run", return_value="private-answer"),
        ):
            self.bot.handle(note())
            self.take()
        synthesize.assert_called_once()
        self.assertNotIn(sid, self.ui.chats)
        self.assertFalse(self.ui.history)
        self.assertIsNone(self.ui.last_job)
        self.assertFalse(self.member.busy)
        self.assertNotIn("private-", repr(self.out.q))

    def test_delete_during_upload_prevents_rate_limit_retry(self):
        self.voice_turn()
        upload = self.out.q.pop()
        self.assertEqual(upload["method"], "sendVoice")

        def reject(method, **kwargs):
            self.assertEqual(method, "sendVoice")
            self.bot.handle(message("/delete"))
            self.tap("del=" + self.ui.current)
            raise TGError(429, "retry later", 2)

        self.bot.tg.call.side_effect = reject
        self.out._msg(upload)
        self.assertNotIn("private-", repr(self.out.q))
        self.out._msg(upload)
        self.bot.tg.call.assert_called_once()

    def test_cannot_reopen_picker_while_transcripts_are_being_cleared(self):
        self.voice_turn()
        self.bot.handle(note())
        self.bot.handle(message("/delete"))
        self.tap("del=" + self.ui.current)
        self.bot.handle(message("/delete"))
        self.assertNotIn("private-", repr(self.out.q))
        self.take()
        self.assertFalse(self.ui.history)
        self.assertFalse(self.ui.started)

    def test_discard_also_revokes_fallbacks_and_replacements(self):
        from telegram_io import MsgRef

        for error in [TGError(400, "not found"), TGError(400, "parse error"), TGError(503, "busy")]:
            with self.subTest(code=error.code, reason=error.desc):
                self.ui.new_chat()
                live = MsgRef(44, scope=self.ui.scope)
                self.out.answer(live, ["private-first " * 500, "private-second"], None, 42)
                self.bot.tg.call.side_effect = error
                self.out._msg(self.out.q.popleft())
                self.assertGreaterEqual(len(self.out.q), 2)
                self.ui.drop_chat(self.ui.current)
                self.assertFalse(self.out.q)
                self.out.edit(live, "private-late")
                self.out.answer(live, ["private-after-delete", "stale"], None, 42)
                self.assertFalse(self.out.q)

    def test_late_progress_does_not_overwrite_final_answer(self):
        self.ui.begin(42)
        live = self.ui.live
        self.ui.finish("complete answer", 42)
        self.out.edit(live, "stale progress")
        self.assertEqual(len(self.out.q), 1)
        self.assertEqual(self.out.q[0]["text"], "complete answer")
