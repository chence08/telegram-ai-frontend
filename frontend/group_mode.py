"""One fixed group, one serialized inference queue, no private agent or host tools."""

import asyncio
import base64
import hashlib
import queue
import secrets
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

import httpx

import tg_render
from discovery import Catalog, Changes, model_key
from team import run_team
from telegram_io import TG, Bucket, Outbox, kb, log, poll_forever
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


def validate(cfg):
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


def label(model):
    name = model["id"].rsplit("/", 1)[-1]
    return f"{name[:48]} · {urlsplit(model['base']).port}"


class Member:
    """Studio adapter. Session state and buttons belong to one sender and stay in memory."""

    def __init__(self, group):
        self.group = group
        self.out, self.cfg = group.out, group.cfg
        self.state = {}
        self.selected = None
        self.cancel = threading.Event()
        self.busy = False
        self.jobs = self
        self.studio = Studio(self)
        self.nonce = secrets.token_hex(6)

    def kb_fn(self, *rows):
        return kb(*[[(text, self.nonce + ":" + data) for text, data in row] for row in rows])

    def save_state(self):
        pass

    def qsize(self):
        return self.group.jobs.qsize()

    def put(self, job):
        # The polling thread is the sole producer. Set busy before handing off to the worker.
        if self.busy or self.group.jobs.full():
            raise queue.Full
        self.cancel.clear()
        self.busy = True
        self.group.jobs.put_nowait((self, job))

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
            return answer("Open your own /model or prompt card.")
        if self.busy:
            return answer("Wait for your request or use /stop.")
        if data.startswith("pick:"):
            key = data.removeprefix("pick:")
            model = next((m for m in self.group.catalog.models if model_key(m) == key), None)
            if not model:
                return answer("Model offline. Reopen /model.")
            if model.get("kind") == "comfy":
                self.studio.activate(model["base"], model["id"].split(":")[1])
            else:
                self.studio.deactivate()
            self.selected = key
            return answer(f"{label(model)} selected. Send /ask with a prompt.")
        if not self.studio.active or not self.model() or not data.startswith("c:"):
            return answer("Choose a model with /model.")
        # Accept only controls emitted on this member's card. Telegram clients can forge data.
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
            if self.busy:
                self.cancel.set()
            return self.out.send(
                "Cancellation requested." if self.busy else "You have no pending job.", reply_to=mid
            )
        if command == "help":
            return self.out.send(HELP, reply_to=mid)
        if self.busy:
            return self.out.send("Wait for your request or use /stop.", reply_to=mid)
        model = self.model()
        if command == "model" or not model:
            return self.pick(mid)
        photo = msg.get("photo")
        if command == "swarm" and (self.studio.active or photo):
            return self.out.send("Choose a chat model and send a text goal.", reply_to=mid)
        if not text and not photo:
            return self.out.send(HELP, reply_to=mid)
        if self.studio.active and not photo:
            if len(text) > 2400:
                return self.out.send("Please shorten the media prompt to 2400 characters.", reply_to=mid)
            return self.studio.on_text(text)
        try:
            self.put(("prompt", (model, command, text, photo[-1]["file_id"] if photo else None, mid)))
        except queue.Full:
            self.out.send("Queue full. Try again later.", reply_to=mid)

    def process(self, kind, payload):
        if self.cancel.is_set():
            return
        if not self.model():
            return self.out.send("Selected model offline. Choose another with /model.")
        if kind == "comfy":
            return self.studio.generate(payload)
        if kind == "file":
            return self.studio.on_result_button(payload, "file", lambda *_: None)
        model, command, text, file_id, mid = payload
        if file_id:
            photo = self.group.tg.download(file_id)
            if self.studio.active:
                return self.studio.on_photo(photo, text)

            url = "data:image/jpeg;base64," + base64.b64encode(photo).decode()
            text = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": url}}]
        if command == "swarm":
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
        for page in tg_render.paginate(result):
            self.out.send(tg_render.render(page), reply_to=mid)


class GroupBot:
    def __init__(self, cfg, save, offset_path):
        validate(cfg)
        if not cfg["group_only"] or not cfg["token"]:
            raise ValueError("Group-only configuration required")
        self.cfg, self.save, self.offset_path = cfg, save, offset_path
        self.chat = cfg["group_id"]
        self.state = {"offset": int(offset_path.read_text()) if offset_path.exists() else 0}
        self.tg = TG(cfg["token"], cfg["api_base"])
        self.out = Outbox(self)
        self.out.msg_bucket = Bucket(1, 0.31)
        self.out.drafts_ok = False
        self.members = OrderedDict()
        self.jobs = queue.Queue(maxsize=12)
        self.http = httpx.Client(timeout=httpx.Timeout(3, connect=0.6), trust_env=False)
        self.catalog = Catalog(cfg, self.http)

    def save_state(self):
        tmp = self.offset_path.with_suffix(".tmp")
        tmp.write_text(str(self.state["offset"]))
        tmp.replace(self.offset_path)

    def menu(self):
        self.out.quick(
            "setMyCommands",
            scope={"type": "chat", "chat_id": self.chat},
            commands=[{"command": k, "description": v} for k, v in COMMANDS.items()],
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
            updated = dict(self.cfg, group_id=gid, bind_hash="")
            self.save(updated)  # Never open the gate before the binding is durable.
            self.cfg, self.chat = updated, gid
            self.menu()
            self.out.send("This is now the only authorized group. " + HELP)
            log("Group enrollment complete")
            return
        if gid != self.chat:
            return
        if not cq:
            if head.startswith("/"):
                command = head[1:]
                if (target and target != self.username) or command not in COMMANDS:
                    return
            elif msg.get("reply_to_message", {}).get("from", {}).get("id") == self.bot_id and (
                body or msg.get("photo")
            ):
                command, text = "ask", body
            else:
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
                member.busy = False
                self.jobs.task_done()

    def watch(self):
        changes = Changes(self.catalog.models)
        while True:
            time.sleep(20)
            try:
                added, gone = changes.update(self.catalog.refresh())
                if self.chat and self.cfg["notify_changes"]:
                    for title, models in (("Online", added), ("Offline", gone)):
                        if models:
                            self.out.send(
                                title + " · " + tg_render.esc(", ".join(map(label, models))) + "\n/model"
                            )
            except Exception as exc:
                log("Group discovery failed", type(exc).__name__)

    def run(self):
        me = self.tg.call("getMe")
        self.username, self.bot_id = me["username"].lower(), me["id"]
        self.catalog.refresh()
        self.out.start()
        self.out.quick("deleteMyCommands")
        if self.chat:
            self.menu()
        threading.Thread(target=self.watch, daemon=True).start()
        threading.Thread(target=self.worker, daemon=True).start()
        log("Group-only frontend ready", "bound" if self.chat else "awaiting enrollment")
        poll_forever(self)
