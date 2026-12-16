# Telegram AI Frontend

**Use models you already run from a private Telegram chat or one designated group.** Ask a question, send a screenshot, edit an image, or make a video with sound. The bot builds the controls for the model you select. Your existing server handles loading, offloading and GPU allocation.

[![Frontend checks](https://github.com/chence08/telegram-ai-frontend/actions/workflows/test.yml/badge.svg)](https://github.com/chence08/telegram-ai-frontend/actions/workflows/test.yml)

**Alpha · Linux · Python 3.12 · private or group-only mode.** The frontend runs alongside your model APIs. Telegram still carries your messages and files. Read [the security notes](SECURITY.md) before enabling coding tools.

## What you can do

| Choose in `/model` | What appears in Telegram | Reference backend |
| --- | --- | --- |
| DeepSeek | Streamed replies, effort controls, optional coding tools | DeepSeek V4.1 Flash |
| GLM | Chat, document input and image questions on vision builds | GLM 5.3 Flash |
| Qwen | Chat and a parallel research or reasoning task with `/swarm` | Qwen4 via an OpenAI-compatible server |
| FLUX | A prompt card with size, references, seed, steps and batch controls | ComfyUI with FLUX.3 Klein |
| MiniMax H3 | A video card with duration, audio, seed, Turbo and an optional LoRA | ComfyUI with MiniMax H3 |

Use `/swarm` on any supported chat endpoint that also accepts non-streaming requests. Image input requires a vision-capable checkpoint. The [connector guide](docs/connectors.md) lists the precise API and workflow assumptions.

## First run

Run the frontend on the machine serving your models. A GPU is optional for the frontend itself. You can also forward your own server ports to loopback.

```bash
git clone https://github.com/chence08/telegram-ai-frontend.git
cd telegram-ai-frontend
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
bin/tg-bot check
```

**Check** lists endpoints and model IDs. It works without a Telegram token and sends no generation requests. If a model is missing, see [connecting your own server](docs/connectors.md#custom-endpoints).

1. Create a bot with [BotFather](https://t.me/BotFather). Use a separate token for this frontend.
2. Run `bin/tg-bot setup` and paste the token at the hidden prompt. Keep the one-time pairing code private.
3. Run `bin/tg-bot run`. Open the private chat and send the exact `/start` command printed during setup.
4. Send `/model`, choose the model **and port**, then send a prompt. The bot remembers your selection across restarts.

For a background service, stop the foreground process first. Run `bin/tg-bot install` once, then use `bin/tg-bot status`, `logs`, `restart` or `disable`. These commands manage only the Telegram process. [Operations and troubleshooting](docs/operations.md) covers upgrades, data storage and recovery.

## Use one group exclusively

1. Pair the operator in a private chat using steps 1–3 above. Add the bot to the intended group. Leave [Telegram privacy mode](https://core.telegram.org/bots/faq#what-messages-will-my-bot-get) on.
2. Stop the foreground process or run `bin/tg-bot stop`. Run `bin/tg-bot group` on the host. This disables private access and coding tools in the saved configuration.
3. Start with `bin/tg-bot group-run` or reinstall the stopped service with `bin/tg-bot install`. Send the exact one-time command printed in step 2 **as the paired account or a [binding admin](docs/operations.md#group-only-mode) in the intended group**. Send it directly, with anonymous admin mode off. Wait for the confirmation.
4. Each member opens `/model`, picks an endpoint and sends `/ask your prompt`. If several bots are present, address commands to the bot, for example `/model@YourBot`. Replies to bot messages also work. Ordinary group chatter is ignored.

Members can send photos, use image and video cards, run `/swarm`, request `/help` and use `/stop` for their own job. To set a seed, tap **Seed → Type a seed** and send `/ask 123456`. Each text request starts fresh. Everyone in the group can see the results. Private history, documents, shell access and coding tools are unavailable. See [group operations](docs/operations.md#group-only-mode) for recovery and limits.

## Private chat walkthrough

- **Chat** — send a message or a photo with a caption. Try `/swarm Compare three ways to cache image thumbnails and recommend one for a laptop`. The swarm uses only that goal, with no chat history or host tools.
- **Image** — choose FLUX, describe the image, attach a reference if desired and tap **Generate**.
- **Video** — choose H3 and send a shot description. Tap **Seed → Type a seed** and send `123456`. Change one setting and generate again to compare results.
- **When a server changes** — the bot reports stable arrivals and departures. Open the picker to choose a different endpoint. It never silently reroutes a conversation.

| Command | Purpose |
| --- | --- |
| `/model` | Refresh available models and choose a controller |
| `/status` | Inspect the selected API, available metrics or media queue |
| `/new` · `/chats` · `/export` | Start, revisit or export conversations |
| `/settings` · `/effort` | Inspect controls and adjust reasoning settings where supported |
| `/stop` · `/retry` | Stop local work or retry the previous request |
| `/help` | List commands for this configuration |

## Working on the project

Start with the [architecture](docs/architecture.md), [contributor guide](CONTRIBUTING.md) and [agent instructions](AGENTS.md). Run `scripts/check` for the offline suite. No Telegram credentials, model weights, CUDA runtime or running servers are required.

This alpha includes a Telegram frontend, an optional coding agent and a small parallel task runner. Model weights, GPU launchers, full external swarm services and private configuration stay with the operator.
