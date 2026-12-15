"""GLM Code / DeepSeek Code, full-screen: the swarm-style terminal app for the local models.

Same agent, tools, permissions and sessions as the inline mode (agent.py); this file only adds the screen.

Layout: gradient top bar (model, server health, clock) · conversation · live sidebar (throughput, GB300,
cache, context, session, todos, edited files) · rounded composer with slash/@ completion · status line.

Keys: Enter send · Alt/Ctrl+J newline · Esc stop · Shift+Tab mode · Ctrl+E effort · Ctrl+O thinking
      Ctrl+R resume · Ctrl+N new · Ctrl+B sidebar · Ctrl+Y copy answer · F1 help · Ctrl+Q quit
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import time
from collections import namedtuple
from pathlib import Path

import httpx
from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import Markdown, OptionList, Static, TextArea
from textual.widgets.option_list import Option

import agent as core
from agent import (
    APP,
    AURORA,
    BAD,
    BG,
    CMD,
    EFFORT_COLOR,
    EFFORTS,
    FAINT,
    LINE,
    LOGO,
    MEMFILE,
    MODE_LABEL,
    MODES,
    MUTED,
    OK,
    PANEL,
    SHORT,
    TEXT,
    WARN,
    Agent,
    P,
    ago,
    chip,
    gbar,
    gradient,
    gradient_block,
    keycap,
    mix,
    section,
)

SURFACE = "#0e121a"
SIDE_W = 40
KEYS = [
    ("enter", "send"),
    ("alt+enter · ctrl+j", "newline"),
    ("esc", f"stop {SHORT}"),
    ("shift+tab", "permission mode"),
    ("ctrl+e", "reasoning effort"),
    ("ctrl+o", "show / hide thinking"),
    ("ctrl+r", "resume or delete chats"),
    ("ctrl+n", "new conversation"),
    ("ctrl+b", "sidebar"),
    ("ctrl+y", "copy last answer"),
    ("↑ ↓", "input history"),
    ("@path", "attach a file (tab completes)"),
    ("! cmd", "run a shell command"),
    ("# note", f"save a note to {MEMFILE}"),
    ("f1", "this help"),
    ("ctrl+q", "quit"),
]


def fmt_n(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}k" if n >= 1e4 else f"{n:,.0f}"


def spark(values: list[float], width: int, height: int = 3) -> Text:
    """Multi-row sparkline with a vertical gradient (cool at the bottom, warm at the top)."""
    vals = ([0.0] * width + list(values))[-width:]
    top = max(vals + [1.0])
    out = Text()
    for row in range(height):
        level = height - 1 - row
        col = mix(AURORA, (level + 0.5) / height)
        for v in vals:
            fill = min(8, max(0, round(v / top * height * 8) - level * 8))
            out.append(" ▁▂▃▄▅▆▇█"[fill], style=col)
        if row < height - 1:
            out.append("\n")
    return out


def gpu_stats() -> dict | None:
    """The largest GPU (the GB300) from nvidia-smi, or None when unavailable."""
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


# =============================================================================================== widgets
class TopBar(Static):
    def __init__(self, agent: Agent, **kw):
        super().__init__(**kw)
        self.agent = agent
        self.health: bool | None = None

    def render(self):
        a = self.agent
        left = Text.assemble(gradient(f" ◆ {APP}", bold=True), (f"  v{core.VERSION}", FAINT))
        info = [a.model.split("/")[-1]] + [
            x for x in (a.quant, f"{core._k(a.max_ctx)} ctx" if a.max_ctx else "") if x
        ]
        left.append("   " + " · ".join(info), style=MUTED)
        right = Text()
        right.append("● ", style=OK if self.health else BAD if self.health is False else FAINT)
        right.append(a.base.split("//")[-1].removesuffix("/v1") + "   ", style=MUTED)
        right.append(time.strftime("%H:%M "), style=f"bold {TEXT}")
        g = Table.grid(expand=True)
        g.add_column(justify="left", ratio=1)
        g.add_column(justify="right")
        g.add_row(left, right)
        return g


class Rule(Static):
    def render(self):
        return gradient("▔" * max(1, self.size.width), core.RULE_STOPS)


class Section(Static):
    def __init__(self, title: str, **kw):
        super().__init__(**kw)
        self.title = title
        self.body = None

    def set(self, body):
        self.body = body
        self.display = body is not None
        self.refresh(layout=True)

    def render(self):
        head = section(self.title)
        return Group(head, self.body) if self.body is not None else head


class Welcome(Vertical):
    def __init__(self, agent: Agent, **kw):
        super().__init__(**kw)
        self.agent = agent

    def compose(self) -> ComposeResult:
        yield Static(classes="logo")
        yield Static(classes="tagline")
        yield Static(classes="recent")
        yield Static(classes="tips")

    def on_mount(self):
        self.refresh_content()

    def refresh_content(self):
        a = self.agent
        self.query_one(".logo", Static).update(gradient_block(LOGO))
        tag = Text.assemble(("Local coding agent on ", MUTED), (a.model.split("/")[-1], f"bold {TEXT}"))
        for bit in (a.quant, f"{core._k(a.max_ctx)} context" if a.max_ctx else ""):
            if bit:
                tag.append(f" · {bit}", style=MUTED)
        home = str(Path.home())
        cwd = "~" + a.cwd[len(home) :] if a.cwd.startswith(home) else a.cwd
        tag.append(f"\nworking in {cwd}", style=FAINT)
        self.query_one(".tagline", Static).update(tag)
        recent = [s for s in Agent.sessions(a.cwd) if s["id"] != a.session_id][:4]
        rec = Text()
        if recent:
            rec.append_text(section("recent in this folder"))
            for s in recent:
                title = (s.get("title") or "(untitled)").replace("\n", " ")
                rec.append("\n↺ ", style=mix(AURORA, 0.2))
                rec.append(title[:70] + ("…" if len(title) > 70 else ""), style=TEXT)
                rec.append(f"  {ago(s.get('updated', 0))} · {len(s['messages'])} msgs", style=FAINT)
            rec.append("\nctrl+r to resume or delete", style=FAINT)
        self.query_one(".recent", Static).update(rec)
        self.query_one(".recent", Static).display = bool(recent)
        tips = Text()
        for k, d in [
            ("/", "commands"),
            ("@", "files"),
            ("!", "shell"),
            ("⇧⇥", "mode"),
            ("esc", "stop"),
            ("F1", "help"),
        ]:
            tips.append_text(keycap(k, d))
        self.query_one(".tips", Static).update(tips)


class UserMsg(Static):
    def __init__(self, text: str):
        super().__init__()
        self.text = text

    def render(self):
        t = Text()
        for i, line in enumerate(self.text.splitlines() or [""]):
            t.append("› " if i == 0 else "  ", style=f"bold {mix(AURORA, 0.35)}")
            t.append(line + "\n", style=TEXT)
        t.rstrip()
        return t


class Note(Static):
    """Anything the agent core prints (tool headers, results, diffs, panels) lands here."""


class AssistantMsg(Vertical):
    """One model response: animated head, (toggleable) thinking, streamed markdown answer, meta line."""

    def __init__(self, label: str, show_thinking: bool, **kw):
        super().__init__(**kw)
        self.label = label
        self.show_thinking = show_thinking
        self.t0 = time.time()
        self.done = False
        self.reasoning = self.answer = ""
        self.ntok = 0
        self.tools: list[str] = []
        self.think_s = 0.0
        self.verb = "Thinking"
        self._sent = 0
        self._stream = None

    def compose(self) -> ComposeResult:
        yield Static(classes="a-head")
        yield Static(classes="thinking")
        yield Markdown(classes="answer")
        yield Static(classes="meta")

    def on_mount(self):
        self.query_one(".thinking").display = False
        self.query_one(".answer").display = False
        self.query_one(".meta").display = False
        self.render_head(0.0)

    def render_head(self, phase: float):
        t = Text.assemble(("◆ ", f"bold {mix(AURORA, 0.55)}"), (self.label, f"bold {TEXT}"))
        if not self.done:
            what = (
                f"preparing {', '.join(self.tools)}"
                if self.tools
                else "writing"
                if self.answer
                else self.verb.lower()
            )
            t.append("  ")
            t.append_text(gradient(f"{what}… {time.time() - self.t0:.0f}s", phase=phase))
            t.append(f"  ↓ {core._k(self.ntok)} tokens", style=FAINT)
        else:
            if self.reasoning:
                t.append(f"  thought for {max(1, round(self.think_s))}s", style=FAINT)
                if not self.show_thinking:
                    t.append("  ctrl+o to show", style=FAINT)
            if self.tools:
                t.append(f"  → {', '.join(self.tools)}", style=FAINT)
        self.query_one(".a-head", Static).update(t)

    def set_thinking_visible(self, on: bool):
        self.show_thinking = on
        th = self.query_one(".thinking", Static)
        th.display = on and bool(self.reasoning)
        if self.done:
            self.render_head(0.0)

    async def feed(self, reasoning: str, answer: str, tools: list[str], ntok: int, verb: str):
        self.verb, self.ntok, self.tools = verb, ntok, tools
        if reasoning != self.reasoning:
            self.reasoning = reasoning
            th = self.query_one(".thinking", Static)
            th.update(Text(reasoning.strip()[-6000:], style=f"italic {FAINT}"))
            th.display = self.show_thinking
        if len(answer) > self._sent:
            md = self.query_one(".answer", Markdown)
            md.display = True
            if self._stream is None:
                self._stream = Markdown.get_stream(md)
            await self._stream.write(answer[self._sent :])
            self._sent = len(answer)
            self.answer = answer

    async def finish(self, res: dict):
        await self.feed(
            res["reasoning"], res["content"], [c["name"] for c in res["tool_calls"]], self.ntok, self.verb
        )
        if self._stream is not None:
            await self._stream.stop()
        self.done = True
        self.think_s = res.get("think_s") or 0
        self.render_head(0.0)
        if not (res["content"].strip() or res["reasoning"].strip()):
            await self.remove()

    def set_meta(self, text: str):
        if not self.is_mounted:
            self.app.add_note(Text("  " + text, style=FAINT))
            return
        m = self.query_one(".meta", Static)
        m.update(Text(text, style=FAINT))
        m.display = True


class RunningCmd(Static):
    def __init__(self, command: str):
        super().__init__()
        self.command = command
        self.tail: list[str] = []
        self.el = 0.0

    def render(self):
        t = Text.assemble(
            ("❯ ", f"bold {mix(AURORA, 0.12)}"),
            ("running  ", MUTED),
            (self.command[:120], TEXT),
            (f"  {self.el:.0f}s · esc to stop", FAINT),
        )
        for line in self.tail:
            t.append("\n  " + line[:160], style=FAINT)
        return t


class PromptArea(TextArea):
    class Submit(Message):
        def __init__(self, text: str):
            super().__init__()
            self.text = text

    async def _on_key(self, event: events.Key) -> None:
        app: GLMApp = self.app  # type: ignore[assignment]
        k = event.key
        if k == "enter":
            event.prevent_default()
            event.stop()
            if app.suggest_open():
                app.accept_suggestion()
            else:
                self.post_message(self.Submit(self.text))
            return
        if k in ("alt+enter", "ctrl+j", "shift+enter"):
            event.prevent_default()
            event.stop()
            self.insert("\n")
            return
        if k == "tab" and app.suggest_open():
            event.prevent_default()
            event.stop()
            app.accept_suggestion()
            return
        if k in ("up", "down") and app.suggest_open():
            event.prevent_default()
            event.stop()
            app.move_suggestion(-1 if k == "up" else 1)
            return
        if k == "up" and self.cursor_location[0] == 0 and app.recall(-1):
            event.prevent_default()
            event.stop()
            return
        if k == "down" and self.cursor_location[0] == self.document.line_count - 1 and app.recall(1):
            event.prevent_default()
            event.stop()
            return
        await super()._on_key(event)


# =============================================================================================== modals
class ChoiceBar(Vertical):
    """Permission / confirmation menu that takes the input box's place, so the diff or command stays visible."""

    class Picked(Message):
        def __init__(self, index: int):
            super().__init__()
            self.index = index

    def __init__(self, question: str, options: list[str], default: int = 0, cancel: int | None = None):
        super().__init__(id="choice")
        self.question, self.options, self.default = question, options, default
        self.cancel = len(options) - 1 if cancel is None else cancel

    def compose(self) -> ComposeResult:
        yield Static(
            Text.assemble(("? ", f"bold {mix(AURORA, 0.35)}"), (self.question or "Choose", f"bold {TEXT}")),
            id="choice-q",
        )
        yield OptionList(
            *[Option(Text(f"{i + 1}. {o}"), id=str(i)) for i, o in enumerate(self.options)], id="choice-list"
        )
        yield Static(
            Text(
                f"↑↓ select · enter confirm · 1-{len(self.options)} pick · esc = "
                f"{self.options[self.cancel].split('(')[0].strip().split(' · ')[0].lower()}",
                style=FAINT,
            )
        )

    def on_mount(self):
        ol = self.query_one(OptionList)
        ol.highlighted = self.default
        ol.focus()

    def on_key(self, event: events.Key):
        n = len(self.options)
        if event.character and event.character.isdigit() and 1 <= int(event.character) <= n:
            event.stop()
            self.post_message(self.Picked(int(event.character) - 1))
        elif event.key == "y" and self.cancel == n - 1:
            event.stop()
            self.post_message(self.Picked(0))
        elif event.key == "n":
            event.stop()
            self.post_message(self.Picked(self.cancel))

    @on(OptionList.OptionSelected)
    def _picked(self, ev: OptionList.OptionSelected):
        ev.stop()
        self.post_message(self.Picked(int(ev.option.id)))


class ResumeScreen(ModalScreen[str | None]):
    """Pick a saved conversation (enter) or delete it (d), with a preview."""

    BINDINGS = [
        Binding("escape", "dismiss(None)", "Close"),
        Binding("d", "delete", "Delete"),
        Binding("delete", "delete", show=False),
    ]

    def __init__(self, agent: Agent):
        super().__init__()
        self.agent = agent
        self.rows: list[dict] = []
        self.armed: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="resume"):
            yield Static(id="resume-title")
            with Horizontal(id="resume-main"):
                yield OptionList(id="resume-list")
                with VerticalScroll(id="resume-preview-box"):
                    yield Static(id="resume-preview")
            yield Static(
                Text.assemble(keycap("enter", "resume"), keycap("d", "delete"), keycap("esc", "close"))
            )

    def on_mount(self):
        self.reload()
        self.query_one("#resume-list").focus()

    def reload(self):
        self.rows = Agent.sessions(self.agent.cwd)
        ol = self.query_one("#resume-list", OptionList)
        ol.clear_options()
        for s in self.rows:
            title = (s.get("title") or "(untitled)").replace("\n", " ")
            t = Text(title[:60], style=TEXT)
            if s["id"] == self.agent.session_id:
                t.append("  current", style=f"bold {mix(AURORA, 0.35)}")
            t.append(f"\n{ago(s.get('updated', 0))} · {len(s['messages'])} msgs · {s['id']}", style=FAINT)
            ol.add_option(Option(t, id=s["id"]))
        self.query_one("#resume-title", Static).update(
            Text.assemble(
                gradient("◆ Conversations", bold=True),
                (f"  {len(self.rows)} saved in {self.agent.cwd}", MUTED),
            )
        )
        if not self.rows:
            self.query_one("#resume-preview", Static).update(
                Text("No saved conversations in this folder.", style=MUTED)
            )
        else:
            ol.highlighted = 0

    @on(OptionList.OptionHighlighted)
    def _preview(self, ev: OptionList.OptionHighlighted):
        self.armed = None
        s = next((r for r in self.rows if r["id"] == ev.option.id), None)
        if not s:
            return
        t = Text()
        for m in s["messages"][-14:]:
            if m["role"] == "user" and isinstance(m.get("content"), str):
                t.append("› " + m["content"][:300].replace("\n", " ") + "\n\n", style=f"bold {TEXT}")
            elif m["role"] == "assistant" and (m.get("content") or "").strip():
                t.append("◆ " + m["content"][:400] + "\n\n", style=MUTED)
            elif m["role"] == "assistant":
                for tc in m.get("tool_calls") or []:
                    t.append(
                        f"  {core.TOOL_ICON.get(tc['function']['name'], '•')} {tc['function']['name']}\n",
                        style=FAINT,
                    )
        self.query_one("#resume-preview", Static).update(t)

    @on(OptionList.OptionSelected)
    def _pick(self, ev: OptionList.OptionSelected):
        self.dismiss(ev.option.id)

    def action_delete(self):
        ol = self.query_one("#resume-list", OptionList)
        if ol.highlighted is None or not self.rows:
            return
        sid = self.rows[ol.highlighted].get("id")
        if self.armed != sid:  # first press arms, second press deletes (no accidental deletions)
            self.armed = sid
            self.query_one("#resume-preview", Static).update(
                Text.assemble(
                    ("⚠ Delete this conversation permanently?\n", f"bold {WARN}"),
                    ("Press d again to delete, any other key to keep it.", MUTED),
                )
            )
            return
        Agent.delete_sessions([sid])
        self.app.notify("Conversation deleted", severity="information")
        if sid == self.agent.session_id:
            self.app.call_later(self.app.new_conversation, False)
        self.armed = None
        self.reload()

    def on_key(self, event: events.Key):
        if self.armed and event.key not in ("d", "delete"):
            self.armed = None
            ol = self.query_one("#resume-list", OptionList)
            if ol.highlighted is not None:
                ol.highlighted = ol.highlighted


class HelpScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape", "dismiss", "Close"), Binding("f1", "dismiss", "Close")]

    def compose(self) -> ComposeResult:
        t = Table.grid(padding=(0, 2))
        t.add_column(style=f"bold {mix(AURORA, 0.35)}", no_wrap=True)
        t.add_column(style=MUTED)
        for c, d in core.COMMANDS.items():
            t.add_row(c, d)
        k = Table.grid(padding=(0, 1))
        k.add_column(no_wrap=True)
        k.add_column(style=MUTED)
        for a, b in KEYS:
            k.add_row(Text(f" {a} ", style=f"bold {TEXT} on {LINE}"), b)
        with VerticalScroll(id="help"):
            yield Static(
                Group(
                    gradient(f"◆ {APP} v{core.VERSION}", bold=True),
                    Text(""),
                    section("commands"),
                    t,
                    Text(""),
                    section("keys"),
                    k,
                    Text(""),
                    Text("esc to close", style=FAINT),
                )
            )


# =============================================================================================== agent glue
class ChatConsole:
    """Stands in for agent.console: everything the agent core prints becomes a widget in the chat."""

    def __init__(self, app: "GLMApp"):
        self.app = app
        self.last_text = ""
        self.last_note = None

    @property
    def width(self):
        try:
            return max(40, self.app.query_one("#chat").size.width - 8)
        except Exception:  # noqa: BLE001
            return 100

    @property
    def size(self):
        return namedtuple("Size", "width height")(self.width, max(10, self.app.size.height - 10))

    def clear(self):
        pass

    def print(self, *objs, **kw):
        if not objs:
            return
        objs = [Text(o) if isinstance(o, str) else o for o in objs]
        if len(objs) == 1 and isinstance(objs[0], Text):
            plain = objs[0].plain.strip()
            if not plain:
                return
            self.last_text = plain
        r = objs[0] if len(objs) == 1 else Group(*objs)
        self.last_note = self.app.ui(self.app.add_note, r)


class _StreamView:
    def __init__(self, app: "GLMApp", snapshot):
        self.app, self.snapshot = app, snapshot
        self.widget: AssistantMsg = app.ui(app.new_assistant)
        self.last = 0.0

    def cancelled(self) -> bool:
        return self.app.cancel.is_set()

    def update(self, force=False):
        now = time.time()
        if not force and now - self.last < 1 / 15:
            return
        self.last = now
        res, ntok, _, verb = self.snapshot()
        tools = (
            [tc["name"] for tc in res["tool_calls"].values() if tc["name"]]
            if isinstance(res["tool_calls"], dict)
            else [c["name"] for c in res["tool_calls"]]
        )
        self.app.ui(self.widget.feed, res["reasoning"], res["content"], tools, ntok, verb)

    def close(self):
        self.update(force=True)


class _RunView:
    def __init__(self, app: "GLMApp", snapshot):
        self.app, self.snapshot = app, snapshot
        cmd = snapshot()[0]
        self.widget: RunningCmd = app.ui(app.mount_chat, RunningCmd(cmd.replace("\n", " ⏎ ")))
        self.last = 0.0

    def cancelled(self) -> bool:
        return self.app.cancel.is_set()

    def update(self):
        if time.time() - self.last < 0.2:
            return
        self.last = time.time()
        _, tail, el = self.snapshot()
        self.widget.tail, self.widget.el = tail, el
        self.app.ui(lambda: self.widget.refresh(layout=True))

    def close(self):
        self.app.ui(self.widget.remove)


class TuiAgent(Agent):
    def __init__(self, args, app: "GLMApp"):
        super().__init__(args)
        self.app = app

    def stream_view(self, frame, toggle, snapshot):
        self.current_view = _StreamView(self.app, snapshot)
        return self.current_view

    def run_view(self, frame, snapshot):
        return _RunView(self.app, snapshot)

    def show_response(self, res):
        self.app.ui(self.current_view.widget.finish, res)

    def _print_meta(self, turn):
        tok = self.stats["completion"] - turn["tok"]
        gtok, gs = self.stats.get("gen_tok", 0) - turn["gtok"], self.stats["gen_s"] - turn["gs"]
        bits = (
            [f"{tok:,} tokens"]
            + ([f"{gtok / gs:,.0f} tok/s"] if gs > 0 else [])
            + [f"{time.time() - turn['t0']:.1f}s"]
            + ([f"{turn['tools']} tool{'s' * (turn['tools'] != 1)}"] if turn["tools"] else [])
        )
        w = getattr(self, "current_view", None)
        if w is not None:
            self.app.ui(w.widget.set_meta, " · ".join(bits))


# =============================================================================================== app
CSS = f"""
Screen {{ background: {BG}; color: {TEXT}; }}
#topbar {{ height: 1; background: {PANEL}; }}
#rule {{ height: 1; background: {BG}; }}
#body {{ height: 1fr; }}
#chat {{ width: 1fr; padding: 0 3 1 3; background: {BG}; scrollbar-size-vertical: 1;
         scrollbar-color: #2a3446; scrollbar-color-hover: #3b4a63; scrollbar-background: {BG}; }}
#side {{ width: {SIDE_W}; background: {SURFACE}; border-left: vkey {LINE}; padding: 0 1 0 2; scrollbar-size-vertical: 0; }}
#side.hidden {{ display: none; }}
Section {{ margin: 1 0 0 0; height: auto; }}

Welcome {{ height: auto; margin: 1 0 0 0; }}
Welcome .logo {{ height: auto; margin: 1 0 0 0; }}
Welcome .tagline {{ margin: 1 0 0 0; height: auto; }}
Welcome .recent {{ margin: 2 0 0 0; height: auto; }}
Welcome .tips {{ margin: 2 0 0 0; height: auto; }}

UserMsg {{ margin: 1 0 0 0; padding: 0 1; background: {PANEL}; border-left: tall {mix(AURORA, 0.35)}; height: auto; }}
Note {{ height: auto; margin: 0; }}
RunningCmd {{ height: auto; margin: 1 0 0 0; padding: 0 1; border-left: tall {mix(AURORA, 0.12)}; background: {SURFACE}; }}
AssistantMsg {{ margin: 1 0 0 0; height: auto; }}
AssistantMsg .a-head {{ height: 1; }}
AssistantMsg .thinking {{ margin: 0 0 0 2; padding: 0 1; border-left: tall {LINE}; height: auto; max-height: 16;
                          overflow-y: auto; }}
AssistantMsg .answer {{ margin: 0 0 0 2; padding: 0; background: {BG}; }}
AssistantMsg .meta {{ margin: 0 0 0 2; height: 1; }}
Markdown {{ background: {BG}; margin: 0; padding: 0; }}
MarkdownFence {{ background: {SURFACE}; }}

#composer {{ height: auto; padding: 0 3 0 3; background: {BG}; }}
#suggest {{ height: auto; max-height: 12; display: none; background: {PANEL}; border: round {LINE}; }}
#suggest.open {{ display: block; }}
#inputbox {{ height: auto; border: round #2b3648; background: {SURFACE}; padding: 0 1; }}
#inputbox:focus-within {{ border: round {mix(AURORA, 0.35)}; }}
#prompt {{ height: auto; max-height: 12; min-height: 1; background: {SURFACE}; border: none; padding: 0; }}
#prompt:focus {{ border: none; }}
#prompt .text-area--cursor-line {{ background: {SURFACE}; }}
#status {{ height: 1; margin: 0 1; }}

#choice {{ height: auto; border: round {mix(AURORA, 0.35)}; background: {SURFACE}; padding: 0 1; }}
#choice-q {{ height: auto; margin: 0 0 1 0; }}
#choice-list {{ height: auto; max-height: 12; background: {SURFACE}; border: none; }}
ResumeScreen, HelpScreen {{ align: center middle; background: #05070bcc; }}
#resume {{ width: 92%; height: 85%; border: round {mix(AURORA, 0.35)}; background: {SURFACE}; padding: 0 1; }}
#resume-title {{ height: 1; margin: 0 0 1 0; }}
#resume-main {{ height: 1fr; }}
#resume-list {{ width: 50%; background: {SURFACE}; border: none; }}
#resume-preview-box {{ width: 50%; border-left: vkey {LINE}; padding: 0 1; }}
OptionList > .option-list--option-highlighted {{ background: #1c2340; }}
OptionList:focus > .option-list--option-highlighted {{ background: #222b52; }}
#help {{ width: 90; height: 85%; border: round {mix(AURORA, 0.35)}; background: {SURFACE}; padding: 1 2; }}
"""


class GLMApp(App):
    CSS = CSS
    TITLE = APP
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("escape", "escape", "Stop", priority=True),
        Binding("shift+tab", "cycle_mode", "Mode", priority=True),
        Binding("ctrl+e", "cycle_effort", "Effort", priority=True),
        Binding("ctrl+o", "toggle_thinking", "Thinking", priority=True),
        Binding("ctrl+r", "resume", "Resume", priority=True),
        Binding("ctrl+n", "new_chat", "New", priority=True),
        Binding("ctrl+b", "toggle_sidebar", "Sidebar", priority=True),
        Binding("ctrl+y", "copy_last", "Copy", priority=True),
        Binding("f1", "help", "Help", priority=True),
        Binding("pageup", "scroll_chat(-1)", show=False, priority=True),
        Binding("pagedown", "scroll_chat(1)", show=False, priority=True),
    ]

    def __init__(self, args, first_prompt: str = "", resume: dict | None = None):
        super().__init__()
        self.agent = TuiAgent(args, self)
        self.first_prompt, self.resume_data = first_prompt, resume
        self.cancel = threading.Event()
        self.busy = False
        self.chat_console = ChatConsole(self)
        self._phase = 0.0
        self._prev_metrics: tuple | None = None
        self.gen_hist: list[float] = []
        self.metrics: dict = {}
        self.gpu: dict | None = None
        from prompt_toolkit.history import FileHistory

        core.HOME.mkdir(parents=True, exist_ok=True)
        self._fh = FileHistory(str(core.HOME / "history"))
        self._history = list(self._fh.load_history_strings())[::-1]
        self._hist_pos: int | None = None
        self._suggest_items: list[tuple[str, str]] = []

    # ---- thread bridge ----------------------------------------------------------------------
    def ui(self, fn, *args):
        """Run fn on the UI thread (directly if already there) and return its result."""
        if threading.get_ident() == self._thread_id:
            r = fn(*args)
            if asyncio.iscoroutine(r):
                asyncio.ensure_future(r)
                return None
            return r
        return self.call_from_thread(fn, *args)

    def choose(self, options: list[str], default: int = 0, cancel: int | None = None) -> int:
        """Replaces agent.select_menu: swaps the input box for a ChoiceBar and blocks the agent thread."""
        q = self.chat_console.last_text.strip()
        self._choice_done, self._choice_box = threading.Event(), {}

        def show():
            last = self.chat_console.last_note
            if last is not None and q and last.is_mounted:
                last.remove()  # the question is shown in the bar; don't repeat it in the chat
            self.query_one("#inputbox").display = False
            self.query_one("#composer").mount(ChoiceBar(q, options, default, cancel), before="#inputbox")

        self.call_from_thread(show)
        self._choice_done.wait()
        r = self._choice_box.get("r")
        return default if r is None else r

    @on(ChoiceBar.Picked)
    def _choice_picked(self, ev: ChoiceBar.Picked):
        self.close_choice(ev.index)

    def close_choice(self, index: int):
        for w in self.query(ChoiceBar):
            w.remove()
        self.query_one("#inputbox").display = True
        self.query_one("#prompt").focus()
        self._choice_box["r"] = index
        self._choice_done.set()

    def choice_open(self) -> ChoiceBar | None:
        bars = self.query(ChoiceBar)
        return bars.first() if bars else None

    # ---- layout -----------------------------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield TopBar(self.agent, id="topbar")
        yield Rule(id="rule")
        with Horizontal(id="body"):
            with VerticalScroll(id="chat"):
                yield Welcome(self.agent, id="welcome")
            with VerticalScroll(id="side"):
                for sid, title in [
                    ("s-tp", "throughput"),
                    ("s-gpu", "gpu"),
                    ("s-cache", "cache"),
                    ("s-ctx", "context"),
                    ("s-sess", "session"),
                    ("s-todo", "todos"),
                    ("s-files", "files changed"),
                ]:
                    yield Section(title, id=sid)
        with Vertical(id="composer"):
            yield OptionList(id="suggest")
            with Vertical(id="inputbox"):
                yield PromptArea(
                    id="prompt",
                    compact=True,
                    highlight_cursor_line=False,
                    show_line_numbers=False,
                    placeholder=f"Ask {SHORT} to read, change or run code · / commands · @ files · ! shell",
                )
            yield Static(id="status")

    def on_mount(self):
        self.register_theme(
            Theme(
                name="aurora",
                primary=mix(AURORA, 0.33),
                secondary=mix(AURORA, 0.66),
                accent=AURORA[0],
                background=BG,
                surface=SURFACE,
                panel=PANEL,
                foreground=TEXT,
                success=OK,
                warning=WARN,
                error=BAD,
                dark=True,
            )
        )
        self.theme = "aurora"
        core.console = self.chat_console
        core.select_menu = self.choose
        self.query_one("#chat", VerticalScroll).anchor()
        self.query_one("#prompt").focus()
        if self.size.width < 110:
            self.query_one("#side").add_class("hidden")
        for sid in ("s-todo", "s-files"):
            self.query_one(f"#{sid}", Section).set(None)
        self.render_status()
        self.render_local_sections()
        self.set_interval(1.0, self.poll_metrics)
        self.set_interval(2.0, self.poll_gpu)
        self.set_interval(5.0, self.poll_health)
        self.set_interval(1 / 12, self.animate)
        self.set_interval(30, lambda: self.query_one("#topbar").refresh())
        self.poll_metrics()
        self.poll_gpu()
        self.poll_health()
        if self.resume_data:
            self.call_after_refresh(self.load_session, self.resume_data)
        if self.first_prompt:
            self.call_after_refresh(self.submit, self.first_prompt)

    # ---- chat helpers -----------------------------------------------------------------------
    def mount_chat(self, w):
        chat = self.query_one("#chat", VerticalScroll)
        chat.mount(w)
        return w

    def add_note(self, renderable):
        return self.mount_chat(Note(renderable))

    def new_assistant(self) -> AssistantMsg:
        return self.mount_chat(AssistantMsg(self.agent.model.split("/")[-1], self.agent.show_thinking))

    def clear_chat(self, welcome=True):
        chat = self.query_one("#chat", VerticalScroll)
        chat.remove_children()
        if welcome:
            chat.mount(Welcome(self.agent, id="welcome"))

    def new_conversation(self, save=True):
        if save:
            self.agent.save()
        self.agent.reset_conversation()
        self.clear_chat()
        self.render_local_sections()

    def load_session(self, s: dict):
        self.agent.load(s)
        self.clear_chat(welcome=False)
        self.add_note(
            Text.assemble(
                ("↺ ", mix(AURORA, 0.2)),
                (f"Resumed “{(s.get('title') or '')[:60]}”", MUTED),
                (f"  {len(s['messages'])} messages", FAINT),
            )
        )
        for m in self.agent.messages[-40:]:
            if m["role"] == "user" and isinstance(m.get("content"), str):
                if m["content"].startswith("<bash-input>"):
                    continue
                self.mount_chat(UserMsg(m["content"][:2000]))
            elif m["role"] == "assistant":
                if (m.get("content") or "").strip():
                    w = AssistantMsg(self.agent.model.split("/")[-1], self.agent.show_thinking)
                    self.mount_chat(w)
                    w.done = True
                    self.call_after_refresh(
                        w.finish,
                        {
                            "reasoning": m.get("reasoning_content") or "",
                            "content": m["content"],
                            "tool_calls": [],
                            "think_s": 0,
                        },
                    )
                for tc in m.get("tool_calls") or []:
                    try:
                        a = json.loads(tc["function"]["arguments"])
                    except json.JSONDecodeError:
                        a = {}
                    name = tc["function"]["name"]
                    self.add_note(core._tool_header(name, core._summarize_args(name, a, self.agent.cwd)))
        self.render_local_sections()

    # ---- composer ---------------------------------------------------------------------------
    @on(PromptArea.Submit)
    def _submit(self, ev: PromptArea.Submit):
        self.submit(ev.text)

    def submit(self, text: str):
        text = text.rstrip()
        if not text.strip():
            return
        if self.busy:
            self.notify(f"{SHORT} is still working; press esc to stop it first.", severity="warning")
            return
        self.query_one("#prompt", PromptArea).text = ""
        self.close_suggest()
        if not self._history or self._history[-1] != text:
            self._history.append(text)
            try:
                self._fh.store_string(text)
            except OSError:
                pass
        self._hist_pos = None
        cmd = text.split()[0] if text.startswith("/") else ""
        if cmd in ("/exit", "/quit"):
            self.exit()
            return
        if cmd in ("/clear", "/new"):
            self.new_conversation()
            return
        if cmd == "/help":
            self.action_help()
            return
        if cmd == "/resume":
            self.action_resume()
            return
        if cmd == "/thinking":
            self.action_toggle_thinking()
            return
        if cmd == "/memory":
            p = Path(self.agent.cwd) / MEMFILE
            p.touch()
            with self.suspend():
                subprocess.call([os.environ.get("EDITOR", "nano"), str(p)])
            self.notify(f"Saved {p}")
            return
        if self.query("#welcome"):
            self.query_one("#welcome").remove()
        self.mount_chat(UserMsg(text))
        self.run_agent(text)

    @work(thread=True, exclusive=True, group="agent")
    def run_agent(self, text: str):
        a = self.agent
        self.cancel.clear()
        self.busy = True
        self.ui(self.render_status)
        try:
            if text.startswith("/"):
                before = len(a.messages)
                core.handle_command(a, text)
                if text.split()[0] == "/delete" and not a.messages and before:
                    self.ui(self.clear_chat)
                if text.split()[0] == "/delete" and not (core.HOME / "history").exists():
                    self._history.clear()
            elif text.startswith("!"):
                cmd = text[1:].strip()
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
            elif text.startswith("#"):
                p = Path(a.cwd) / MEMFILE
                with p.open("a") as f:
                    f.write(f"- {text[1:].strip()}\n")
                core.console.print(Text(f"  ⎿  Saved to {core._short(str(p), a.cwd)}", style=MUTED))
            else:
                a.run_turn(core.expand_mentions(a, text))
                if a.max_ctx and a.ctx_used > 0.85 * a.max_ctx:
                    core.console.print(Text("  ⎿  Context is 85% full; auto-compacting…", style=WARN))
                    a.compact()
        except Exception as e:  # noqa: BLE001
            core.console.print(Text(f"  ⎿  Error: {e}", style=BAD))
        finally:
            self.busy = False
            self.cancel.clear()
            self.ui(self.render_status)
            self.ui(self.render_local_sections)
            self.ui(self.query_one("#topbar").refresh)

    # ---- suggestions: /commands and @files --------------------------------------------------
    @on(TextArea.Changed, "#prompt")
    def _changed(self, ev: TextArea.Changed):
        text = ev.text_area.text
        before = text[: len(text)]
        items: list[tuple[str, str]] = []
        if text.startswith("/") and " " not in text and "\n" not in text:
            items = [(c, d) for c, d in core.COMMANDS.items() if c.startswith(text)]
        elif text.startswith(("/effort ", "/mode ", "/delete ")):
            cmd, _, part = text.partition(" ")
            opts = {"/effort": EFFORTS, "/mode": MODES, "/delete": ["current", "all", "everything"]}[cmd]
            items = [(f"{cmd} {o}", "") for o in opts if o.startswith(part)]
        else:
            m = re.search(r"@([^\s@]*)$", before)
            if m:
                frag = m.group(1)
                base, part = os.path.split(frag)
                d = os.path.join(self.agent.cwd, os.path.expanduser(base or "."))
                try:
                    ents = sorted(os.scandir(d), key=lambda e: (not e.is_dir(), e.name))
                except OSError:
                    ents = []
                for e in ents[:200]:
                    if e.name.startswith(part) and (part.startswith(".") or not e.name.startswith(".")):
                        val = os.path.join(base, e.name) + ("/" if e.is_dir() else "")
                        items.append((before[: m.start()] + "@" + val, "dir" if e.is_dir() else "file"))
                    if len(items) >= 30:
                        break
        if items == [(text, "")] or (len(items) == 1 and items[0][0] == text):
            items = []
        self._suggest_items = items
        ol = self.query_one("#suggest", OptionList)
        ol.clear_options()
        if not items:
            ol.remove_class("open")
            return
        for val, desc in items:
            shown = val.rsplit("@", 1)[-1] if "@" in val and not val.startswith("/") else val
            t = Text(shown, style=f"bold {mix(AURORA, 0.35)}")
            if desc:
                t.append(f"  {desc}", style=MUTED)
            ol.add_option(Option(t))
        ol.highlighted = 0
        ol.add_class("open")

    def suggest_open(self) -> bool:
        return self.query_one("#suggest").has_class("open") and bool(self._suggest_items)

    def close_suggest(self):
        self.query_one("#suggest").remove_class("open")
        self._suggest_items = []

    def move_suggestion(self, d: int):
        ol = self.query_one("#suggest", OptionList)
        n = len(self._suggest_items)
        ol.highlighted = ((ol.highlighted or 0) + d) % n

    def accept_suggestion(self):
        ol = self.query_one("#suggest", OptionList)
        val = self._suggest_items[ol.highlighted or 0][0]
        pa = self.query_one("#prompt", PromptArea)
        is_dir = val.endswith("/")
        pa.text = val + (
            ""
            if is_dir or val.startswith("/") and val in core.COMMANDS and val in ("/delete",)
            else ""
            if is_dir
            else " "
        )
        pa.move_cursor(pa.document.end)
        if not is_dir:
            self.close_suggest()

    def recall(self, d: int) -> bool:
        if not self._history:
            return False
        pa = self.query_one("#prompt", PromptArea)
        if self._hist_pos is None:
            if d > 0:
                return False
            self._hist_pos = len(self._history)
        self._hist_pos = max(0, min(len(self._history), self._hist_pos + d))
        pa.text = self._history[self._hist_pos] if self._hist_pos < len(self._history) else ""
        pa.move_cursor(pa.document.end)
        if self._hist_pos >= len(self._history):
            self._hist_pos = None
        return True

    # ---- actions ----------------------------------------------------------------------------
    def modal_open(self) -> bool:
        return len(self.screen_stack) > 1

    def check_action(self, action: str, parameters) -> bool | None:
        # while a dialog (help, conversations) is open, only esc / quit reach the app
        if self.modal_open() and action not in ("escape", "quit"):
            return False
        return True

    def action_escape(self):
        if self.modal_open():
            self.screen.dismiss(None)
            return
        bar = self.choice_open()
        if bar is not None:
            self.close_choice(bar.cancel)
        elif self.suggest_open():
            self.close_suggest()
        elif self.busy:
            self.cancel.set()
            self.notify("Stopping…", timeout=1.5)
        else:
            self.query_one("#prompt", PromptArea).text = ""

    def action_cycle_mode(self):
        bar = self.choice_open()
        if bar is not None:  # shift+tab on a permission prompt = "yes, and don't ask again"
            if len(bar.options) > 2 and bar.cancel == len(bar.options) - 1:
                self.close_choice(1)
            return
        a = self.agent
        a.mode = MODES[(MODES.index(a.mode) + 1) % len(MODES)]
        self.render_status()

    def action_cycle_effort(self):
        a = self.agent
        a.effort = EFFORTS[(EFFORTS.index(a.effort) + 1) % len(EFFORTS)]
        self.render_status()

    def action_toggle_thinking(self):
        a = self.agent
        a.show_thinking = not a.show_thinking
        for w in self.query(AssistantMsg):
            w.set_thinking_visible(a.show_thinking)
        self.render_status()

    def action_toggle_sidebar(self):
        self.query_one("#side").toggle_class("hidden")

    def action_copy_last(self):
        msgs = [
            m for m in self.agent.messages if m["role"] == "assistant" and (m.get("content") or "").strip()
        ]
        if not msgs:
            self.notify("Nothing to copy yet", severity="warning")
            return
        self.copy_to_clipboard(msgs[-1]["content"])
        self.notify("Copied the last answer")

    def action_help(self):
        self.push_screen(HelpScreen())

    def action_new_chat(self):
        if self.busy:
            self.notify(f"Stop {SHORT} first (esc)", severity="warning")
            return
        self.new_conversation()

    def action_resume(self):
        if self.busy:
            self.notify(f"Stop {SHORT} first (esc)", severity="warning")
            return

        def picked(sid):
            if sid:
                s = next((x for x in Agent.sessions() if x["id"] == sid), None)
                if s:
                    self.agent.save()
                    self.load_session(s)
            elif not self.agent.messages and not self.query("#welcome"):
                self.clear_chat()
            else:
                w = self.query("#welcome")
                if w:
                    w.first().refresh_content()

        self.push_screen(ResumeScreen(self.agent), callback=picked)

    def action_scroll_chat(self, d: int):
        chat = self.query_one("#chat", VerticalScroll)
        chat.scroll_relative(y=d * max(5, chat.size.height - 4), animate=False)

    # ---- status line ------------------------------------------------------------------------
    def animate(self):
        self._phase = (self._phase + 0.04) % 1.0
        if self.busy:
            for w in self.query(AssistantMsg):
                if not w.done:
                    w.render_head(self._phase)
            for w in self.query(RunningCmd):
                w.refresh()
            self.render_status()

    def render_status(self):
        a = self.agent
        t = Text()
        if self.busy:
            t.append_text(gradient("◆ working", bold=True, phase=self._phase))
            t.append("  ")
            t.append_text(keycap("esc", "stop"))
        lab, col = MODE_LABEL.get(a.mode, ("default", mix(AURORA, 0.15)))
        t.append_text(chip("mode", lab.replace("⏵⏵ ", "").replace("⏸ ", "").replace(" on", ""), col))
        t.append_text(chip("effort", a.effort, EFFORT_COLOR.get(a.effort, MUTED)))
        if a.show_thinking:
            t.append_text(chip("thinking", "shown", mix(AURORA, 0.6)))
        if not self.busy:
            t.append("  ")
            for k, d in [("⏎", "send"), ("⇧⇥", "mode"), ("^E", "effort"), ("^R", "chats"), ("F1", "help")]:
                t.append_text(keycap(k, d))
        self.query_one("#status", Static).update(t)

    # ---- sidebar ----------------------------------------------------------------------------
    def _side_w(self) -> int:
        return max(16, self.query_one("#side").size.width - 3 or SIDE_W - 3)

    def render_local_sections(self):
        """Context, session, todos and files: data the app already has (no polling needed)."""
        a, s, w = self.agent, self.agent.stats, self._side_w()
        t = Text()
        frac = a.ctx_used / a.max_ctx if a.max_ctx else 0
        t.append_text(gbar(frac, w - 7))
        t.append(f" {100 * frac:4.1f}%\n", style=TEXT)
        t.append(f"{fmt_n(a.ctx_used)}", style=f"bold {TEXT}")
        t.append(f" / {fmt_n(a.max_ctx)} tokens", style=MUTED)
        turns = sum(
            1 for m in a.messages if m["role"] == "user" and not str(m.get("content", "")).startswith("[")
        )
        t.append(f"\n{turns} turn{'s' * (turns != 1)} · {len(a.messages)} messages", style=FAINT)
        self.query_one("#s-ctx", Section).set(t)

        t = Text()
        t.append(f"{a.session_id}\n", style=TEXT)
        t.append(f"{fmt_n(s['prompt'])}", style=f"bold {TEXT}")
        t.append(" in · ", style=MUTED)
        t.append(f"{fmt_n(s['completion'])}", style=f"bold {TEXT}")
        t.append(" out · ", style=MUTED)
        t.append(f"{100 * s['cached'] / s['prompt']:.0f}%" if s["prompt"] else "–", style=f"bold {TEXT}")
        t.append(" cached\n", style=MUTED)
        if s["gen_s"]:
            t.append(f"{s.get('gen_tok', 0) / s['gen_s']:.0f}", style=f"bold {mix(AURORA, 0.15)}")
            t.append(" tok/s avg", style=MUTED)
            t.append(f" · last {a.last_tps:.0f}\n", style=FAINT)
        t.append(f"{s['api_s']:.0f}s model time · $0.00", style=FAINT)
        self.query_one("#s-sess", Section).set(t)

        if a.todos:
            done = sum(1 for x in a.todos if x.get("status") == "completed")
            t = Text()
            t.append_text(gbar(done / len(a.todos), w - 8, stops=[OK, mix(AURORA, 0.0)]))
            t.append(f" {done}/{len(a.todos)}\n", style=TEXT)
            t.append_text(core._todo_view(a.todos))
            self.query_one("#s-todo", Section).set(t)
        else:
            self.query_one("#s-todo", Section).set(None)

        if a.edited:
            t = Text()
            for i, (p, (add, rem)) in enumerate(sorted(a.edited.items())[-12:]):
                name = core._short(p, a.cwd)
                name = name if len(name) <= w - 12 else "…" + name[-(w - 13) :]
                t.append(f"{name}", style=TEXT)
                t.append(f"  +{add}", style=OK)
                t.append(f" −{rem}", style=BAD)
                if i < min(len(a.edited), 12) - 1:
                    t.append("\n")
            self.query_one("#s-files", Section).set(t)
        else:
            self.query_one("#s-files", Section).set(None)

    @work(exclusive=True, group="metrics")
    async def poll_metrics(self):
        if self.busy:
            self.render_local_sections()
        url = self.agent.base.removesuffix("/v1") + "/metrics"
        try:
            async with httpx.AsyncClient(timeout=2) as c:
                txt = (await c.get(url)).text
        except Exception:  # noqa: BLE001
            self.query_one("#s-tp", Section).set(Text("server unreachable", style=BAD))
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
        g, p = m.get("vllm:generation_tokens_total", 0.0), m.get("vllm:prompt_tokens_total", 0.0)
        gen = prm = 0.0
        if self._prev_metrics:
            dt = max(now - self._prev_metrics[0], 1e-3)
            gen, prm = (g - self._prev_metrics[1]) / dt, (p - self._prev_metrics[2]) / dt
        self._prev_metrics = (now, g, p)
        self.gen_hist.append(max(0.0, gen))
        del self.gen_hist[:-200]
        w = self._side_w()
        run, wait = int(m.get("vllm:num_requests_running", 0)), int(m.get("vllm:num_requests_waiting", 0))
        t = Text()
        t.append_text(gradient(f"{gen:>7,.0f}", bold=True))
        t.append(" tok/s out", style=MUTED)
        t.append(f"  peak {fmt_n(max(self.gen_hist))}\n", style=FAINT)
        t.append_text(spark(self.gen_hist, w, 3))
        t.append("\n")
        t.append(f"{run}", style=f"bold {TEXT}")
        t.append(" running · ", style=MUTED)
        t.append(f"{wait}", style=f"bold {WARN if wait else TEXT}")
        t.append(" queued · ", style=MUTED)
        t.append(f"{fmt_n(prm)}", style=f"bold {TEXT}")
        t.append(" in/s", style=MUTED)
        self.query_one("#s-tp", Section).set(t)

        kv = m.get("vllm:kv_cache_usage_perc", 0.0)
        q, h = m.get("vllm:prefix_cache_queries_total", 0.0), m.get("vllm:prefix_cache_hits_total", 0.0)
        dr, acc = (
            m.get("vllm:spec_decode_num_drafts_total", 0.0),
            m.get("vllm:spec_decode_num_accepted_tokens_total", 0.0),
        )
        t = Text()
        t.append("KV cache   ", style=MUTED)
        t.append_text(gbar(kv, w - 17))
        t.append(f" {100 * kv:4.0f}%\n", style=TEXT)
        t.append("prefix hit ", style=MUTED)
        t.append_text(gbar(h / q if q else 0, w - 17, stops=AURORA[:2]))
        t.append(f" {100 * h / q:4.0f}%" if q else "    –", style=TEXT)
        if dr:
            t.append(f"\n{P.get('spec', 'MTP')} ", style=MUTED)
            t.append(f"{1 + acc / dr:.2f}", style=f"bold {mix(AURORA, 0.7)}")
            t.append(" tokens per step", style=MUTED)
        self.query_one("#s-cache", Section).set(t)

    @work(exclusive=True, group="gpu")
    async def poll_gpu(self):
        g = await asyncio.to_thread(gpu_stats)
        sec = self.query_one("#s-gpu", Section)
        if not g:
            sec.set(None)
            return
        sec.title = g["name"]
        w = self._side_w()
        t = Text()
        t.append("memory  ", style=MUTED)
        t.append_text(gbar(g["mem"] / g["total"], w - 19))
        t.append(f" {g['mem']:.0f}/{g['total']:.0f}G\n", style=TEXT)
        t.append("compute ", style=MUTED)
        t.append_text(gbar(g["util"] / 100, w - 19, stops=AURORA[:2]))
        t.append(f" {g['util']:>6.0f}%\n", style=TEXT)
        temp_col = OK if g["temp"] < 70 else WARN if g["temp"] < 85 else BAD
        t.append(f"{g['power']:.0f} W", style=f"bold {TEXT}")
        t.append("   ", style=MUTED)
        t.append(f"{g['temp']:.0f}°C", style=f"bold {temp_col}")
        sec.set(t)

    @work(exclusive=True, group="health")
    async def poll_health(self):
        top = self.query_one("#topbar", TopBar)
        try:
            async with httpx.AsyncClient(timeout=2) as c:
                top.health = (await c.get(self.agent.base.removesuffix("/v1") + "/health")).status_code == 200
        except Exception:  # noqa: BLE001
            top.health = False
        top.refresh()


def run(args, first_prompt: str = "", resume: dict | None = None):
    app = GLMApp(args, first_prompt, resume)
    err = app.agent.connect()
    if err:
        core.console.print(Text(f"✗ {err}\n  Check your model endpoint.", style=BAD))
        raise SystemExit(1)
    app.run()
    app.agent.save()
    s = app.agent.stats
    if app.agent.messages:
        core.Console(highlight=False).print(
            Text(
                f"Session {app.agent.session_id} saved · {core._k(s['prompt'])} in / {core._k(s['completion'])} out tokens · "
                f"resume with: {CMD} -c",
                style=MUTED,
            )
        )
