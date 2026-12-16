import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree

from group_tools import GroupTools

import tg_render as R
from telegram_io import MsgRef, Outbox, TGError

BUTTONS = {"inline_keyboard": [[{"text": "Retry", "callback_data": "retry"}]]}


class PageTests(unittest.TestCase):
    def test_lossless_formatted_splits(self):
        fence = chr(96) * 3
        for name, source in {
            "long-list": "1. x\n" * 980,
            "nested": "> **" + ("many *words* and 🍵 & <> " * 900) + "end**",
            "table": "|a|b|\n|---|---|\n|" + ("a" * 180) + "|1|\n" + ("|x|2|\n" * 300),
            "code": fence + "python\n" + "s='🍵 & <test>'\n" * 1000 + fence,
            "one-line": "🪷" * 17501 + "END",
            "links": "[documentation](https://example.org/a?b=1&c=2) " * 400,
            "mixed": "📝 東京 مرحبا\n\n" * 2200,
        }.items():
            with self.subTest(name=name):
                pages = R.answer_pages(source)
                self.assertGreater(len(pages), 1)
                self.assertEqual("".join(R.strip_tags(p) for p in pages), R.strip_tags(R.render(source)))
                for page in pages:
                    self.assertLessEqual(R.vis_len(page), 3500)
                    ElementTree.fromstring("<root>" + page + "</root>")
        self.assertIn("980. x", R.strip_tags(R.answer_pages("1. x\n" * 980)[-1]))

    def test_raw_fallback_and_short_answer(self):
        self.assertEqual(R.answer_pages("**hello**"), ["<b>hello</b>"])
        self.assertEqual(R.answer_pages("---"), ["──────────"])
        self.assertEqual(R.answer_pages("   "), ["No text returned."])
        note = GroupTools.checked_result({"content": "partial"}, "length")
        self.assertTrue(note["content"].startswith("partial\n\n"))
        self.assertIn("output limit", note["content"])


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.tg = Mock()
        self.tg.call.return_value = {"message_id": 5}
        self.out = Outbox(SimpleNamespace(tg=self.tg, chat=-42))

    def drain(self):
        for _ in range(100):
            if not self.out.q:
                return
            self.out._msg(self.out.q.popleft())
        self.fail("Unexpected delivery loop")

    def test_order_and_buttons(self):
        preview = self.out.send("Starting", BUTTONS, reply_to=99)
        self.drain()
        self.tg.reset_mock()
        self.out.edit(preview, "still writing", BUTTONS)
        parts = R.answer_pages("1. x\n" * 980)
        self.out.answer(preview, parts, BUTTONS, 99)
        self.out.send("next request")
        self.drain()
        calls = self.tg.call.call_args_list
        self.assertEqual([c.args[0] for c in calls], ["editMessageText", "sendMessage", "sendMessage"])
        self.assertIn("Part 1/2", calls[0].kwargs["text"])
        self.assertNotIn("reply_markup", calls[0].kwargs)
        self.assertIn("Part 2/2", calls[1].kwargs["text"])
        self.assertIn("980. x", calls[1].kwargs["text"])
        self.assertEqual(calls[1].kwargs["reply_markup"], BUTTONS)
        self.assertEqual(calls[1].kwargs["reply_parameters"]["message_id"], 99)
        self.assertEqual(calls[-1].kwargs["text"], "next request")

    def test_unsent_preview_replaced_and_retry_preserves_order(self):
        preview = self.out.send("preview", BUTTONS, reply_to=7)
        self.out.answer(preview, ["aaa", "bbb"], BUTTONS, 7)
        self.tg.call.side_effect = [
            TGError(429, "slow", 2),
            TGError(503, "temporary"),
            {"message_id": 1},
            {"message_id": 2},
        ]
        self.drain()
        self.assertEqual(
            [c.kwargs["text"].splitlines()[-1] for c in self.tg.call.call_args_list], ["aaa"] * 3 + ["bbb"]
        )
        self.assertTrue(all(c.args[0] == "sendMessage" for c in self.tg.call.call_args_list))

    def test_disappearing_preview(self):
        self.out.answer(MsgRef(44), ["first", "second"], BUTTONS, 13)
        self.tg.call.side_effect = [
            TGError(400, "message to edit not found"),
            {"message_id": 7},
            {"message_id": 8},
        ]
        self.drain()
        self.assertEqual(
            [c.args[0] for c in self.tg.call.call_args_list],
            ["editMessageText", "sendMessage", "sendMessage"],
        )
        self.assertIn("first", self.tg.call.call_args_list[1].kwargs["text"])

    def test_plain_retry_keeps_entire_tail(self):
        source = ("A < B 🍵 & C\n" * 1200) + "FINAL"
        self.out.send("<pre>" + R.esc(source) + "</pre>", BUTTONS, reply_to=42)
        self.tg.call.side_effect = [TGError(400, "message is too long")] + [
            {"message_id": n} for n in range(10)
        ]
        self.drain()
        calls = self.tg.call.call_args_list[1:]
        self.assertEqual("".join(c.kwargs["text"] for c in calls), source)
        self.assertTrue(all("parse_mode" not in c.kwargs and R.u16(c.kwargs["text"]) <= 4096 for c in calls))
        self.assertTrue(all("reply_markup" not in c.kwargs for c in calls[:-1]))
        self.assertEqual(calls[-1].kwargs["reply_markup"], BUTTONS)

    def test_rejected_markup_keeps_number_and_final_controls(self):
        self.out.answer(MsgRef(1), ["<b>" + "🍵" * 1750 + "</b>", "last"], BUTTONS, 15)
        self.tg.call.side_effect = [
            TGError(400, "can't parse entities"),
            {"message_id": 1},
            {"message_id": 2},
        ]
        self.drain()
        calls = self.tg.call.call_args_list
        self.assertEqual(calls[1].kwargs["text"], "Part 1/2\n\n" + "🍵" * 1750)
        self.assertNotIn("parse_mode", calls[1].kwargs)
        self.assertEqual(calls[-1].kwargs["reply_markup"], BUTTONS)
