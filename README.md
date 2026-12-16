# Telegram AI Frontend

[![Frontend checks](https://github.com/chence08/telegram-ai-frontend/actions/workflows/test.yml/badge.svg)](https://github.com/chence08/telegram-ai-frontend/actions/workflows/test.yml)

Use the models already running on your GPU server from Telegram. Pick a model once and let a whole group continue the conversation. One person can ask a question by voice, another can follow up in text, and a third can adjust a video card and start the render.

The frontend discovers OpenAI-compatible chat endpoints and ComfyUI, builds controls for each model and reports backend changes. Your server stays in charge of loading, offloading and GPU allocation.

## First run

Use **Linux, Python 3.12 with venv, and a dedicated [BotFather](https://t.me/BotFather) token**. Run alongside your local APIs or forward them to loopback. The frontend can start before any model is online.

```bash
git clone https://github.com/chence08/telegram-ai-frontend.git
cd telegram-ai-frontend
scripts/start --shared
```

The launcher creates a virtual environment, installs dependencies, verifies the token and starts polling. Enter the token at the hidden prompt. Send the printed `/start` command privately to the bot, then add it to your group and send the printed `/bind@YourBot` command there. Keep [privacy mode](https://core.telegram.org/bots/faq#what-messages-will-my-bot-get) on. After binding, the bot accepts requests only from that group.

Send `/model` to choose a model and port. Try `/ask What can we make with the ingredients in this photo?` with a photo on a vision model. Others can reply to the bot or use `/ask`. Ordinary group chatter is ignored.

**Choose one launch command** after cloning. New installations default to one private chat. Later launches with `scripts/start` reuse the saved mode and settings. Stop the current poller before changing modes.

| Launch command | Who can do what |
| --- | --- |
| `scripts/start` | Pair one private chat on a fresh installation. Coding tools start disabled. |
| `scripts/start --group` | Use one group with separate member selections, cards and jobs. Plain chat requests start fresh. |
| `scripts/start --shared` | Share one model, history, settings, queue and media controls across the group. Every member can stop a job, export chat history or delete a conversation. |
| `scripts/start --shared --voice` | Add English and Mandarin voice notes. Requires FFmpeg with Opus and about 2 GiB free. Review [speech model terms and setup](docs/voice.md). |
| `scripts/start --check` | Inspect local APIs and model IDs without a token or inference request. |
| `scripts/start --test` | Install dependencies and run the synthetic test suite without credentials or a GPU. |

Append `--service` to a launch command to install a systemd user service. For unattended token input, point `TG_TOKEN_FILE` at a private file outside the checkout. Initial Telegram pairing still requires the intended account. Read [operations](docs/operations.md) for upgrades, permissions and recovery.

## In the group

| Try this | What happens |
| --- | --- |
| `/voice`, then reply with a recording | A local CPU worker transcribes up to two minutes. The model replies in English or Mandarin with full text and a spoken answer. Long answers get a shorter audio version. |
| `/voice Explain eclipses in two sentences` | Receive both text and a voice note for a typed question. |
| `/settings` · `/effort` · `/thinking` | Adjust the active model and choose whether to display any reasoning the backend streams. |
| `/swarm Compare three ways to store image thumbnails` | A planner splits the goal, up to four workers run in parallel, and a writer combines the reports. |
| `/status` · `/stop` · `/retry` | Inspect the queue, stop the current turn or rerun the last prompt. Queued follow-ups run in order. |
| `/new` · `/chats` · `/compact` · `/export` | Start, switch, trim or export a conversation. Group exports are visible to everyone. |
| `/delete` → **Delete** | Clear a local conversation, including transcripts, retry state and unsent replies. Messages already in Telegram stay there. |

Shared groups retain up to eight conversations in memory. Long replies arrive in numbered parts. The frontend filters raw DeepSeek tool markup, retries formatting failures as plain text and keeps the controls on the final part.

## Plug in a backend

| Backend | What the frontend uses |
| --- | --- |
| DeepSeek, GLM and Qwen | OpenAI-compatible chat APIs with model-specific effort and template settings |
| Other chat models | A generic profile, with optional overrides for compatible fine-tunes |
| FLUX.3 Klein | ComfyUI image generation and editing with references, size, steps, batch and seed |
| MiniMax H3 | ComfyUI video with duration, audio, seed, Turbo and optional LoRA strength |

```bash
scripts/start --shared --voice --endpoint http://127.0.0.1:9000/v1 --comfy http://127.0.0.1:8188 --h3-lora my-style.safetensors
```

Use loader filenames as listed by ComfyUI. On the H3 card, tap **Seed → Type a seed**, then send `/ask 123456`. See [connectors](docs/connectors.md) for graph requirements, GPU discovery, extra endpoints and aliases. When an endpoint disappears, the bot keeps the selection and lets the group choose what to do next.

**Optional tools** require a [trusted local tool API](docs/tools.md). Add `--tools-url http://127.0.0.1:8400/tools` to a group launch to expose supported search, page reading, web image, browsing, sandboxed code and swarm coordination functions. Enforce permissions and isolation in that service. Review [security and privacy](SECURITY.md) first. The frontend works without a tool service.

## For maintainers and agents

Start with [AGENTS.md](AGENTS.md), [architecture](docs/architecture.md) and [contributing](CONTRIBUTING.md). The [release checklist](docs/operations.md#release-checks) exercises startup through a loopback Telegram fixture. Model weights, operator credentials, GPU launchers and external service implementations stay outside this repository.
