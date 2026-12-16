"""Session-scoped Telegram panels and rate-limited group progress messages."""

import queue
import secrets
import threading
import time
from collections import OrderedDict

import group_tools
import group_voice

from discovery import model_key
from profiles import PROFILES, profile_for, template_kwargs
from telegram_io import MsgRef, log
from tg_render import answer_pages, esc, text_pages

COMMANDS = {
    "settings": "Open your control panel",
    "start": "Open your control panel",
    "thinking": "Toggle live model reasoning",
    "effort": "Adjust reasoning effort",
    "status": "Model, context and queue",
    "chats": "Your recent group conversations",
    "new": "Start a fresh group conversation",
    "retry": "Retry your latest prompt",
    "export": "Export your current group conversation",
    "compact": "Trim older turns",
}
TITLES = {
    "web_search": "Search",
    "fetch_page": "Read pages",
    "run_code": "Code",
    "browse": "Browser",
    "view_image": "Web images",
    "swarm_tasks": "Tasks",
    "swarm_board": "Board",
    "swarm_memory": "Memory",
}


class Controls:
    def __init__(self, member):
        self.m = member
        self.thinking = True
        self.efforts = {}
        self.allowed = set(group_tools.ALLOWED) if member.tools_enabled else set()
        self.chats = OrderedDict()
        self.scopes = {}
        self.list_scope = threading.Event()
        self.new_chat()

    def new_chat(self):
        self.current = secrets.token_hex(5)
        self.chats[self.current] = []
        self.scopes[self.current] = threading.Event()
        while len(self.chats) > 8:
            self.drop_chat(next(iter(self.chats)))
        self.started = self.elapsed = self.last_edit = 0
        self.live = None
        self.stage = ""
        self.last_job = None
        self.thought = ""
        self.turn = ""

    @property
    def scope(self):
        return self.scopes[self.current]

    def revoke(self, sid):
        self.m.out.discard(self.scopes[sid])
        # The chat picker can contain a prefix of every retained transcript.
        self.m.out.discard(self.list_scope)
        self.list_scope = threading.Event()

    def drop_chat(self, sid):
        self.revoke(sid)
        del self.scopes[sid]
        turns = self.chats.pop(sid)
        for turn in turns:
            turn.clear()
        turns.clear()
        if sid == self.current:
            self.new_chat()

    @property
    def history(self):
        return self.chats[self.current]

    def profile(self):
        name = (self.m.model() or {}).get("id", "")
        return self.m.cfg.get("profiles", {}).get(name, profile_for(name))

    def effort(self):
        p = self.profile()
        return self.efforts.get(p, PROFILES[p]["effort_default"])

    def options(self):
        options = template_kwargs(self.profile(), self.effort(), True)
        return {"chat_template_kwargs": options} if options else {}

    def title(self):
        model = self.m.model()
        if not model:
            return "Selection offline" if self.m.selected else "Choose a model"
        if self.m.studio.active:
            return self.m.studio.label()
        return model["id"].rsplit("/", 1)[-1][:65]

    def panel(self, page="settings", mid=None, ref=None):
        m = self.m
        back = [("‹ Settings", "ui:settings"), ("✕ Close", "ui:close")]
        header = f"<b>{esc(self.title())}</b>"
        rows = []
        if page == "model":
            models = m.group.catalog.models
            body = "<b>🤖 Available models</b>\nSelect a model for your own conversation."
            if not models:
                body += "\nNo models online."
            for model in models[:30]:
                key = model_key(model)
                name = model["id"].rsplit("/", 1)[-1]
                if model.get("kind") == "comfy":
                    name = m.studio.label(model["id"].split(":")[1])
                port = model["base"].split(":")[-1].split("/")[0]
                rows.append([(("✓ " if key == m.selected else "") + name[:44] + " · " + port, "pick:" + key)])
            rows.append([("↻ Rescan", "ui:rescan")])
        elif page == "effort":
            profile = PROFILES[self.profile()]
            body = header + "\n\n🧠 <b>Reasoning effort</b>\n"
            if m.studio.active or not m.model() or self.profile() == "generic":
                body += "Choose a chat model with adjustable reasoning."
            else:
                for e in profile["efforts"]:
                    body += f"\n<b>{e}</b> · {esc(profile['effort_desc'][e])}"
                    rows.append([(("✓ " if e == self.effort() else "") + e, "ui:effort=" + e)])
                body += "\n\n<i>Thinking controls what the group sees. Effort controls the model.</i>"
        elif page == "tools":
            body = (
                header
                + "\n\n🧰 <b>Tools for your prompts</b>\nToggle each tool. Changes apply to /ask and /swarm. Tools use the configured service. The swarm board, tasks and memory are shared here."
            )
            available = m.group.available_tools
            buttons = [
                (
                    ("✓ " if name in self.allowed else "○ ")
                    + title
                    + (" · offline" if available is not None and name not in available else ""),
                    "ui:tool=" + name,
                )
                for name, title in TITLES.items()
            ]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
            rows.append([("Enable all", "ui:all"), ("Disable all", "ui:none")])
        elif page == "chats":
            body = "<b>🗂 Your group chats</b>\nChoose a conversation to resume. The last eight are kept in memory until restart or session eviction."
            body += "\nDelete clears local history, voice transcripts, retries and unsent replies. Telegram messages stay in the group."
            for key, hist in reversed(self.chats.items()):
                title = hist[0]["content"][:36] if hist else "New chat"
                rows.append(
                    [
                        (("✓ " if key == self.current else "") + title, "ui:chat=" + key),
                        ("Delete", "ui:del=" + key),
                    ]
                )
            rows.append([("＋ New chat", "ui:new")])
        elif page == "export":
            body = "<b>Export to the group?</b>\nEveryone in this group can read the retained turns of your current group conversation."
            rows = [[("Export Markdown", "ui:confirm=" + self.current)]]
        elif page == "compact":
            body = "<b>Trim this conversation?</b>\nKeep only the two most recent exchanges in the bot's memory. Existing Telegram posts stay visible."
            rows = [[("Keep last two", "ui:trim=" + self.current)]]
        elif page == "status":
            model = m.model() or {}
            ctx = model.get("ctx") or "unknown"
            body = (
                header
                + f"\n\n📊 <b>Status</b>\nContext window · {ctx}\nRetained turns · {len(self.history) // 2}\nQueue · {m.qsize()} waiting\nYour request · {'busy' if m.busy else 'idle'}\nTools enabled · {len(self.allowed)}/8"
            )
            if self.started:
                body += f"\nLast run · {self.elapsed:.1f}s"
            rows = [[("↻ Refresh", "ui:status"), ("🤖 Model", "ui:model")]]
        else:
            body = "⚙️ <b>Your settings</b>\n" + header
            if m.studio.active:
                body += "\nSend /ask with a prompt. Adjust seed, size, steps and model options on the card."
            else:
                body += f"\n🧠 Effort · <b>{self.effort()}</b>    💭 Thinking · <b>{'on' if self.thinking else 'off'}</b>\n🧰 Tools · {len(self.allowed)}/8    💬 Turns · {len(self.history) // 2}\n\nUse /ask or reply to a bot message. This group can see your prompts, reasoning and answers."
            rows = [
                [("🤖 Model", "ui:model"), ("🧠 Effort", "ui:effort"), ("📊 Status", "ui:status")],
                [
                    ("💭 Thinking · " + ("on" if self.thinking else "off"), "ui:thinking"),
                    ("🧰 Tools", "ui:tools"),
                ],
                [("＋ New", "ui:new"), ("🗂 Chats", "ui:chats"), ("↻ Retry", "ui:retry")],
                [("Trim", "ui:compact"), ("Export", "ui:export"), ("✕ Close", "ui:close")],
            ]
        if page == "settings" and not m.tools_enabled:
            rows[1].pop()
        if m.shared:
            if page == "settings" and not m.studio.active and m.voice_enabled:
                rows.insert(2, [("🎙 Voice note · 语音对话", "ui:voice")])
            body = (
                body.replace("for your own conversation", "for the entire group")
                .replace("Tools for your prompts", "Group tools")
                .replace("Your group chats", "Shared chats")
                .replace("Your settings", "Shared group settings")
                .replace("Your request", "Group request")
                .replace("your current group conversation", "the current shared conversation")
                .replace("until restart or session eviction", "until restart")
            )
            if page == "settings":
                body += "\n<i>Changes here apply to everyone in the group.</i>"
        if page != "settings":
            rows.append(back)
        scope = self.list_scope if page == "chats" else None
        if ref:
            ref.scope = scope
            m.out.edit(ref, body, m.kb_fn(*rows))
        else:
            m.out.send(body, m.kb_fn(*rows), ref=MsgRef(scope=scope), reply_to=mid)

    def retry(self):
        if (
            not self.last_job
            or not self.m.model()
            or self.m.selected != self.last_job[0]
            or self.current != self.last_job[1]
        ):
            return "No prompt to retry on this model."
        try:
            self.m.put(("retry", self.last_job[2]))
            return "Retry queued."
        except queue.Full:
            return "Queue full."

    def command(self, command, text, mid):
        if command == "thinking":
            self.thinking = {"on": True, "off": False}.get(text.strip().lower(), not self.thinking)
            command = "settings"
        elif command == "effort" and text in PROFILES[self.profile()]["efforts"]:
            self.efforts[self.profile()] = text
        elif command == "new":
            self.new_chat()
            command = "settings"
        elif command == "retry":
            return self.m.out.send(self.retry(), reply_to=mid)
        self.panel(command, mid=mid)

    def callback(self, data, cq, answer):
        m = self.m
        mid = cq["message"]["message_id"]
        ref = MsgRef(mid)
        if m.forgetting:
            return answer("Deletion is already in progress.")
        if data == "voice" and m.voice_enabled:
            if m.studio.active or not m.model():
                return answer("Choose a chat model first.")
            m.out.send(group_voice.WELCOME, reply_to=mid)
            return answer("Reply with a voice note.")
        if data == "open:settings":
            self.panel(mid=mid)
            return answer()
        action, _, arg = data.partition("=")
        if action in {"tools", "tool", "all", "none"} and not m.tools_enabled:
            return answer("Tools are disabled by the operator.")
        if action == "stop" and arg == self.turn and m.busy and self.live:
            m.request_stop()
            return answer("Stopping the current request.")
        if action == "live" and arg == self.turn and m.busy and self.live:
            self.thinking = not self.thinking
            self.progress(self.stage, force=True)
            return answer("Thinking " + ("on" if self.thinking else "off"))
        if action == "del":
            with m.lock:
                if arg not in self.chats:
                    return answer("This conversation has expired.")
                if m.busy and arg == self.current:
                    if not m.shared or m.studio.active:
                        return answer("Wait for the current job to finish.")
                    # All queued prompts belong to the current chat. The worker
                    # drops its references before replacing the conversation.
                    m.forgetting = ref
                    m.cancel.set()
                    self.revoke(arg)
                    return answer("Stopping requests and clearing this chat locally…")
                self.drop_chat(arg)
                self.panel("chats", ref=ref)
                return answer("Local conversation cleared.")
        if m.busy:
            return answer("Wait for queued requests to finish or use /stop.")
        if action == "reason":
            token, _, page = arg.partition(".")
            if not self.thought or token != self.turn or not page.isdigit():
                return answer("This reasoning preview has expired.")
            chunks = [self.thought[i : i + 1650] for i in range(0, len(self.thought), 1650)]
            i = int(page)
            if i >= len(chunks):
                return answer("Page unavailable.")
            nav = [
                (title, f"ui:reason={token}.{j}")
                for title, j in (("‹ Previous", i - 1), ("Next ›", i + 1))
                if 0 <= j < len(chunks)
            ]
            markup = m.kb_fn(nav, [("✕ Close", "ui:close")])
            content = f"<b>💭 Model reasoning · {i + 1}/{len(chunks)}</b>\n<blockquote expandable>{esc(chunks[i])}</blockquote>"
            if cq["message"].get("text", "").startswith("💭 Model reasoning"):
                ref.scope = self.scope
                m.out.edit(ref, content, markup)
            else:
                m.out.send(content, markup, ref=MsgRef(scope=self.scope), reply_to=mid)
            return answer()
        if action == "close":
            m.out.delete(ref)
            return answer()
        if action == "retry":
            if arg and arg != self.turn:
                return answer("This answer has expired.")
            return answer(self.retry())
        if action == "rescan":
            try:
                m.put(("rescan", ref))
                return answer("Refreshing models…")
            except queue.Full:
                return answer("Queue full.")
        if action == "effort" and arg:
            if arg not in PROFILES[self.profile()]["efforts"]:
                return answer("Unavailable for this model.")
            self.efforts[self.profile()] = arg
        elif action == "thinking":
            self.thinking = not self.thinking
            action = "settings"
        elif action == "tool" and arg in TITLES:
            self.allowed.symmetric_difference_update({arg})
            action = "tools"
        elif action in ("all", "none"):
            self.allowed = set(TITLES) if action == "all" else set()
            action = "tools"
        elif action == "new":
            self.new_chat()
            action = "settings"
        elif action == "chat" and arg in self.chats:
            self.current = arg
            self.last_job = None
            self.thought = ""
            self.turn = ""
            self.stage = ""
            action = "settings"
        elif action == "confirm" and arg == self.current:
            if not self.history:
                return answer("This conversation is empty.")
            md = "\n\n".join("## " + x["role"] + "\n\n" + x["content"] for x in self.history)
            m.out.document("group-conversation.md", md.encode(), scope=self.scope)
            action = "settings"
        elif action == "trim" and arg == self.current:
            del self.history[:-4]
            action = "settings"
        elif action not in {"settings", "model", "status", "effort", "tools", "chats", "compact", "export"}:
            return answer("This control has expired.")
        answer()
        # A shortcut attached to a completed answer must not overwrite the answer.
        self.panel(action, mid=mid, ref=None if data.startswith("open:") else ref)

    def begin(self, mid):
        self.turn = secrets.token_hex(5)
        self.started = time.monotonic()
        self.elapsed = 0
        self.last_edit = 0
        self.thought = ""
        self.stage = "Starting"
        self.live = self.m.out.send(
            "⏳ " + esc(self.title()), self.live_keys(), ref=MsgRef(scope=self.scope), reply_to=mid
        )

    def live_keys(self):
        return self.m.kb_fn(
            [
                ("💭 " + ("Hide thinking" if self.thinking else "Show thinking"), "ui:live=" + self.turn),
                ("■ Stop", "ui:stop=" + self.turn),
            ]
        )

    def progress(self, stage, thought="", partial="", force=False):
        live = self.live
        if not live:
            return
        self.stage = stage
        if self.thinking and thought:
            self.thought = (self.thought + thought)[-24000:]
        now = time.monotonic()
        if not force and now - self.last_edit < 3.5:
            return
        self.last_edit = now
        html = f"<b>{esc(self.title())}</b> · {int(now - self.started)}s\n{esc(stage)}"
        if self.thinking and self.thought:
            html += "\n<blockquote expandable>" + esc(self.thought[-820:]) + "</blockquote>"
        if partial:
            html += f" · {len(partial):,} characters\n" + esc(partial[-850:])
        self.m.out.edit(live, html, self.live_keys())

    def finish(self, result, mid):
        self.elapsed = time.monotonic() - self.started
        buttons = [("⚙ Settings", "ui:open:settings"), ("↻ Retry", "ui:retry=" + self.turn)]
        if self.thinking and self.thought:
            buttons.insert(0, ("💭 Reasoning", "ui:reason=" + self.turn + ".0"))
        else:
            self.thought = ""
        try:
            pages = answer_pages(result)
        except Exception as exc:
            log("Group formatting fallback", type(exc).__name__)
            pages = [esc(part) for part in text_pages(result)]
        self.m.out.answer(self.live, pages, self.m.kb_fn(buttons), mid)
        self.live = None
