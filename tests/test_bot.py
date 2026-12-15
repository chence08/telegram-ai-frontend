"""Exercise the Telegram/controller boundary using temporary state and fake transports."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

import tg_bot as tg
import tg_render as render
from discovery import model_key
from telegram_io import log

CHAT = {"base": "http://127.0.0.1:8011/v1", "id": "DeepSeek-local", "ctx": 64000}
COMFY = {"base": "http://127.0.0.1:8188", "id": "comfy:h3", "ctx": 0, "kind": "comfy"}


class ControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, HOME=tmp.name, DS_CODE_HOME=str(root / "sessions")))
        self.enterContext(
            patch.multiple(tg, CONF_DIR=root, STATE=root / "state.json", CONF=root / "config.toml")
        )
        self.enterContext(patch.multiple(tg.core, console=Mock(), select_menu=Mock()))
        self.enterContext(patch.object(tg, "TG"))
        self.found = [CHAT, COMFY]
        self.enterContext(patch.object(tg.Catalog, "refresh", side_effect=lambda *a, **kw: list(self.found)))
        tg.save_conf(dict(tg.load_conf(), token="test", chat_id=10, detect_gpu=False))
        self.bot = tg.Bot()
        self.bot.out = Mock()
        self.bot.out.draft_start.return_value = 1
        self.addCleanup(self.close_clients)
        self.addCleanup(tg.core.set_profile, "generic")

    def close_clients(self):
        for client in (self.bot.probe_http, self.bot.agent.http, self.bot.metrics.http):
            client.close()
        if self.bot.studio.client:
            self.bot.studio.client.http.close()

    def click(self, data):
        self.bot.handle(
            {
                "callback_query": {
                    "data": data,
                    "id": "button",
                    "message": {"message_id": 1, "chat": {"id": 10}},
                }
            }
        )

    def choose(self, model):
        self.click("s:model=" + model_key(model))

    def test_unauthorized_updates(self):
        self.bot.on_message = Mock()
        self.bot.on_callback = Mock()
        for uid, kind in ((20, "private"), (10, "group")):
            self.bot.handle({"message": {"chat": {"id": uid, "type": kind}, "text": "hello"}})
        self.bot.handle({"callback_query": {"id": "test", "message": {"chat": {"id": 20}}}})
        self.bot.on_message.assert_not_called()
        self.bot.on_callback.assert_not_called()

    def test_pair_once_and_keep_profiles(self):
        self.bot.chat = 0
        self.bot.cfg.update(pair_code="once", chat_id=0, profiles={"alias": "qwen"})
        self.bot.handle({"message": {"chat": {"id": 42, "type": "private"}, "text": "/start once"}})
        self.bot.handle({"message": {"chat": {"id": 15, "type": "private"}, "text": "/start once"}})
        cfg = tg.load_conf()
        self.assertEqual(cfg["chat_id"], 42)
        self.assertEqual(cfg["pair_code"], "")
        self.assertEqual(cfg["profiles"], {"alias": "qwen"})
        self.assertEqual(tg.CONF.stat().st_mode & 0o777, 0o600)

    def test_stale_buttons_never_select_replacement(self):
        self.assertFalse(self.bot.agent.model)
        _, markup = self.bot.panel_view("model")
        old = markup["inline_keyboard"][0][0]["callback_data"]
        self.found.pop(0)
        self.click(old)
        self.assertFalse(self.bot.studio.active)
        self.assertFalse(self.bot.agent.model)
        self.choose(COMFY)
        self.assertTrue(self.bot.studio.active)
        self.assertEqual(self.bot.studio.family, "h3")

    def test_families_and_queue(self):
        self.choose(CHAT)
        self.assertEqual(tg.core.PROFILE_KEY, "deepseek")
        self.bot.on_message({"text": "hello"})
        self.choose(COMFY)
        self.assertFalse(self.bot.studio.active)
        self.bot.jobs.get_nowait()
        self.bot.jobs.task_done()
        self.choose(COMFY)
        self.assertTrue(self.bot.studio.active)
        self.assertEqual(self.bot.agent.model, CHAT["id"])
        self.choose(CHAT)
        self.assertFalse(self.bot.studio.active)

    def test_offline_selection_does_not_fall_back(self):
        self.choose(CHAT)
        self.found.remove(CHAT)
        self.bot.agent.run_turn = Mock()
        self.bot.run_job(("turn", "private message", []))
        self.bot.agent.run_turn.assert_not_called()
        self.assertEqual(self.bot.agent.model, CHAT["id"])

    def test_stream_from_chat_through_render(self):
        self.choose(CHAT)

        def stream(request):
            body = json.loads(request.content)
            self.assertNotIn("tools", body)
            self.assertEqual(body["messages"][-1]["content"], "!not a command")
            self.assertEqual(body["model"], CHAT["id"])
            self.assertEqual(request.url.path, "/v1/chat/completions")
            chunk = {"choices": [{"delta": {"content": "**hello**"}, "finish_reason": "stop"}]}
            return httpx.Response(200, text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n")

        self.bot.agent.http.close()
        self.bot.agent.http = httpx.Client(transport=httpx.MockTransport(stream))
        self.bot.run_job(("turn", "!not a command", []))
        self.assertIn("<b>hello</b>", str(self.bot.out.send.call_args_list))
        self.assertEqual(self.bot.agent.messages[-1]["content"], "**hello**")

    def test_disabled_tools_reject_unsolicited_calls(self):
        self.choose(CHAT)
        with patch.object(tg.core.Agent, "generate", return_value={"tool_calls": [{"name": "Task"}]}):
            result = self.bot.agent.generate()
        self.assertFalse(result["tool_calls"])
        self.assertTrue(result["error"])

    def test_override_and_images(self):
        alias = dict(CHAT, id="private-alias")
        self.found.append(alias)
        self.bot.cfg["profiles"] = {"private-alias": "qwen"}
        self.choose(alias)
        self.assertEqual(tg.core.PROFILE_KEY, "qwen")
        self.bot.tg.download.return_value = b"sample"
        self.bot.uploads = 1
        self.bot.on_upload({"photo": [{"file_id": "1", "width": 20, "height": 20}]}, "look")
        job = self.bot.jobs.get_nowait()
        self.bot.agent.run_turn = Mock()
        self.bot.run_job(job)
        parts = self.bot.agent.run_turn.call_args.args[0]
        self.assertEqual(parts[0]["text"], "look")
        self.assertTrue(parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(self.bot.uploads, 0)

    def test_cancel_stale_approval(self):
        self.bot.cfg["coding_tools"] = True
        self.bot.choice = {"token": "new", "ev": Mock(), "r": None}
        self.bot.choice["ev"].is_set.return_value = False
        self.click("p:0:expired")
        self.bot.choice["ev"].set.assert_not_called()

    def test_token_redaction(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            log("request", "/file/bot123:example/whatever")
        self.assertNotIn("example", stream.getvalue())

    def test_long_telegram_message(self):
        pages = render.paginate("**Hello** " + "🍵" * 5200 + " <tag>")
        self.assertGreater(len(pages), 2)
        self.assertTrue(all(render.vis_len(render.render(p)) <= 4096 for p in pages))
        self.assertIn("&lt;tag&gt;", render.render(pages[-1]))
