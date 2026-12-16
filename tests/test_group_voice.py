import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import group_tools
import group_voice
from test_group import VIDEO, message
from test_pinned_tools import BOUND, MODEL

from group_mode import GroupBot


def note(user=8, group=-10, kind="supergroup", target=55, duration=5, size=6000):
    msg = message(
        "",
        user=user,
        group=group,
        kind=kind,
        voice=dict(file_id="voice-file", duration=duration, file_size=size),
        reply_to_message={"from": {"id": target}},
    )
    del msg["message"]["text"]
    return msg


class VoiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch("group_mode.TG"):
            b = GroupBot(
                dict(BOUND, shared_group_id=-10, voice_enabled=True), Mock(), Path(tmp.name) / "offset"
            )
        self.addCleanup(b.http.close)
        b.username, b.bot_id = "testbot", 55
        b.catalog.models = [MODEL]
        b.tg.download.return_value = b"OggS synthetic note"
        self.b = b

    def take(self):
        m, job = self.b.jobs.get_nowait()
        try:
            m.process(*job)
        finally:
            m.finish_job()
            self.b.jobs.task_done()

    def test_bound_replies_only(self):
        for msg in (
            note(group=8, kind="private"),
            note(group=-11),
            note(target=42),
            note(kind="channel"),
            note(duration=121),
            note(size=21 * 1024 * 1024),
        ):
            self.b.handle(msg)
        self.assertTrue(self.b.jobs.empty())
        self.b.tg.download.assert_not_called()
        self.b.handle(message("/voice@TestBot"))
        self.assertTrue(self.b.out.q[-1]["markup"]["force_reply"])
        self.assertIn("普通话", self.b.out.q[-1]["text"])

    def test_chat_model_required(self):
        self.b.catalog.models = [VIDEO]
        self.b.shared.select(VIDEO)
        self.addCleanup(self.b.shared.studio.client.http.close)
        self.b.handle(note())
        self.assertTrue(self.b.jobs.empty())
        self.assertFalse(self.b.shared.studio.cards)

    def test_shared_voice_turn_and_text_only_followup(self):
        seen = []

        async def respond(runner, model, command, text):
            seen.append((runner.voice_language, command, text, list(runner.history)))
            return "下午好。" if runner.voice_language == "zh" else "Hi!"

        with (
            patch("group_voice.transcribe", return_value=("你好", "zh")) as stt,
            patch("group_voice.synthesize", return_value=b"OggS-out") as tts,
            patch.object(group_tools.GroupTools, "run", respond),
        ):
            self.b.handle(note())
            self.b.tg.download.assert_not_called()
            self.take()
            self.assertEqual(seen[0][:3], ("zh", "ask", "你好"))
            self.assertEqual(self.b.shared.ui.history[0]["content"], "你好")
            self.assertNotIn("voice-file", repr(self.b.shared.ui.last_job))
            self.assertEqual(self.b.out.q[-1]["method"], "sendVoice")
            self.b.out._msg(self.b.out.q.popleft())
            self.b.out._msg(self.b.out.q.popleft())
            kwargs = self.b.tg.call.call_args.kwargs
            self.assertEqual(kwargs["files"]["voice"], ("answer.ogg", b"OggS-out", "audio/ogg"))
            self.assertEqual(kwargs["reply_parameters"]["message_id"], 42)
            self.assertEqual(kwargs["chat_id"], -10)
            self.b.handle(message("/retry", user=9))
            self.take()
            stt.assert_called_once()
            self.assertEqual(tts.call_count, 2)
            self.b.handle(message("/ask continue", user=7))
            self.take()
            self.assertIsNone(seen[-1][0])
            self.assertEqual(seen[-1][3][0]["content"], "你好")
            self.assertEqual(tts.call_count, 2)
            self.assertFalse(self.b.shared.busy)

    def test_transcript_is_never_a_command(self):
        with (
            patch("group_voice.transcribe", return_value=("/stop", "en")),
            patch("group_voice.synthesize", return_value=b"audio"),
            patch.object(group_tools.GroupTools, "run", return_value="ok") as run,
        ):
            self.b.handle(note())
            self.take()
            self.assertEqual(run.await_args.args[-1], "/stop")
            self.assertFalse(self.b.shared.cancel.is_set())

    def test_unreadable_note(self):
        with (
            patch("group_voice.transcribe", side_effect=group_voice.SpeechError(group_voice.UNREADABLE)),
            patch.object(group_tools.GroupTools, "run") as run,
        ):
            self.b.handle(note())
            self.take()
            run.assert_not_called()
            self.assertFalse(self.b.shared.ui.history)
            self.assertIn("没听清", self.b.out.q[-1]["text"])

    def test_spoken_typed_answer_and_failed_synthesis(self):
        with (
            patch.object(group_tools.GroupTools, "run", return_value="Written reply"),
            patch("group_voice.synthesize", side_effect=TimeoutError) as speak,
        ):
            self.b.handle(message("/voice how are you?"))
            self.take()
            self.b.tg.download.assert_not_called()
            self.assertEqual(speak.call_args.args[1], "en")
            self.assertIn("Written reply", self.b.out.q[-2]["text"])
            self.assertIn("Voice unavailable", self.b.out.q[-1]["text"])

    def test_media_validation_and_cancel(self):
        flag = threading.Event()
        with self.assertRaises(group_voice.SpeechError):
            group_voice.transcribe(b"bad input", flag)
        flag.set()
        with self.assertRaises(InterruptedError):
            group_voice.transcribe(b"OggS test", flag)
        with self.assertRaises(InterruptedError):
            group_voice.synthesize("This should never run", "en", flag)
