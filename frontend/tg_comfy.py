"""ComfyUI mode of the Telegram bot: a prompt card per request (prompt, seed, size, steps, duration...), a checklist
that helps make the prompt complete, live progress while it renders, and the images/videos delivered to the chat.

Families: FLUX.3 Image Klein (text-to-image, reference edits) and MiniMax H3 (text-to-video with audio).
"""

from __future__ import annotations

import collections
import html
import itertools
import re
import secrets
import time

import comfy_client as C

esc = html.escape

FLUX_SIZES = [
    ("1:1", 1024, 1024),
    ("4:3", 1152, 864),
    ("3:4", 864, 1152),
    ("3:2", 1216, 816),
    ("2:3", 816, 1216),
    ("16:9", 1344, 768),
    ("9:16", 768, 1344),
    ("1:1 ·S", 768, 768),
    ("1:1 ·L", 1408, 1408),
]
H3_SIZES = [
    ("3:2 draft", 384, 256),
    ("5:3", 640, 384),
    ("16:9", 832, 480),
    ("16:9 HD", 1024, 576),
    ("16:9 720p", 1280, 704),
    ("2:3 draft", 256, 384),
    ("9:16", 480, 832),
    ("1:1", 512, 512),
]
H3_SECONDS = [1, 2, 3, 5, 8, 10]
STEP_RANGE = {"flux3": (1, 50), "h3": (1, 60)}
DEFAULTS = {
    "flux3": {"size": [1024, 1024], "steps": 16, "upsample": False, "batch": 1},
    "h3": {"size": [384, 256], "steps": 20, "seconds": 2, "turbo": False, "lora": False, "strength": 1.0},
}
STAGE = {
    "UNETLoader": "Loading the model",
    "CLIPLoader": "Loading the text encoder",
    "VAELoader": "Loading the VAE",
    "LoraLoaderModelOnly": "Applying the LoRA",
    "TextGenerateV2": "Upsampling the prompt",
    "CLIPTextEncode": "Encoding the prompt",
    "MiniMaxH3ReferenceToVideo": "Encoding the prompt",
    "ReferenceMultiLatent": "Encoding references",
    "LoadImage": "Loading references",
    "KSampler": "Sampling",
    "SamplerCustomAdvanced": "Sampling",
    "VAEDecode": "Decoding frames",
    "VAEDecodeAudio": "Decoding audio",
    "CreateVideo": "Encoding the video",
    "SaveVideo": "Saving",
    "SaveImage": "Saving",
}
# first-run guesses (seconds), refined from real runs: per sampling step per megapixel (per frame for video)
RATE0 = {"flux3": 0.06, "h3": 0.0042}
LOAD0 = {"flux3": 13.0, "h3": 25.0}

TEMPLATE = {
    "flux3": (
        "A [medium: photograph / illustration / 3D render] of [subject and what it is doing], "
        "[framing: close-up / wide / overhead, where it sits in the frame]. [Light: source, direction, "
        'time of day]. [Background / setting]. [Materials, colours, mood]. Any text in quotes: "OPEN".'
    ),
    "h3": (
        "integrated_multimodal_description: [Shot 1] [Live-action / animated] [shot size] of [subject] "
        "[doing what, in order]. The camera [holds / pans left / tracks / pushes in] as [what changes].\n\n"
        "overall_soundscape: [ambient sound, effects, footsteps, rain…]\n\n"
        "non_diegetic_music: [music style, or N/A]"
    ),
}


def fmt_s(t: float) -> str:
    t = int(t) + 1
    return f"{t}s" if t < 90 else f"{t // 60}m {t % 60:02d}s"


def _has(text: str, words) -> bool:
    t = text.lower()
    return any(re.search(rf"\b{re.escape(w)}(s|es|ed|ing)?\b", t) for w in words)


def checklist(spec: dict) -> list[tuple[bool, str, str]]:
    """(ok, aspect, hint) for each part a complete prompt for this model covers."""
    p = spec["prompt"]
    words = len(p.split())
    out = []
    if spec["family"] == "flux3":
        out.append(
            (
                _has(
                    p,
                    [
                        "photo",
                        "photograph",
                        "illustration",
                        "painting",
                        "render",
                        "3d",
                        "drawing",
                        "sketch",
                        "poster",
                        "watercolor",
                        "watercolour",
                        "oil",
                        "digital art",
                        "film still",
                        "portrait",
                        "screenshot",
                        "logo",
                        "icon",
                        "cartoon",
                        "anime",
                        "macro",
                    ],
                ),
                "medium",
                "lead with the medium: photograph, illustration, 3D render…",
            )
        )
        out.append((words >= 6, "subject", "say what the subject is and what it is doing"))
        out.append(
            (
                _has(
                    p,
                    [
                        "close-up",
                        "closeup",
                        "wide",
                        "medium shot",
                        "overhead",
                        "top-down",
                        "aerial",
                        "centered",
                        "centred",
                        "left",
                        "right",
                        "foreground",
                        "background",
                        "frame",
                        "angle",
                        "shot",
                        "view",
                        "portrait",
                        "landscape",
                        "full body",
                        "low angle",
                    ],
                ),
                "framing",
                "give framing and placement: close-up / wide, left of centre…",
            )
        )
        out.append(
            (
                _has(
                    p,
                    [
                        "light",
                        "lit",
                        "sun",
                        "sunlight",
                        "sunset",
                        "sunrise",
                        "daylight",
                        "moonlight",
                        "shadow",
                        "glow",
                        "golden hour",
                        "dusk",
                        "dawn",
                        "night",
                        "neon",
                        "lamp",
                        "candle",
                        "overcast",
                        "studio",
                        "backlit",
                        "rim",
                        "lighting",
                        "illuminat",
                        "lantern",
                    ],
                )
                or "illuminat" in p.lower(),
                "lighting",
                "describe the light: source, direction, time of day",
            )
        )
        out.append(
            (
                _has(
                    p,
                    [
                        "background",
                        "behind",
                        "wall",
                        "street",
                        "room",
                        "sky",
                        "forest",
                        "beach",
                        "table",
                        "desk",
                        "city",
                        "field",
                        "interior",
                        "outdoor",
                        "indoors",
                        "setting",
                        " in a ",
                        " on a ",
                        " at a ",
                    ],
                )
                or " in a " in p.lower()
                or " on a " in p.lower(),
                "setting",
                "say where it is: background, setting, surface",
            )
        )
        if _has(p, ["text", "sign", "label", "says", "reads", "title", "logo", "caption", "words"]):
            out.append(('"' in p or "“" in p, "text", "put the exact words to render in quotes"))
        if spec.get("refs"):
            out.append(
                (
                    "<ref_image" in p or _has(p, ["preserve", "keep", "change", "replace", "make"]),
                    "edit",
                    "say what to keep and what to change; refer to <ref_image_0>",
                )
            )
    else:
        out.append(
            (
                "integrated_multimodal_description" in p and "overall_soundscape" in p,
                "sections",
                "use the three sections (tap 🪄 Structure)",
            )
        )
        out.append(("[Shot" in p, "shot", "start the description with [Shot 1]"))
        out.append((words >= 15, "action", "describe the visible action in order"))
        out.append(
            (
                _has(
                    p,
                    [
                        "camera",
                        "pans",
                        "pan ",
                        "tracks",
                        "tracking",
                        "push",
                        "pull",
                        "dolly",
                        "zoom",
                        "static",
                        "holds",
                        "handheld",
                        "orbit",
                        "tilt",
                        "crane",
                        "follows",
                    ],
                ),
                "camera",
                "say how the camera moves: holds / pans / tracks / pushes in",
            )
        )
        snd = re.search(r"overall_soundscape:\s*(.+)", p)
        snd = snd.group(1).strip() if snd else ""
        out.append(
            (
                bool(snd) and "[" not in snd and snd != GENERIC_SOUND,
                "sound",
                "replace the placeholder soundscape with the sounds to hear (ambience, effects)"
                if snd == GENERIC_SOUND
                else "describe the sound in overall_soundscape (ambience, effects)",
            )
        )
        out.append(("non_diegetic_music" in p, "music", "add non_diegetic_music (style, or N/A)"))
        if _has(p, ["says", "speaks", "said", "dialogue", "talks", "whispers", "shouts", "sings"]):
            out.append(("<d>" in p, "speech", "write speech as S1 <d>[English] Exact words.</d>"))
        actions = len(re.findall(r"\b(then|as|while|before|after)\b", p.lower()))
        if actions >= 4 and spec["seconds"] <= 2:
            out.append(
                (False, "length", f"that is a lot of action for {spec['seconds']} s; raise the duration")
            )
    return out


GENERIC_SOUND = "Natural ambient sound that matches the scene."


def structure_h3(text: str) -> str:
    """Wrap a free-form idea in H3's three-section format (keeps anything already structured)."""
    if "integrated_multimodal_description" in text:
        return text
    body = text.strip()
    if not body.startswith("[Shot"):
        body = "[Shot 1] " + body
    return (
        f"integrated_multimodal_description: {body}\n\n"
        f"overall_soundscape: {GENERIC_SOUND}\n\n"
        "non_diegetic_music: N/A"
    )


class ProgressView:
    """Live draft while ComfyUI renders: stage, step bar, elapsed, ETA. The draft's ■ stops the job."""

    def __init__(self, bot, spec: dict, eta: float):
        self.bot, self.spec, self.eta = bot, spec, eta
        self.t0 = time.time()
        self.stage, self.value, self.max = "Queued", 0, 0
        self.s0 = None  # when sampling started: the step rate gives a better ETA
        self.closed = False
        bot.out.draft_start(self)

    def update(self):
        self.bot.out.draft_poke(self)

    def close(self):
        self.closed = True
        self.bot.out.draft_stop(self)

    def produce(self):
        if self.closed:
            return None
        f = C.FAMILIES[self.spec["family"]]
        el = time.time() - self.t0
        line = f"{f['icon']} <b>{esc(f['name'])}</b> · {esc(self.stage)}"
        if self.max:
            frac = self.value / self.max
            k = round(frac * 12)
            line += f"\n<code>{'▰' * k}{'▱' * (12 - k)}</code> {self.value}/{self.max} · {100 * frac:.0f}%"
        left = max(0, self.eta - el)
        if self.s0 and self.max and self.value >= 2 and self.stage == "Sampling":
            left = (self.max - self.value) * (time.time() - self.s0) / (self.value - 1) + 1.5
        line += (
            f"\n<i>{fmt_s(el)}"
            + (f" · about {fmt_s(left)} left" if left > 1 and self.stage != "Saving" else "")
            + "</i>"
        )
        return line


class Studio:
    def __init__(self, bot):
        self.bot = bot
        self.active = False
        self.base = ""
        self.family = "flux3"
        self.client: C.Comfy | None = None
        self.cards: collections.OrderedDict = collections.OrderedDict()  # id -> spec
        self.results: collections.OrderedDict = collections.OrderedDict()  # id -> {spec, files}
        self.ids = itertools.count(secrets.randbits(40))
        self.awaiting: tuple[str, str] | None = None  # (card id, "prompt" | "seed")
        st = bot.state.get("comfy", {})
        self.defaults = {k: {**v, **st.get("defaults", {}).get(k, {})} for k, v in DEFAULTS.items()}
        self.rate = {**RATE0, **st.get("rate", {})}
        self.warm: dict[str, float] = {}
        self.last_spec: dict | None = None

    # ---- activation ----------------------------------------------------------------------------
    def activate(self, base: str, family: str):
        if self.base != base.rstrip("/") or self.family != family:
            self.cards.clear()
            self.results.clear()
            self.last_spec = None
            if self.client:
                self.client.http.close()
            self.client = C.Comfy(base)
        self.awaiting = None
        self.active, self.base, self.family = True, base.rstrip("/"), family

    def deactivate(self):
        self.active = False

    def save(self):
        self.bot.state["comfy"] = {"defaults": self.defaults, "rate": self.rate}
        self.bot.save_state()

    def label(self, family: str | None = None) -> str:
        f = C.FAMILIES[family or self.family]
        return f"{f['icon']} {f['name']}"

    # ---- cards -------------------------------------------------------------------------------
    def new_card(self, prompt: str, family: str | None = None, base: dict | None = None) -> dict:
        fam = family or self.family
        spec = {
            "family": fam,
            "prompt": prompt.strip(),
            "seed": C.new_seed(),
            "lock": False,
            "refs": [],
            **{k: (list(v) if isinstance(v, list) else v) for k, v in self.defaults[fam].items()},
        }
        spec["checkpoint"] = self.bot.cfg.get(fam + "_model") or C.FAMILIES[fam]["file"]
        if fam == "h3":
            spec["lora_file"] = self.bot.cfg.get("h3_lora", "")
            if not spec["lora_file"]:
                spec["lora"] = False
        if base:
            spec.update(
                {
                    k: (list(v) if isinstance(v, list) else v)
                    for k, v in base.items()
                    if k not in ("id", "ref")
                }
            )
        cid = str(next(self.ids))
        spec["id"], spec["page"] = cid, "main"
        self.cards[cid] = spec
        while len(self.cards) > 40:
            self.cards.popitem(last=False)
        spec["ref"] = self.bot.out.send(*self.card_view(spec))
        return spec

    def refresh(self, spec: dict):
        self.bot.out.edit(spec["ref"], *self.card_view(spec))

    def estimate(self, spec: dict, cold: bool = True) -> float:
        w, h = spec["size"] if spec["size"] != "ref" else (1024, 1024)
        mp = w * h / 1e6
        if spec["family"] == "flux3":
            work = (
                spec["steps"] * mp * spec.get("batch", 1)
                + (3 if spec.get("upsample") else 0) / self.rate["flux3"]
            )
        else:
            work = spec["steps"] * mp * C.h3_frames(spec["seconds"])
        t = work * self.rate[spec["family"]] + 1.0
        if cold and time.time() - self.warm.get(spec["family"], 0) > 600:
            t += LOAD0[spec["family"]]
        return t

    def card_view(self, spec: dict) -> tuple[str, dict]:
        fam, page = spec["family"], spec.get("page", "main")
        kb = self.bot.kb_fn
        cid = spec["id"]
        p = spec["prompt"]
        size = "match reference" if spec["size"] == "ref" else f"{spec['size'][0]}×{spec['size'][1]}"
        lines = [
            f"{self.label(fam)} · <b>prompt card</b>",
            f"<blockquote expandable>{esc(p) if p else '<i>(no prompt yet: send one)</i>'}</blockquote>",
        ]
        seed = f"🎲 {spec['seed']}" + (" 🔒" if spec["lock"] else " (new each run)")
        if fam == "flux3":
            lines.append(f"📐 {size} · 🔢 {spec['steps']} steps · {seed}")
            lines.append(
                f"🪄 upsampler {'on' if spec['upsample'] else 'off'} · 🖼 {len(spec['refs'])} reference"
                f"{'s' * (len(spec['refs']) != 1)} · ×{spec['batch']} image{'s' * (spec['batch'] != 1)}"
            )
        else:
            frames = C.h3_frames(spec["seconds"])
            lines.append(
                f"📐 {size} · ⏱ {spec['seconds']} s ({frames} frames @ {C.H3_FPS} fps) · "
                f"🔢 {spec['steps']} steps"
            )
            if spec.get("lora_file"):
                lines.append("LoRA · " + (f"on ({spec['strength']:.1f})" if spec["lora"] else "off"))
            lines.append(f"{seed} · ⚡ turbo {'on' if spec['turbo'] else 'off'} · 🔊 audio on")
        checks = checklist(spec) if p else []
        if checks:
            good = [a for ok, a, _ in checks if ok]
            bad = [(a, h) for ok, a, h in checks if not ok]
            lines.append("")
            if good:
                lines.append("✅ " + " · ".join(good))
            for a, h in bad[:5]:
                lines.append(f"⚠ <b>{a}</b>: {esc(h)}")
            if not bad:
                lines.append("<i>The prompt covers everything this model responds to.</i>")
            elif len(bad) >= 3:
                lines.append(
                    "💡 <i>"
                    + (
                        "Short idea? Turn on 🪄 Upsample to let the local model expand it, or tap "
                        "📝 Template."
                        if fam == "flux3" and not spec["upsample"]
                        else "Tap 🪄 Structure for the three sections, or 📝 Template for an example."
                        if fam == "h3"
                        else "The upsampler will fill in the gaps."
                    )
                    + "</i>"
                )
        hot, cold = self.estimate(spec, False), self.estimate(spec)
        lines.append(
            f"⏱ about {fmt_s(hot)}"
            + (f" · first run also loads the model (~{fmt_s(cold - hot)})" if cold - hot > 1 else "")
        )
        if self.awaiting and self.awaiting[0] == cid:
            lines.append(
                {
                    "prompt": "✏️ <b>Send the new prompt as a message.</b>",
                    "seed": "🎲 <b>Send a seed number as a message.</b>",
                }[self.awaiting[1]]
            )
        back = [("« Back", f"c:{cid}:pg:main")]
        if page == "size":
            opts = FLUX_SIZES if fam == "flux3" else H3_SIZES
            rows = [
                [
                    ((("✓ " if spec["size"] == [w, h] else "") + f"{lab} {w}×{h}"), f"c:{cid}:size:{w}x{h}")
                    for lab, w, h in opts[i : i + 2]
                ]
                for i in range(0, len(opts), 2)
            ]
            if fam == "flux3" and spec["refs"]:
                rows.append(
                    [
                        (
                            ("✓ " if spec["size"] == "ref" else "") + "Match the first reference",
                            f"c:{cid}:size:ref",
                        )
                    ]
                )
            return "\n".join(lines), kb(*rows, back)
        if page == "steps":
            lo, hi = STEP_RANGE[fam]
            presets = [4, 8, 16, 24, 32] if fam == "flux3" else [4, 8, 12, 20, 30, 40]
            return "\n".join(lines) + "\n<i>More steps: finer detail, slower. " + (
                "FLUX Klein is tuned for ~16." if fam == "flux3" else "H3: 20 standard, 4 with turbo."
            ) + "</i>", kb(
                [
                    ("−4", f"c:{cid}:steps:-4"),
                    ("−1", f"c:{cid}:steps:-1"),
                    (f"{spec['steps']}", f"c:{cid}:pg:steps"),
                    ("+1", f"c:{cid}:steps:+1"),
                    ("+4", f"c:{cid}:steps:+4"),
                ],
                [(("✓ " if spec["steps"] == n else "") + str(n), f"c:{cid}:steps:={n}") for n in presets],
                back,
            )
        if page == "dur":
            return "\n".join(lines), kb(
                [
                    (("✓ " if spec["seconds"] == s else "") + f"{s} s", f"c:{cid}:sec:{s}")
                    for s in H3_SECONDS[:3]
                ],
                [
                    (("✓ " if spec["seconds"] == s else "") + f"{s} s", f"c:{cid}:sec:{s}")
                    for s in H3_SECONDS[3:]
                ],
                back,
            )
        if page == "seed":
            return "\n".join(lines), kb(
                [
                    ("🎲 New seed", f"c:{cid}:seed:new"),
                    ("🔓 Unlock" if spec["lock"] else "🔒 Lock", f"c:{cid}:seed:lock"),
                ],
                [("⌨ Type a seed", f"c:{cid}:seed:type")]
                + ([("↩ Last used", f"c:{cid}:seed:last")] if self.last_spec else []),
                back,
            )
        if page == "refs":
            refs = spec["refs"]
            body = (
                "\n".join(lines) + "\n\n🖼 <b>References</b>: send photos to add them (first one = <code>"
                "&lt;ref_image_0&gt;</code>). " + (f"{len(refs)} attached." if refs else "None yet.")
            )
            return body, kb([("🗑 Clear references", f"c:{cid}:refs:clear")] if refs else [], back)
        rows = [
            [
                ("📐 Size", f"c:{cid}:pg:size"),
                ("🔢 Steps", f"c:{cid}:pg:steps"),
                ("🎲 Seed", f"c:{cid}:pg:seed"),
            ]
        ]
        if fam == "flux3":
            rows.append(
                [
                    (f"🪄 Upsample: {'on' if spec['upsample'] else 'off'}", f"c:{cid}:up"),
                    (f"🖼 Refs ({len(spec['refs'])})", f"c:{cid}:pg:refs"),
                    (f"×{spec['batch']}", f"c:{cid}:batch"),
                ]
            )
        else:
            if spec.get("lora_file"):
                rows.append([(f"LoRA: {'on' if spec['lora'] else 'off'}", f"c:{cid}:lora")])
                rows.append(
                    [
                        ("−0.1", f"c:{cid}:strength:down"),
                        (f"Strength {spec['strength']:.1f} ↺", f"c:{cid}:strength:reset"),
                        ("+0.1", f"c:{cid}:strength:up"),
                    ]
                )
            rows.append(
                [
                    (f"⏱ {spec['seconds']} s", f"c:{cid}:pg:dur"),
                    (f"⚡ Turbo: {'on' if spec['turbo'] else 'off'}", f"c:{cid}:turbo"),
                    ("🪄 Structure", f"c:{cid}:struct"),
                ]
            )
        rows.append([("✏️ Edit prompt", f"c:{cid}:edit"), ("📝 Template", f"c:{cid}:tpl")])
        rows.append([("▶ Generate", f"c:{cid}:go"), ("✖ Close", f"c:{cid}:close")])
        return "\n".join(lines), kb(*rows)

    # ---- input from the chat ---------------------------------------------------------------------
    def on_text(self, text: str):
        if self.awaiting:
            cid, what = self.awaiting
            spec = self.cards.get(cid)
            self.awaiting = None
            if spec:
                if what == "seed":
                    if re.fullmatch(r"\d{1,20}", text.strip()) and int(text) < 2**64:
                        spec["seed"], spec["lock"] = int(text), True
                    else:
                        self.bot.out.send("⚠ A seed is a whole number (0 to 2⁶⁴−1).")
                else:
                    spec["prompt"] = text.strip()
                spec["page"] = "main"
                self.refresh(spec)
                return
        self.new_card(text)

    def media_error(self, detail):
        if self.bot.cfg.get("group_only"):
            detail = "Media request failed. Check the model and try again."
        self.bot.out.send(detail)

    def on_photo(self, data: bytes, caption: str):
        if self.family != "flux3":
            self.bot.out.send(
                "🎬 MiniMax H3 runs text-to-video here; reference images aren't enabled for it. "
                "Describe the shot in words instead."
            )
            return
        try:
            name = self.client.upload(data, f"ref-{secrets.token_hex(8)}.jpg")
        except Exception as e:  # noqa: BLE001
            self.media_error(f"⚠ Could not upload the reference to ComfyUI: {esc(str(e))}")
            return
        spec = next((s for s in reversed(self.cards.values()) if s["family"] == "flux3"), None)
        if caption or spec is None:
            self.new_card(caption, "flux3", {"refs": [name], "size": "ref"})
        else:
            spec["refs"].append(name)
            if len(spec["refs"]) == 1:
                spec["size"] = "ref"
            self.refresh(spec)

    # ---- buttons ------------------------------------------------------------------------------
    def on_button(self, data: str, answer):
        _, cid, *rest = data.split(":", 3)
        spec = self.cards.get(cid)
        if spec is None and rest[0] not in ("again", "var", "tweak", "file"):
            return answer("This card has expired; send the prompt again")
        act, arg = rest[0], (rest[1] if len(rest) > 1 else "")
        if act in ("again", "var", "tweak", "file"):
            return self.on_result_button(cid, act, answer)
        toast = None
        if act == "pg":
            spec["page"] = arg
        elif act == "size":
            spec["size"] = "ref" if arg == "ref" else [int(x) for x in arg.split("x")]
            spec["page"] = "main"
        elif act == "steps":
            lo, hi = STEP_RANGE[spec["family"]]
            v = int(arg[1:]) if arg.startswith("=") else spec["steps"] + int(arg)
            spec["steps"] = max(lo, min(hi, v))
        elif act == "sec":
            spec["seconds"], spec["page"] = int(arg), "main"
        elif act == "lora" and spec.get("lora_file"):
            spec["lora"] = not spec["lora"]
            toast = f"LoRA on ({spec['strength']:.1f})" if spec["lora"] else "LoRA off"
        elif act == "strength" and spec.get("lora_file"):
            ticks = round(spec["strength"] * 10)
            if arg == "reset":
                ticks = 10
            elif arg in ("up", "down"):
                ticks += 1 if arg == "up" else -1
            else:
                return answer("Unknown strength setting")
            if not 1 <= ticks <= 20:
                return answer("Strength ranges from 0.1 to 2.0. Tap LoRA to turn it off.")
            spec["strength"] = ticks / 10
            toast = f"LoRA strength {ticks / 10:.1f}" + ("" if spec["lora"] else " (LoRA off)")
        elif act == "turbo":
            spec["turbo"] = not spec["turbo"]
            spec["steps"] = 4 if spec["turbo"] else 20
            toast = "Turbo: 4-step preview LoRA" if spec["turbo"] else "Turbo off: 20 steps"
        elif act == "up":
            spec["upsample"] = not spec["upsample"]
            toast = "The local upsampler will expand the prompt" if spec["upsample"] else "Upsampler off"
        elif act == "batch":
            spec["batch"] = {1: 2, 2: 4}.get(spec["batch"], 1)
        elif act == "struct":
            new = structure_h3(spec["prompt"])
            toast = "Already structured" if new == spec["prompt"] else "Wrapped in H3's three sections"
            spec["prompt"] = new
        elif act == "seed":
            if arg == "new":
                spec["seed"] = C.new_seed()
            elif arg == "lock":
                spec["lock"] = not spec["lock"]
            elif arg == "last" and self.last_spec:
                spec["seed"], spec["lock"] = self.last_spec["seed"], True
            elif arg == "type":
                self.awaiting = (cid, "seed")
        elif act == "refs" and arg == "clear":
            spec["refs"] = []
            if spec["size"] == "ref":
                spec["size"] = list(self.defaults["flux3"]["size"])
        elif act == "edit":
            self.awaiting = (cid, "prompt")
            answer("Send the new prompt")
            self.refresh(spec)
            if spec["prompt"]:
                self.bot.out.send(f"✏️ Tap to copy, edit, and send it back:\n<pre>{esc(spec['prompt'])}</pre>")
            return
        elif act == "tpl":
            answer()
            return self.bot.out.send(
                f"📝 <b>{esc(self.label(spec['family']))} prompt template</b> (copy, fill in, "
                f"send)\n<pre>{esc(TEMPLATE[spec['family']])}</pre>"
            )
        elif act == "close":
            answer()
            self.cards.pop(cid, None)
            return self.bot.out.delete(spec["ref"])
        elif act == "go":
            if not spec["prompt"]:
                return answer("Send a prompt first", alert=True)
            n = self.bot.jobs.qsize() + (1 if self.bot.busy else 0)
            self.bot.jobs.put(("comfy", dict(spec, refs=list(spec["refs"]))))
            answer("Queued" + (f" (#{n + 1})" if n else ""))
            if not spec["lock"]:
                spec["seed"] = C.new_seed()  # the next press gets a fresh seed; the result keeps this one
            self.refresh(spec)
            return
        answer(toast)
        self.refresh(spec)

    def on_result_button(self, rid: str, act: str, answer):
        r = self.results.get(rid)
        if not r:
            return answer("That result is no longer in memory")
        spec = dict(r["spec"])
        if act == "again":
            spec["lock"] = True
            self.bot.jobs.put(("comfy", spec))
            return answer(f"Same seed {spec['seed']}")
        if act == "var":
            spec["seed"], spec["lock"] = C.new_seed(), False
            self.bot.jobs.put(("comfy", spec))
            return answer("New seed")
        if act == "tweak":
            answer()
            spec["lock"] = True
            self.new_card(spec["prompt"], spec["family"], spec)
            return
        if act == "file":
            answer("Sending the original file")
            for f in r["files"]:
                try:
                    self.bot.out.media("sendDocument", "document", f["filename"], self.client.fetch(f))
                except Exception as e:  # noqa: BLE001
                    self.media_error(f"⚠ Could not fetch {esc(f['filename'])}: {esc(str(e))}")

    # ---- generation (worker thread) ---------------------------------------------------------------
    def generate(self, spec: dict):
        fam = spec["family"]
        f = C.FAMILIES[fam]
        eta = self.estimate(spec)
        view = ProgressView(self.bot, spec, eta)
        graph = C.build(spec)
        t0 = time.time()
        sample_t = [None, None]

        def on_event(kind, data):
            if kind == "executing" and data.get("node") is not None:
                ct = graph.get(str(data["node"]), {}).get("class_type", "")
                view.stage, view.value, view.max = STAGE.get(ct, ct or "Working"), 0, 0
                view.update()
            elif kind == "progress" and data.get("max"):
                ct = graph.get(str(data.get("node")), {}).get("class_type", "")
                if ct in ("KSampler", "SamplerCustomAdvanced"):
                    if sample_t[0] is None:
                        sample_t[0] = time.time()
                        view.s0 = time.time() - 1e-3
                    sample_t[1] = time.time()
                view.stage = STAGE.get(ct, view.stage)
                view.value, view.max = data["value"], data["max"]
                view.update()

        try:
            hist = self.client.run(graph, on_event, cancelled=self.bot.cancel.is_set)
        except Exception as e:  # noqa: BLE001
            view.close()
            down = isinstance(e, (C.httpx.ConnectError, ConnectionError))
            self.media_error(
                f"⚠ <b>{esc(f['name'])}</b> failed: <code>{esc(str(e)[:1500])}</code>"
                + ("\nCheck ComfyUI and refresh /model." if down else "")
            )
            return
        view.close()
        el = time.time() - t0
        status = (hist.get("status") or {}).get("status_str")
        if (
            self.bot.cancel.is_set()
            or status == "interrupted"
            or any(m[0] == "execution_interrupted" for m in (hist.get("status") or {}).get("messages", []))
        ):
            self.bot.out.send(
                f"■ <i>{esc(f['name'])} tracking stopped after {el:.0f}s. A running render may finish on the server.</i>"
            )
            return
        if status == "error":
            msg = next(
                (m[1] for m in (hist.get("status") or {}).get("messages", []) if m[0] == "execution_error"),
                {},
            )
            self.media_error(
                f"⚠ <b>{esc(f['name'])}</b> error in {esc(str(msg.get('node_type', '?')))}: "
                f"<code>{esc(str(msg.get('exception_message', ''))[:1500])}</code>"
            )
            return
        files = self.client.files(hist)
        used = self.client.texts(hist)
        if used:
            spec = dict(spec, expanded=used[0])
        if not files:
            self.bot.out.send(f"⚠ {esc(f['name'])} finished but returned no files.")
            return
        # learn the speed (sampling only) so the next estimates are close
        if sample_t[0] and sample_t[1] and spec["steps"] > 1:
            w, h = spec["size"] if spec["size"] != "ref" else (1024, 1024)
            unit = (w * h / 1e6) * (spec.get("batch", 1) if fam == "flux3" else C.h3_frames(spec["seconds"]))
            per = (sample_t[1] - sample_t[0]) / max(1, spec["steps"] - 1) / max(unit, 1e-3)
            self.rate[fam] = 0.6 * self.rate[fam] + 0.4 * per
        self.warm[fam] = time.time()
        for k in ("size", "steps", "seconds", "turbo", "lora", "strength", "upsample", "batch"):
            if k in spec and k in self.defaults[fam] and not (k == "size" and spec[k] == "ref"):
                self.defaults[fam][k] = list(spec[k]) if isinstance(spec[k], list) else spec[k]
        self.save()
        self.last_spec = dict(spec)
        rid = f"r{next(self.ids)}"
        self.results[rid] = {"spec": dict(spec), "files": files}
        while len(self.results) > 50:
            self.results.popitem(last=False)
        self.deliver(spec, files, el, rid)

    def deliver(self, spec: dict, files: list[dict], el: float, rid: str):
        fam = spec["family"]
        f = C.FAMILIES[fam]
        size = "reference size" if spec["size"] == "ref" else f"{spec['size'][0]}×{spec['size'][1]}"
        meta = f"{f['icon']} <b>{esc(f['name'])}</b> · {size} · {spec['steps']} steps"
        if fam == "h3":
            meta += f" · {spec['seconds']} s" + (" · turbo" if spec["turbo"] else "")
            if spec.get("lora"):
                meta += f" · LoRA {spec['strength']:.1f}"
        elif spec.get("upsample"):
            meta += " · upsampled"
        meta += f"\n🎲 seed <code>{spec['seed']}</code> · {el:.1f}s"
        p = spec["prompt"]
        if spec.get("expanded"):
            x = spec["expanded"]
            quote = (
                f"\n<blockquote expandable>🪄 {esc(x[:560] + ('…' if len(x) > 560 else ''))}\n\n"
                f"✏️ {esc(p[:200] + ('…' if len(p) > 200 else ''))}</blockquote>"
            )
        else:
            quote = f"\n<blockquote expandable>{esc(p[:700] + ('…' if len(p) > 700 else ''))}</blockquote>"
        caption = meta + quote
        buttons = self.bot.kb_fn(
            [("🔂 Same seed", f"c:{rid}:again"), ("🎲 New seed", f"c:{rid}:var")],
            [("⚙ Tweak", f"c:{rid}:tweak"), ("📄 Original file", f"c:{rid}:file")],
        )
        for i, fl in enumerate(files):
            last = i == len(files) - 1
            try:
                data = self.client.fetch(fl)
            except Exception as e:  # noqa: BLE001
                self.media_error(f"⚠ Could not fetch {esc(fl['filename'])}: {esc(str(e))}")
                continue
            name = fl["filename"]
            cap = caption if i == 0 else ""
            mk = buttons if last else None
            if name.lower().endswith((".mp4", ".webm", ".mov")):
                extra = {"supports_streaming": True}
                if fam == "h3" and spec["size"] != "ref":
                    extra.update(
                        width=spec["size"][0],
                        height=spec["size"][1],
                        duration=max(1, round(C.h3_frames(spec["seconds"]) / C.H3_FPS)),
                    )
                if len(data) > 49 * 1024 * 1024:
                    if self.bot.cfg.get("group_only"):
                        self.bot.out.send("The video exceeds the Telegram upload limit. Try a smaller size.")
                        continue
                    self.bot.out.send(
                        f"{caption}\n⚠ The video is {len(data) / 2**20:.0f} MB, over the 50 MB bot "
                        "upload limit; it is in ~/comfy/output/" + esc(fl.get("subfolder", "")),
                        markup=mk,
                    )
                    continue
                self.bot.out.media("sendVideo", "video", name, data, cap, mk, extra)
            elif name.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                if len(data) > 9.5 * 1024 * 1024:
                    self.bot.out.media("sendDocument", "document", name, data, cap, mk)
                else:
                    self.bot.out.media("sendPhoto", "photo", name, data, cap, mk)
            else:
                self.bot.out.media("sendDocument", "document", name, data, cap, mk)

    # ---- status ---------------------------------------------------------------------------------
    def status_lines(self) -> list[str]:
        out = [f"{self.label()} · ComfyUI {esc(self.base)}"]
        try:
            st = self.client.stats()
            for g in st.get("devices", []):
                used = (g["vram_total"] - g["vram_free"]) / 2**30
                name = re.sub(r"^cuda:\d+\s*|\s*:\s*\w+$", "", g["name"])
                out.append(f"🎛 {esc(name)} · {used:.0f}/{g['vram_total'] / 2**30:.0f} GiB VRAM in use")
            out.append(f"🧾 queue: {self.client.queue_len()} job(s)")
        except Exception as e:  # noqa: BLE001
            out.append(f"⚠ ComfyUI unreachable ({esc(type(e).__name__)}). Check /model.")
        for fam in C.FAMILIES:
            if fam in self.warm:
                out.append(
                    f"{C.FAMILIES[fam]['icon']} warm · last used {int(time.time() - self.warm[fam])}s ago"
                )
        return out
