"""Only synthetic model and loopback tool transports. Never run a real tool."""

import asyncio
import json
import threading
import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import group_tools as tools
import httpx

from group_mode import Member

CHAT = -42
MODEL = {"id": "example", "base": "http://127.0.0.1:8000/v1"}
SHARED = dict(group_only=True, group_id=CHAT, shared_group_id=CHAT, coding_tools=False)
URL = "http://127.0.0.1:8765/api/functions"
PINNED = dict(SHARED, tools_group_id=CHAT, tools_namespace="tg-" + "a" * 28, group_tools_url=URL + "/")


def descriptor(name, *args):
    params = {"type": "object", "properties": {key: {"type": "string"} for key in args}}
    return {"type": "function", "function": {"name": name, "parameters": params}}


def runner(cfg):
    member = SimpleNamespace(
        ui=SimpleNamespace(allowed=set(tools.ALLOWED), current="chat1", options=dict, progress=Mock()),
        group=SimpleNamespace(cfg=cfg.copy(), chat=CHAT),
        cancel=threading.Event(),
        shared=True,
        tool_scope="scoped",
    )
    return tools.GroupTools(member)


def transport(handler):
    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
    return patch.object(tools.httpx, "AsyncClient", factory)


def answer(**message):
    return httpx.Response(200, json={"choices": [{"message": dict(role="assistant", **message)}]})


def call(name):
    return {"id": "id-" + name, "type": "function", "function": {"name": name, "arguments": "{}"}}


class ToolConnectorTests(unittest.IsolatedAsyncioTestCase):
    def test_url_validation(self):
        for url in (URL, "http://localhost:8000/tools", "http://[::1]:9000"):
            self.assertEqual(tools.validate_url(url + "/"), url)
        self.assertEqual(tools.validate_url(""), "")
        for value in (
            True,
            None,
            [],
            8400,
            "http://127.0.0.1",
            "http://127.0.0.1:0/tools",
            "http://localhost:99999",
            "http://example.invalid:8400/tools",
            "http://127.0.0.1.attacker.invalid:80",
            "http://user:password@localhost:8400/tools",
            "http://localhost:8400@evil.invalid/tools",
            URL + "?secret=x",
            URL + "#anchor",
            URL + "/../other",
            URL + "/%2F",
            URL + "\n",
            URL + "/\\",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                tools.validate_url(value)

    async def test_no_catalog_request_without_an_exact_binding(self):
        with patch.object(tools.httpx, "AsyncClient") as factory:
            for changes in (
                {"group_only": False},
                {"group_id": -43},
                {"tools_group_id": True},
                {"tools_group_id": -43},
                {"group_tools_url": ""},
                {"group_tools_url": "bad-url"},
                {"coding_tools": True},
                {"bind_hash": "pending"},
            ):
                self.assertFalse(await tools.discover(dict(PINNED, **changes)))
            self.assertFalse(await tools.discover(SHARED))
            factory.assert_not_called()

    async def test_filter_invalid_and_duplicate_schemas_and_protect_reserved_fields(self):
        memory = descriptor("swarm_memory", "swarm", "agent", "action")
        memory["function"]["parameters"]["required"] = ["action", "swarm", "agent"]
        memory["function"]["service_secret"] = "never-forward"
        broken = descriptor("browse")
        broken["function"]["parameters"]["properties"] = []
        invalid = descriptor("web_search", "query")
        invalid["function"]["parameters"]["required"] = ["typo"]
        payload = [
            None,
            1,
            [],
            {},
            {"type": "function", "function": None},
            descriptor("unknown"),
            descriptor(["browse"]),
            descriptor("run_code"),
            descriptor("run_code"),
            broken,
            invalid,
            memory,
            descriptor("fetch_page", "url"),
        ]

        def handle(request):
            self.assertEqual(str(request.url), URL)
            return httpx.Response(200, json=payload)

        with transport(handle):
            catalog = await tools.discover(PINNED)
        self.assertEqual(set(catalog), {"fetch_page", "swarm_memory"})
        self.assertNotIn("never-forward", json.dumps(catalog))
        schema = catalog["swarm_memory"]["function"]["parameters"]
        self.assertEqual(schema["required"], ["action"])
        self.assertEqual(set(schema["properties"]), {"action"})

    async def test_redirects_are_not_followed(self):
        requests = []

        def redirect(request):
            requests.append(str(request.url))
            return httpx.Response(307, headers={"location": "http://example.invalid/"})

        with transport(redirect):
            self.assertEqual(await tools.discover(PINNED), {})
        self.assertEqual(requests, [URL])

    async def test_shared_chat_and_voice_are_independent_of_tools(self):
        for cfg in (SHARED, PINNED):
            client = runner(cfg)
            client.voice_language = "zh"
            if cfg is PINNED:
                client.ui.allowed.clear()
            requests = []

            def model(request):
                self.assertEqual(str(request.url), MODEL["base"] + "/chat/completions")
                body = json.loads(request.content)
                self.assertNotIn("tools", body)
                self.assertIn("Mandarin", body["messages"][0]["content"])
                requests.append(request)
                return answer(tool_calls=[call("run_code")]) if len(requests) == 1 else answer(content="你好")

            with transport(model):
                self.assertEqual(await client.run(MODEL, "ask", "hello"), "你好")
            self.assertEqual(len(requests), 2)

    async def test_loopback_tool_and_inference_cookie_isolation(self):
        agent = runner(PINNED)
        requests = []

        def handle(request):
            requests.append(str(request.url))
            self.assertNotIn("cookie", request.headers)
            if request.method == "GET":
                return httpx.Response(
                    200, json=[descriptor("web_search")], headers={"Set-Cookie": "sid=private; Path=/"}
                )
            if request.url.port == 8765:
                return httpx.Response(200, json={"result": {"ok": True}})
            body = json.loads(request.content)
            if len(requests) == 2:
                self.assertEqual(body["tools"][0]["function"]["name"], "web_search")
                return answer(tool_calls=[call("web_search")])
            self.assertEqual(json.loads(body["messages"][-1]["content"]), {"ok": True})
            return answer(content="ok")

        with transport(handle):
            self.assertEqual(await agent.run(MODEL, "ask", "question"), "ok\n\nTools called · web_search")
        self.assertEqual(requests[2], URL + "/web_search")
        self.assertEqual(len(requests), 4)

    async def test_invalid_or_disallowed_batch_triggers_tool_free_synthesis(self):
        for calls in (
            [call("web_search"), call("run_code")],
            [call("web_search"), call("web_search")],
            [None],
            [{"function": {"name": "web_search"}}],
            [{"id": "x", "function": None}],
            [dict(call("web_search"), type="other")],
        ):
            agent = runner(PINNED)
            agent.model = MODEL
            agent.catalog = {"web_search": descriptor("web_search")}
            agent.client = AsyncMock()
            agent.stream = AsyncMock(side_effect=[{"tool_calls": calls}, {"content": "safe"}])
            self.assertEqual(await agent.complete("question"), "safe")
            agent.client.post.assert_not_called()
            self.assertNotIn("tools", agent.stream.await_args.args[1])

    async def test_dispatch_rechecks_operator_pin_url_and_user_switches(self):
        agent = runner(PINNED)
        agent.catalog = {"browse": descriptor("browse")}
        agent.client = AsyncMock()
        agent.ui.allowed.clear()
        await agent.invoke("browse", {}, "worker")
        agent.ui.allowed.add("browse")
        cfg = agent.member.group.cfg
        cfg["tools_group_id"] = -44
        await agent.invoke("browse", {}, "worker")
        cfg.update(PINNED, group_tools_url=URL + "/other")
        await agent.invoke("browse", {}, "worker")
        cfg.update(PINNED)
        agent.member.cancel.set()
        with self.assertRaises(asyncio.CancelledError):
            await agent.invoke("browse", {}, "worker")
        agent.client.post.assert_not_called()

    async def test_sessions_follow_conversations_but_swarm_storage_stays_shared(self):
        member = Member(SimpleNamespace(cfg=PINNED.copy(), chat=CHAT, out=Mock()))
        agent = tools.GroupTools(member)
        agent.catalog = {key: descriptor(key) for key in tools.ALLOWED}
        seen = []

        def handle(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"result": "ok"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            agent.client = client
            original = agent.ui.current
            agent.ui.new_chat()
            for sid in (original, agent.ui.current, original):
                agent.ui.current = sid
                await agent.invoke("browse", {"session": "same"}, member.tool_scope)
            await agent.invoke("run_code", {"session": "same"}, member.tool_scope)
            for i in (1, 2):
                await agent.invoke(
                    "swarm_tasks", {"swarm": "bad", "agent": "bad"}, "same-long-prefix-" + str(i)
                )
        self.assertEqual(seen[0], seen[2])
        self.assertEqual(len({item["session"] for item in seen[:4]}), 3)
        for item in seen[4:]:
            self.assertEqual(item["swarm"], PINNED["tools_namespace"])
            self.assertTrue(item["agent"].startswith("group-"))
        self.assertNotEqual(seen[4]["agent"], seen[5]["agent"])
