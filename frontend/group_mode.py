"""One bound group, one inference queue and optional scoped tools. No private agent."""

import asyncio
import base64
import hashlib
import json
import queue
import secrets
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

import group_tools
import group_ui
import group_voice
import httpx

import tg_render
from discovery import Catalog, Changes, model_key
from team import run_team
from telegram_io import TG, Bucket, MsgRef, Outbox, kb, log, poll_forever
from tg_comfy import Studio

COMMANDS = {
    "model": "Choose your model",
    "ask": "Send a prompt or enter a seed",
    "swarm": "Run a team on your selected chat model",
    "stop": "Cancel your own request",
    "help": "Show group instructions",
}
HELP = (
    "Use /model to choose your model, then /ask followed by a prompt. "
    "You can also reply to a bot message. For images or video, adjust the card and tap Generate. "
    "After Type a seed, send /ask 123456. Use /swarm with a chat model or /stop to cancel your request. "
    "Everyone here can see prompts and results."
)


def shared_enabled(cfg, chat):
    pin = cfg.get("shared_group_id")
    return (
        cfg.get("group_only") is True
        and type(pin) is int
        and pin < 0
        and pin == cfg.get("group_id") == chat
        and not cfg.get("bind_hash")
        and not cfg.get("coding_tools")
    )


def validate(cfg):
    for key in ("share_on_bind", "voice_enabled"):
        if not isinstance(cfg.get(key, False), bool):
            raise ValueError(f"{key} must be true or false")
    pending = cfg.get("group_only") is True and not cfg["group_id"] and bool(cfg["bind_hash"])
    if cfg.get("share_on_bind") and not pending:
        raise ValueError("Shared enrollment requires a pending group binding")
    if cfg.get("shared_group_id") is not None and not shared_enabled(cfg, cfg["group_id"]):
        raise ValueError("Shared controls must match the bound group")
    if cfg.get("voice_enabled") and not (cfg.get("share_on_bind") or shared_enabled(cfg, cfg["group_id"])):
        raise ValueError("Voice requires shared group mode")
    url = cfg.get("group_tools_url", "")
    if not isinstance(url, str):
        raise ValueError("group_tools_url must be a string")
    if url:
        group_tools.validate_url(url)
        if not pending and cfg.get("tools_group_id") is None:
            raise ValueError("Use scripts/start --tools-url to pin tools to a group")
    if cfg.get("tools_group_id") is not None and (
        not group_tools.enabled(cfg, cfg.get("group_id"))
        or not isinstance(cfg.get("tools_namespace"), str)
        or not cfg["tools_namespace"].startswith("tg-")
        or len(cfg["tools_namespace"]) < 24
    ):
        raise ValueError("Group tools require the original bound group and a dedicated namespace")
    admins = cfg.get("bind_admin_ids", [])
    if not isinstance(admins, list) or any(type(uid) is not int or uid <= 0 for uid in admins):
        raise ValueError("bind_admin_ids must contain positive integer Telegram user IDs")
    gid = cfg["group_id"]
    if type(gid) is not int or gid > 0:
        raise ValueError("Invalid group ID")
    if not cfg["group_only"]:
        if gid or cfg["bind_hash"]:
            raise ValueError("Cannot open a group configuration in private mode")
        return
    owner = cfg["chat_id"]
    if type(owner) is not int or owner <= 0 or cfg["pair_code"] or cfg["coding_tools"]:
        raise ValueError("Group mode requires a paired owner and disabled coding tools")
    if bool(gid) == bool(cfg["bind_hash"]):
        raise ValueError("Group mode requires either a pending code or a bound group")


def bind_features(cfg, gid, shared):
    """Materialize explicitly requested features only after the group ID is known."""
    updated = dict(cfg, group_id=gid, bind_hash="")
    updated.pop("share_on_bind", None)
    if shared:
        updated["shared_group_id"] = gid
    else:
        updated.pop("shared_group_id", None)
        updated.pop("voice_enabled", None)
    if updated.get("group_tools_url"):
        updated["tools_group_id"] = gid
        if cfg.get("tools_group_id") != gid or not cfg.get("tools_namespace"):
            updated["tools_namespace"] = "tg-" + secrets.token_hex(16)
    else:
        updated.pop("tools_group_id", None)
        updated.pop("tools_namespace", None)
    validate(updated)
    return updated


def digest(code):
    return hashlib.sha256(code.encode()).hexdigest()


def enroll(cfg, save):
    if cfg["group_id"]:
        raise SystemExit("Already bound. Group changes require local configuration.")
    if not cfg["token"] or not cfg["chat_id"] or cfg["pair_code"]:
        raise SystemExit("Pair your private Telegram account first.")
    me = TG(cfg["token"], cfg["api_base"]).call("getMe")
    if not me.get("can_join_groups"):
        raise SystemExit("Enable group membership in BotFather first.")
    code = secrets.token_urlsafe(18)
    updated = dict(cfg, group_only=True, coding_tools=False, bind_hash=digest(code))
    validate(updated)
    save(updated)
    print(
        "Start the group-only bot, then send this once as the owner or a binding admin in the intended group:"
    )
    print(f"/bind@{me['username']} {code}")
    return updated


def label(model):
    name = model["id"].rsplit("/", 1)[-1]
    return f"{name[:48]} · {urlsplit(model['base']).port}"


class Member:
    """Controller for a shared group or a standalone sender in legacy mode."""

    def __init__(self, group):
        self.group = group
        self.out, self.cfg = group.out, group.cfg
        self.state = {}
        self.selected = None
        self.cancel = threading.Event()
        self.busy = False
        self.pending = 0
        self.forgetting = None
        self.lock = threading.Lock()
        self.shared = shared_enabled(group.cfg, group.chat)
        self.jobs = self
        self.studio = Studio(self)
        self.nonce = secrets.token_hex(6)
        self._tool_seed = secrets.token_hex(16)
        self.tools_enabled = group_tools.enabled(self.cfg, group.chat)
        self.voice_enabled = self.shared and self.cfg.get("voice_enabled", False)
        self.ui = group_ui.Controls(self) if self.shared or self.tools_enabled else None

    @property
    def tool_scope(self):
        # Keep named browser/code sessions separate across chats and after deletion.
        return digest(self._tool_seed + ":" + self.ui.current)

    def kb_fn(self, *rows):
        return kb(*[[(text, self.nonce + ":" + data) for text, data in row] for row in rows])

    def save_state(self):
        pass

    def qsize(self):
        return self.group.jobs.qsize()

    def put(self, job):
        # New chat turns may queue. Changes to the model and context wait for a drained queue.
        with self.lock:
            if (
                self.forgetting
                or (self.busy and not (self.shared and job[0] == "prompt" and not self.studio.active))
                or self.group.jobs.full()
            ):
                raise queue.Full
            if not self.pending:
                self.cancel.clear()
            self.busy = True
            self.pending += 1
            self.group.jobs.put_nowait((self, job))

    def finish_job(self):
        with self.lock:
            self.pending -= 1
            # Stop cancels just the current turn. Delete cancels the entire chat.
            if self.forgetting:
                if self.pending:
                    return
                self.ui.drop_chat(self.ui.current)
                self.ui.panel("chats", ref=self.forgetting)
                self.forgetting = None
            self.cancel.clear()
            self.busy = self.pending > 0

    def request_stop(self):
        with self.lock:
            if self.busy:
                self.cancel.set()
            return self.busy

    def select(self, model):
        if model.get("kind") == "comfy":
            self.studio.activate(model["base"], model["id"].split(":")[1])
        else:
            self.studio.deactivate()
        self.selected = model_key(model)

    def prepare(self):
        if self.selected is None:
            models = self.group.catalog.models
            if len(models) == 1 and not models[0].get("kind"):
                self.select(models[0])
        elif not self.studio.active:
            current = self.model()
            if current and current.get("kind") == "comfy":
                self.select(current)

    def preferences(self):
        return dict(
            group_id=self.group.chat,
            selected=self.selected,
            thinking=self.ui.thinking,
            efforts=self.ui.efforts.copy(),
            tools_configured=self.tools_enabled,
            allowed=sorted(self.ui.allowed),
        )

    def restore_preferences(self, path):
        if not path.exists():
            return
        prefs = json.loads(path.read_text())
        if prefs.get("group_id") != self.group.chat:
            return  # Never apply a previous group’s selection or privileges.
        self.selected = prefs.get("selected")
        self.ui.thinking = prefs["thinking"]
        self.ui.efforts = prefs["efforts"]
        if self.tools_enabled and prefs.get("tools_configured", True):
            self.ui.allowed = set(group_tools.ALLOWED.intersection(prefs["allowed"]))

    def model(self):
        return next((m for m in self.group.catalog.models if model_key(m) == self.selected), None)

    def pick(self, mid):
        rows = [[(label(m), "pick:" + model_key(m))] for m in self.group.catalog.models]
        self.out.send(
            "Choose your model." if rows else "No models online.",
            self.kb_fn(*rows) if rows else None,
            reply_to=mid,
        )

    def button(self, cq):
        def answer(text=None, alert=False):
            self.out.quick(
                "answerCallbackQuery", callback_query_id=cq["id"], text=text or "", show_alert=alert
            )

        prefix, _, data = cq.get("data", "").partition(":")
        if prefix != self.nonce:
            return answer("This panel expired. Reopen /settings.")
        if self.ui and data.startswith(("ui:", "pick:")):
            buttons = cq["message"].get("reply_markup", {}).get("inline_keyboard", [])
            if not any(btn.get("callback_data") == cq["data"] for row in buttons for btn in row):
                return answer("Control expired. Open /settings.")
            if data.startswith("ui:"):
                return self.ui.callback(data[3:], cq, answer)
        if self.busy:
            return answer("Wait for queued requests to finish or use /stop.")
        if data.startswith("pick:"):
            key = data.removeprefix("pick:")
            model = next((m for m in self.group.catalog.models if model_key(m) == key), None)
            if not model:
                return answer("Model offline. Reopen /model.")
            self.select(model)
            if self.ui:
                self.ui.panel(ref=MsgRef(cq["message"]["message_id"]))
            return answer(f"{label(model)} selected. Send /ask with a prompt.")
        if not self.studio.active or not self.model() or not data.startswith("c:"):
            return answer("Choose a model with /model.")
        # Accept only controls emitted on the current card. Telegram clients can forge data.
        parts = data.split(":")
        if len(parts) < 3:
            return answer("Expired button.")
        cid, action = parts[1:3]
        card = self.studio.cards.get(cid)
        if card:
            _, markup = self.studio.card_view(card)
            if not any(b["callback_data"] == cq["data"] for row in markup["inline_keyboard"] for b in row):
                return answer("Card changed. Try again.")
        elif cid not in self.studio.results or action not in ("again", "var", "tweak", "file"):
            return answer("Expired result.")
        try:
            if action == "file":
                self.put(("file", cid))
                return answer("Fetching original.")
            self.studio.on_button(data, answer)
        except queue.Full:
            answer("Queue full. Try again later.")

    def message(self, command, text, msg):
        mid = msg["message_id"]
        if command == "stop":
            stopped = self.request_stop()
            return self.out.send(
                "Stopping the current request." if stopped else "No pending request.", reply_to=mid
            )
        if command == "help":
            return self.out.send(self.group.help, reply_to=mid)
        with self.lock:
            if self.forgetting:
                return self.out.send("Clearing this conversation. Try again in a moment.", reply_to=mid)
            if command == "delete" and self.shared:
                return self.ui.panel("chats", mid=mid)
        note = msg.get("voice")
        if note or command == "voice":
            if not self.voice_enabled:
                return
            if self.studio.active:
                return self.out.send(
                    "Select a chat model in /model for voice conversations. 请先选择聊天模型。", reply_to=mid
                )
            if not self.model():
                return self.ui.panel("model", mid=mid)
            if not note and not text:
                return self.out.send(
                    group_voice.WELCOME, {"force_reply": True, "selective": True}, reply_to=mid
                )
            try:
                clip = group_voice.check_note(note) if note else None
                waiting = self.busy
                self.put(("prompt", (self.model(), "voice", text, clip, mid)))
                if waiting:
                    self.out.send("Queued in the shared conversation.", reply_to=mid)
            except group_voice.SpeechError as e:
                self.out.send(str(e), reply_to=mid)
            except queue.Full:
                self.out.send("Queue full. Try again later.", reply_to=mid)
            return
        if self.busy and self.shared and command == "status":
            return self.ui.panel("status", mid=mid)
        if self.busy and not (self.shared and command in ("ask", "swarm") and not self.studio.active):
            return self.out.send(
                "Wait for queued requests to finish or use /stop for the current one.", reply_to=mid
            )
        model = self.model()
        if self.ui and command not in ("ask", "swarm"):
            return self.ui.command(command, text, mid)
        if self.ui and not model:
            return self.ui.panel("model", mid=mid)
        if command == "model" or not model:
            return self.pick(mid)
        photo = msg.get("photo")
        if command == "swarm" and (self.studio.active or photo):
            return self.out.send("Choose a chat model and send a text goal.", reply_to=mid)
        if not text and not photo:
            return self.out.send(self.group.help, reply_to=mid)
        if self.studio.active and not photo:
            if len(text) > 2400:
                return self.out.send("Please shorten the media prompt to 2400 characters.", reply_to=mid)
            return self.studio.on_text(text)
        try:
            waiting = self.busy
            self.put(("prompt", (model, command, text, photo[-1]["file_id"] if photo else None, mid)))
            if waiting:
                self.out.send("Queued in the shared conversation.", reply_to=mid)
        except queue.Full:
            self.out.send("Queue full. Try again later.", reply_to=mid)

    def speak(self, result, lang, mid):
        if self.cancel.is_set():
            return
        try:
            audio = group_voice.synthesize(result, lang, self.cancel)
            if not self.cancel.is_set():
                self.out.media(
                    "sendVoice",
                    "voice",
                    "answer.ogg",
                    audio,
                    scope=self.ui.scope,
                    extra={"reply_parameters": {"message_id": mid, "allow_sending_without_reply": True}},
                )
        except InterruptedError:
            return
        except Exception as exc:
            log("Reply unavailable", type(exc).__name__)
            if not self.cancel.is_set():
                self.out.send(
                    "Voice unavailable. The full answer is in the text reply. 语音暂不可用，请查看文字回复。",
                    ref=MsgRef(scope=self.ui.scope),
                    reply_to=mid,
                )

    def process(self, kind, payload):
        if self.cancel.is_set():
            return
        if kind == "rescan" and self.ui:
            self.group.catalog.refresh(force=True)
            self.ui.panel("model", ref=payload)
            return
        if not self.model():
            return self.out.send("Selected model offline. Choose another with /model.")
        if kind == "comfy":
            return self.studio.generate(payload)
        if kind == "file":
            return self.studio.on_result_button(payload, "file", lambda *_: None)
        model, command, text, file_id, mid = payload
        lang = None
        if command in ("voice", "voice:en", "voice:zh"):
            if not self.voice_enabled or self.studio.active:
                return
            self.ui.begin(mid)
            if isinstance(file_id, group_voice.Clip):
                self.ui.progress("🎙 Transcribing · 正在转写", force=True)
                try:
                    audio = self.group.tg.download(file_id.file_id)
                    text, lang = group_voice.transcribe(audio, self.cancel)
                    del audio
                except Exception as exc:
                    if not self.cancel.is_set():
                        log("Input unavailable", type(exc).__name__)
                    warning = str(exc) if isinstance(exc, group_voice.SpeechError) else group_voice.UNREADABLE
                    self.out.edit(
                        self.ui.live,
                        "■ Request stopped." if self.cancel.is_set() else warning,
                        {"inline_keyboard": []},
                    )
                    self.ui.live = None
                    return
            else:
                lang = command.partition(":")[2] or group_voice.language(text)
            # Keep the transcript in shared context and on retry, never the audio or file ID.
            file_id = None
            payload = (model, "voice:" + lang, text, None, mid)
            command = "ask"
        if file_id:
            photo = self.group.tg.download(file_id)
            if self.studio.active:
                return self.studio.on_photo(photo, text)

            url = "data:image/jpeg;base64," + base64.b64encode(photo).decode()
            text = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": url}}]
        if self.ui is not None:
            ui = self.ui
            if not lang:
                ui.begin(mid)
            retry = kind == "retry"
            runner = group_tools.GroupTools(self)
            if lang:
                runner.voice_language = lang
            runner.history = ui.history[:-2] if retry else ui.history[:]
            try:
                result = asyncio.run(runner.run(model, command, text))
                if self.cancel.is_set() or not result:
                    self.out.edit(
                        ui.live,
                        "■ Request stopped." if self.cancel.is_set() else "No answer returned.",
                        {"inline_keyboard": []},
                    )
                    ui.live = None
                    return
                if retry:
                    del ui.history[-2:]
                prompt = payload[2] if not file_id else "[Photo] " + payload[2]
                ui.history.extend(
                    [{"role": "user", "content": prompt}, {"role": "assistant", "content": result}]
                )
                del ui.history[:-24]
                ui.last_job = (self.selected, ui.current, payload)
                ui.finish(result, mid)
                if lang:
                    self.speak(result, lang, mid)
            except Exception as exc:
                log("Group inference failed", type(exc).__name__)
                self.out.edit(
                    ui.live, "Request failed. Check /status and try again.", {"inline_keyboard": []}
                )
                ui.live = None
            return
        elif command == "swarm":
            result = asyncio.run(run_team(model["base"], model["id"], text, self.cancel, lambda *_: None))
        else:
            response = self.group.http.post(
                model["base"] + "/chat/completions",
                json={"model": model["id"], "messages": [{"role": "user", "content": text}], "stream": False},
                timeout=300,
            )
            response.raise_for_status()
            result = response.json()["choices"][0]["message"].get("content")
        if self.cancel.is_set():
            return
        if not isinstance(result, str) or not result.strip():
            return self.out.send("No text returned.", reply_to=mid)
        for page in tg_render.answer_pages(result):
            self.out.send(page, reply_to=mid)


class GroupBot:
    def __init__(self, cfg, save, offset_path):
        validate(cfg)
        if not cfg["group_only"] or not cfg["token"]:
            raise ValueError("Group-only configuration required")
        self.cfg, self.save, self.offset_path = cfg, save, offset_path
        self.chat = cfg["group_id"]
        self.available_tools = None
        self.state = {"offset": int(offset_path.read_text()) if offset_path.exists() else 0}
        self.tg = TG(cfg["token"], cfg["api_base"])
        self.out = Outbox(self)
        self.out.msg_bucket = Bucket(1, 0.31)
        self.out.drafts_ok = False
        self.shared = None
        self.members = OrderedDict()
        self.jobs = queue.Queue(maxsize=12)
        self.http = httpx.Client(timeout=httpx.Timeout(3, connect=0.6), trust_env=False)
        self.catalog = Catalog(cfg, self.http)
        self.configure_access()

    def configure_access(self):
        """Build the correct controller on startup and immediately after /bind."""
        self.commands = dict(COMMANDS)
        self.help = HELP
        tools = group_tools.enabled(self.cfg, self.chat)
        if tools or shared_enabled(self.cfg, self.chat):
            self.commands.update(group_ui.COMMANDS)
            self.help += (
                "\n\n/settings opens your controls. /new starts fresh. Each member has separate recent "
                "chats. Live thinking is visible to the whole group when enabled."
            )
        if shared_enabled(self.cfg, self.chat):
            self.shared = Member(self)
            self.prefs_path = self.offset_path.with_name("group-controls.json")
            self.shared.restore_preferences(self.prefs_path)
            self.last_prefs = self.shared.preferences()
            self.commands.update(
                model="Choose the group model",
                stop="Stop the current group request",
                swarm="Run a team on the shared chat model",
                settings="Open shared controls",
                start="Open shared controls",
                chats="Resume a shared conversation",
                delete="Clear a shared conversation from the workstation",
                retry="Retry the last group prompt",
                export="Export the group conversation",
            )
            self.help = (
                "Everyone in this group shares the model, settings, conversation and media cards. "
                "Use /settings or /model. Send /ask with a prompt or reply to the bot. "
                "Chat prompts run in order. /stop cancels the current request. "
                "Use /new for a fresh conversation or /chats to resume one. "
                "Any member can adjust or export a shared chat. Use /delete to clear its local copy, "
                "including voice transcripts. Telegram messages stay in the group. "
                "For a custom seed tap Type a seed and send /ask 123456."
            )
            if self.shared.voice_enabled:
                self.commands["voice"] = "Start an English or Mandarin voice conversation"
                self.help += (
                    "\n\nUse /voice or reply to any bot message with an English or Mandarin voice note "
                    "(up to two minutes). The transcript joins this shared conversation. "
                    "Send /voice followed by a typed question for a spoken answer and full text."
                )
        if tools:
            self.commands["tools"] = "List this group's available tools"
            self.help += group_tools.HELP

    def save_preferences(self):
        prefs = self.shared.preferences()
        if prefs != self.last_prefs:
            tmp = self.prefs_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(prefs))
            tmp.chmod(0o600)
            tmp.replace(self.prefs_path)
            self.last_prefs = prefs

    def save_state(self):
        tmp = self.offset_path.with_suffix(".tmp")
        tmp.write_text(str(self.state["offset"]))
        tmp.replace(self.offset_path)

    def menu(self):
        self.out.quick(
            "setMyCommands",
            scope={"type": "chat", "chat_id": self.chat},
            commands=[{"command": k, "description": v} for k, v in self.commands.items()],
        )

    def handle(self, update):
        cq = update.get("callback_query")
        msg = (cq or update).get("message") or {}
        chat = msg.get("chat", {})
        sender = (cq or msg).get("from", {})
        uid, gid = sender.get("id"), chat.get("id")
        if (
            chat.get("type") not in ("group", "supergroup")
            or type(gid) is not int
            or gid >= 0
            or type(uid) is not int
            or uid <= 0
            or sender.get("is_bot") is not False
            or msg.get("sender_chat")
        ):
            return
        body = (msg.get("text") or msg.get("caption") or "").strip()
        words = body.split(maxsplit=1)
        head, _, target = (words[0] if words else "").lower().partition("@")
        text = words[1] if len(words) == 2 else ""
        if not self.chat:
            if (
                cq
                or (uid != self.cfg["chat_id"] and uid not in self.cfg.get("bind_admin_ids", []))
                or head != "/bind"
                or target != self.username
                or msg.get("forward_origin")
                or msg.get("via_bot")
                or not msg.get("text")
                or not secrets.compare_digest(digest(text), self.cfg["bind_hash"])
            ):
                return
            updated = bind_features(self.cfg, gid, self.cfg.get("share_on_bind", False))
            self.save(updated)  # Never open the gate before the binding is durable.
            self.cfg, self.chat = updated, gid
            self.configure_access()
            self.menu()
            self.out.send("This is now the only authorized group. " + self.help)
            log("Group enrollment complete")
            return
        if gid != self.chat:
            return
        if not cq:
            if head.startswith("/"):
                command = head[1:]
                if (target and target != self.username) or command not in self.commands:
                    return
            elif msg.get("reply_to_message", {}).get("from", {}).get("id") == self.bot_id and (
                body or msg.get("photo") or (self.shared and self.shared.voice_enabled and msg.get("voice"))
            ):
                command, text = "ask", body
            else:
                return
        if self.shared:
            # The exact chat and human sender check above applies to callbacks as well as messages.
            if not self.shared.busy:
                self.shared.prepare()
            if cq:
                self.shared.button(cq)
            else:
                self.shared.message(command, text, msg)
            self.save_preferences()
            return
        if uid not in self.members:
            if cq:
                return self.out.quick(
                    "answerCallbackQuery", callback_query_id=cq["id"], text="Open your own /model."
                )
            if len(self.members) >= 128:
                key = next(k for k, member in self.members.items() if not member.busy)
                old = self.members.pop(key)
                if old.studio.client:
                    old.studio.client.http.close()
            self.members[uid] = Member(self)
        self.members.move_to_end(uid)
        member = self.members[uid]
        if cq:
            member.button(cq)
        else:
            member.message(command, text, msg)

    def worker(self):
        while True:
            member, job = self.jobs.get()
            try:
                member.process(*job)
            except Exception as exc:
                log("Group request failed", type(exc).__name__)
                self.out.send("Request failed. Check the model and input, then try again.")
            finally:
                del job  # Release the full payload before waiting for another update.
                member.finish_job()
                del member
                self.jobs.task_done()

    def watch(self):
        changes = Changes(self.catalog.models)
        while True:
            time.sleep(20)
            try:
                added, gone = changes.update(self.catalog.refresh())
                if group_tools.enabled(self.cfg, self.chat):
                    self.available_tools = set(asyncio.run(group_tools.discover(self.cfg)))
                if self.chat and self.cfg["notify_changes"]:
                    for title, models in (("Online", added), ("Offline", gone)):
                        if models:
                            self.out.send(
                                title + " · " + tg_render.esc(", ".join(map(label, models))) + "\n/model"
                            )
            except Exception as exc:
                log("Group discovery failed", type(exc).__name__)

    def run(self):
        if self.cfg.get("voice_enabled") and not group_voice.available():
            raise SystemExit("Voice runtime missing. Run scripts/install-voice or scripts/start --no-voice.")
        me = self.tg.call("getMe")
        self.username, self.bot_id = me["username"].lower(), me["id"]
        self.catalog.refresh()
        if group_tools.enabled(self.cfg, self.chat):
            self.available_tools = set(asyncio.run(group_tools.discover(self.cfg)))
        self.out.start()
        self.out.quick("deleteMyCommands")
        if self.chat:
            self.menu()
        threading.Thread(target=self.watch, daemon=True).start()
        threading.Thread(target=self.worker, daemon=True).start()
        log("Group-only frontend ready", "bound" if self.chat else "awaiting enrollment")
        poll_forever(self)
