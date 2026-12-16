"""Telegram HTTP transport, draft throttling and ordered delivery."""

from __future__ import annotations

import collections
import itertools
import json
import re
import threading
import time
import traceback

import httpx

import tg_render as R
from tg_render import esc


def log(*args):
    line = " ".join(map(str, args))
    print(time.strftime("%H:%M:%S"), re.sub(r"/bot[0-9]+:[^/\s]+", "/bot[redacted]", line), flush=True)


class TGError(Exception):
    def __init__(self, code: int, desc: str, retry_after: float | None = None):
        super().__init__(f"{code} {desc}")
        self.code, self.desc, self.retry_after = code, desc, retry_after


class TG:
    def __init__(self, token: str, base: str):
        self.base = base.rstrip("/")
        self.url = f"{self.base}/bot{token}/"
        self.file_url = f"{self.base}/file/bot{token}/"
        lim = httpx.Limits(max_keepalive_connections=4, keepalive_expiry=120)
        self.http = httpx.Client(timeout=httpx.Timeout(30, connect=10), limits=lim)
        self.poll_http = httpx.Client(timeout=httpx.Timeout(75, connect=10), limits=lim)

    def call(self, method: str, poll: bool = False, files=None, **params):
        cli = self.poll_http if poll else self.http
        if files:
            r = cli.post(
                self.url + method,
                data={
                    k: (json.dumps(v) if isinstance(v, (dict, list, bool)) else str(v))
                    for k, v in params.items()
                },
                files=files,
                timeout=httpx.Timeout(300, connect=10),
            )
        else:
            r = cli.post(self.url + method, json=params)
        try:
            j = r.json()
        except ValueError:
            raise TGError(r.status_code, r.text[:200]) from None
        if not j.get("ok"):
            raise TGError(
                j.get("error_code", r.status_code),
                j.get("description", ""),
                (j.get("parameters") or {}).get("retry_after"),
            )
        return j["result"]

    def download(self, file_id: str) -> bytes:
        fp = self.call("getFile", file_id=file_id)["file_path"]
        with self.http.stream("GET", self.file_url + fp, timeout=120) as response:
            if not response.is_success:
                raise TGError(response.status_code, "File download failed")
            data = bytearray()
            for part in response.iter_bytes():
                if len(data) + len(part) > 20 * 1024 * 1024:
                    raise ValueError("File exceeds 20 MiB")
                data.extend(part)
            return bytes(data)


# ============================================================================================ rate limits
class Bucket:
    """Token bucket: `cap` back-to-back calls, then `rate` per second."""

    def __init__(self, cap: float, rate: float):
        self.cap, self.rate, self.tokens, self.t = cap, rate, cap, time.monotonic()

    def _fill(self, now):
        self.tokens = min(self.cap, self.tokens + (now - self.t) * self.rate)
        self.t = now

    def wait(self, now) -> float:
        self._fill(now)
        return 0.0 if self.tokens >= 1 else (1 - self.tokens) / self.rate

    def take(self, now):
        self._fill(now)
        self.tokens -= 1


class Windows:
    """Hard sliding-window caps, e.g. [(5, 18), (30, 36)] = at most 18 calls in any 5 s and 36 in any 30 s."""

    def __init__(self, spec):
        self.spec, self.ts = spec, collections.deque()

    def wait(self, now) -> float:
        w = 0.0
        for span, cap in self.spec:
            recent = [t for t in self.ts if t > now - span]
            if len(recent) >= cap:
                w = max(w, recent[-cap] + span - now + 0.01)
        return w

    def add(self, now):
        self.ts.append(now)
        horizon = max(s for s, _ in self.spec)
        while self.ts and self.ts[0] < now - horizon:
            self.ts.popleft()


class MsgRef:
    """A chat message that may not exist yet: the sender fills in the id when the send goes out."""

    __slots__ = ("id", "dead", "scope", "finalized")

    def __init__(self, mid: int | None = None, *, scope=None):
        self.id, self.dead, self.scope = mid, False, scope
        self.finalized = False

    @property
    def expired(self):
        return self.scope is not None and self.scope.is_set()


class Outbox(threading.Thread):
    DRAFT_KEEPALIVE = 20.0  # drafts vanish after ~30 s without an update
    DRAFT_MIN_GAP = 0.3

    def __init__(self, bot):
        super().__init__(daemon=True, name="outbox")
        self.bot, self.tg = bot, bot.tg
        self.cv = threading.Condition()
        self.fast: collections.deque = collections.deque()  # callback answers, reactions, setup calls
        self.q: collections.deque = collections.deque()  # sends / edits / deletes / documents, in order
        self.msg_bucket, self.msg_block = Bucket(4, 0.9), 0.0
        self.draft = None  # {"view", "dirty", "last", "id"}
        self.draft_bucket, self.draft_win, self.draft_block = (
            Bucket(6, 1.0),
            Windows([(5, 18), (30, 36)]),
            0.0,
        )
        self.drafts_ok = True
        self.ids = itertools.count(int(time.time()) % 1_000_000 * 1000 + 1)
        self.stats = collections.Counter()

    # ---- producers (any thread) ---------------------------------------------------------------
    def discard(self, scope):
        """Drop unsent data locally. An in-flight operation may finish but cannot retry."""
        with self.cv:
            scope.set()
            self.q = collections.deque(op for op in self.q if not op["ref"].expired)
            self.cv.notify()

    def _requeue(self, *ops):
        # Called under cv, including after network I/O where a chat may have been deleted.
        self.q.extendleft(op for op in reversed(ops) if not op["ref"].expired)
        self.cv.notify()

    def _put(self, op):
        with self.cv:
            if op["ref"].expired:
                return
            self.q.append(op)
            self.cv.notify()

    def send(self, html: str, markup=None, ref: MsgRef | None = None, reply_to: int | None = None) -> MsgRef:
        ref = ref or MsgRef()
        self._put(
            {"op": "send", "ref": ref, "text": html, "markup": markup, "reply_to": reply_to, "tries": 0}
        )
        return ref

    def edit(self, ref: MsgRef, html: str, markup=None):
        with self.cv:
            if ref.expired or ref.finalized:
                return
            for op in reversed(self.q):  # merge into a pending send/edit of the same message
                if op["ref"] is ref and op["op"] in ("send", "edit"):
                    op["text"], op["markup"] = html, markup
                    return
            self.q.append({"op": "edit", "ref": ref, "text": html, "markup": markup, "tries": 0})
            self.cv.notify()

    def answer(self, live, pages, markup, reply_to):
        """Commit the full answer in one queue operation. Never interleave another turn."""
        total = len(pages)
        ops = []
        for number, body in enumerate(pages, 1):
            header = f"<b>Part {number}/{total}</b>\n\n" if total > 1 else ""
            ops.append(
                dict(
                    op="edit" if number == 1 else "send",
                    ref=live if number == 1 else MsgRef(scope=live.scope),
                    text=header + body,
                    markup=markup if number == total else None,
                    reply_to=reply_to,
                    tries=0,
                    part=f"{number}/{total}",
                )
            )
        with self.cv:
            if live.expired or live.finalized:
                return
            live.finalized = True
            # If progress has not left the queue, send the first page directly.
            for op in list(self.q):
                if op["ref"] is live and op["op"] in ("send", "edit"):
                    if op["op"] == "send":
                        ops[0]["op"] = "send"
                    self.q.remove(op)
            self.q.extend(ops)
            self.cv.notify()
        log("Answer queued", total, "parts", sum(R.vis_len(page) for page in pages), "units")

    def delete(self, ref: MsgRef):
        self._put({"op": "delete", "ref": ref, "tries": 0})

    def document(self, name: str, data: bytes, caption: str = "", *, scope=None):
        self.media("sendDocument", "document", name, data, caption, scope=scope)

    def media(
        self,
        method: str,
        field: str,
        name: str,
        data: bytes,
        caption: str = "",
        markup=None,
        extra: dict | None = None,
        *,
        scope=None,
    ) -> MsgRef:
        """sendPhoto / sendVideo / sendDocument with an HTML caption (max 1024 characters)."""
        ref = MsgRef(scope=scope)
        self._put(
            {
                "op": "media",
                "ref": ref,
                "method": method,
                "field": field,
                "name": name,
                "data": data,
                "caption": caption,
                "markup": markup,
                "extra": extra or {},
                "tries": 0,
            }
        )
        return ref

    def quick(self, method: str, **params):
        with self.cv:
            self.fast.append((method, params))
            self.cv.notify()

    def draft_start(self, view) -> int:
        with self.cv:
            did = next(self.ids)
            self.draft = {"view": view, "dirty": True, "last": 0.0, "id": did}
            self.cv.notify()
            return did

    def draft_poke(self, view):
        with self.cv:
            d = self.draft
            if d and d["view"] is view and not d["dirty"]:
                d["dirty"] = True
                self.cv.notify()

    def draft_stop(self, view):
        with self.cv:
            if self.draft and self.draft["view"] is view:
                self.draft = None

    def draft_id(self, view) -> int | None:
        with self.cv:
            return self.draft["id"] if self.draft and self.draft["view"] is view else None

    def new_draft_id(self, view):
        with self.cv:
            if self.draft and self.draft["view"] is view:
                self.draft["id"] = next(self.ids)

    def idle(self) -> bool:
        with self.cv:
            return not self.q and not self.fast and not (self.draft and self.draft["dirty"])

    # ---- the sender thread ------------------------------------------------------------------
    def run(self):
        while True:
            kind, item = self._next()
            try:
                if kind == "fast":
                    self._fast(*item)
                elif kind == "msg":
                    self._msg(item)
                elif kind == "typing":
                    self._fast("sendChatAction", {"chat_id": self.bot.chat, "action": "typing"})
                else:
                    self._draft(item)
            except httpx.HTTPError as e:
                log("telegram network error:", type(e).__name__)
                if kind == "msg" and item["tries"] < 6:
                    item["tries"] += 1
                    with self.cv:
                        self._requeue(item)
                time.sleep(min(8, 0.5 * 2 ** (item["tries"] if kind == "msg" else 1)))
            except Exception as exc:
                log("outbox error:", type(exc).__name__)
            finally:
                del item

    def _next(self):
        with self.cv:
            while True:
                now = time.monotonic()
                if self.fast:
                    return "fast", self.fast.popleft()
                waits = []
                if self.q:
                    w = max(self.msg_block - now, self.msg_bucket.wait(now))
                    if w <= 0:
                        self.msg_bucket.take(now)
                        return "msg", self.q.popleft()
                    waits.append(w)
                elif self.draft and not self.drafts_ok:  # no live drafts: show "typing…" (lasts ~5 s) instead
                    d = self.draft
                    w = max(self.msg_block - now, d["last"] + 4.5 - now)
                    if w <= 0:
                        d["last"] = now
                        return "typing", d
                    waits.append(w)
                elif (
                    self.draft and self.drafts_ok
                ):  # drafts only when no message is waiting: order stays right
                    d = self.draft
                    due = d["dirty"] or now - d["last"] > self.DRAFT_KEEPALIVE
                    w = max(
                        self.draft_block - now,
                        self.draft_bucket.wait(now),
                        self.draft_win.wait(now),
                        d["last"] + self.DRAFT_MIN_GAP - now,
                    )
                    if due and w <= 0:
                        d["dirty"] = False
                        return "draft", d
                    waits.append(w if due else d["last"] + self.DRAFT_KEEPALIVE - now)
                self.cv.wait(timeout=max(0.02, min(waits)) if waits else None)

    def _fast(self, method, params):
        try:
            self.tg.call(method, **params)
        except TGError as e:
            if e.retry_after:
                time.sleep(min(e.retry_after, 10))
            log(f"{method} failed:", e)

    def _msg(self, op):
        chat = self.bot.chat
        ref: MsgRef = op["ref"]
        if ref.expired:
            return
        p: dict = {"chat_id": chat}
        if op.get("part") and op["op"] == "edit" and (ref.id is None or ref.dead):
            op["op"] = "send"
        try:
            if op["op"] == "send":
                p.update(
                    text=op["text"] or "·", parse_mode="HTML", link_preview_options={"is_disabled": True}
                )
                if op["markup"]:
                    p["reply_markup"] = op["markup"]
                if op.get("reply_to"):
                    p["reply_parameters"] = {
                        "message_id": op["reply_to"],
                        "allow_sending_without_reply": True,
                    }
                if op.get("plain"):
                    p.pop("parse_mode")
                ref.id = self.tg.call("sendMessage", **p)["message_id"]
            elif op["op"] == "edit":
                if ref.id is None:
                    return
                p.update(
                    message_id=ref.id,
                    text=op["text"] or "·",
                    parse_mode="HTML",
                    link_preview_options={"is_disabled": True},
                )
                if op["markup"]:
                    p["reply_markup"] = op["markup"]
                if op.get("plain"):
                    p.pop("parse_mode")
                self.tg.call("editMessageText", **p)
            elif op["op"] == "delete":
                if ref.id is not None:
                    self.tg.call("deleteMessage", chat_id=chat, message_id=ref.id)
            elif op["op"] == "media":
                p = {"chat_id": chat, **op["extra"]}
                if op["markup"]:
                    p["reply_markup"] = op["markup"]
                cap = op["caption"]
                if cap and R.vis_len(cap) > 1000:
                    cap = esc(R.strip_tags(cap)[:990]) + "…"
                if cap:
                    p.update(caption=cap, parse_mode="HTML")
                upload = (op["name"], op["data"])
                if op["method"] == "sendVoice":
                    upload = (*upload, "audio/ogg")
                files = {op["field"]: upload}
                try:
                    r = self.tg.call(op["method"], files=files, **p)
                except TGError as e:
                    if (
                        e.code != 400
                        or not cap
                        or not ("parse" in e.desc.lower() or "entit" in e.desc.lower())
                    ):
                        raise
                    if ref.expired:
                        return
                    p.pop("parse_mode")
                    p["caption"] = R.strip_tags(cap)[:1000]
                    r = self.tg.call(op["method"], files=files, **p)
                ref.id = r["message_id"]
            self.stats[op["op"]] += 1
            if op.get("part"):
                log("Answer delivered", op["part"], op["op"], "plain" if op.get("plain") else "html")
        except TGError as e:
            d = e.desc.lower()
            if e.code == 429:
                self.stats["429_msg"] += 1
                log("flood control on messages, retry after", e.retry_after)
                with self.cv:
                    self.msg_block = time.monotonic() + (e.retry_after or 3) + 0.5
                    self._requeue(op)
            elif (
                op["op"] in ("send", "edit")
                and e.code in (400, 413)
                and not op.get("plain")
                and (
                    e.code == 413
                    or any(
                        word in d
                        for word in ("parse", "too long", "entit", "too many tags", "message text is empty")
                    )
                )
            ):
                self._plain_retry(op)
            elif (
                op.get("part")
                and op["op"] == "edit"
                and ("not found" in d or "can't be edited" in d or "cannot be edited" in d)
            ):
                log("Preview unavailable, sending answer", op["part"])
                with self.cv:
                    self._requeue(dict(op, op="send", ref=MsgRef(scope=ref.scope)))
            elif 500 <= e.code < 600 and op["tries"] < 5:
                op["tries"] += 1
                with self.cv:
                    self.msg_block = max(self.msg_block, time.monotonic() + min(2 ** op["tries"], 15))
                    self._requeue(op)
            elif "not modified" in d:
                pass
            elif "not found" in d or "can't be edited" in d or "message can't be deleted" in d:
                ref.dead = True
            else:
                log(f"{op['op']} failed:", e.code)

    def _plain_retry(self, op):
        """Queue every fallback piece ahead of later messages, through normal throttling."""
        chunks = R.text_pages(R.strip_tags(op["text"]) or "·", 3900)
        self.stats["plain_fallback"] += 1
        log("Telegram formatting fallback", op.get("part", ""), len(chunks), "pieces")
        ops = []
        for i, chunk in enumerate(chunks):
            item = dict(op, text=chunk, plain=True, markup=op["markup"] if i == len(chunks) - 1 else None)
            if i:
                item.update(op="send", ref=MsgRef(scope=op["ref"].scope))
            ops.append(item)
        with self.cv:
            self._requeue(*ops)

    def _draft(self, d):
        view = d["view"]
        try:
            out = view.produce()
        except Exception:  # noqa: BLE001
            log("draft render error:", traceback.format_exc())
            return
        with self.cv:
            if self.draft is not d or out is None or self.q:  # stale view, nothing to show, or pages to send
                if self.draft is d and self.q:
                    d["dirty"] = True
                return
            now = time.monotonic()
            self.draft_bucket.take(now)
            self.draft_win.add(now)
            d["last"] = now
            did = d["id"]
        p = {"chat_id": self.bot.chat, "draft_id": did, "text": out, "parse_mode": "HTML", "can_stop": True}
        try:
            self.tg.call("sendMessageDraft", **p)
            self.stats["draft"] += 1
        except TGError as e:
            d2 = e.desc.lower()
            if e.code == 429:
                self.stats["429_draft"] += 1
                log("flood control on drafts, retry after", e.retry_after)
                with self.cv:
                    self.draft_block = time.monotonic() + (e.retry_after or 3) + 0.5
                    d["dirty"] = True
            elif e.code == 400 and ("parse" in d2 or "entit" in d2 or "too long" in d2):
                p.pop("parse_mode")
                p["text"] = R.strip_tags(out)[:3500]
                self.tg.call("sendMessageDraft", **p)
            elif e.code in (400, 403, 404) and ("draft" in d2 or "method" in d2):
                log("live drafts unavailable, falling back to final messages only:", e)
                with self.cv:
                    self.drafts_ok = False
                    d["last"] = 0.0  # show "typing…" right away
                    self.cv.notify()
            else:
                log("draft failed:", e)


def kb(*rows) -> dict:
    """Inline keyboard from rows of (label, callback_data)."""
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows if row]}


def poll_forever(bot):
    offset = int(bot.state.get("offset", 0))
    while True:
        try:
            ups = bot.tg.call(
                "getUpdates",
                poll=True,
                offset=offset,
                timeout=50,
                allowed_updates=["message", "callback_query", "stopped_message_generation"],
            )
        except (TGError, httpx.HTTPError) as e:
            log("getUpdates failed:", type(e).__name__)
            time.sleep(3 if not isinstance(e, TGError) or e.code != 409 else 10)
            continue
        for u in ups:
            offset = u["update_id"] + 1
            try:
                bot.handle(u)
            except Exception as e:  # noqa: BLE001
                log("update error:", type(e).__name__)
        if ups:
            bot.state["offset"] = offset
            bot.save_state()
            del u, ups  # Do not retain a batch of voice IDs and prompts during long polling.
