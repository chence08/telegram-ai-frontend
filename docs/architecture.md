# Architecture

The frontend is a long-running client for one paired private chat or one bound group. Its lifetime is independent of model residency.

```mermaid
flowchart LR
    U[Authorized Telegram chat] --> P[Long polling]
    P --> B[Pairing and controller]
    B --> Q[Job queue]
    D[API discovery] --> B
    GPU[Local GPU process hints] -.-> D
    Q --> S[Optional local speech worker]
    S --> C[Chat or swarm]
    Q --> C
    C --> T[Optional scoped tool API]
    C --> V[Optional spoken answer]
    V --> O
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
| Group controller | [group_mode.py](../frontend/group_mode.py) | Owner enrollment, access gate, separate or shared controls and serialized jobs |
| Private controller | [tg_bot.py](../frontend/tg_bot.py) | Pairing, callbacks, polling offset, queue, settings, metrics and session routing |
| Discovery | [discovery.py](../frontend/discovery.py) | Candidate endpoints, model identity, API probes and stable change detection |
| Chat | [profiles.py](../frontend/profiles.py), [agent.py](../frontend/agent.py) | Template options, SSE, context, history and optional coding tools |
| Parallel tasks | [team.py](../frontend/team.py) | A planner, up to four concurrent workers and a writer on the selected chat API |
| Media | [tg_comfy.py](../frontend/tg_comfy.py), [comfy_client.py](../frontend/comfy_client.py) | Prompt cards, graph construction, seed and adapter settings, progress and file transfer |
| Optional terminal | [terminal.py](../frontend/terminal.py) | Textual UI for the same coding agent |

| Shared controls | [group_ui.py](../frontend/group_ui.py) | Picker, effort, tool toggles, thinking, local history and retries |
| Group inference | [group_tools.py](../frontend/group_tools.py), [tool_protocol.py](../frontend/tool_protocol.py) | Stream parsing, bounded tool calls, clean final answers |
| Speech | [group_voice.py](../frontend/group_voice.py), [speech_cpu.py](../frontend/speech_cpu.py), [voice_text.py](../frontend/voice_text.py) | Local transcription, spoken excerpt and Opus encoding |
| Setup | [bootstrap.py](../frontend/bootstrap.py), [launcher](../scripts/start) | Dependency installation, private owner proof and access policy |

## Group request path

1. On first use the launcher waits for a private one-time owner proof. In group mode only the owner or a configured binding admin may redeem the addressed group command. Only its digest is saved. The first successful binding atomically saves the numeric group ID and optional feature grants. The controller updates its menu immediately.
2. Every prompt and callback passes the human sender and exact group checks. A random nonce scopes buttons to a controller. Separate mode assigns one controller per sender. Shared mode assigns one to the whole group, including media cards. The private agent and its stored sessions are never constructed in group mode.
3. One worker serializes model requests. Shared chat prompts can queue during a turn. The worker takes the history snapshot when a turn begins, so the next sender sees the previous answer. Model changes wait for a drained queue. The watcher swaps catalog snapshots. Pickers resolve stable keys against the latest snapshot.
4. A shared voice turn downloads a bounded recording, normalizes it with FFmpeg, then passes PCM through a CPU speech process. Only the transcript enters the chat path. An independent worker process synthesizes a spoken excerpt of the final answer. The text reply remains available if speech fails.
5. The optional [tool connector](tools.md) checks the bound group, URL, supported names, catalog, user selection and call budget. Only structured calls can execute. The preview filter handles split DSML markers. A malformed or unfinished tool sequence gets a final tool-free synthesis attempt.
6. The outbox queues a complete answer in order. It splits formatted pages, falls back to plain text on parse errors and prevents late progress edits from replacing a committed answer. All continuations, retries, exports and voice uploads inherit a revocable conversation scope. Deletion also invalidates pending chat lists containing transcript snippets.

## Private controller and backend changes

1. Startup restores the saved selection. First use requires a choice. A missing saved endpoint remains selected until the user chooses another one.
2. The watcher refreshes the catalog around every 20 seconds. Two consecutive observations confirm an arrival or departure. Set `notify_changes = false` to silence notifications. `/model` forces a fresh read.
3. A button encodes a digest of the endpoint, model ID and API kind. The handler probes again before applying the choice. Inventory reordering cannot redirect an old button. Selection waits for queued work and uploads to finish.
4. A chat selection changes the request profile, resets the effort to the profile default and clears remembered tool approvals. Existing chat messages carry over on the next turn. Use `/new` before sending anything to a different trust domain.
5. A media selection activates the matching card controller. Chat state remains available behind it. Changing the media family or host clears endpoint-specific cards and references.
6. A backend disappearing during a job can interrupt it. The bot reports failures and keeps polling. It never starts a backend, unloads a model, kills a server process or automatically retries a failed job on another endpoint.

## Work and cancellation

One worker processes chat, media and swarm jobs. The outbox runs independently so slow Telegram sends do not block token generation. Host tool prompts carry a per-request nonce. The agent profile and console hooks are process-global, so only the private controller uses them.

`/swarm` sends an isolated goal to the chosen model. The planner proposes up to four tasks. If it returns invalid JSON, two workers propose a solution and critique its assumptions. A writer combines their reports. Each worker receives its assigned task and goal. Only group workers with an explicit tool grant can access the configured functions. The planner and writer receive no tools. The separate coding-agent Task tool is available only when coding tools are enabled.

`/stop` targets the current job. Chat cancels the client stream and swarm cancellation unwinds local tasks. For ComfyUI the client asks to delete its own queued prompt by ID and stops following progress. An already-running render can finish. Global ComfyUI interrupts would affect unrelated clients.

## Backend lifecycle

The frontend keeps polling when no models are loaded. GPU processes only suggest ports to probe. Shared preferences and the polling offset survive a restart. Group conversation contents, retry data and media cards are in memory. A backend operator can explicitly invoke the [group cleanup hook](operations.md#backend-stop-hook) after stopping a model. A transient model outage never triggers a wipe.
