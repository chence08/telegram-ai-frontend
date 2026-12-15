"""Offline contract checks. No Telegram account, model, Docker daemon or GPU is required."""

import asyncio
import json
import os
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

import comfy_client as media
import discovery
import profiles
import team
import tg_comfy
from tg_bot import kb

CHAT = "http://127.0.0.1:8011/v1"
COMFY = "http://127.0.0.1:8188"


class ChatTests(unittest.TestCase):
    def test_reference_models(self):
        for model, profile in (
            ("DeepSeek-V4.1-Flash-1017", "deepseek"),
            ("DeepSeek-V4.1-Flash-1214-Uncensored", "deepseek"),
            ("GLM-5.3-Flash", "glm"),
            ("qwen4-unbound", "qwen"),
            ("org/Qwen-variant", "qwen"),
            ("other", "generic"),
        ):
            with self.subTest(model=model):
                self.assertEqual(profiles.profile_for(model), profile)

    def test_options(self):
        options = profiles.template_kwargs
        self.assertEqual(options("deepseek", "off", False), {"thinking": False})
        self.assertEqual(options("deepseek", "high", False), {"thinking": True, "reasoning_effort": "high"})
        self.assertEqual(options("glm", "max", True), {"reasoning_effort": "max", "clear_thinking": True})
        self.assertEqual(options("qwen", "low", False), {"reasoning_effort": "low"})
        for family in ("qwen", "generic"):
            self.assertEqual(options(family, "default", False), {})


class DiscoveryTests(unittest.TestCase):
    def test_custom_port_and_offline_peer(self):
        def server(req):
            if req.url.port == 8011:
                raise httpx.ConnectError("offline")
            if req.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "Qwen-Custom", "max_model_len": 8000}, {}]})
            return httpx.Response(404)

        with (
            patch.object(discovery, "gpu_ports", return_value={4981}),
            httpx.Client(transport=httpx.MockTransport(server)) as http,
        ):
            catalog = discovery.Catalog({"default_endpoint": CHAT}, http)
            self.assertEqual(
                catalog.refresh(), [{"base": "http://127.0.0.1:4981/v1", "id": "Qwen-Custom", "ctx": 8000}]
            )

    def test_gpu_only_same_owner_loopback_listeners(self):
        def proc(pid, user):
            return SimpleNamespace(
                pid=pid,
                uids=lambda: SimpleNamespace(effective=user),
                net_connections=lambda kind: [
                    SimpleNamespace(status="LISTEN", laddr=SimpleNamespace(ip=ip, port=port))
                    for ip, port in [("0.0.0.0", pid), ("192.0.2.2", pid + 1)]
                ],
            )

        user = os.geteuid()
        with (
            patch.object(discovery.subprocess, "run", return_value=SimpleNamespace(stdout="1234\n")),
            patch.object(discovery.psutil, "Process", return_value=proc(1234, user)),
            patch.object(discovery.os, "getpgid", side_effect=lambda pid: 3000 if pid < 2000 else 3001),
            patch.object(
                discovery.psutil,
                "process_iter",
                return_value=[proc(1235, user), proc(1400, user + 1), proc(2345, user)],
            ),
        ):
            self.assertEqual(discovery.gpu_ports(), {1235})

    def test_never_probe_external_urls(self):
        for base in ("https://example.org:8000", "http://127.0.0.1:80@other:1", "http://u:p@localhost:8188"):
            with self.assertRaises(ValueError):
                discovery.local_base(base)

    def test_flap_reorder_and_duplicate_ids(self):
        a = {"base": CHAT, "id": "qwen4-unbound"}
        b = dict(a, base="http://127.0.0.1:8000/v1")
        self.assertNotEqual(discovery.model_key(a), discovery.model_key(b))
        changes = discovery.Changes([a])
        for sample in ([], [a], [a, b]):
            self.assertEqual(changes.update(sample), ([], []))
        self.assertEqual(changes.update([b, a]), ([b], []))
        self.assertEqual(changes.update([b]), ([], []))
        self.assertEqual(changes.update([b]), ([], [a]))
        self.assertEqual(changes.update([b]), ([], []))


class MediaTests(unittest.TestCase):
    def test_manifest(self):
        info = {
            "UNETLoader": {"input": {"required": {"unet_name": [[media.H3, "custom.safetensors"]]}}},
            "EmptyFlux2LatentImage": {},
            "MiniMaxH3ReferenceToVideo": {},
        }
        self.assertEqual(media.families(info), ["h3"])
        self.assertEqual(media.families(info, {"flux3_model": "custom.safetensors"}), ["flux3", "h3"])
        del info["MiniMaxH3ReferenceToVideo"]
        self.assertEqual(media.families(info), [])

    def test_flux_edit(self):
        graph = media.build(
            dict(
                family="flux3",
                size="ref",
                checkpoint="custom.safetensors",
                steps=16,
                prompt="clouds",
                seed=91,
                refs=["test.png"],
                upsample=True,
            )
        )
        self.assertEqual(graph["1"]["inputs"]["unet_name"], "custom.safetensors")
        self.assertEqual(graph["6"]["inputs"]["seed"], 91)
        self.assertEqual(graph["6"]["inputs"]["latent_image"], ["20", 2])
        self.assertEqual(graph["90"]["inputs"]["clip_name"], media.FLUX_UPSAMPLER)
        self.assertNotIn("LoraLoaderModelOnly", str(graph))

    def test_h3_card(self):
        bot = Mock(cfg={"h3_lora": "style.safetensors"}, kb_fn=kb, state={}, jobs=queue.Queue(), busy=False)
        studio = tg_comfy.Studio(bot)
        studio.new_card("A lake at dusk", "h3")
        cid = next(iter(studio.cards))

        def press(action):
            studio.on_button(f"c:{cid}:{action}", Mock())

        press("seed:type")
        studio.on_text("123456")
        press("lora")
        press("go")
        press("strength:down")
        press("turbo")
        press("go")
        first, second = [media.build(bot.jobs.get_nowait()[1]) for _ in range(2)]
        for graph in (first, second):
            self.assertEqual(graph["12"]["inputs"]["noise_seed"], 123456)
            self.assertEqual(graph["9"]["inputs"]["model"], ["3", 0])
            self.assertEqual(graph["10"]["inputs"]["model"], ["3", 0])
            self.assertEqual(graph["17"]["class_type"], "SaveVideo")
        self.assertEqual(first["3"]["inputs"]["strength_model"], 1.0)
        self.assertEqual(second["3"]["inputs"]["strength_model"], 0.9)
        self.assertEqual(second["3"]["inputs"]["model"], ["2", 0])
        self.assertEqual(second["2"]["inputs"]["lora_name"], media.H3_TURBO)
        self.assertEqual(media.h3_frames(5), 124)

    def test_no_lora_by_default(self):
        graph = media.h3_graph("test", 640, 384, 5, 20, 23)
        self.assertEqual(graph["9"]["inputs"]["model"], ["1", 0])
        self.assertNotIn("LoraLoaderModelOnly", str(graph))

    def test_output_filter(self):
        result = {
            "outputs": {
                "17": {
                    "videos": [
                        {"filename": "out.mp4", "type": "output"},
                        {"filename": "preview.mp4", "type": "temp"},
                    ]
                }
            }
        }
        self.assertEqual(
            media.Comfy.files(None, result), [{"key": "videos", "filename": "out.mp4", "type": "output"}]
        )


class TeamTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_workers(self):
        seen = []
        both = asyncio.Event()

        async def answer(request):
            body = json.loads(request.content)
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(body["model"], "my-model")
            self.assertNotIn("tools", body)
            role = body["messages"][0]["content"]
            if role.startswith("Split"):
                text = '["first", "second"]'
            elif role.startswith("Answer only"):
                seen.append(body)
                if len(seen) == 2:
                    both.set()
                await asyncio.wait_for(both.wait(), 2)
                text = "report"
            else:
                self.assertEqual(body["messages"][1]["content"].count("report"), 2)
                text = "summary"
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

        result = await team.run_team(
            CHAT, "my-model", "test", threading.Event(), Mock(), transport=httpx.MockTransport(answer)
        )
        self.assertEqual(result, "summary")

    async def test_cancel_before_request(self):
        cancel = threading.Event()
        cancel.set()
        transport = httpx.MockTransport(lambda req: self.fail("unexpected request"))
        self.assertIsNone(await team.run_team(CHAT, "m", "test", cancel, Mock(), transport=transport))
