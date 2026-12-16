"""First run, upgrades and explicit local changes to the access policy."""

import argparse
import getpass
import os
import secrets
import subprocess
import sys
from pathlib import Path

import group_tools
import httpx

import group_mode
import tg_bot
from discovery import local_base
from telegram_io import TG, TGError

ROOT = Path(__file__).resolve().parents[1]


def parse_args(argv=None):
    ap = argparse.ArgumentParser(prog="scripts/start", description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--shared", action="store_true", help="one trusted group, shared chats and controls")
    mode.add_argument("--group", action="store_true", help="one group, separate member controls")
    speech = ap.add_mutually_exclusive_group()
    speech.add_argument(
        "--voice", action="store_true", help="install and enable English and Mandarin for shared chats"
    )
    speech.add_argument("--no-voice", action="store_true", help="disable spoken replies and voice input")
    tools = ap.add_mutually_exclusive_group()
    tools.add_argument("--tools-url", help="grant this group access to the specified loopback tool API")
    tools.add_argument("--no-tools", action="store_true", help="remove group tool access")
    ap.add_argument("--endpoint", action="append", help="chat API base ending in /v1, repeatable")
    ap.add_argument("--comfy", action="append", help="ComfyUI base URL, repeatable")
    ap.add_argument("--h3-lora", help="adapter filename as shown by ComfyUI")
    ap.add_argument(
        "--service",
        action="store_true",
        help="install a systemd user service instead of running in the foreground",
    )
    ap.add_argument(
        "--check", action="store_true", help="install dependencies and inspect endpoints without Telegram"
    )
    ap.add_argument("--test", action="store_true", help="run the offline test suite without Telegram")
    args = ap.parse_args(argv)
    if (args.check or args.test) and (
        args.group
        or args.shared
        or args.voice
        or args.tools_url is not None
        or args.no_voice
        or args.no_tools
        or args.service
        or args.h3_lora is not None
    ):
        ap.error("--check and --test cannot change access or install the service")
    if args.test and (args.check or args.endpoint or args.comfy):
        ap.error("use --test on its own")
    if args.tools_url is not None and not args.tools_url:
        ap.error("Specify a local tool URL or use --no-tools")
    return args


def pair_owner(tg, username):
    """Wait only for the one-time private proof. Never dispatch a private prompt here."""
    code = secrets.token_urlsafe(18)
    print(f"Open https://t.me/{username} privately and send the following command once.", flush=True)
    print(f"/start {code}", flush=True)
    offset = 0
    while True:
        updates = tg.call("getUpdates", poll=True, offset=offset, timeout=45, allowed_updates=["message"])
        for update in updates:
            offset = update["update_id"] + 1
            msg = update.get("message") or {}
            chat = msg.get("chat") or {}
            sender = msg.get("from") or {}
            uid = sender.get("id")
            if (
                chat.get("type") == "private"
                and type(uid) is int
                and uid > 0
                and chat.get("id") == uid
                and sender.get("is_bot") is False
                and not any(k in msg for k in ("forward_origin", "sender_chat", "via_bot"))
                and secrets.compare_digest(
                    (msg.get("text") or "").strip().encode(), f"/start {code}".encode()
                )
            ):
                return uid


def endpoints(cfg, args):
    cfg = cfg.copy()
    if args.endpoint:
        urls = [local_base(s) for s in args.endpoint]
        cfg.update(default_endpoint=urls[0], endpoints=urls[1:])
    if args.comfy:
        cfg["comfy_endpoints"] = [local_base(s) for s in args.comfy]
    if args.h3_lora is not None:
        cfg["h3_lora"] = args.h3_lora
    return cfg


def configure(cfg, args):
    cfg = endpoints(cfg, args)
    group = cfg["group_only"] or args.group or args.shared
    shared = args.shared or (not args.group and bool(cfg.get("shared_group_id") or cfg.get("share_on_bind")))
    if args.voice and not shared:
        raise ValueError("First enable a shared group with --shared --voice")
    if args.tools_url and not group:
        raise ValueError("Select --group or --shared for group tools")
    if args.tools_url:
        cfg["group_tools_url"] = group_tools.validate_url(args.tools_url)
    elif args.no_tools:
        cfg.pop("group_tools_url", None)
    if args.voice:
        env = dict(os.environ, PYTHON=sys.executable)
        subprocess.run([str(ROOT / "scripts/install-voice")], env=env, check=True)
        cfg["voice_enabled"] = True
    elif args.no_voice or not shared:
        cfg.pop("voice_enabled", None)
    if not cfg["token"]:
        path = os.environ.get("TG_TOKEN_FILE")
        token = Path(path).expanduser().read_text() if path else getpass.getpass("BotFather token (hidden): ")
        cfg["token"] = token.strip()
        if not cfg["token"]:
            raise ValueError("A Telegram bot token is required")
    if not cfg["chat_id"]:
        tg = TG(cfg["token"], cfg["api_base"])
        try:
            me = tg.call("getMe")
            if group and not me.get("can_join_groups"):
                raise ValueError("Enable group membership in BotFather")
            cfg["chat_id"] = pair_owner(tg, me["username"])
            cfg["pair_code"] = ""
        finally:
            tg.http.close()
            tg.poll_http.close()
        print("Owner paired.", flush=True)
    if group:
        cfg.update(group_only=True, coding_tools=False)
        if not cfg["group_id"]:
            cfg["share_on_bind"] = shared
            return group_mode.enroll(cfg, tg_bot.save_conf)
        cfg = group_mode.bind_features(cfg, cfg["group_id"], shared)
    group_mode.validate(cfg)
    tg_bot.save_conf(cfg)
    return cfg


def main(argv=None):
    os.umask(0o077)
    args = parse_args(argv)
    if args.test:
        os.execve(ROOT / "scripts/check", ["scripts/check"], dict(os.environ, PYTHON=sys.executable))
    if args.check:
        return tg_bot.check_endpoints(endpoints(tg_bot.load_conf(), args))
    try:
        with tg_bot.exclusive_config():
            cfg = configure(tg_bot.load_conf(), args)
    except (httpx.HTTPError, TGError) as exc:
        # Transport exceptions can contain the token in a request URL.
        sys.exit(f"Telegram setup failed ({type(exc).__name__}). Check the token, network and other pollers.")
    if args.service:
        cmd = "install"
    else:
        cmd = "group-run" if cfg["group_only"] else "run"
    sys.stdout.flush()
    launcher = ROOT / "bin/tg-bot"
    os.execve(launcher, [str(launcher), cmd], dict(os.environ, TG_PY=sys.executable))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Startup failed. {exc}")
