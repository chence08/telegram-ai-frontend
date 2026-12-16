# Connecting model servers

## Custom endpoints

Use `scripts/start --check --endpoint http://127.0.0.1:9000/v1` for a temporary check. Repeat `--endpoint` for multiple chat servers and `--comfy` for media servers. Passing these flags to a normal launch replaces the corresponding configured URL list. GPU hints remain enabled unless you set `detect_gpu = false`. The default probes cover the reference ports below. To configure an installation **before pairing**, copy the example once. If you've already paired, edit the existing private file in place and keep its token and chat fields.

```bash
install -d -m 700 ~/.config/telegram-ai-frontend
test -e ~/.config/telegram-ai-frontend/config.toml || \
    install -m 600 examples/config.example.toml ~/.config/telegram-ai-frontend/config.toml
```

For example, this configuration uses an existing chat server on port 9000 and a ComfyUI instance on port 8188. It limits discovery to those endpoints.

```toml
default_endpoint = "http://127.0.0.1:9000/v1"
endpoints = []
comfy_endpoints = ["http://127.0.0.1:8188"]
detect_gpu = false
scan_ports = []
profiles = { "studio-instruct" = "qwen" }
```

Run `bin/tg-bot check` after editing and restart the frontend to apply changes. Setup and pairing rewrite the file, including comments. Keep custom profile mappings in the inline `profiles` table. Use a separate `TG_CODE_DIR` to isolate a test installation.

## Chat connectors

| Reference command | API port | Profile and server contract |
| --- | --- | --- |
| `ds-server` | 8011 | `deepseek` · V4.1 Flash, including 1017 and 1214 builds. Thinking can be disabled or given a reasoning effort. |
| `glm-server` | 8010 | `glm` · GLM 5.3 Flash. Sends reasoning effort and the clear-thinking flag. |
| `swarm` | 8000 or 8001 | `qwen` · Qwen4. Defaults to the server template. Explicit effort values are off, low, high and xhigh. |

These are examples of server launchers. The bot calls HTTP endpoints directly. A proxy and its upstream can expose the same model ID on different ports. They remain distinct choices because a proxy can record requests or apply different policies.

1. The server advertises `{"data":[{"id":"my-model","max_model_len":32768}]}` at `GET /v1/models`. The context length is optional.
2. The frontend matches `deepseek`, `glm` or `qwen` in the ID, ignoring case. Exact `profiles` overrides win. The `generic` fallback omits model-specific template kwargs. Use that override if a compatible server rejects specialized fields.
3. Chat uses `POST /v1/chat/completions` with SSE deltas. The server must accept streaming and the request options in [profiles.py](../frontend/profiles.py) and [agent.py](../frontend/agent.py). A vision model also needs image URL content parts. Coding tools require function calling. Parallel work requires non-streaming chat.
4. The optional `/metrics` endpoint adds vLLM counters to `/status`. A model can chat without metrics.

A matching name suggests a profile. It cannot prove the tokenizer accepts the same arguments. Start with a short text reply, then test images, effort controls and tools separately.

## Media connectors

The reference `comfy-server` exposes ComfyUI on 8188. A valid `/system_stats` response and the `/object_info` catalog identify workflows. Detection checks the primary diffusion filename and identifying nodes. Other nodes and auxiliary weights are checked by ComfyUI when the graph is submitted.

| Workflow | Main checkpoint | Required companions |
| --- | --- | --- |
| FLUX.3 Klein | `flux3-image-klein-bf16.safetensors` | Qwen3-VL 4B encoder, FLUX.2 VAE, FLUX sampling and latent nodes |
| MiniMax H3 | `minimax_h3_ref2va_pruned_int8_convrot.safetensors` | MiniMax-specific Qwen3-VL 32B encoder, audio and video VAEs, H3 conditioning and video output nodes |

Use the exact filenames shown in the server's loader menu, including subfolders. Compatible fine-tunes can override `flux3_model` or `h3_model`. One checkpoint per family per configuration is supported. See [comfy_client.py](../frontend/comfy_client.py) for exact encoder and VAE filenames. An incompatible latent format, encoder or graph needs its own adapter.

```toml
flux3_model = "my-compatible-flux3.safetensors"
h3_model = "my-compatible-h3.safetensors"
h3_lora = "my-style.safetensors"
```

- FLUX references use the image upload API and reference latent nodes. Upsampling needs a separate prompt model. Text-only generation does not need either extension.
- H3 produces a video with audio. The duration rounds to a valid frame count at 24 fps. The Telegram H3 controller takes text prompts. Reference photo input is implemented for FLUX.
- An empty `h3_lora` hides the adapter controls. With a compatible file installed on the server, enable the adapter on the H3 card. Adjust strength from 0.1 to 2.0 and tap the value to reset to 1.0. Turbo uses its own four-step adapter. The graph applies Turbo first, then the optional adapter, and routes the result to both the guider and scheduler.
- A typed unsigned 64-bit seed locks the card. Both models preserve the seed when retrying with **Same seed**. A seed alone cannot guarantee identical output across different model builds.

## Discovery boundaries

Only local HTTP endpoints with an explicit port are supported. For custom ports, prefer `endpoints` or `comfy_endpoints`. An optional `scan_ports = [[9000, 9005]]` adds a small inclusive range of local chat ports. Leave the list empty to avoid range probes.

With `detect_gpu = true`, the Linux frontend queries NVIDIA compute PIDs. It looks for IPv4 listeners in the same user's GPU process groups and checks their API responses over loopback. A GPU allocation alone never creates a menu entry. Containers, separate process groups, idle models and non-NVIDIA systems can hide the listener. Explicit endpoints work independently of GPU discovery.
