"""Local launch, enrollment and cleanup. No Telegram credentials or running services."""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import bootstrap
from test_group import BIND, PENDING, message
from test_pinned_tools import BOUND, MODEL

import group_mode
import tg_bot

URL = "http://localhost:8400/tools"


class StartupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.enterContext(patch.multiple(tg_bot, CONF_DIR=self.home, CONF=self.home / "config.toml"))
        self.enterContext(patch.dict(os.environ, TG_TOKEN_FILE=str(self.home / "token")))
        (self.home / "token").write_text("synthetic")
        self.tg = self.enterContext(patch("bootstrap.TG")).return_value
        self.group_tg = self.enterContext(patch("group_mode.TG")).return_value
        self.group_tg.call.return_value = {"username": "TestBot", "can_join_groups": True}
        self.enterContext(patch("secrets.token_urlsafe", return_value="sample"))

    def configure(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            cfg = bootstrap.configure(tg_bot.load_conf(), bootstrap.parse_args(args))
        self.assertNotIn("synthetic", out.getvalue())
        self.assertEqual(cfg, tg_bot.load_conf())
        self.assertEqual(tg_bot.CONF.stat().st_mode & 0o777, 0o600)
        return cfg

    def bot(self, cfg):
        b = group_mode.GroupBot(cfg, tg_bot.save_conf, self.home / "group-offset")
        self.addCleanup(b.http.close)
        b.username, b.bot_id = "testbot", 55
        b.catalog.models = [MODEL]
        return b

    def pair(self):
        good = message("/start sample", user=7, group=7, kind="private")
        bad = [
            message("/start sample", user=8),
            message("/start sample", user=7, group=7, kind="private", forward_origin={}),
            message("/start sample", user=7, group=7, kind="private", via_bot={}),
            message("/start sample", user=7, group=8, kind="private"),
            message("/start 错误", user=8, group=8, kind="private"),
        ]
        self.tg.call.side_effect = [
            {"username": "TestBot", "can_join_groups": True},
            [dict(u, update_id=i) for i, u in enumerate(bad)],
            [dict(good, update_id=len(bad))],
        ]

    def test_one_command_shared_without_tool_access(self):
        self.pair()
        cfg = self.configure(
            "--shared", "--endpoint", "http://localhost:9100/v1/", "--h3-lora", "style.safetensors"
        )
        self.assertTrue(cfg["share_on_bind"])
        self.assertEqual(cfg["chat_id"], 7)
        self.assertEqual(self.tg.call.call_args.kwargs["offset"], 5)
        self.assertEqual(cfg["default_endpoint"], "http://localhost:9100/v1")
        self.assertFalse(cfg["endpoints"])
        self.assertEqual(cfg["h3_lora"], "style.safetensors")
        self.assertNotIn("sample", tg_bot.CONF.read_text())
        b = self.bot(cfg)
        self.assertIsNone(b.shared)
        b.handle(message(BIND, 8))
        self.assertIsNone(b.shared)
        b.handle(message(BIND))
        self.assertEqual(tg_bot.load_conf()["shared_group_id"], -10)
        self.assertIsNotNone(b.shared)
        self.assertNotIn("tools", b.commands)
        self.assertNotIn("voice", b.commands)
        b.handle(message("/settings", 8))
        self.assertNotIn("ui:tools", repr(b.out.q[-1]))
        self.assertNotIn("ui:voice", repr(b.out.q[-1]))
        b.handle(message("/ask hello", 9))
        self.assertEqual(b.jobs.qsize(), 1)
        self.assertNotIn("tools_group_id", self.configure())

    def test_voice_and_tools_pinned_on_bind_revoke_and_restore(self):
        self.pair()
        with patch("bootstrap.subprocess.run") as installer:
            pending = self.configure("--shared", "--voice", "--tools-url", URL)
        self.assertTrue(installer.call_args.args[0][0].endswith("/scripts/install-voice"))
        self.assertNotIn("tools_group_id", pending)
        b = self.bot(pending)
        b.handle(message(BIND))
        self.assertTrue(b.shared.voice_enabled and b.shared.tools_enabled)
        self.assertIn("tools", b.commands)
        self.assertIn("voice", b.commands)
        first = self.configure()
        self.assertEqual(first["tools_namespace"], b.cfg["tools_namespace"])
        self.assertFalse(self.bot(self.configure("--no-tools")).shared.tools_enabled)
        self.assertTrue(tg_bot.load_conf()["voice_enabled"])
        self.assertFalse(self.bot(self.configure("--no-voice")).shared.voice_enabled)
        separate = self.bot(self.configure("--group"))
        self.assertIsNone(separate.shared)
        self.assertEqual(separate.chat, -10)

    def test_preserve_private_and_refuse_implicit_elevation(self):
        self.pair()
        cfg = self.configure()
        self.assertFalse(cfg["group_only"])
        self.assertFalse(cfg["coding_tools"])
        self.assertEqual(self.configure(), cfg)
        for args in [
            ("--voice",),
            ("--tools-url", URL),
            ("--shared", "--tools-url", "http://bad.invalid:8400"),
        ]:
            with self.assertRaises(ValueError):
                self.configure(*args)
        self.assertEqual(tg_bot.load_conf(), cfg)

    def test_new_group_cannot_inherit_swarm_or_preferences(self):
        pending = dict(
            PENDING, tools_namespace=BOUND["tools_namespace"], group_tools_url=URL, share_on_bind=True
        )
        (self.home / "group-controls.json").write_text('{"group_id":-11,"selected":"stale"}')
        b = self.bot(pending)
        b.handle(message(BIND))
        self.assertNotEqual(b.cfg["tools_namespace"], BOUND["tools_namespace"])
        self.assertIsNone(b.shared.selected)
        scope = b.shared.tool_scope
        b.handle(message("/new"))
        self.assertNotEqual(b.shared.tool_scope, scope)

    def test_invalid_shared_policies_fail_closed(self):
        for flag in (
            dict(shared_group_id=0),
            dict(shared_group_id=True),
            dict(voice_enabled=True),
            dict(share_on_bind=1),
            dict(voice_enabled="false"),
            dict(group_tools_url=URL, group_id=-8, bind_hash=""),
        ):
            with self.assertRaises(ValueError):
                group_mode.validate(dict(PENDING, **flag))

    def test_second_poller_cannot_reconfigure_live_bot(self):
        with tg_bot.exclusive_config():
            with self.assertRaisesRegex(SystemExit, "in use"):
                bootstrap.main(["--shared"])
        self.assertFalse(tg_bot.CONF.exists())
        with tg_bot.exclusive_config():
            pass

    def test_no_overwrite_through_links(self):
        kept = self.home / "kept"
        kept.write_text("retained")
        for link in ("symlink", "hardlink"):
            path = self.home / link
            if link == "symlink":
                path.symlink_to(kept)
            else:
                os.link(kept, path)
            self.assertTrue(tg_bot.Bot.shred(path))
            self.assertEqual(kept.read_text(), "retained")
        self.assertTrue(tg_bot.Bot.shred(kept))
        self.assertFalse(kept.exists())

    def test_service_and_stop_hook(self):
        unit = self.home / ".config/systemd/user/telegram-ai-frontend.service"
        systemctl = self.home / "systemctl"
        systemctl.write_text("""#!/bin/bash
echo "$*" >> "$HOME/log"
case "$*" in
 *ActiveState*) echo "$ACTIVE" ;;
 *ExecStart*) echo "argv[]=python tg_bot.py $MODE ;" ;;
esac
""")
        systemctl.chmod(0o700)
        env = dict(
            HOME=str(self.home),
            TG_CODE_DIR=str(self.home),
            TG_PY=sys.executable,
            TG_SPEECH_DIR=str(self.home / "speech"),
            PATH=str(self.home) + os.pathsep + os.environ["PATH"],
        )
        tg_bot.save_conf(dict(PENDING, token="synthetic"))

        def run(cmd, **params):
            return subprocess.run(
                [bootstrap.ROOT / "bin/tg-bot", cmd], env=dict(env, **params), capture_output=True, text=True
            )

        self.assertEqual(run("install").returncode, 0)
        self.assertIn("group-run", unit.read_text())
        self.assertNotIn("synthetic", unit.read_text())
        self.assertIn("TG_SPEECH_DIR=", unit.read_text())
        self.assertIn("KillMode=control-group", unit.read_text())
        for active, mode, keep, restart, rc in [
            ("active", "group-run", "", True, 0),
            ("inactive", "group-run", "", False, 0),
            ("active", "group-run", "1", False, 0),
            ("active", "run", "", False, 1),
            ("activating", "group-run", "", False, 1),
        ]:
            log = self.home / "log"
            log.write_text("")
            r = run("forget", ACTIVE=active, MODE=mode, DS_KEEP_CHATS=keep)
            self.assertEqual(r.returncode, rc, r.stderr)
            self.assertEqual("try-restart" in log.read_text(), restart)
