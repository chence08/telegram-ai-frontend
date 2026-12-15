"""Stream Telegram drafts and render coding-agent status and diffs."""

from __future__ import annotations

import io
import re
import textwrap
import threading
import time
from typing import TYPE_CHECKING

from rich.console import Console

import agent as core
import tg_render as R
from tg_render import esc

if TYPE_CHECKING:
    from tg_bot import Bot

ICONS = set(core.TOOL_ICON.values())


class LiveLog:
    """Tool activity of a turn in one message that grows by edits (merged by the outbox), like the TUI's chat log."""

    LIMIT = 3500

    def __init__(self, bot: "Bot"):
        self.bot, self.items, self.ref = bot, [], None
        self.last_plain, self.last_t = "", 0.0
        self.held = None
        self.lock = threading.RLock()

    def hold(self, html: str, plain: str = ""):
        """A tool header waits for its result: if a permission prompt comes first, the prompt replaces it."""
        with self.lock:
            self._flush_held()
            self.held = (html, plain)

    def drop_held(self):
        with self.lock:
            self.held = None

    def _flush_held(self):
        if self.held:
            h, self.held = self.held, None
            self._add(*h)

    def add(self, html: str, plain: str = ""):
        with self.lock:
            self._flush_held()
            self._add(html, plain)

    def _add(self, html: str, plain: str = ""):
        self.bot.flush_final()
        if self.ref is not None and R.vis_len("\n".join(self.items + [html])) > self.LIMIT:
            self.close()
        self.items.append(html)
        self.last_plain, self.last_t = plain, time.time()
        text = "\n".join(self.items)
        if self.ref is None:
            self.ref = self.bot.out.send(text)
        else:
            self.bot.out.edit(self.ref, text)

    def close(self):
        with self.lock:
            self._flush_held()
            self.items, self.ref = [], None


def _to_plain(objs) -> str:
    from rich.text import Text

    buf = io.StringIO()
    Console(
        file=buf,
        width=160,
        color_system=None,
        highlight=False,
        force_terminal=False,
        soft_wrap=all(isinstance(o, (Text, str)) for o in objs),
    ).print(*objs)
    return buf.getvalue()


_DIFF = re.compile(r"^\s*(\d+) ([-+ ])(.*)$")
TODO_ICONS = {"✔": "✅", "◐": "🔄", "○": "▫️"}


class TgConsole:
    """Stands in for agent.console: everything the agent core prints becomes a line in the live tool log."""

    width = 160
    size = type("Size", (), {"width": 160, "height": 40})()

    def __init__(self, bot: "Bot"):
        self.bot = bot

    def clear(self):
        pass

    def print(self, *objs, **kw):
        if not objs or (self.bot.permit_ctx is not None and self.bot.choice is None):
            return  # permit()'s own panel and question: the button prompt shows them instead
        plain = _to_plain(objs)
        if not plain.strip():
            return
        h = self.classify(plain)
        if h and h.startswith("\x00"):
            self.bot.log.hold(h[1:], plain.strip())
        elif h:
            self.bot.log.add(h, plain.strip())

    def classify(self, plain: str) -> str | None:
        s = plain.strip("\n")
        st = s.strip()
        if st[:1] in ICONS and "\n" not in st:  # tool header: ◧ Read(calc.py)
            m = re.match(r"(\S)\s+(\w+)(?:\((.*)\))?\s*$", st, re.S)
            if m:
                icon, name, arg = m.group(1), m.group(2), (m.group(3) or "")
                return f"\x00{icon} <b>{esc(name)}</b>" + (f" <code>{esc(arg[:300])}</code>" if arg else "")
        if st == "⎿  Interrupted by user" and self.bot.just_stopped:
            self.bot.just_stopped = False  # the cut-off reply already says "interrupted"
            return None
        if st.startswith("⎿"):  # tool result
            lines = s.split("\n")
            first = re.sub(r"^\s*⎿\s*", "", lines[0])
            rest = [ln[5:] if ln.startswith("     ") else ln.strip() for ln in lines[1:]]
            body = [first] + rest
            if body[0][:1] in TODO_ICONS:
                return "\n".join(
                    f"   {TODO_ICONS.get(b[:1], '')} {esc(b[1:].strip())}" for b in body if b.strip()
                )
            if len(body) == 1:
                return f"<i>   ⎿ {esc(first)}</i>"
            return f"<pre>{esc(chr(10).join(body))}</pre>"
        if st[:1] in "✻⚠":
            return f"<i>{esc(st)}</i>"
        if self.bot.skip_block:  # the approved prompt already showed this diff
            self.bot.skip_block = False
            return None
        text = textwrap.dedent(s)
        lines = [ln for ln in text.split("\n")]
        if lines and all(
            _DIFF.match(ln) or not ln.strip() or ln.strip() in ("...", "… diff truncated") for ln in lines
        ):
            return f'<pre><code class="language-diff">{esc(diff_text(text))}</code></pre>'
        return f"<pre>{esc(text[:3000])}</pre>"


def diff_text(plain: str, limit: int = 2800) -> str:
    """agent._diff output ('  12 -old', '  12 +new') -> lines that start with -/+ so Telegram colours them."""
    out = []
    for ln in plain.split("\n"):
        m = _DIFF.match(ln)
        if m:
            out.append(f"{m.group(2)}{m.group(1):>4} {m.group(3)}")
        elif ln.strip():
            out.append(" " + ln.strip())
    s = "\n".join(out)
    return s if len(s) <= limit else s[:limit] + "\n … diff truncated"


# ============================================================================================ live views
class StreamView:
    """The model's streaming reply as a live draft; long answers are committed page by page as they complete."""

    def __init__(self, bot: "Bot", snapshot):
        self.bot, self.snapshot = bot, snapshot
        self.committed, self.closed, self.sent_think = 0, False, False
        bot.out.draft_start(self)

    def cancelled(self) -> bool:
        return self.bot.cancel.is_set()

    def update(self):
        self.bot.out.draft_poke(self)

    def close(self):
        self.closed = True
        self.bot.out.draft_stop(self)

    def produce(self) -> str | None:  # called by the sender thread at send time
        if self.closed:
            return None
        res, ntok, el, _ = self.snapshot()
        body = res["content"][self.committed :]
        if body.strip() and R.vis_len(R.render(body)) > R.DRAFT:
            off = R.stable_prefix(body)
            if off > 0:
                self.bot.send_answer_pages(R.paginate(body[:off]), res, first=self.committed == 0)
                self.sent_think = self.sent_think or bool(res["reasoning"].strip())
                self.committed += off
                self.bot.out.new_draft_id(self)
                return None  # the pages go out first; the next frame shows the rest
        if body.strip():
            return R.render(R.tail(body))
        calls = res["tool_calls"]
        names = [
            tc["name"] for tc in (calls.values() if isinstance(calls, dict) else calls) if tc.get("name")
        ]
        if names:
            return f"🛠 <i>Preparing {esc(', '.join(dict.fromkeys(names)))}…</i>"
        if res["reasoning"]:
            head = f"💭 <i>Thinking · {int(el)}s · {ntok:,} tokens</i>"
            if self.bot.live_thinking:
                t = res["reasoning"].strip()[-1400:]
                t = t[t.find("\n") + 1 :] if "\n" in t[:300] and len(res["reasoning"]) > 1400 else t
                return f"{head}\n<blockquote>{esc(t)}</blockquote>"
            return head
        return ""  # Telegram shows its "Thinking…" placeholder


class RunView:
    """A running Bash command: live tail in a draft; the draft's stop button kills it."""

    def __init__(self, bot: "Bot", snapshot):
        self.bot, self.snapshot, self.closed = bot, snapshot, False
        bot.out.draft_start(self)

    def cancelled(self) -> bool:
        return self.bot.cancel.is_set()

    def update(self):
        self.bot.out.draft_poke(self)

    def close(self):
        self.closed = True
        self.bot.out.draft_stop(self)

    def produce(self) -> str | None:
        if self.closed:
            return None
        cmd, tail, el = self.snapshot()
        c = cmd.replace("\n", " ⏎ ")
        c = c if len(c) < 200 else c[:197] + "…"
        out = "\n".join(t[:200] for t in tail)
        return (
            f"❯ <code>{esc(c)}</code>\n"
            + (f"<pre>{esc(out)}</pre>\n" if out.strip() else "")
            + f"<i>Running · {int(el)}s</i>"
        )
