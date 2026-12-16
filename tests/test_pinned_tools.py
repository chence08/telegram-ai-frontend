import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import group_tools
import httpx
from test_group import PENDING, button, message

from discovery import model_key
from group_mode import GroupBot, validate

BOUND = dict(
    PENDING,
    group_tools_url="http://127.0.0.1:8400/tools",
    group_id=-10,
    bind_hash="",
    tools_group_id=-10,
    tools_namespace="tg-" + "a" * 30,
)
MODEL = {"id": "deepseek-test", "base": "http://127.0.0.1:8011/v1", "ctx": 64000}


class PinnedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch("group_mode.TG"):
            b = GroupBot(BOUND.copy(), Mock(), Path(tmp.name) / "offset")
        self.addCleanup(b.http.close)
        self.b = b
        b.catalog.models = [MODEL]
        b.username, b.bot_id = "testbot", 55

    def member(self, uid=8):
        self.b.handle(message("/settings", user=uid))
        a = self.b.members[uid]
        a.selected = model_key(MODEL)
        return a

    def tap(self, suffix, uid=8, group=-10):
        panel = self.b.out.q[-1]
        data = next(
            k["callback_data"]
            for row in panel["markup"]["inline_keyboard"]
            for k in row
            if k["callback_data"].endswith(suffix)
        )
        u = button(data, uid, group)
        u["callback_query"]["message"]["reply_markup"] = panel["markup"]
        self.b.handle(u)

    def test_pin_and_group_boundary(self):
        for change in [
            dict(group_id=-20),
            dict(tools_group_id=0),
            dict(tools_group_id=True),
            dict(tools_namespace="default"),
            dict(coding_tools=True),
            dict(group_id=0, bind_hash="x"),
        ]:
            with self.assertRaises(ValueError):
                validate(dict(BOUND, **change))
        for text in ["/ask use a tool", "/settings", "/tools", "/swarm work"]:
            self.b.handle(message(text, group=7, kind="private"))
            self.b.handle(message(text, group=-20))
        self.assertFalse(self.b.members or self.b.out.q)
        self.assertTrue(self.b.jobs.empty())

    def test_personal_buttons_and_effort(self):
        b = self.member(9)
        a = self.member(8)
        self.tap("ui:thinking", 9)
        self.tap("ui:thinking", 8, -20)
        self.assertTrue(a.ui.thinking and b.ui.thinking)
        self.tap("ui:thinking")
        self.assertFalse(a.ui.thinking)
        self.tap("ui:effort")
        self.tap("ui:effort=max")
        self.assertEqual(a.ui.options()["chat_template_kwargs"]["reasoning_effort"], "max")
        self.assertEqual(b.ui.effort(), "high")
        self.tap("ui:settings")
        self.tap("ui:tools")
        self.tap("ui:tool=run_code")
        self.assertNotIn("run_code", a.ui.allowed)
        self.assertIn("run_code", b.ui.allowed)
        for page in ("model", "settings", "effort", "tools", "status", "chats", "compact", "export"):
            a.ui.panel(page)
            for row in self.b.out.q[-1]["markup"]["inline_keyboard"]:
                for btn in row:
                    self.assertLessEqual(len(btn["callback_data"].encode()), 64)

    def test_lifecycle_and_history(self):
        a = self.member()
        self.b.handle(message("/ask harmless test", user=8))
        _, job = self.b.jobs.get_nowait()

        async def fake(self, *args):
            self.ui.progress("Thinking", "synthetic preview")
            return "Example answer"

        with patch.object(group_tools.GroupTools, "run", fake):
            a.process(*job)
            a.busy = False
            self.assertEqual(len(a.ui.history), 2)
            self.tap("ui:reason=" + a.ui.turn + ".0")
            self.assertIn("synthetic preview", self.b.out.q[-1]["text"])
            self.b.handle(message("/retry", user=8))
            _, retry = self.b.jobs.get_nowait()
            a.process(*retry)
            a.busy = False
            self.assertEqual(len(a.ui.history), 2)
        self.b.handle(message("/new", user=8))
        self.assertFalse(a.ui.history)
        self.assertEqual(len(a.ui.chats), 2)
        self.assertFalse(self.member(9).ui.history)

    def test_worker_cancellation_is_scoped(self):
        self.member(9)
        a = self.member()
        a.busy = True
        a.ui.begin(42)
        self.tap("ui:stop=" + a.ui.turn, 9)
        self.assertFalse(a.cancel.is_set())
        self.tap("ui:stop=" + a.ui.turn)
        self.assertTrue(a.cancel.is_set())
        self.assertFalse(self.b.members[9].cancel.is_set())

    def test_sse_tools_and_restricted_dispatch(self):
        a = self.member()
        a.ui.begin(42)
        seen = []

        def respond(request):
            body = json.loads(request.content)
            seen.append((request.url.path, body))
            if request.url.port == 8400:
                return httpx.Response(200, json={"result": "success"})
            if len(seen) == 1:
                chunks = [
                    {"reasoning": "local test"},
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "testid",
                                "function": {"name": "run_code", "arguments": '{"code":"pri'},
                            }
                        ]
                    },
                    {"tool_calls": [{"index": 0, "function": {"arguments": 'nt(1)","session":"work"}'}}]},
                ]
            else:
                self.assertEqual(body["messages"][-1]["tool_call_id"], "testid")
                chunks = [{"content": "done"}]
            sse = "".join("data: " + json.dumps({"choices": [{"delta": d}]}) + "\n\n" for d in chunks)
            return httpx.Response(200, text=sse + "data: [DONE]\n\n")

        async def run():
            runner = group_tools.GroupTools(a)
            runner.model = MODEL
            runner.catalog = {k: {} for k in group_tools.ALLOWED}
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                runner.client = client
                self.assertEqual(await runner.complete("calculate"), "done")
                self.assertEqual(a.ui.thought, "local test")
                self.assertEqual(seen[1][0], "/tools/run_code")
                self.assertNotEqual(seen[1][1]["session"], "work")
                self.assertEqual(seen[1][1]["code"], "print(1)")
                await runner.invoke(
                    "swarm_memory", {"swarm": "default", "agent": "other", "action": "list"}, "abc"
                )
                self.assertEqual(seen[-1][1]["swarm"], BOUND["tools_namespace"])
                await runner.invoke("shell", {}, "abc")
                self.assertEqual(len(seen), 4)
                self.b.chat = -11
                with self.assertRaises(asyncio.CancelledError):
                    await runner.invoke("run_code", {}, "abc")
                self.assertEqual(len(seen), 4)

        asyncio.run(run())
