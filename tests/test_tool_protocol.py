"""Synthetic responses only. Raw tool markup must never become an executable call."""

import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from group_tools import GroupTools
from tool_protocol import FINAL, INCOMPLETE, PreviewGuard, has_protocol

from team import run_team

RAW = (
    '<｜DSML｜ calls>\n<｜DSML｜ invoke name="fetch_page">\n'
    '<｜DSML｜ parameter name="url" string="true">https://example.invalid/secret'
    "</｜DSML｜ parameter>\n</｜DSML｜ invoke>\n</｜DSML｜ calls>"
)
MODEL = {"base": "http://127.0.0.1:8011/v1", "id": "deepseek-test", "ctx": 131072}


def calls(n):
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": str(i), "type": "function", "function": {"name": "fetch_page", "arguments": "{}"}}
            for i in range(n)
        ],
    }


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cfg = {
            "group_tools_url": "http://127.0.0.1:8400/tools",
            "group_id": -8,
            "group_only": True,
            "tools_group_id": -8,
        }
        self.member = SimpleNamespace(
            group=SimpleNamespace(cfg=cfg, chat=-8), ui=Mock(), cancel=threading.Event(), tool_scope="test"
        )
        self.member.ui.options.return_value = {}
        self.member.ui.allowed = {"fetch_page"}
        self.agent = GroupTools(self.member)
        self.agent.model = MODEL
        self.agent.catalog = {"fetch_page": {}}
        self.agent.client = AsyncMock()
        self.agent.client.post.return_value = httpx.Response(
            200, request=httpx.Request("POST", "http://localhost"), json={"result": "verified marker 451"}
        )
        self.agent.stream = AsyncMock()

    def test_split_markers_and_ordinary_text(self):
        for marker in (
            RAW,
            RAW.replace("｜", "|"),
            RAW.replace(" calls", " tool_calls"),
            RAW.replace("<", "&lt;"),
            '< | DSML | invoke name="fetch_page">',
            "</｜DSML｜ parameter>",
            "<｜DSML｜function_calls>",
            "|DSML| calls>",
        ):
            self.assertTrue(has_protocol(marker))
            for i in range(len(marker) + 1):
                guard = PreviewGuard()
                visible = guard.feed("prefix " + marker[:i]) + guard.feed(marker[i:]) + guard.feed("secret")
                self.assertEqual(visible, "prefix ")
        normal = "Markdown **bold**, | tables | links |, 4 < 5, A & B, <b> and DSML explained."
        self.assertFalse(has_protocol(normal))
        guard = PreviewGuard()
        self.assertEqual("".join(guard.feed(c) for c in normal), normal)

    async def test_six_rounds_twelve_calls_then_clean_synthesis(self):
        self.agent.stream.side_effect = [calls(2) for _ in range(6)] + [{"content": "answer 451"}]
        self.assertEqual(await self.agent.complete("question"), "answer 451")
        self.assertEqual(self.agent.client.post.await_count, 12)
        self.assertEqual(self.agent.remaining, 4)
        requests = [call.args[1] for call in self.agent.stream.await_args_list]
        self.assertTrue(all("tools" in r for r in requests[:6]))
        end = requests[-1]
        self.assertNotIn("tools", end)
        self.assertNotIn("tool_choice", end)
        self.assertEqual([m["role"] for m in end["messages"]], ["system", "user"])
        self.assertIn(FINAL, end["messages"][0]["content"])
        self.assertIn("question", end["messages"][1]["content"])
        self.assertEqual(end["messages"][1]["content"].count("verified marker 451"), 12)
        self.assertNotIn("tool_calls", json.dumps(end))

    async def test_call_budget_and_failed_synthesis_retry(self):
        self.agent.remaining = 1
        self.agent.stream.side_effect = [calls(3), {"content": RAW}, {"content": "partial answer"}]
        self.assertEqual(await self.agent.complete("query"), "partial answer")
        self.assertEqual(self.agent.client.post.await_count, 1)
        self.assertEqual(self.agent.remaining, 0)
        for call in self.agent.stream.await_args_list[1:]:
            self.assertNotIn("tools", call.args[1])
            self.assertNotIn("secret", str(call.args[1]))

    async def test_raw_dsml_is_never_executed_even_with_budget(self):
        self.agent.stream.side_effect = [{"content": RAW}, calls(1), {"content": RAW}]
        self.assertEqual(await self.agent.complete("query"), INCOMPLETE)
        self.assertEqual(self.agent.stream.await_count, 3)
        self.agent.client.post.assert_not_called()

    async def test_disabled_tools_stay_disabled(self):
        self.agent.catalog = {}
        self.agent.stream.side_effect = [{"content": RAW}, {"content": "No tools available."}]
        self.assertEqual(await self.agent.complete("query"), "No tools available.")
        self.agent.client.post.assert_not_called()
        self.assertTrue(all("tools" not in c.args[1] for c in self.agent.stream.await_args_list))

    async def test_stream_does_not_preview_raw_dsml(self):
        del self.agent.stream
        replies = iter([RAW, "Here is the answer."])

        def respond(request):
            data = next(replies)
            chunks = [{"reasoning": c} for c in "Thinking. " + RAW] + [{"content": c} for c in data]
            sse = "".join("data: " + json.dumps({"choices": [{"delta": x}]}) + "\n\n" for x in chunks)
            return httpx.Response(200, text=sse + "data: [DONE]\n\n")

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as c:
            self.agent.client = c
            self.assertEqual(await self.agent.complete("test"), "Here is the answer.")
        progress = self.member.ui.progress.call_args_list
        self.assertIn("Thinking.", "".join(c.kwargs.get("thought", "") for c in progress))
        self.assertNotIn("secret", str(progress))
        self.assertNotIn("DSML", str(progress))
        self.assertNotIn("｜", str(progress))

    async def test_swarm_writer_retries_with_reports(self):
        answers = iter(['["a","b"]', "first", "second", RAW, "summary"])
        seen = []

        def respond(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": next(answers)}}]})

        result = await run_team(
            MODEL["base"],
            MODEL["id"],
            "goal",
            self.member.cancel,
            Mock(),
            transport=httpx.MockTransport(respond),
        )
        self.assertEqual(result, "summary")
        self.assertIn("first", str(seen[-1]))
        self.assertNotIn("secret", str(seen[-1]))
        self.assertIn(FINAL, seen[-1]["messages"][0]["content"])
