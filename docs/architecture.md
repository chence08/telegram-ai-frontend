# Architecture

The frontend is a long-running client for one paired private chat or one bound group. Its lifetime is independent of model residency.

```mermaid
flowchart LR
    U[Authorized Telegram chat] --> P[Long polling]
    P --> B[Pairing and controller]
    B --> Q[Job queue]
    D[API discovery] --> B
    GPU[Local GPU process hints] -.-> D
    Q --> C[Chat or swarm]
    Q --> M[Image or video card]
    C --> L[Chat completions]
    M --> G[ComfyUI graph]
    L --> O[Outbox]
    G --> O
    D --> O
    O --> U
```

## Ownership

| Layer | Source | Responsibility |
| --- | --- | --- |
| Telegram | [telegram_io.py](../frontend/telegram_io.py), [tg_render.py](../frontend/tg_render.py), [views.py](../frontend/views.py) | HTTP, ordered sends, draft throttling, HTML escaping, pagination and progress |
| Group controller | [group_mode.py](../frontend/group_mode.py) | Owner enrollment, group gate, sender sessions and inference-only jobs |
| Private controller | [tg_bot.py](../frontend/tg_bot.py) | Pairing, callbacks, polling offset, queue, settings, metrics and session routing |
| Discovery | [discovery.py](../frontend/discovery.py) | Candidate endpoints, model identity, API probes and stable change detection |
| Chat | [profiles.py](../frontend/profiles.py), [agent.py](../frontend/agent.py) | Template options, SSE, context, history and optional coding tools |
| Parallel tasks | [team.py](../frontend/team.py) | A planner, up to four concurrent workers and a writer on the selected chat API |
| Media | [tg_comfy.py](../frontend/tg_comfy.py), [comfy_client.py](../frontend/comfy_client.py) | Prompt cards, graph construction, seed and adapter settings, progress and file transfer |
| Optional terminal | [terminal.py](../frontend/terminal.py) | Textual UI for the same coding agent |

## Group request path

The group runner validates the configuration before creating a poller. Every message and callback passes the same group and sender checks. Only enrollment by the owner or a configured binding admin can set the outbox destination. A session nonce scopes buttons to one member. Card actions are validated against the current controls. The worker uses stateless chat completions, the tool-free team runner or that member's Studio. Private histories and agent hooks are never loaded by the group controller.

The discovery watcher replaces the model list as a snapshot. Group pickers resolve stable keys against the current snapshot. A missing model requires a new choice. Group deliveries share a rate limit and use final messages instead of private drafts.

## Private controller and backend changes

1. Startup restores the saved selection. First use requires a choice. A missing saved endpoint remains selected until the user chooses another one.
2. The watcher refreshes the catalog around every 20 seconds. Two consecutive observations confirm an arrival or departure. Set `notify_changes = false` to silence notifications. `/model` forces a fresh read.
3. A button encodes a digest of the endpoint, model ID and API kind. The handler probes again before applying the choice. Inventory reordering cannot redirect an old button. Selection waits for queued work and uploads to finish.
4. A chat selection changes the request profile, resets the effort to the profile default and clears remembered tool approvals. Existing chat messages carry over on the next turn. Use `/new` before sending anything to a different trust domain.
5. A media selection activates the matching card controller. Chat state remains available behind it. Changing the media family or host clears endpoint-specific cards and references.
6. A backend disappearing during a job can interrupt it. The bot reports failures and keeps polling. It never starts a backend, unloads a model, kills a server process or automatically retries a failed job on another endpoint.

## Work and cancellation

One worker processes chat, media and swarm jobs. The outbox runs independently so slow Telegram sends do not block token generation. Host tool prompts carry a per-request nonce. The agent profile and console hooks are process-global, so only the private controller uses them.

`/swarm` sends an isolated goal to the chosen model. The planner proposes up to four tasks. If it returns invalid JSON, two workers propose a solution and critique its assumptions. A writer combines their reports. Workers have no shell, shared external board, search tools or chat history. The separate coding-agent Task tool is available only when coding tools are enabled.

`/stop` targets the current job. Chat cancels the client stream and swarm cancellation unwinds local tasks. For ComfyUI the client asks to delete its own queued prompt by ID and stops following progress. An already-running render can finish. Global ComfyUI interrupts would affect unrelated clients.

## Reference workstation

On the original GB300 host, the chat launchers share a GPU with ComfyUI. DeepSeek spreads weights across GPU memory and host memory. The GLM launcher configures a large GPU allocation. ComfyUI loads models when workflows need them. The Qwen stack adds a recorder, search, browser and a tools service around vLLM.

Those lifecycles are operator policy. Some original stop commands also remove history or generated files. This repository intentionally excludes the launchers, PID files, checkpoints, Docker services and cleanup scripts. The frontend observes the serving APIs through load and unload cycles and tolerates a period with no models available.
