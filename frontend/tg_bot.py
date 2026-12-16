#!/usr/bin/env python3
"""Telegram front end for the local coding agents (DeepSeek Code / GLM Code / any OpenAI-compatible chat endpoint).

Private mode pairs one user. Group mode uses a separate controller with optional group tools. It reuses the ds/glm agent core: same tools,
permission prompts, sessions (separate per profile), so chats move freely between Telegram and the terminal.

Performance and Telegram limits come first:
  * replies stream as live drafts (sendMessageDraft): each frame is rendered when it is sent and only the newest
    frame is sent, at most 6 at once then 1 per second (with hard 18/5 s and 36/30 s windows, below Telegram's
    20/5 s and 40/30 s) to reduce rate limiting;
  * messages and edits share one per-chat bucket (4 burst, 0.9/s; Telegram asks for ~1/s); pending edits of the
    same message are merged; 429 retry_after is honoured; HTML that Telegram rejects is resent as plain text;
  * one sender thread owns every Telegram call, so the model stream never waits on the network.

  tg_bot.py run      serve (the systemd unit runs this)
  tg_bot.py setup    ask for the bot token, check it, print the pairing code
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import fcntl
import getpass
import itertools
import json
import os
import queue
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

import httpx

import agent as core
import group_mode
import tg_comfy
import tg_render as R
from discovery import Catalog, Changes, local_base, model_key
from team import run_team
from telegram_io import TG, MsgRef, Outbox, TGError, kb, log, poll_forever
from tg_render import esc
from views import TODO_ICONS, LiveLog, RunView, StreamView, TgConsole, diff_text

VERSION = core.VERSION
CONF_DIR = Path(os.environ.get("TG_CODE_DIR", "~/.config/telegram-ai-frontend")).expanduser()
CONF = CONF_DIR / "config.toml"
STATE = CONF_DIR / "state.json"
MODE_DESC = {
    "default": "asks before edits and commands",
    "acceptEdits": "edits freely, asks before commands",
    "plan": "read-only research, then a plan",
    "bypassPermissions": "never asks",
}
MODE_ICON = {"default": "🔐", "acceptEdits": "✍️", "plan": "🗺", "bypassPermissions": "⚡"}


# ============================================================================================ config
@contextmanager
def exclusive_config():
    """Serialize access-policy changes and polling for this configuration."""
    CONF_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (CONF_DIR / ".poller.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(
                "This configuration is in use. Stop its frontend before changing access or starting another poller."
            )
        yield


def load_conf() -> dict:
    c = {
        "token": "",
        "chat_id": 0,
        "pair_code": "",
        "group_only": False,
        "group_id": 0,
        "bind_hash": "",
        "bind_admin_ids": [],
        "api_base": "https://api.telegram.org",
        "default_endpoint": "http://127.0.0.1:8011/v1",
        "endpoints": ["http://127.0.0.1:8010/v1", "http://127.0.0.1:8000/v1", "http://127.0.0.1:8001/v1"],
        "comfy_endpoints": ["http://127.0.0.1:8188"],
        "scan_ports": [],
        "detect_gpu": True,
        "notify_changes": True,
        "coding_tools": False,
        "h3_lora": "",
        "workdir": "~",
        "permission_mode": "default",
    }
    if CONF.is_file():
        c.update(tomllib.loads(CONF.read_text()))
    for key in ("coding_tools", "detect_gpu", "notify_changes", "group_only"):
        if not isinstance(c[key], bool):
            raise ValueError(f"{key} must be true or false")
    group_mode.validate(c)
    for profile in c.get("profiles", {}).values():
        if profile not in core.PROFILES:
            raise ValueError("Unknown profile in config.toml")
    return c


def save_conf(c: dict):
    CONF_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    lines = ["# Telegram front end for the local models. Written by `tg-bot setup`; safe to edit by hand."]
    for k, v in c.items():
        if k == "profiles":
            v = "{ " + ", ".join(f"{json.dumps(name)} = {json.dumps(val)}" for name, val in v.items()) + " }"
        else:
            v = json.dumps(v)
        lines.append(f"{k} = {v}")
    tmp = CONF.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(CONF)


class TgAgent(core.Agent):
    def __init__(self, args, bot: "Bot"):
        self.bot = bot
        super().__init__(args)
        self.cur_view: StreamView | None = None

    def load_web_tools(self):
        return super().load_web_tools() if self.bot.cfg["coding_tools"] else []

    def system_prompt(self) -> str:
        if not self.bot.cfg["coding_tools"]:
            return "You are a helpful assistant in Telegram. Use concise Markdown. You have no host tools."
        s = super().system_prompt()
        return (
            s.replace(
                "an interactive terminal coding agent",
                "a coding agent the user talks to through Telegram (usually on a phone)",
            )
            .replace(
                "Your output is shown in a terminal and rendered as GitHub-flavored Markdown.",
                "Your replies appear in a Telegram chat, rendered from Markdown: keep them short, prefer "
                "short paragraphs and lists over tables, and put code in fenced blocks.",
            )
            .replace("(they leave plan mode with Shift+Tab)", "(they leave plan mode with the Mode button)")
        )

    def generate(self, messages=None, tools=True, label=None):
        # Messages the user sent while the agent worked reach it at the next step, like Claude Code.
        last = self.messages[-1] if self.messages else {}
        if messages is None and (
            last.get("role") == "tool" or last.get("role") == "user" and isinstance(last.get("content"), list)
        ):
            queued = self.bot.take_inbox()
            if queued:
                note = "[The user sent this while you were working]\n" + "\n\n".join(queued)
                if last["role"] == "user":
                    last["content"].append({"type": "text", "text": note})
                else:
                    self.messages.append({"role": "user", "content": note})
                self.bot.log.add("<i>   ⎿ passed your message to the model</i>")
        enabled = tools and self.bot.cfg["coding_tools"]
        res = super().generate(messages, enabled, label)
        if not enabled and res["tool_calls"]:
            res["tool_calls"] = []
            res["error"] = "The model requested a tool while tools were disabled."
        return res

    def stream_view(self, frame, toggle, snapshot):
        self.cur_view = StreamView(self.bot, snapshot)
        return self.cur_view

    def run_view(self, frame, snapshot):
        return RunView(self.bot, snapshot)

    def show_response(self, res):
        self.bot.on_response(res, self.cur_view)

    def _print_meta(self, turn):
        tok = self.stats["completion"] - turn["tok"]
        gtok, gs = self.stats.get("gen_tok", 0) - turn["gtok"], self.stats["gen_s"] - turn["gs"]
        bits = (
            [f"{tok:,} tokens"]
            + ([f"{gtok / gs:,.0f} tok/s"] if gs > 0 else [])
            + [f"{time.time() - turn['t0']:.1f}s"]
            + ([f"{turn['tools']} tool{'s' * (turn['tools'] != 1)}"] if turn["tools"] else [])
        )
        self.bot.flush_final(" · ".join(bits))

    def permit(self, name, args):
        self.bot.permit_ctx = (name, args)
        try:
            return super().permit(name, args)
        finally:
            self.bot.permit_ctx = None


# ============================================================================================ metrics
def gpu_stats() -> dict | None:
    try:
        out = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,utilization.gpu,power.draw,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    best = None
    for line in out.strip().splitlines():
        f = [x.strip() for x in line.split(",")]
        try:
            g = {
                "name": f[0].replace("NVIDIA ", ""),
                "mem": float(f[1]) / 1024,
                "total": float(f[2]) / 1024,
                "util": float(f[3]),
                "power": float(f[4]),
                "temp": float(f[5]),
            }
        except (ValueError, IndexError):
            continue
        if best is None or g["total"] > best["total"]:
            best = g
    return best


class Metrics(threading.Thread):
    """Polls the current server's /metrics every 2 s (localhost, cheap) for throughput history and cache stats."""

    def __init__(self, bot: "Bot"):
        super().__init__(daemon=True, name="metrics")
        self.bot = bot
        self.http = httpx.Client(timeout=2, trust_env=False)
        self.hist: collections.deque = collections.deque(maxlen=30)
        self.m: dict = {}
        self.prev = None
        self.up = False
        self.t = 0.0

    def run(self):
        while True:
            self.poll()
            time.sleep(2)

    def poll(self):
        if self.bot.studio.active or not self.bot.agent.model:
            return
        base = self.bot.agent.base.removesuffix("/v1")
        if self.prev and self.prev[2] != base:
            self.hist.clear()
            self.prev = None
        try:
            response = self.http.get(base + "/metrics")
            txt = response.text if response.is_success else ""
            self.up = any(
                m["base"] == self.bot.agent.base and m["id"] == self.bot.agent.model
                for m in self.bot.catalog.models
            )
        except Exception:  # noqa: BLE001
            self.up = False
            return
        m: dict[str, float] = {}
        for line in txt.splitlines():
            if line.startswith("vllm:"):
                name = re.split(r"[{\s]", line, 1)[0]
                try:
                    m[name] = m.get(name, 0.0) + float(line.rsplit(" ", 1)[1])
                except ValueError:
                    pass
        now = time.time()
        g = m.get("vllm:generation_tokens_total", 0.0)
        if self.prev and self.prev[2] == base:
            self.hist.append(max(0.0, (g - self.prev[1]) / max(now - self.prev[0], 1e-3)))
        self.prev, self.m, self.t = (now, g, base), m, now


def spark(vals, width=30) -> str:
    v = ([0.0] * width + list(vals))[-width:]
    top = max(v + [1.0])
    return "".join("▁▂▃▄▅▆▇█"[min(7, round(x / top * 7))] for x in v)


def bar(frac: float, n: int = 12) -> str:
    k = max(0, min(n, round(frac * n)))
    return "▰" * k + "▱" * (n - k)


def short_home(p: str) -> str:
    h = str(Path.home())
    return "~" + p[len(h) :] if p == h or p.startswith(h + "/") else p


# ============================================================================================ the bot
class Bot:
    def __init__(self):
        self.cfg = load_conf()
        if self.cfg["group_only"]:
            raise ValueError("Private mode disabled")
        if not self.cfg["token"] or not (self.cfg["pair_code"] or self.cfg["chat_id"]):
            sys.exit(f"No bot token in {CONF}. Run: tg-bot setup")
        self.tg = TG(self.cfg["token"], self.cfg["api_base"])
        self.chat = int(self.cfg.get("chat_id") or 0)
        self.state = json.loads(STATE.read_text()) if STATE.is_file() else {}
        self.state_lock = threading.Lock()
        self.out = Outbox(self)
        self.log = LiveLog(self)
        self.cancel = threading.Event()
        self.busy = False
        self.jobs: queue.Queue = queue.Queue()
        self.inbox: list[str] = []
        self.attachments: list[str] = []
        self.inbox_lock = threading.Lock()
        self.choice: dict | None = None
        self.permit_ctx = None
        self.skip_block = False
        self.just_stopped = False
        self.pending: dict | None = None
        self.thoughts: collections.OrderedDict = collections.OrderedDict()
        self.live_thinking = bool(self.state.get("live_thinking", False))
        self.dirs: dict = {}
        self.probe_http = httpx.Client(timeout=httpx.Timeout(3, connect=0.6), trust_env=False)
        self.catalog = Catalog(self.cfg, self.probe_http)
        self.uploads = 0
        self.uid = itertools.count(secrets.randbits(40))

        self.kb_fn = kb
        self.studio = tg_comfy.Studio(self)
        core.console = TgConsole(self)
        core.select_menu = self.choose
        ns = argparse.Namespace(
            base_url=self.cfg["default_endpoint"],
            api_key="local",
            model="",
            effort="high",
            clear_thinking=False,
            dangerously_skip_permissions=False,
            permission_mode=self.cfg.get("permission_mode", "default"),
        )
        core.set_profile("generic")
        self.agent = TgAgent(ns, self)
        self.restore()
        self.changes = Changes(self.catalog.models)
        self.metrics = Metrics(self)

    # ---- startup / state ----------------------------------------------------------------------
    def restore(self):
        a, st = self.agent, self.state
        cwd = os.path.expanduser(st.get("cwd") or self.cfg["workdir"])
        a.cwd = cwd if os.path.isdir(cwd) else str(Path.home())
        os.chdir(a.cwd)
        a.mode = st.get("mode", a.mode)
        models = self.discover()
        # Never fall back to another endpoint with the saved conversation.
        base, name = st.get("llm_base"), st.get("llm_model")
        if name and base:
            match = next((m for m in models if (m["base"], m["id"]) == (base, name)), None)
            self.use_model(local_base(base), name, quiet=True, ctx=match["ctx"] if match else 0)
        else:
            core.set_profile("generic")
        if st.get("model", "").startswith("comfy:") and st.get("base"):
            self.use_model(local_base(st["base"]), st["model"], quiet=True)
        if st.get("effort") in core.EFFORTS:
            a.effort = st["effort"]
        else:
            a.effort = core.P["effort_default"]
        sid = st.get("session")
        if sid:
            s = next((x for x in core.Agent.sessions() if x["id"] == sid), None)
            if s:
                a.load(s)
                if s.get("cwd") and os.path.isdir(s["cwd"]):
                    a.cwd = s["cwd"]

    def save_state(self):
        a = self.agent
        st = self.studio if hasattr(self, "studio") else None
        self.state.update(
            cwd=a.cwd,
            mode=a.mode,
            effort=a.effort,
            base=st.base if st and st.active else a.base,
            model=f"comfy:{st.family}" if st and st.active else a.model,
            llm_base=a.base,
            llm_model=a.model,
            session=a.session_id if a.messages else None,
            live_thinking=self.live_thinking,
        )
        try:
            with self.state_lock:
                CONF_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
                tmp = STATE.with_suffix(f".{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(self.state))
                tmp.replace(STATE)
        except OSError as e:
            log("could not save state:", e)

    # ---- models on this machine ---------------------------------------------------------------
    def discover(self, force=False):
        return self.catalog.refresh(force)

    def watch(self):
        while True:
            time.sleep(20)
            try:
                added, gone = self.changes.update(self.discover(force=True))
                if self.chat and self.cfg["notify_changes"] and (added or gone):
                    lines = []
                    for label, models in (("Available", added), ("Offline", gone)):
                        for m in models[:6]:
                            port = urllib.parse.urlparse(m["base"]).port
                            lines.append(f"{label} · <code>{esc(m['id'][:80])}</code> · {port}")
                    self.out.send("\n".join(lines), markup=kb([("Choose model", "s:model=rescan")]))
            except Exception as e:
                log("Discovery failed", type(e).__name__)

    def use_model(self, base: str, model: str, quiet=False, ctx=0):
        """Called only on startup or explicit selection. Backend processes belong to the user."""
        a = self.agent
        if model.startswith("comfy:"):
            self.studio.activate(base, model.split(":", 1)[1])
        else:
            key = self.cfg.get("profiles", {}).get(model, core.profile_for(model))
            if a.messages and key != core.PROFILE_KEY:
                a.save()
            self.studio.deactivate()
            core.set_profile(key)
            if key == "generic":
                core.P["model_desc"] = model
            a.base, a.model, a.max_ctx = base, model, ctx
            if not quiet or a.effort not in core.EFFORTS:
                a.effort = core.P["effort_default"]
            if a.messages:
                a.save()
            a.allowed_bash.clear()
            a.allowed_web.clear()
        if not quiet:
            self.attachments.clear()
            self.save_state()

    # ---- inbox (messages sent while busy) -------------------------------------------------------
    def take_inbox(self) -> list[str]:
        with self.inbox_lock:
            q, self.inbox = self.inbox, []
            return q

    # ---- answer pages ------------------------------------------------------------------------
    def thought_quote(self, res) -> str:
        r = (res.get("reasoning") or "").strip()
        if not r:
            return ""
        secs = res.get("think_s") or res.get("elapsed")
        label = f"Thought for {max(1, round(secs))}s" if secs else "Thought"
        t = r[-1200:]
        if len(r) > 1200:
            t = "…" + t[t.find("\n") + 1 :] if "\n" in t[:200] else "…" + t
        return f"<blockquote expandable>💭 <i>{label}</i>\n{esc(t)}</blockquote>"

    def remember_thought(self, res) -> str | None:
        r = (res.get("reasoning") or "").strip()
        if not r:
            return None
        key = str(next(self.uid))
        self.thoughts[key] = r
        while len(self.thoughts) > 60:
            self.thoughts.popitem(last=False)
        return key

    def send_answer_pages(self, pages: list[str], res, first: bool, meta: str = "", markup=None):
        """Send answer pages; the thought quote leads the first page, the meta line and buttons end the last."""
        self.log.close()
        htmls = [R.render(p) for p in pages] or [""]
        if first:
            q = self.thought_quote(res)
            if q:
                if R.vis_len(q) + R.vis_len(htmls[0]) + 2 <= 4000:
                    htmls[0] = q + ("\n" + htmls[0] if htmls[0] else "")
                else:
                    htmls.insert(0, q)
        if meta:
            m = f"<i>◆ {esc(meta)}</i>"
            if R.vis_len(htmls[-1]) + R.vis_len(m) + 2 <= 4000:
                htmls[-1] = (htmls[-1] + "\n\n" + m) if htmls[-1] else m
            else:
                htmls.append(m)
        for i, h in enumerate(htmls):
            if h.strip():
                self.out.send(h, markup=markup if i == len(htmls) - 1 else None)

    def on_response(self, res, view: StreamView | None):
        """show_response hook: tool steps are sent now; the final answer waits for its meta line."""
        if view is not None:
            view.close()
        committed = view.committed if view else 0
        first = not (view and view.sent_think) and committed == 0
        body = res["content"][committed:]
        if res["tool_calls"] and not res["cancelled"]:
            if body.strip():
                self.send_answer_pages(R.paginate(body), res, first)
            elif res["reasoning"].strip() and first:
                secs = max(1, round(res.get("think_s") or res["elapsed"]))
                self.log.add(f"<i>💭 Thought for {secs}s</i>")
            return
        self.pending = {"body": body, "res": res, "first": first}
        if res["cancelled"] or res["error"]:
            self.just_stopped = bool(res["cancelled"])
            self.flush_final("interrupted" if res["cancelled"] else "")

    def flush_final(self, meta: str = ""):
        p, self.pending = self.pending, None
        if p is None:
            return
        res = p["res"]
        tkey = self.remember_thought(res)
        row = [("🔄 Retry", "a:r")] + ([("💭 Thinking", f"a:t:{tkey}")] if tkey else []) + [("⚙", "s:open")]
        pages = R.paginate(p["body"])
        if not pages and not res["reasoning"].strip() and not meta:
            return
        self.send_answer_pages(pages, res, p["first"], meta=meta, markup=kb(row))

    def note(self, html: str):
        self.log.add(html)

    # ---- permission prompts and other menus from the core (replaces select_menu) ---------------
    def choose(self, options: list[str], default: int = 0, cancel: int | None = None) -> int:
        cancel = len(options) - 1 if cancel is None else cancel
        ctx = self.permit_ctx
        labels = [re.sub(r"\s*\((esc|shift\+tab)\)", "", o) for o in options]
        extra = None
        if ctx and len(options) == 3:
            html, labels = self.permit_card(*ctx)
            rows = [
                [(labels[0], "p:0"), (labels[2], "p:2")],
                [(labels[1], "p:1")],
                [("⚡ Bypass all prompts", "p:3")],
            ]
            extra = 3
        else:
            q = self.log.last_plain if time.time() - self.log.last_t < 1.0 else ""
            html = "❓ " + esc(re.sub(r"^\W+", "", q) or "Choose:")
            rows = [[((("✓ " if i == default else "") + lab)[:60], f"p:{i}")] for i, lab in enumerate(labels)]
        self.flush_final()
        if ctx:
            self.log.drop_held()
        self.log.close()
        ev = threading.Event()
        token = secrets.token_hex(8)
        rows = [[(text, f"{data}:{token}") for text, data in row] for row in rows]
        self.choice = {"ev": ev, "r": None, "feedback": None, "token": token}
        ref = self.out.send(html, markup=kb(*rows))
        while not ev.wait(0.25):
            if self.cancel.is_set():
                self.choice["r"] = cancel
                break
        r = self.choice["r"]
        fb = self.choice["feedback"]
        self.choice = None
        r = cancel if r is None else r
        if extra is not None and r == extra:
            self.agent.mode = "bypassPermissions"
            verdict = "⚡ Allowed · bypass mode on (no more prompts)"
            r = 0
        else:
            verdict = labels[r] if r < len(labels) else "?"
            if fb:
                verdict += f" · “{fb[:80]}”"
        self.out.edit(ref, f"{html}\n<i>→ {esc(verdict)}</i>")
        if ctx and r == 0 and ctx[0] in ("Edit", "Write"):
            self.skip_block = True  # the result diff would repeat the one in the prompt
        return r

    def permit_card(self, name: str, args: dict) -> tuple[str, list[str]]:
        a = self.agent
        if name == "Bash":
            cmd = args.get("command", "")
            desc = args.get("description", "")
            pre = core._bash_prefix(cmd)
            html = (
                f'❯ <b>Bash</b> · run this?\n<pre><code class="language-bash">{esc(cmd[:3000])}</code></pre>'
                + (f"\n<i>{esc(desc)}</i>" if desc else "")
            )
            return html, ["✅ Yes", f"♾ Always allow “{pre[:24]}”", "✋ No"]
        if name not in ("Edit", "Write"):
            icon = core.TOOL_ICON.get(name, "◆")
            if name == "browse":
                what = args.get("url") or "(current page)"
                acts = args.get("actions")
                body = f"<code>{esc(what)}</code>" + (
                    f"\n<pre>{esc(json.dumps(acts, indent=1)[:2500])}</pre>" if acts else ""
                )
            elif name == "run_code":
                lang = re.sub(r"[^\w+#-]", "", args.get("language") or "python")
                body = f'<pre><code class="language-{lang}">{esc(args.get("code", "")[:3000])}</code></pre>'
            else:
                body = f"<pre>{esc(json.dumps(args, indent=1)[:3000])}</pre>"
            return f"{icon} <b>{esc(name)}</b> · allow?\n{body}", [
                "✅ Yes",
                f"♾ Always allow {name}",
                "✋ No",
            ]
        path = a._abs(args.get("file_path", ""))
        short = core._short(path, a.cwd)
        if name == "Edit":
            try:
                old = Path(path).read_text()
                new = (
                    old.replace(args.get("old_string", ""), args.get("new_string", ""))
                    if args.get("replace_all")
                    else old.replace(args.get("old_string", ""), args.get("new_string", ""), 1)
                )
                d = diff_text(core._diff(old, new).plain)
            except OSError as e:
                d = f"cannot read {path}: {e}"
            html = f'✎ <b>Edit</b> <code>{esc(short)}</code> · apply?\n<pre><code class="language-diff">{esc(d)}</code></pre>'
        else:
            content = args.get("content", "")
            lines = content.splitlines()
            verb = "overwrite" if os.path.exists(path) else "create"
            ext = re.sub(r"[^\w+#-]", "", Path(path).suffix.lstrip(".")) or ""
            body = "\n".join(lines[:40]) + (f"\n… +{len(lines) - 40} lines" if len(lines) > 40 else "")
            body = body[:2800]
            code = (
                f'<pre><code class="language-{ext}">{esc(body)}</code></pre>'
                if ext
                else f"<pre>{esc(body)}</pre>"
            )
            html = f"✚ <b>Write</b> <code>{esc(short)}</code> · {verb} ({len(lines)} lines)?\n{code}"
        return html, ["✅ Yes", "♾ Yes to all edits", "✋ No"]

    # ---- incoming updates ----------------------------------------------------------------------
    def handle(self, u: dict):
        if "callback_query" in u:
            cq = u["callback_query"]
            chat = ((cq.get("message") or {}).get("chat") or {}).get("id")
            if (
                not self.chat
                or chat != self.chat
                or cq.get("from", {}).get("id", self.chat) != self.chat
                or cq["message"]["chat"].get("type", "private") != "private"
            ):
                self.out.quick("answerCallbackQuery", callback_query_id=cq["id"])
                return
            self.on_callback(cq)
        elif "message" in u:
            m = u["message"]
            chat = m["chat"]
            if chat.get("type") != "private":
                return
            if not self.chat:
                self.try_pair(m)
                return
            if chat["id"] != self.chat:
                return
            self.on_message(m)
        elif "stopped_message_generation" in u:
            s = u["stopped_message_generation"]
            if s.get("chat", {}).get("id") == self.chat:
                self.stop()

    def try_pair(self, m):
        code = self.cfg.get("pair_code", "")
        text = (m.get("text") or "").strip()
        if code and text in (f"/start {code}", code):
            self.chat = m["chat"]["id"]
            self.cfg["chat_id"], self.cfg["pair_code"] = self.chat, ""
            save_conf(self.cfg)
            log("Paired")
            self.out.send("🔗 <b>Paired.</b> This bot now answers only you.")
            self.cmd_start()

    def stop(self):
        self.cancel.set()
        ev = getattr(self.agent, "cancel_event", None)
        if ev is not None:
            ev.set()
        if self.choice:
            self.choice["ev"].set()

    def on_message(self, m: dict):
        text = (m.get("text") or m.get("caption") or "").strip()
        if m.get("document") or m.get("photo"):
            if not self.studio.active and not self.agent.model:
                return self.panel("model")
            if self.uploads >= 4:
                return self.out.send("Please wait for the current uploads.")
            self.uploads += 1
            threading.Thread(target=self.on_upload, args=(m, text), daemon=True).start()
            return
        if any(k in m for k in ("video", "voice", "audio", "animation", "video_note")):
            return self.out.send(
                "This version accepts text, photos and documents. Use /model for media generation."
            )
        if not text:
            return
        if self.studio.active and not text.startswith("/"):
            self.studio.on_text(text)
            return
        if not self.agent.model and not text.startswith("/"):
            return self.panel("model")
        if self.attachments and not text.startswith(("/", "!", "#")):
            text, self.attachments = text + "\n\n" + "\n".join(self.attachments), []
        if self.choice is not None and not text.startswith("/"):
            # typing while a prompt waits = "No, and tell it what to do differently"
            self.choice["feedback"] = text
            self.choice["r"] = None
            with self.inbox_lock:
                self.inbox.append(text)
            self.choice["ev"].set()
            return
        if text.startswith("/"):
            self.command(text, m)
            return
        self.submit(("turn", text, []), m)

    def submit(self, job, m: dict | None = None):
        if self.busy or not self.jobs.empty():
            if job[0] == "turn" and not job[2] and self.cfg["coding_tools"]:
                with self.inbox_lock:
                    self.inbox.append(job[1])
                if m:
                    self.out.quick(
                        "setMessageReaction",
                        chat_id=self.chat,
                        message_id=m["message_id"],
                        reaction=[{"type": "emoji", "emoji": "👀"}],
                    )
                return
        self.jobs.put(job)

    # ---- uploads ------------------------------------------------------------------------------
    def on_upload(self, m: dict, caption: str):
        a = self.agent
        try:
            doc = m.get("document") or {}
            if self.studio.active and (m.get("photo") or str(doc.get("mime_type", "")).startswith("image/")):
                fid = (
                    max(m["photo"], key=lambda p: p.get("file_size", 0) or p["width"] * p["height"])[
                        "file_id"
                    ]
                    if m.get("photo")
                    else doc["file_id"]
                )
                return self.studio.on_photo(self.tg.download(fid), caption)
            if self.studio.active:
                return self.out.send("This workflow requires text or an image reference.")
            if not self.cfg["coding_tools"]:
                photo = m.get("photo")
                file = max(photo, key=lambda f: f["width"] * f["height"]) if photo else doc
                mime = "image/jpeg" if photo else file.get("mime_type", "")
                data = self.tg.download(file["file_id"])
                if mime in core.IMAGE_MIME.values():
                    if len(data) > core.MAX_IMAGE_BYTES:
                        return self.out.send("Image exceeds 10 MiB.")
                    url = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
                    return self.submit(("turn", caption or "Describe this image.", [url]))
                if len(data) > 100_000 or b"\0" in data:
                    return self.out.send("Please send a UTF-8 text file under 100 KB or an image.")
                try:
                    body = data.decode("utf-8")
                except UnicodeDecodeError:
                    return self.out.send("This file is not UTF-8 text.")
                return self.submit(("turn", (caption or "Summarize this document.") + "\n\n" + body, []))
            if m.get("photo"):
                ph = max(m["photo"], key=lambda p: p.get("file_size", 0) or p["width"] * p["height"])
                data = self.tg.download(ph["file_id"])
                d = Path("~/.cache/telegram-ai-frontend/photos").expanduser()
                d.mkdir(parents=True, exist_ok=True)
                path = d / f"photo-{a.session_id}-{secrets.token_hex(8)}.jpg"
                path.write_bytes(data)
                ref = f"[The user sent an image, saved at {path}. Read it to see it.]"
                self.out.send(
                    f"🖼 Saved <code>{esc(short_home(str(path)))}</code>"
                    + ("" if caption else " · <i>it goes with your next message</i>")
                )
                if caption:
                    self.submit(("turn", f"{caption}\n\n{ref}", []), m)
                else:
                    self.attachments.append(ref)
            else:
                doc = m["document"]
                if (doc.get("file_size") or 0) > 20 * 1024 * 1024:
                    self.out.send("⚠ Telegram bots can only download files up to 20 MB.")
                    return
                data = self.tg.download(doc["file_id"])
                name = re.sub(r"[/\\\x00]", "_", doc.get("file_name") or f"upload-{int(time.time())}")
                path = Path(a.cwd) / name
                for k in range(1000):
                    if k:
                        path = Path(a.cwd) / f"{Path(name).stem}-{k}{Path(name).suffix}"
                    try:
                        with path.open("xb") as stream:
                            stream.write(data)
                        break
                    except FileExistsError:
                        continue
                else:
                    raise ValueError("Too many files with this name")
                rel = core._short(str(path), a.cwd)
                self.out.send(
                    f"📎 Saved <code>{esc(rel)}</code> ({len(data):,} bytes) in <code>"
                    f"{esc(short_home(a.cwd))}</code>"
                    + ("" if caption else " · <i>it goes with your next message</i>")
                )
                ref = f"@{rel}" if " " not in rel else f"[The user uploaded {path}]"
                if caption:
                    self.submit(("turn", f"{caption}\n\n{ref}", []), m)
                else:
                    self.attachments.append(ref)
        except Exception as e:  # noqa: BLE001
            self.out.send(f"⚠ Upload failed ({type(e).__name__}).")
        finally:
            self.uploads -= 1

    # ---- the worker ---------------------------------------------------------------------------
    def worker(self):
        while True:
            job = self.jobs.get()
            self.busy = True
            self.cancel.clear()
            try:
                self.run_job(job)
            except Exception as e:  # noqa: BLE001
                log("job error:", traceback.format_exc())
                try:
                    self.note(f"⚠ <i>Error: {esc(str(e))}</i>")
                except Exception:  # noqa: BLE001
                    pass
            try:
                self.flush_final()
                self.log.close()
            except Exception:  # noqa: BLE001
                log("after-job error:", traceback.format_exc())
            self.cancel.clear()
            self.save_state()
            if self.jobs.empty():
                q = self.take_inbox()
                if q:
                    self.jobs.put(("turn", "\n\n".join(q), []))

            self.jobs.task_done()
            self.busy = False

    def ensure_cwd(self, notify: bool = True):
        """The working folder may be deleted or renamed while the bot runs: move to the nearest one that exists."""
        a = self.agent
        if os.path.isdir(a.cwd):
            return
        old, p = a.cwd, a.cwd
        while p not in ("/", "") and not os.path.isdir(p):
            p = os.path.dirname(p.rstrip("/"))
        a.cwd = p if os.path.isdir(p) and p != "/" else str(Path.home())
        os.chdir(a.cwd)
        self.dirs = {}
        self.save_state()
        if notify:
            self.out.send(
                f"📂 <code>{esc(short_home(old))}</code> no longer exists; working in "
                f"<code>{esc(short_home(a.cwd))}</code> (change it with /cd)"
            )

    def run_job(self, job):
        a = self.agent
        kind = job[0]
        self.ensure_cwd()
        ev = getattr(a, "cancel_event", None)
        if ev is not None:
            ev.clear()
        if kind == "comfy":
            return self.studio.generate(job[1])
        if not a.model or not any(m["base"] == a.base and m["id"] == a.model for m in self.discover()):
            return self.out.send("The selected model is offline. Use /model and resend your message.")
        if kind == "swarm":
            return self.run_swarm(job[1])
        if self.cfg["coding_tools"] and not a.web_tools:
            a.web_tools = a.load_web_tools()
        if kind == "turn":
            text, images = job[1], job[2]
            if self.cfg["coding_tools"] and text.startswith("!"):
                return self.run_shell(text[1:].strip())
            if self.cfg["coding_tools"] and text.startswith("#"):
                p = Path(a.cwd) / core.MEMFILE
                with p.open("a") as f:
                    f.write(f"- {text[1:].strip()}\n")
                return self.note(f"<i>   ⎿ Saved to {esc(core._short(str(p), a.cwd))}</i>")
            content = core.expand_mentions(a, text) if self.cfg["coding_tools"] else text
            if images:
                content = [{"type": "text", "text": content}] + [
                    {"type": "image_url", "image_url": {"url": url}} for url in images
                ]
            self.log.close()
            a.run_turn(content)
            if a.max_ctx and a.ctx_used > 0.85 * a.max_ctx:
                self.note("<i>⚠ Context is 85% full; compacting…</i>")
                a.compact()

        elif kind == "compact":
            a.compact(job[1])
        elif kind == "init":
            core.handle_command(a, "/init")
        elif kind == "retry":
            idx = next(
                (
                    i
                    for i in range(len(a.messages) - 1, -1, -1)
                    if a.messages[i]["role"] == "user"
                    and not str(a.messages[i].get("content", "")).startswith(
                        ("[Request interrupted", "[The user sent", "<bash-input>")
                    )
                ),
                None,
            )
            if idx is None:
                return self.note("<i>Nothing to retry</i>")
            content = a.messages[idx]["content"]
            a.messages = a.messages[:idx]
            self.note("<i>🔄 Retrying the last request…</i>")
            self.log.close()
            a.run_turn(content)

    def run_swarm(self, goal):
        ref = self.out.send("Planning…")

        def progress(stage):
            self.out.edit(ref, esc(stage) + "…")

        try:
            result = asyncio.run(run_team(self.agent.base, self.agent.model, goal, self.cancel, progress))
        except Exception as e:
            log("Swarm failed", type(e).__name__)
            return self.out.edit(ref, "Swarm failed. Check /model and the server context limit.")
        self.out.edit(ref, "Swarm complete" if result else "Swarm cancelled")
        if result:
            for page in R.paginate(result):
                self.out.send(R.render(page))

    def run_shell(self, cmd: str):
        a = self.agent
        core.console.print(core._tool_header("Bash", cmd))
        o = a.t_Bash(cmd)
        a.messages.append(
            {
                "role": "user",
                "content": f"<bash-input>{cmd}</bash-input>\n"
                f"<bash-output>{core._trunc(o, 8000)}</bash-output>",
            }
        )
        a.messages.append({"role": "assistant", "content": "(noted the command output)"})
        a.save()

    # ---- commands ----------------------------------------------------------------------------
    def command(self, text: str, m: dict):
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        a = self.agent
        simple = {
            "/start": self.cmd_start,
            "/help": self.cmd_help,
            "/settings": lambda: self.panel("main"),
            "/menu": lambda: self.panel("main"),
            "/status": self.cmd_status,
            "/context": self.cmd_status,
            "/cost": self.cmd_status,
            "/todos": self.cmd_todos,
            "/memory": self.cmd_memory,
            "/export": self.cmd_export,
            "/chats": lambda: self.panel("chats"),
            "/resume": lambda: self.panel("chats"),
            "/delete": lambda: self.panel("chats"),
        }
        if not self.cfg["coding_tools"] and cmd in ("/memory", "/mode", "/cd", "/init"):
            return self.out.send("Coding tools are disabled in the local configuration.")
        if cmd == "/swarm":
            if self.studio.active or not a.model:
                return self.out.send("Choose a chat model with /model before running a swarm.")
            if not arg:
                return self.out.send("Use /swarm followed by a self-contained goal.")
            return self.submit(("swarm", arg))
        if cmd in simple:
            return simple[cmd]()
        if cmd == "/stop":
            return self.stop() if (self.busy or self.choice) else self.out.send("<i>Nothing is running.</i>")
        if self.studio.active and cmd in ("/new", "/clear"):
            return self.studio.new_card("")
        if self.studio.active and cmd == "/retry":
            if not self.studio.last_spec:
                return self.out.send("<i>Nothing to retry yet.</i>")
            return self.jobs.put(("comfy", dict(self.studio.last_spec, lock=True)))
        if cmd in ("/new", "/clear"):
            if self.busy:
                return self.out.send("<i>Busy — press Stop on the live reply or send /stop first.</i>")
            a.save()
            a.reset_conversation()
            self.save_state()
            return self.out.send(
                f"🆕 <b>New conversation</b> · <code>{esc(a.model)}</code> · "
                f"<code>{esc(short_home(a.cwd))}</code>"
            )
        if cmd == "/thinking":
            self.live_thinking = not self.live_thinking
            self.save_state()
            return self.out.send(f"💭 Live thinking <b>{'on' if self.live_thinking else 'off'}</b>")
        if cmd == "/mode":
            if arg in core.MODES:
                a.mode = arg
                self.save_state()
                return self.out.send(f"{MODE_ICON[arg]} Mode <b>{arg}</b> · {MODE_DESC[arg]}")
            return self.panel("mode")
        if cmd == "/effort":
            if arg in core.EFFORTS:
                a.effort = arg
                self.save_state()
                return self.out.send(f"🧠 Effort <b>{arg}</b> · {esc(core.P['effort_desc'][arg])}")
            return self.panel("effort")
        if cmd == "/model":
            return self.panel("model", arg="rescan")
        if cmd == "/cd":
            if not arg:
                self.dirs = {"path": a.cwd, "page": 0}
                return self.panel("dir")
            p = a._abs(arg)
            if self.busy:
                return self.out.send("<i>Busy — stop it first.</i>")
            if not os.path.isdir(p):
                return self.out.send(f"⚠ No such folder: <code>{esc(p)}</code>")
            a.cwd = p
            os.chdir(p)
            self.save_state()
            return self.out.send(f"📂 <code>{esc(short_home(p))}</code>")
        if cmd == "/compact":
            return self.submit(("compact", arg))
        if cmd == "/init":
            return self.submit(("init",))
        if cmd == "/retry":
            return self.submit(("retry",))
        self.out.send(f"Unknown command <code>{esc(cmd)}</code> · /help")

    def header(self) -> str:
        a = self.agent
        if self.studio.active:
            return (
                f"◆ <b>ComfyUI</b> · {esc(self.studio.label())}\n<code>{esc(self.studio.base)}</code> · "
                "your messages become prompt cards"
            )
        if not a.model:
            return "Choose a local model with /model."
        up = "●" if self.metrics.up or not self.metrics.t else "○"
        port = urllib.parse.urlparse(a.base).port
        if not self.cfg["coding_tools"]:
            return f"<b>{esc(core.SHORT)}</b> {up} · <code>{esc(a.model)}</code> · {port} · {esc(a.effort)}"
        return (
            f"◆ <b>{esc(core.SHORT)}</b> {up}\n<code>{esc(a.model)}</code> · {core._k(a.max_ctx)} ctx · :{port}\n"
            f"{MODE_ICON.get(a.mode, '')} {a.mode} · 🧠 {a.effort} · 📂 <code>{esc(short_home(a.cwd))}</code>"
        )

    def cmd_start(self):
        a = self.agent
        if not self.cfg["coding_tools"]:
            return self.out.send(
                self.header() + "\n\nUse /model to choose a chat, image or video model. "
                "Use /swarm for independent reports on a goal. See /help for commands.",
                markup=kb([("Choose model", "s:model=rescan"), ("Status", "st:new")]),
            )
        recent = [s for s in core.Agent.sessions() if s["id"] != a.session_id][:3]
        rec = "".join(
            f"\n↺ {esc((s.get('title') or '(untitled)')[:48])} · <i>{core.ago(s.get('updated', 0))}</i>"
            for s in recent
        )
        html = (
            f"{self.header()}\n\nJust type: the model reads, edits and runs code on this machine; edits and "
            "commands ask first. Tap ■ on a live reply to stop it."
            f"\n<b>!</b>cmd shell · <b>#</b>note memory · <b>@</b>path attach · send files or photos"
            + (f"\n\n<b>Recent</b>{rec}" if rec else "")
        )
        self.out.send(
            html, markup=kb([("⚙ Settings", "s:open"), ("🗂 Chats", "s:openchats"), ("📊 Status", "st:new")])
        )

    def comfy_intro(self):
        st = self.studio
        f = tg_comfy.C.FAMILIES[st.family]
        if st.family == "flux3":
            body = (
                "Send a description and you get a prompt card: check the ✅/⚠ list, set size, steps and seed, "
                "then ▶ Generate. Send photos to use them as references for edits (<code>&lt;ref_image_0&gt;</code>"
                "). 🪄 Upsample lets the local model expand a short idea."
            )
        else:
            body = (
                "Send a description of the shot and you get a prompt card: 🪄 Structure puts it in H3's three "
                "sections (description, soundscape, music); set duration, size, steps, seed, turbo; then ▶ "
                "Generate. Videos come with sound."
            )
        self.out.send(
            f"{f['icon']} <b>{esc(f['name'])}</b> is active.\n{body}\n"
            "/model switches back to a language model."
        )

    def cmd_help(self):
        rows = [
            ("/swarm goal", "plan, run parallel tasks and combine the reports"),
            ("/new", "new conversation"),
            ("/chats", "resume or delete conversations"),
            ("/settings", "model, mode, effort, thinking, folder"),
            ("/status", "server, GPU, cache, context"),
            ("/stop", "interrupt (or ■ on the live reply)"),
            ("/retry", "regenerate the last answer"),
            ("/model", "switch between the models on this machine"),
            ("/mode", "permission mode"),
            ("/effort", "reasoning effort"),
            ("/thinking", "live thinking on/off"),
            ("/cd [path]", "working folder (browser without a path)"),
            ("/compact [focus]", "summarise to free context"),
            ("/todos", "the model's task list"),
            ("/export", "conversation as a Markdown file"),
            ("/memory", f"show {core.MEMFILE} notes"),
            ("/init", f"write {core.MEMFILE} for this codebase"),
        ]
        if not self.cfg["coding_tools"]:
            return self.out.send(
                "\n".join(
                    f"{c} · {esc(d)}"
                    for c, d in rows
                    if c.split()[0] not in {"/cd", "/mode", "/memory", "/init", "/todos"}
                )
                + "\nSend photos or short UTF-8 documents to a compatible chat model. "
                "Select FLUX or H3 for generation cards."
            )
        html = (
            f"◆ <b>{esc(core.APP)}</b> on Telegram · v{VERSION}\n\n"
            + "\n".join(f"{c} · {esc(d)}" for c, d in rows)
            + "\n\n🎨 <b>Images and video</b>: /model → FLUX.3 Klein or MiniMax H3 (ComfyUI); your messages then "
            "become prompt cards with size, steps, seed and duration buttons"
            + "\n\n<b>!</b>cmd run a shell command (output joins the context)\n<b>#</b>note append to "
            f"{core.MEMFILE}\n<b>@</b>path attach a file or folder\n📎 files are saved in the working folder; "
            "🖼 photos go to the model when it supports images\n✋ typing while a prompt waits = “No, do this "
            "instead”\n💬 messages sent while it works reach the model at its next step"
        )
        self.out.send(html)

    def cmd_todos(self):
        t = self.agent.todos
        if not t:
            return self.out.send("<i>No todos</i>")
        done = sum(1 for x in t if x.get("status") == "completed")
        self.out.send(
            f"☰ <b>Todos</b> {done}/{len(t)}\n"
            + "\n".join(
                f"{TODO_ICONS.get({'completed': '✔', 'in_progress': '◐'}.get(x.get('status'), '○'))} {esc(x.get('content', ''))}"
                for x in t
            )
        )

    def cmd_memory(self):
        a = self.agent
        files = [
            p
            for p in [
                core.HOME / core.MEMFILE,
                Path(a.cwd) / core.MEMFILE,
                Path(a.cwd) / "AGENTS.md",
                Path(a.cwd) / "CLAUDE.md",
            ]
            if p.is_file()
        ]
        if not files:
            return self.out.send(
                f"<i>No memory files. Send</i> <code># a note</code> <i>to start "
                f"{esc(core.MEMFILE)}, or /init to write one for this codebase.</i>"
            )
        parts = [
            f"📝 <code>{esc(short_home(str(p)))}</code>\n<pre>{esc(p.read_text(errors='replace')[:1500])}</pre>"
            for p in files
        ]
        self.out.send("\n".join(parts)[:4000] if R.vis_len("\n".join(parts)) < 3900 else parts[0][:3900])

    def cmd_export(self):
        a = self.agent
        if not a.messages:
            return self.out.send("<i>Nothing to export yet.</i>")
        parts = []
        for m in a.messages:
            c = m.get("content")
            c = c if isinstance(c, str) else " ".join(x.get("text", "[image]") for x in c or [])
            c = c or ""
            if m["role"] == "user":
                parts.append(f"## User\n\n{c}")
            elif m["role"] == "assistant":
                s = c or ""
                for tc in m.get("tool_calls") or []:
                    s += f"\n\n`{tc['function']['name']}` {tc['function']['arguments']}"
                parts.append(f"## {core.SHORT}\n\n{s.strip()}")
            elif m["role"] == "tool":
                parts.append(f"```\n{(c or '')[:4000]}\n```")
        self.out.document(
            f"{core.CMD}-session-{a.session_id}.md",
            ("\n\n".join(parts) + "\n").encode(),
            caption=f"📤 {esc((a.messages[0].get('content') or '')[:60] if isinstance(a.messages[0].get('content'), str) else 'conversation')}",
        )

    def status_html(self) -> str:
        a, mt = self.agent, self.metrics
        if self.studio.active:
            return "\n".join([self.header(), ""] + self.studio.status_lines())
        if time.time() - mt.t > 3:
            mt.poll()
        m, s = mt.m, a.stats
        lines = [self.header(), ""]
        if not mt.up:
            lines.append("Choose an available model with /model.")
        elif not m:
            lines.append("API detected · no vLLM metrics")
        else:
            gen = mt.hist[-1] if mt.hist else 0
            run, wait = int(m.get("vllm:num_requests_running", 0)), int(m.get("vllm:num_requests_waiting", 0))
            lines.append(
                f"⚡ <b>{gen:,.0f}</b> tok/s out · peak {max(mt.hist, default=0):,.0f} · {run} running · "
                f"{wait} queued"
            )
            lines.append(f"<code>{spark(mt.hist)}</code>")
            kv = m.get("vllm:kv_cache_usage_perc", 0.0)
            q, h = m.get("vllm:prefix_cache_queries_total", 0.0), m.get("vllm:prefix_cache_hits_total", 0.0)
            dr, acc = (
                m.get("vllm:spec_decode_num_drafts_total", 0.0),
                m.get("vllm:spec_decode_num_accepted_tokens_total", 0.0),
            )
            c = f"🗄 KV {100 * kv:.0f}% · prefix hits {100 * h / q:.0f}%" if q else f"🗄 KV {100 * kv:.0f}%"
            if dr:
                c += f" · {core.P.get('spec', 'MTP')} {1 + acc / dr:.2f} tok/step"
            lines.append(c)
        g = gpu_stats()
        if g:
            lines.append(
                f"🎛 {esc(g['name'])} {g['mem']:.0f}/{g['total']:.0f} GiB · {g['util']:.0f}% · "
                f"{g['power']:.0f} W · {g['temp']:.0f}°C"
            )
        frac = a.ctx_used / a.max_ctx if a.max_ctx else 0
        lines.append(f"🧠 {bar(frac)} {core._k(a.ctx_used)} / {core._k(a.max_ctx)} ({100 * frac:.1f}%)")
        cached = f" · {100 * s['cached'] / s['prompt']:.0f}% cached" if s["prompt"] else ""
        speed = f" · {s.get('gen_tok', 0) / s['gen_s']:.0f} tok/s" if s["gen_s"] else ""
        lines.append(f"📈 {core._k(s['prompt'])} in · {core._k(s['completion'])} out{cached}{speed}")
        lines.append(f"🗨 <code>{a.session_id}</code> · {len(a.messages)} messages")
        extra = []
        if hasattr(a, "web_tools"):
            extra.append("🌐 web tools on" if a.web_tools else "🌐 web tools off")
        jobs = getattr(a, "bg_jobs", {})
        running = [k for k, j in jobs.items() if j["proc"].poll() is None]
        if jobs:
            extra.append(
                f"⏱ {len(running)} background job{'s' * (len(running) != 1)} running"
                + (f" ({', '.join(running[:4])})" if running else "")
            )
        if extra:
            lines.append(" · ".join(extra))
        if a.todos:
            done = sum(1 for x in a.todos if x.get("status") == "completed")
            cur = next((x["content"] for x in a.todos if x.get("status") == "in_progress"), "")
            lines.append(f"☰ {done}/{len(a.todos)} todos" + (f" · 🔄 {esc(cur[:60])}" if cur else ""))
        if a.edited:
            lines.append(
                "✎ "
                + " · ".join(
                    f"<code>{esc(core._short(p, a.cwd)[-40:])}</code> +{x[0]} −{x[1]}"
                    for p, x in sorted(a.edited.items())[-6:]
                )
            )
        if self.busy:
            lines.append("◆ <i>working…</i>")
        return "\n".join(lines)

    def cmd_status(self):
        self.out.send(self.status_html(), markup=kb([("🔄 Refresh", "st:r"), ("⚙ Settings", "s:main")]))

    # ---- settings panel (one message, edited in place) --------------------------------------
    def panel(self, page: str, ref: MsgRef | None = None, arg: str = ""):
        html, markup = self.panel_view(page, arg)
        if ref is None:
            self.out.send(html, markup=markup)
        else:
            self.out.edit(ref, html, markup)

    def panel_view(self, page: str, arg: str = "") -> tuple[str, dict]:
        a = self.agent
        self.ensure_cwd(notify=False)
        back = [("« Back", "s:main")]
        if page == "main" and self.studio.active:
            html = (
                f"⚙ <b>Settings</b>\n{esc(self.studio.label())} on ComfyUI · <code>{esc(self.studio.base)}</code>"
                "\n<i>Prompts become prompt cards; size, steps, seed and duration are set on each card and the "
                "last values you used become the defaults.</i>"
            )
            return html, kb([("🤖 Model", "s:model"), ("📊 Status", "st:r")], [("✖ Close", "s:close")])
        if page == "main" and not self.cfg["coding_tools"]:
            return self.header(), kb(
                [("Model", "s:model"), ("Effort", "s:effort"), ("Status", "st:r")],
                [("New", "s:new"), ("Chats", "s:chats"), ("Export", "s:export")],
                [("Close", "s:close")],
            )
        if page == "main":
            html = (
                f"⚙ <b>Settings</b>\n🤖 <code>{esc(a.model)}</code> · {core._k(a.max_ctx)} ctx\n"
                f"{MODE_ICON.get(a.mode, '')} Mode <b>{a.mode}</b> · {MODE_DESC.get(a.mode, '')}\n"
                f"🧠 Effort <b>{a.effort}</b> · {esc(core.P['effort_desc'].get(a.effort, ''))}\n"
                f"💭 Live thinking <b>{'on' if self.live_thinking else 'off'}</b>\n"
                f"📂 <code>{esc(short_home(a.cwd))}</code>"
            )
            return html, kb(
                [
                    ("🤖 Model", "s:model"),
                    (f"{MODE_ICON.get(a.mode, '🔐')} Mode", "s:mode"),
                    ("🧠 Effort", "s:effort"),
                ],
                [
                    (f"💭 Live thinking: {'on' if self.live_thinking else 'off'}", "s:think"),
                    ("📂 Folder", "s:dir"),
                ],
                [("🆕 New", "s:new"), ("🗂 Chats", "s:chats"), ("📊 Status", "st:r")],
                [("🗜 Compact", "s:compact"), ("📤 Export", "s:export"), ("✖ Close", "s:close")],
            )
        if page == "mode":
            rows = [
                [(("✓ " if m == a.mode else "") + f"{MODE_ICON[m]} {m}", f"s:mode={m}")] for m in core.MODES
            ]
            return (
                "🔐 <b>Permission mode</b>\n"
                + "\n".join(f"{MODE_ICON[m]} <b>{m}</b> · {MODE_DESC[m]}" for m in core.MODES)
            ), kb(*rows, back)
        if page == "effort":
            rows = [[(("✓ " if e == a.effort else "") + e, f"s:effort={e}")] for e in core.EFFORTS]
            return (
                "🧠 <b>Reasoning effort</b>\n"
                + "\n".join(f"<b>{e}</b> · {esc(core.P['effort_desc'][e])}" for e in core.EFFORTS)
            ), kb(*rows, back)
        if page == "model":
            ms = self.discover(force=arg == "rescan")
            rows = []
            for m in ms[:12]:
                port = urllib.parse.urlparse(m["base"]).port
                cur = m["base"] == a.base and m["id"] == a.model
                if m.get("kind") == "comfy":
                    cur = (
                        self.studio.active
                        and self.studio.base == m["base"]
                        and m["id"] == f"comfy:{self.studio.family}"
                    )
                    rows.append(
                        [
                            (
                                ("✓ " if cur else "") + self.studio.label(m["id"][6:]) + f" :{port}",
                                f"s:model={model_key(m)}",
                            )
                        ]
                    )
                    continue
                cur = cur and not self.studio.active
                rows.append(
                    [(("✓ " if cur else "● ") + f"{m['id'][:40]} :{port}", f"s:model={model_key(m)}")]
                )

            def line(m):
                if m.get("kind") == "comfy":
                    f = tg_comfy.C.FAMILIES[m["id"][6:]]
                    return f"{f['icon']} <b>{esc(f['name'])}</b> · {f['kind']} · ComfyUI {esc(m['base'])}"
                return f"● <code>{esc(m['id'][:96])}</code> · {core._k(m['ctx'])} ctx · {esc(m['base'])}"

            html = "🤖 <b>Models on this machine</b>\n" + (
                "\n".join(line(m) for m in ms[:12])
                or "<i>No supported models detected. Check the local server, then tap Rescan.</i>"
            )
            html += "\n<i>The conversation carries over when you switch.</i>"
            return html, kb(*rows, [("🔄 Rescan", "s:model=rescan")], back)
        if page == "dir":
            p = self.dirs.get("path") or a.cwd
            if not os.path.isdir(p):
                p = a.cwd
                self.dirs = {"path": p, "page": 0}
            try:
                subs = sorted(e.name for e in os.scandir(p) if e.is_dir() and not e.name.startswith("."))
            except OSError:
                subs = []
            pg = int(self.dirs.get("page", 0))
            per = 10
            self.dirs.update(path=p, subs=subs)
            shown = subs[pg * per : (pg + 1) * per]
            rows = [
                [(f"📁 {n[:30]}", f"d:i:{pg * per + k}") for k, n in enumerate(shown[j : j + 2], j)]
                for j in range(0, len(shown), 2)
            ]
            nav = ([("◀", "d:p:-1")] if pg > 0 else []) + (
                [("▶", "d:p:1")] if (pg + 1) * per < len(subs) else []
            )
            html = (
                f"📂 <b>Working folder</b>\n<code>{esc(short_home(p))}</code>\n"
                f"<i>{len(subs)} folder{'s' * (len(subs) != 1)} · tools run here</i>"
                + (f"\n<i>current: {esc(short_home(a.cwd))}</i>" if p != a.cwd else "")
            )
            return html, kb(
                *rows, nav, [("⬆ Up", "d:up"), ("🏠 Home", "d:home"), ("✓ Work here", "d:ok")], back
            )
        if page == "chats":
            ss = core.Agent.sessions()
            per = 7
            pg = int(arg or 0)
            pages = max(1, (len(ss) + per - 1) // per)
            pg = min(pg, pages - 1)
            shown = ss[pg * per : (pg + 1) * per]
            rows = [
                [
                    (
                        (
                            ("▸ " if s["id"] == a.session_id else "")
                            + (s.get("title") or "(untitled)").replace("\n", " ")
                        )[:38]
                        + f" · {core.ago(s.get('updated', 0))}",
                        f"h:o:{s['id']}",
                    )
                ]
                for s in shown
            ]
            nav = ([("◀", f"h:l:{pg - 1}")] if pg > 0 else []) + (
                [("▶", f"h:l:{pg + 1}")] if pg + 1 < pages else []
            )
            html = (
                f"🗂 <b>Conversations</b> · {len(ss)} saved"
                + (f" · page {pg + 1}/{pages}" if pages > 1 else "")
                + f"\n<i>{esc(core.APP)} history, shared with the</i> <code>{esc(core.CMD)}</code> <i>terminal app</i>"
            )
            if not ss:
                html += "\n\n<i>No saved conversations yet.</i>"
            return html, kb(
                *rows, nav, [("🆕 New", "s:new")] + ([("🗑 Delete all…", "h:da")] if ss else []), back
            )
        if page == "card":
            s = next((x for x in core.Agent.sessions() if x["id"] == arg), None)
            if not s:
                return "<i>That conversation is gone.</i>", kb([("« Chats", "s:chats")])
            msgs = s["messages"]
            lu = next(
                (
                    m["content"]
                    for m in reversed(msgs)
                    if m["role"] == "user"
                    and isinstance(m.get("content"), str)
                    and not m["content"].startswith(("[", "<bash"))
                ),
                "",
            )
            la = next(
                (
                    m.get("content")
                    for m in reversed(msgs)
                    if m["role"] == "assistant" and (m.get("content") or "").strip()
                ),
                "",
            )
            html = (
                f"🗨 <b>{esc((s.get('title') or '(untitled)')[:80])}</b>\n"
                f"<code>{esc(short_home(s.get('cwd', '')))}</code> · {core.ago(s.get('updated', 0))} · "
                f"{len(msgs)} messages"
                + (" · <i>current</i>" if s["id"] == a.session_id else "")
                + (f"\n\n› {esc(lu[:300])}" if lu else "")
                + (f"\n\n◆ {esc(R.strip_tags(R.render(la))[:600])}" if la else "")
            )
            return html, kb(
                [("↺ Resume", f"h:r:{arg}"), ("🗑 Delete", f"h:d:{arg}")], [("« Chats", "s:chats")]
            )
        return "?", kb(back)

    # ---- button presses ----------------------------------------------------------------------
    def on_callback(self, cq: dict):
        data = cq.get("data") or ""
        ref = MsgRef(cq["message"]["message_id"])
        a = self.agent
        toast = None

        def answer(t=None, alert=False):
            self.out.quick(
                "answerCallbackQuery",
                callback_query_id=cq["id"],
                **({"text": t} if t else {}),
                **({"show_alert": True} if alert else {}),
            )

        if not self.cfg["coding_tools"] and (
            data == "s:mode" or data.startswith(("s:mode=", "s:dir", "d:", "p:"))
        ):
            return answer("Coding tools disabled")
        if data.startswith("c:"):
            if not self.studio.active:
                return answer("Choose a media model with /model first.")
            return self.studio.on_button(data, answer)
        if data.startswith("p:"):
            choice = self.choice
            _, _, payload = data.partition(":")
            value, _, token = payload.partition(":")
            if not choice or choice["ev"].is_set() or choice["token"] != token or not value.isdecimal():
                return answer("This prompt has expired")
            choice["r"] = int(value)
            choice["ev"].set()
            return answer()
        busy_block = {"s:new", "h:r", "d:ok", "s:compact"}
        if (
            (self.busy or self.jobs.unfinished_tasks or self.uploads)
            and data != "s:model=rescan"
            and (data in busy_block or data.startswith(("h:r:", "s:model=", "h:d", "h:x", "a:r")))
        ):
            return answer("Busy — tap ■ on the live reply or send /stop first", alert=True)
        if data == "st:r":
            answer()
            return self.out.edit(
                ref, self.status_html(), kb([("🔄 Refresh", "st:r"), ("⚙ Settings", "s:main")])
            )
        if data == "st:new":
            answer()
            return self.cmd_status()
        if data == "a:r":
            answer("Retrying…")
            return self.submit(("retry",))
        if data.startswith("a:t:"):
            r = self.thoughts.get(data[4:])
            if not r:
                return answer("That thinking is no longer in memory")
            answer()
            pages = R.paginate(r)
            if len(pages) > 3:
                return self.out.document("thinking.md", r.encode(), caption="💭 Full thinking")
            for i, pgs in enumerate(pages):
                self.out.send(
                    ("💭 <b>Thinking</b>\n" if i == 0 else "") + f"<blockquote expandable>{R.render(pgs)}"
                    "</blockquote>"
                )
            return
        if data.startswith("s:"):
            key, _, val = data[2:].partition("=")
            if key in ("open", "openchats"):
                answer()
                return self.panel("main" if key == "open" else "chats")
            if key == "close":
                answer()
                return self.out.delete(ref)
            if key == "new":
                a.save()
                a.reset_conversation()
                self.save_state()
                answer("New conversation")
                return self.out.edit(
                    ref,
                    f"🆕 <b>New conversation</b> · <code>{esc(a.model)}</code> · "
                    f"<code>{esc(short_home(a.cwd))}</code>",
                )
            if key == "think":
                self.live_thinking = not self.live_thinking
                self.save_state()
                toast = f"Live thinking {'on' if self.live_thinking else 'off'}"
                key = "main"
            if key == "mode" and val:
                a.mode = val
                self.save_state()
                toast, key = f"Mode: {val}", "main"
            if key == "effort" and val:
                a.effort = val
                self.save_state()
                toast, key = f"Effort: {val}", "main"
            if key == "model" and val and val != "rescan":
                match = next((m for m in self.discover(force=True) if model_key(m) == val), None)
                if not match:
                    answer("That model is offline. Choose an available model.")
                    return self.panel("model", ref)
                self.use_model(match["base"], match["id"], ctx=match["ctx"])
                toast = "Model: " + (self.studio.label() if self.studio.active else match["id"][:40])
                if self.studio.active:
                    self.comfy_intro()
                key = "main"
            if key == "compact":
                answer("Compacting…")
                return self.submit(("compact", ""))
            if key == "export":
                answer()
                return self.cmd_export()
            if key == "dir":
                self.dirs = {"path": a.cwd, "page": 0}
            answer(toast)
            return self.panel(key, ref, val)
        if data.startswith("d:"):
            p = self.dirs.get("path") or a.cwd
            if data.startswith("d:i:"):
                subs = self.dirs.get("subs") or []
                i = int(data[4:])
                if i < len(subs):
                    self.dirs = {"path": os.path.join(p, subs[i]), "page": 0}
            elif data.startswith("d:p:"):
                self.dirs["page"] = max(0, int(self.dirs.get("page", 0)) + int(data[4:]))
            elif data == "d:up":
                self.dirs = {"path": os.path.dirname(p.rstrip("/")) or "/", "page": 0}
            elif data == "d:home":
                self.dirs = {"path": str(Path.home()), "page": 0}
            elif data == "d:ok":
                a.cwd = p
                os.chdir(p)
                self.save_state()
                answer(f"Working in {short_home(p)}")
                return self.panel("main", ref)
            answer()
            return self.panel("dir", ref)
        if data.startswith("h:"):
            op, _, sid = data[2:].partition(":")
            if op == "l":
                answer()
                return self.panel("chats", ref, sid)
            if op == "o":
                answer()
                return self.panel("card", ref, sid)
            if op == "r":
                s = next((x for x in core.Agent.sessions() if x["id"] == sid), None)
                if not s:
                    return answer("That conversation is gone")
                if a.messages:
                    a.save()
                a.reset_conversation()
                a.load(s)
                if s.get("cwd") and os.path.isdir(s["cwd"]):
                    a.cwd = s["cwd"]
                    os.chdir(a.cwd)
                self.save_state()
                answer("Resumed")
                self.out.edit(ref, f"↺ <b>Resumed</b> “{esc((s.get('title') or '')[:60])}”")
                return self.replay(s)
            if op == "d":
                answer()
                s = next((x for x in core.Agent.sessions() if x["id"] == sid), None)
                t = (s.get("title") or "(untitled)")[:60] if s else sid
                return self.out.edit(
                    ref,
                    f"⚠ Delete “{esc(t)}”? This cannot be undone.",
                    kb([("🗑 Yes, delete it", f"h:x:{sid}"), ("Keep", f"h:o:{sid}")]),
                )
            if op == "x":
                self.purge([sid])
                answer("Deleted")
                return self.panel("chats", ref)
            if op == "da":
                n = len(core.Agent.sessions())
                answer()
                return self.out.edit(
                    ref,
                    f"⚠ Delete all {n} saved {esc(core.APP)} conversations? This cannot be undone.",
                    kb([("🗑 Yes, delete all", "h:xa"), ("Keep", "s:chats")]),
                )
            if op == "xa":
                if self.busy:
                    return answer("Busy — stop it first", alert=True)
                n = self.purge([s["id"] for s in core.Agent.sessions()])
                answer(f"Deleted {n}")
                return self.panel("chats", ref)
        answer()

    # ---- clean deletes ---------------------------------------------------------------------------
    @staticmethod
    def shred(path: Path) -> bool:
        """Best-effort overwrite for ordinary files. Never write through links."""
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(path, flags), "wb", buffering=0) as f:
                    opened = os.fstat(f.fileno())
                    if os.path.samestat(info, opened) and opened.st_nlink == 1:
                        left = opened.st_size
                        while left > 0:
                            left -= f.write(bytes(min(left, 1 << 20)))
                        os.fsync(f.fileno())
        except FileNotFoundError:
            return False
        except OSError as exc:
            log("Local overwrite failed", type(exc).__name__)
        try:
            path.unlink()
            return True
        except OSError:
            return False

    def forget_memory(self):
        """Drop everything about the current conversation that lives only in this process."""
        a = self.agent
        if hasattr(a, "kill_bg_jobs"):
            a.kill_bg_jobs()
        if hasattr(a, "bg_jobs"):
            a.bg_jobs = {}
        a.reset_conversation()
        for attr in ("allowed_bash", "allowed_web"):
            if isinstance(getattr(a, attr, None), set):
                getattr(a, attr).clear()
        if hasattr(a, "pending_images"):
            a.pending_images = []
        self.thoughts.clear()
        self.pending = None
        st = self.studio  # prompt cards, results and seeds of the ComfyUI mode
        st.cards.clear()
        st.results.clear()
        st.last_spec, st.awaiting = None, None
        self.attachments = []
        self.take_inbox()
        self.log.close()

    def purge(self, ids: list[str]) -> int:
        """Delete conversations completely: their JSON in every model's history folder, their background-job
        logs, the photos sent during them, and (for the open one) everything held in memory."""
        n = 0
        homes = {
            Path(os.environ.get(f"{pr['env']}_CODE_HOME", pr["home"])).expanduser()
            for pr in core.PROFILES.values()
        }
        photos = Path("~/.cache/telegram-ai-frontend/photos").expanduser()
        for sid in ids:
            if not re.fullmatch(r"[0-9a-f]{6,32}", sid):
                continue
            hit = False
            for h in homes:
                hit |= self.shred(h / "sessions" / f"{sid}.json")
                for f in (h / "jobs").glob(f"{sid}-*"):
                    self.shred(f)
            for f in photos.glob(f"photo-{sid}-*"):
                self.shred(f)
            n += hit
            if sid == self.agent.session_id:
                self.forget_memory()
        self.save_state()
        return n

    def replay(self, s: dict):
        """After resuming: show the last exchange (not the whole history: rate limits)."""
        msgs = s["messages"]
        lu = next(
            (
                m["content"]
                for m in reversed(msgs)
                if m["role"] == "user"
                and isinstance(m.get("content"), str)
                and not m["content"].startswith(("[", "<bash"))
            ),
            "",
        )
        la = next(
            (
                m.get("content")
                for m in reversed(msgs)
                if m["role"] == "assistant" and (m.get("content") or "").strip()
            ),
            "",
        )
        html = f"<i>↺ {len(msgs)} messages · </i><code>{esc(short_home(self.agent.cwd))}</code>"
        if lu:
            html += f"\n\n<b>You</b>\n{esc(lu[:500])}"
        if la:
            body = R.paginate(la)[-1]
            html += f"\n\n<b>{esc(core.SHORT)}</b>\n" + R.render(body)
        self.out.send(html if R.vis_len(html) < 4000 else html[:3800])

    # ---- main ----------------------------------------------------------------------------------
    def run(self):
        self.out.start()
        self.metrics.start()
        threading.Thread(target=self.watch, daemon=True, name="models").start()
        threading.Thread(target=self.worker, daemon=True, name="worker").start()
        self.tg.call("getMe")
        st = self.studio
        cur = (
            f"{st.label()} (ComfyUI) @ {st.base}"
            if st.active
            else f"{self.agent.model or '(none up)'} @ {self.agent.base}"
        )
        log(f"Telegram frontend up · {cur}")
        cmds = [
            ("new", "New conversation"),
            ("chats", "Resume or delete conversations"),
            ("settings", "Model, mode, effort, thinking, folder"),
            ("status", "Server, GPU, cache and context"),
            ("stop", "Interrupt the model"),
            ("retry", "Regenerate the last answer"),
            ("model", "Switch model"),
            ("mode", "Permission mode"),
            ("effort", "Reasoning effort"),
            ("thinking", "Live thinking on/off"),
            ("cd", "Working folder"),
            ("compact", "Summarise to free context"),
            ("todos", "Task list"),
            ("export", "Conversation as Markdown"),
            ("memory", "Memory notes"),
            ("init", "Write memory notes for this codebase"),
            ("help", "Help"),
        ]
        cmds.append(("swarm", "Run parallel tasks on a goal"))
        if not self.cfg["coding_tools"]:
            cmds = [(k, v) for k, v in cmds if k not in {"mode", "cd", "memory", "init", "todos"}]
        self.out.quick("setMyCommands", commands=[{"command": c, "description": d} for c, d in cmds])
        poll_forever(self)


# ============================================================================================ setup
def setup():
    c = load_conf()
    if c["group_only"]:
        sys.exit("Group mode is locked. Use a separate configuration for private setup.")
    print(
        "Telegram front end setup.\n1. In Telegram, open @BotFather, send /newbot and copy the token it gives you."
    )
    tok = getpass.getpass("2. Paste the bot token here (hidden): ").strip()
    try:
        me = TG(tok, c["api_base"]).call("getMe")
    except Exception as e:  # noqa: BLE001
        sys.exit(f"Could not verify the token ({type(e).__name__}).")
    c["token"], c["chat_id"] = tok, 0
    c["pair_code"] = secrets.token_urlsafe(18)
    save_conf(c)
    print(f"\nToken OK: @{me['username']}. Saved to {CONF} (only you can read it).")
    print(
        f"3. Open https://t.me/{me['username']} in Telegram and send:\n\n"
        f"   /start {c['pair_code']}\n\nThe bot answers only the chat that sends this code."
    )


def check_endpoints(cfg):
    with httpx.Client(timeout=httpx.Timeout(3, connect=0.6), trust_env=False) as http:
        models = Catalog(cfg, http).refresh()
    for model in models:
        name = model["id"]
        profile = model.get("kind") or cfg.get("profiles", {}).get(name, core.profile_for(name))
        print(f"{profile:10} {model['base']}   {name!r}")
    if not models:
        print("No compatible local API detected. Check the server or endpoint configuration.")


def main():
    os.umask(0o077)
    ap = argparse.ArgumentParser(prog="tg_bot.py")
    ap.add_argument("cmd", choices=["run", "setup", "check", "group", "group-run"])
    args = ap.parse_args()
    if args.cmd == "check":
        check_endpoints(load_conf())
        return
    with exclusive_config():
        if args.cmd == "setup":
            return setup()
        cfg = load_conf()
        if args.cmd == "group":
            group_mode.enroll(cfg, save_conf)
        elif cfg["group_only"] or args.cmd == "group-run":
            group_mode.GroupBot(cfg, save_conf, CONF_DIR / "group-offset").run()
        else:
            Bot().run()


if __name__ == "__main__":
    try:
        main()
    except (TGError, httpx.HTTPError) as exc:
        sys.exit(f"Startup request failed ({type(exc).__name__}). Check credentials and connectivity.")
