"""ComfyUI client for the Telegram bot: FLUX.3 Image Klein and MiniMax H3 graphs, job submission, live progress
over ComfyUI's websocket, and output download. Standard library + httpx only.

Supports FLUX.3 Klein and MiniMax H3 workflows on an existing ComfyUI server.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import socket
import struct
import time
import urllib.parse
import uuid

import httpx

FLUX = "flux3-image-klein-bf16.safetensors"
FLUX_CLIP = "qwen3vl_4b_bf16.safetensors"
FLUX_UPSAMPLER = "qwen3.5_9b_flux3_prompt_upsampler_bf16.safetensors"
FLUX_VAE = "flux2-vae.safetensors"
H3 = "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
H3_CLIP = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
H3_VIDEO = "minimax_h3_video_vae_fp16.safetensors"
H3_AUDIO = "minimax_h3_audio_vae_fp32.safetensors"
H3_TURBO = "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors"
H3_FPS = 24

FAMILIES = {
    "flux3": {
        "name": "FLUX.3 Klein",
        "kind": "image",
        "icon": "🎨",
        "needs": ["EmptyFlux2LatentImage", "UNETLoader"],
        "file": FLUX,
    },
    "h3": {
        "name": "MiniMax H3",
        "kind": "video",
        "icon": "🎬",
        "needs": ["MiniMaxH3ReferenceToVideo"],
        "file": H3,
    },
}


def node(class_type, **inputs):
    return {"class_type": class_type, "inputs": inputs}


def h3_frames(seconds: float) -> int:
    """H3 clip length in frames: 5 + 17k at 24 fps (the node's step is 17)."""
    return 5 + 17 * max(1, round((seconds * H3_FPS - 5) / 17))


def flux_graph(caption, size, steps, seed, references=(), upsample=False, batch=1):
    width, height = size or (1024, 1024)
    reference_fields, caption_images, graph = {}, {}, {}
    for i, name in enumerate(references):
        idx = str(100 + i)
        graph[idx] = node("LoadImage", image=name)
        reference_fields[f"images.image{i}"] = [idx, 0]
        if upsample:
            scaled = str(120 + i)
            graph[scaled] = node(
                "ImageScaleToTotalPixels",
                image=[idx, 0],
                upscale_method="lanczos",
                megapixels=0.35,
                resolution_steps=1,
            )
            caption_images[f"images.image{i + 1}"] = [scaled, 0]
    text = caption
    if upsample:
        system = (
            "Write one caption describing the finished image after applying the edit instruction to the reference "
            "images. Preserve appearance, framing, composition, and details the instruction does not change. Clearly "
            "describe the new details in the scene. Output only the caption, without headings, edit instructions, or "
            "reference markers."
            if references
            else "Expand this request into a single detailed image caption. Preserve the requested objects, counts, "
            "positions and exact quoted wording. Describe the scene, composition, materials and lighting. Output only "
            "the caption."
        )
        graph["90"] = node("CLIPLoader", clip_name=FLUX_UPSAMPLER, type="flux3", device="default")
        graph["91"] = node(
            "TextGenerateV2",
            clip=["90", 0],
            prompt=caption,
            max_length=320,
            sampling_mode="off",
            thinking=False,
            mtp="off",
            use_default_template=True,
            system_prompt=system,
            **caption_images,
        )
        text = ["91", 0]
        graph["92"] = node("PreviewAny", source=["91", 0])  # shows the expanded prompt in the history
    positive, negative, latent = ["3", 0], ["4", 0], ["5", 0]
    if references:
        graph["20"] = node(
            "ReferenceMultiLatent",
            positive=positive,
            negative=negative,
            vae=["7", 0],
            resolution="resize",
            **{"resolution.megapixels": min(1.0, max(0.01, width * height / 1e6)), **reference_fields},
        )
        positive, negative = ["20", 0], ["20", 1]
        if size is None:
            latent = ["20", 2]
    if latent[0] == "5":
        graph["5"] = node("EmptyFlux2LatentImage", width=width, height=height, batch_size=batch)
    graph.update(
        {
            "1": node("UNETLoader", unet_name=FLUX, weight_dtype="default"),
            "2": node("CLIPLoader", clip_name=FLUX_CLIP, type="flux3", device="default"),
            "3": node("CLIPTextEncode", clip=["2", 0], text=text),
            "4": node("ConditioningZeroOut", conditioning=["3", 0]),
            "6": node(
                "KSampler",
                model=["10", 0],
                seed=seed,
                steps=steps,
                cfg=1.0,
                sampler_name="euler",
                scheduler="simple",
                positive=positive,
                negative=negative,
                latent_image=latent,
                denoise=1.0,
            ),
            "7": node("VAELoader", vae_name=FLUX_VAE),
            "8": node("VAEDecode", samples=["6", 0], vae=["7", 0]),
            "9": node("SaveImage", images=["8", 0], filename_prefix="tg/flux3"),
            "10": node(
                "ModelSamplingFlux",
                model=["1", 0],
                max_shift=2.77259,
                base_shift=2.77259,
                width=width,
                height=height,
            ),
        }
    )
    return graph


def h3_graph(prompt, width, height, seconds, steps, seed, turbo=False, lora="", strength=1.0):
    graph = {"1": node("UNETLoader", unet_name=H3, weight_dtype="default")}
    model = ["1", 0]
    if turbo:
        graph["2"] = node("LoraLoaderModelOnly", model=model, lora_name=H3_TURBO, strength_model=1.0)
        model = ["2", 0]
    if lora:
        graph["3"] = node("LoraLoaderModelOnly", model=model, lora_name=lora, strength_model=strength)
        model = ["3", 0]
    graph.update(
        {
            "4": node("CLIPLoader", clip_name=H3_CLIP, type="minimax", device="default"),
            "5": node("VAELoader", vae_name=H3_VIDEO),
            "6": node("VAELoader", vae_name=H3_AUDIO),
            "8": node(
                "MiniMaxH3ReferenceToVideo",
                clip=["4", 0],
                vae=["5", 0],
                audio_vae=["6", 0],
                prompt=prompt,
                width=width,
                height=height,
                length=h3_frames(seconds),
                ref_image_size="match",
            ),
            "9": node("BasicGuider", model=model, conditioning=["8", 0]),
            "10": node("BasicScheduler", model=model, scheduler="simple", steps=steps, denoise=1.0),
            "11": node("KSamplerSelect", sampler_name="res_multistep"),
            "12": node("RandomNoise", noise_seed=seed),
            "13": node(
                "SamplerCustomAdvanced",
                noise=["12", 0],
                guider=["9", 0],
                sampler=["11", 0],
                sigmas=["10", 0],
                latent_image=["8", 1],
            ),
            "14": node("VAEDecode", samples=["13", 0], vae=["5", 0]),
            "15": node("VAEDecodeAudio", samples=["13", 0], vae=["6", 0]),
            "16": node("CreateVideo", images=["14", 0], audio=["15", 0], fps=H3_FPS),
            "17": node("SaveVideo", video=["16", 0], filename_prefix="tg/h3", format="mp4", codec="auto"),
        }
    )
    return graph


def families(info, config=None):
    """Match the two supported graph contracts. A filename override does not change the graph."""
    cfg = config or {}
    names = info.get("UNETLoader", {}).get("input", {}).get("required", {}).get("unet_name", [[]])[0] or []
    return [
        family
        for family, meta in FAMILIES.items()
        if all(node in info for node in meta["needs"]) and cfg.get(family + "_model", meta["file"]) in names
    ]


def build(spec: dict) -> dict:
    graph = _build(spec)
    graph["1"]["inputs"]["unet_name"] = spec.get("checkpoint") or FAMILIES[spec["family"]]["file"]
    return graph


def _build(spec: dict) -> dict:
    """Spec (the bot's prompt card) -> API-format graph."""
    if spec["family"] == "flux3":
        size = None if spec.get("size") == "ref" else tuple(spec["size"])
        return flux_graph(
            spec["prompt"],
            size,
            spec["steps"],
            spec["seed"],
            spec.get("refs", []),
            spec.get("upsample", False),
            spec.get("batch", 1),
        )
    w, h = spec["size"]
    return h3_graph(
        spec["prompt"],
        w,
        h,
        spec["seconds"],
        spec["steps"],
        spec["seed"],
        spec.get("turbo", False),
        lora=spec.get("lora_file", "") if spec.get("lora") else "",
        strength=spec.get("strength", 1.0),
    )


# ------------------------------------------------------------------------------------------------ websocket
class WS:
    """Minimal RFC 6455 client: enough to read ComfyUI's progress events (text frames; binary previews skipped)."""

    def __init__(self, url: str, timeout: float = 5.0):
        u = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + (f"?{u.query}" if u.query else "")
        self.sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake failed")
            head += chunk
        status, _, rest = head.partition(b"\r\n\r\n")
        if b" 101 " not in status.split(b"\r\n")[0]:
            raise ConnectionError(status.split(b"\r\n")[0].decode(errors="replace"))
        self.buf = rest

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self.buf)))
            if not chunk:
                raise ConnectionError("websocket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send(self, opcode: int, payload: bytes = b""):
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode]) + (
            bytes([0x80 | n]) if n < 126 else bytes([0xFE]) + struct.pack(">H", n)
        )
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv(self, timeout: float) -> str | None:
        """Next text message, or None on timeout."""
        self.sock.settimeout(timeout)
        try:
            data, text = b"", None
            while True:
                b0, b1 = self._read(2)
                op, n = b0 & 0x0F, b1 & 0x7F
                if n == 126:
                    n = struct.unpack(">H", self._read(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", self._read(8))[0]
                payload = self._read(n)
                if op == 0x9:
                    self._send(0xA, payload)
                    continue
                if op == 0x8:
                    raise ConnectionError("websocket closed by server")
                if op in (0x1, 0x2):
                    text, data = op == 0x1, payload
                elif op == 0x0:
                    data += payload
                if b0 & 0x80:
                    if text:
                        return data.decode(errors="replace")
                    data = b""  # binary frame (preview image): ignore
        except socket.timeout:
            return None

    def close(self):
        try:
            self._send(0x8)
            self.sock.close()
        except OSError:
            pass


# ------------------------------------------------------------------------------------------------ client
class Comfy:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.http = httpx.Client(timeout=httpx.Timeout(30, connect=3), trust_env=False)

    def families(self) -> list[str]:
        """Which of FLUX / H3 this server can run (nodes present and weights visible)."""
        oi = self.http.get(f"{self.base}/object_info", timeout=10).json()
        return families(oi)

    def stats(self) -> dict:
        return self.http.get(f"{self.base}/system_stats", timeout=3).json()

    def queue_len(self) -> int:
        q = self.http.get(f"{self.base}/queue", timeout=3).json()
        return len(q.get("queue_running", [])) + len(q.get("queue_pending", []))

    def upload(self, data: bytes, name: str) -> str:
        r = self.http.post(
            f"{self.base}/upload/image",
            files={"image": (name, data)},
            data={"type": "input", "subfolder": "tg", "overwrite": "true"},
            timeout=60,
        )
        r.raise_for_status()
        j = r.json()
        return f"{j['subfolder']}/{j['name']}" if j.get("subfolder") else j["name"]

    def cancel_pending(self, pid):
        """Remove just this queued prompt. A running render may finish on the server."""
        try:
            self.http.post(f"{self.base}/queue", json={"delete": [pid]}, timeout=5)
        except httpx.HTTPError:
            pass

    def run(self, graph: dict, on_event=None, cancelled=lambda: False, timeout: float = 3600) -> dict:
        """Queue a graph and follow it to the end. on_event(kind, data) gets progress; returns the history entry."""
        cid = uuid.uuid4().hex
        ws = WS(f"{self.base.replace('http', 'ws', 1)}/ws?clientId={cid}")
        try:
            r = self.http.post(f"{self.base}/prompt", json={"prompt": graph, "client_id": cid})
            if r.status_code != 200:
                raise RuntimeError(_prompt_error(r))
            pid = r.json()["prompt_id"]
            t0 = time.time()
            while time.time() - t0 < timeout:
                if cancelled():
                    self.cancel_pending(pid)
                    return {"status": {"status_str": "interrupted"}, "outputs": {}}
                msg = ws.recv(0.5)
                if msg is None:
                    if self._done(pid):
                        break
                    continue
                try:
                    ev = json.loads(msg)
                except ValueError:
                    continue
                kind, data = ev.get("type"), ev.get("data") or {}
                if data.get("prompt_id") not in (None, pid):
                    continue
                if on_event:
                    on_event(kind, data)
                if kind in ("execution_success", "execution_error", "execution_interrupted"):
                    break
                if kind == "executing" and data.get("node") is None and data.get("prompt_id") == pid:
                    break
            for _ in range(20):
                h = self._done(pid)
                if h:
                    return h
                time.sleep(0.25)
            return {"status": {"status_str": "unknown"}, "outputs": {}}
        finally:
            ws.close()

    def _done(self, pid: str) -> dict | None:
        try:
            h = self.http.get(f"{self.base}/history/{pid}", timeout=5).json()
        except (httpx.HTTPError, ValueError):
            return None
        e = h.get(pid)
        return (
            e if e and e.get("status", {}).get("completed") is not None or (e and e.get("outputs")) else None
        )

    def texts(self, hist: dict) -> list[str]:
        """Text shown by PreviewAny nodes (the upsampled prompt)."""
        out = []
        for o in (hist.get("outputs") or {}).values():
            for t in o.get("text") or []:
                if isinstance(t, str) and t.strip():
                    out.append(t.strip())
        return out

    def files(self, hist: dict) -> list[dict]:
        out = []
        for nid, o in (hist.get("outputs") or {}).items():
            for key in ("images", "videos", "gifs", "video", "audio"):
                for f in o.get(key) or []:
                    if isinstance(f, dict) and f.get("filename") and f.get("type", "output") == "output":
                        out.append({**f, "key": key})
        return out

    def fetch(self, f: dict) -> bytes:
        q = urllib.parse.urlencode(
            {"filename": f["filename"], "subfolder": f.get("subfolder", ""), "type": f.get("type", "output")}
        )
        r = self.http.get(f"{self.base}/view?{q}", timeout=120)
        r.raise_for_status()
        return r.content


def _prompt_error(r) -> str:
    try:
        j = r.json()
    except ValueError:
        return f"HTTP {r.status_code}: {r.text[:300]}"
    e = j.get("error") or {}
    msg = e.get("message", "") if isinstance(e, dict) else str(e)
    for nid, ne in (j.get("node_errors") or {}).items():
        for x in ne.get("errors", [])[:2]:
            msg += (
                f"\n· node {nid} ({ne.get('class_type')}): {x.get('message')} {x.get('details', '')}".rstrip()
            )
    return msg or f"HTTP {r.status_code}"


def new_seed() -> int:
    return secrets.randbits(48)


if __name__ == "__main__":  # quick manual test: python comfy_client.py flux3|h3 "prompt"
    import sys

    fam, prompt = sys.argv[1], sys.argv[2]
    c = Comfy(os.environ.get("COMFY", "http://127.0.0.1:8188"))
    print("families:", c.families())
    spec = (
        {"family": "flux3", "prompt": prompt, "size": [1024, 1024], "steps": 16, "seed": new_seed()}
        if fam == "flux3"
        else {
            "family": "h3",
            "prompt": prompt,
            "size": [384, 256],
            "seconds": 2,
            "steps": 20,
            "seed": new_seed(),
            "turbo": len(sys.argv) > 3,
        }
    )
    t0 = time.time()
    last = [0.0]

    def ev(kind, data):
        if kind == "progress" and time.time() - last[0] > 2:
            last[0] = time.time()
            print(
                f"{time.time() - t0:6.1f}s  node {data.get('node')}  {data.get('value')}/{data.get('max')}",
                flush=True,
            )
        elif kind in ("execution_cached", "execution_error", "execution_success", "execution_interrupted"):
            print(f"{time.time() - t0:6.1f}s  {kind} {str(data)[:300]}", flush=True)

    h = c.run(build(spec), ev)
    print("status:", h.get("status", {}).get("status_str"), f"{time.time() - t0:.1f}s")
    for f in c.files(h):
        b = c.fetch(f)
        print(f["key"], f["filename"], len(b), "bytes")
