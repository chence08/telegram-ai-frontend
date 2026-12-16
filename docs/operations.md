# Running the frontend

## Startup and upgrades

Use Python 3.12 on Linux. Start with the [first run](../README.md#first-run). The launcher resolves the checkout relative to itself. `TG_PY` overrides the default `.venv/bin/python`. `TG_CODE_DIR` overrides the private configuration directory. Set both before installing the service if required. `scripts/start` uses `PYTHON` to select the interpreter for creating its own virtual environment. It reuses that environment until the requirements file changes. Run `scripts/start --help` for flags.

For a new trusted group with speech, run `scripts/start --shared --voice --service` in a terminal. A one-time private proof establishes the owner. The launcher then prints the group command and starts the user service, which waits for that command. Keep a dedicated token per deployment. If you use `TG_TOKEN_FILE`, point it at a mode-0600 file outside the checkout. The configuration directory and optional `TG_SPEECH_DIR` must be private.

For an existing paired account, `scripts/start --shared` can enroll a group directly. For an already bound group, the same command enables shared state on that exact group. `scripts/start --group` restores separate controls and turns voice off. The explicit tools grant persists unless you pass `--no-tools`. Use `--no-voice` to turn off speech without removing weights. Stop the existing poller before changing settings. Append `--service` when resuming as a service.

| Action | Command |
| --- | --- |
| Inspect local APIs without a token | `bin/tg-bot check` |
| Verify a token and issue a fresh pairing code | `bin/tg-bot setup` |
| Run interactively | `bin/tg-bot run` |
| Create and start the optional systemd user service | `bin/tg-bot install` |
| Inspect or follow the service | `bin/tg-bot status` or `bin/tg-bot logs` |
| Apply configuration changes | `bin/tg-bot restart` |
| Stop polling and disable automatic startup | `bin/tg-bot disable` |

Only one poller can use a token. A per-directory lock prevents concurrent setup and polling on the same configuration. Different directories do not share that lock. Stop the foreground bot before using systemd. The user service follows the user manager's lifetime. Reinstall after moving the checkout or changing the environment path. Re-running setup resets the paired chat. Keep the same trusted owner or use a fresh OS account and state for a new owner.

If you are upgrading an experimental installation with a pre-existing `tools_group_id`, add its trusted `group_tools_url` to the private TOML before launching. To disable the old grant, remove `tools_group_id`, `group_tools_url` and `tools_namespace` together. Run `scripts/start --shared --voice` to enable speech explicitly.

For upgrades, save the current commit ID and back up private state outside the checkout. Wait for the queue to drain. Test a clean checkout, stop the old frontend, install dependencies and run `scripts/check` and `bin/tg-bot check` before enabling the new service. To roll back, stop the new process and start the previous checkout with its original environment and compatible state. Leave model servers alone throughout.

## Group-only mode

Use [the launch commands](../README.md#first-run) for normal setup. For manual enrollment, stop the private bot after pairing, run `bin/tg-bot group` and start `bin/tg-bot group-run`. The group runner rejects private configurations. Reinstall a stopped service after changing mode so its launcher matches the saved policy.

- **Binding admins** are optional. With the service stopped, set `bind_admin_ids` in the private TOML file to a list of positive Telegram user IDs. The default is `[]`. Restart the service. Each listed account can use the same one-time command as the owner. The first successful binding consumes the code for everyone. This grants no Telegram moderation rights, private access or ability to change the bound group. To revoke a pending delegation, remove the ID while stopped and restart.
- **Before binding** the bot is silent except for a successful enrollment. If you lose the command, stop the service, run `bin/tg-bot group` again and start it. The previous code expires.
- **After binding** verify that `/model@YourBot` works in the group and that the same command in a private chat is ignored. The group has its own menu. The model picker shows the most recent discovery snapshot. Allow around 20 seconds after a backend starts.
- **Replacing a group** requires fresh enrollment, including after a migration to a different numeric ID. Stop the poller. Use a fresh private `TG_CODE_DIR` and repeat `scripts/start --shared` or `scripts/start --group` with the same dedicated token. Reapply trusted endpoint and tool options. Never copy old group IDs, tool grants, namespaces, controls or offsets. Retire the old private configuration securely.
- **Separate mode** holds up to 128 member controllers in memory with one outstanding job per sender. Base chat turns start fresh. Opting into a group tool service also enables per-member chat history and advanced controls. The external swarm workspace is group-wide.
- **Shared mode** allows up to 12 waiting jobs. `/stop` cancels the current one. `/delete` opens the conversation picker. Deleting the current chat cancels its pending turns and discards local transcripts, retry state and unsent deliveries. It leaves Telegram posts intact. Up to eight conversations with 12 recent exchanges each are held in memory. Actual context sent to the model can be shorter.
- **Persistent settings** live in `group-controls.json` alongside `group-offset`. They include the group ID, selected model key, reasoning preferences and tool choices. A restart clears chats, pending work and media cards. The user service never stores tokens in its unit file.

## Backend stop hook

After your own launcher stops a model, it can call the following command to clear an active group frontend. Use the same OS account that owns the systemd user unit.

```bash
/path/to/telegram-ai-frontend/bin/tg-bot forget
```

The hook checks the unit's active state and group runner, then restarts the frontend's control group, including any speech workers. It leaves inactive services stopped and refuses private runners. A nonzero exit means cleanup was not confirmed. Set `TG_KEEP_CHATS=1` to skip cleanup. The hook also honors `DS_KEEP_CHATS=1` when `TG_KEEP_CHATS` is unset. For a `ds-server` wrapper, put the hook in its explicit `stop` path. Keep the restart or model-switch path separate if conversations should continue.

This is an explicit opt-in. Discovery and model load or unload events never trigger deletion. For a foreground group bot, stop and relaunch the process to clear its memory. This does not remove saved private agent chats, external tool data, GPU server logs, or Telegram messages.

## Release checks

```bash
scripts/start --test
.venv/bin/python tests/smoke_start.py
scripts/start --check
```

The first command installs dependencies and runs the offline suite. The second starts temporary loopback fixtures and launches a new shared bot in a disposable home. It verifies pairing, the group boundary, model discovery and multipart delivery. The third reads your configured API catalogs. No real Telegram messages or inference requests are sent.

For the optional speech check, first [install the speech assets](voice.md). Run the following with the path to that trusted installation. This test uses the actual speech worker and a local fixture for Telegram and the chat model.

```bash
TG_SPEECH_DIR="$HOME/.local/share/telegram-ai-frontend/speech-v1" .venv/bin/python tests/smoke_start.py --voice
```

## Private smoke test

1. Open `/model`. Verify model IDs and ports. Select a chat endpoint and send a short message. Check final delivery even if the Telegram client lacks draft support.
2. Use `/status`. A generic server can serve chat without exposing throughput counters.
3. Send `/swarm List two independent checks for a CSV import`. Expect a planning message, worker progress and one combined answer.
4. With a compatible ComfyUI server, use a simple landscape prompt for FLUX or an abstract animation for H3. Verify size, locked seed and original file delivery. Real renders consume GPU time.
5. When an operator next changes a backend, check the notification and try the old picker. An expired choice should refresh the list. Verify that the frontend stayed up and did not send the old prompt to a new endpoint.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Empty picker | Run `bin/tg-bot check`. Confirm a loopback API is reachable in the same network namespace and the URL has the expected suffix. |
| Duplicate model names | Compare ports. A recorder and its upstream can both expose the same ID. |
| Chat works but tools fail | Verify tool calling support and the optional local tool server. Leave coding tools disabled for plain chat. |
| Media model missing | Compare the exact name in `UNETLoader` and the identifying nodes with [the connector guide](connectors.md). |
| Render fails after selection | Inspect the server error for a missing encoder, VAE, adapter or node. Try the base workflow with optional features disabled. |
| No backend notification | The initial list is silent. Two stable observations are required. Check `notify_changes` and use Rescan for an immediate read. |
| Stale card after restart | Cards, results and jobs are in memory. Reopen the controller and submit a new card. |
| Telegram conflict or no delivery | Check for a second poller, an existing webhook or an unpaired account. Keep service logs private. |

## Data locations

- `~/.config/telegram-ai-frontend/config.toml` holds the bot token and pairing state. `state.json` beside it stores the poll offset, selected endpoints, working directory, session ID and controller preferences.
- `~/.local/state/telegram-ai-frontend/` holds profile-specific chats and coding job logs. A conversation carried across profiles may have copies in multiple folders.
- Chat mode sends photos as image parts. Saved chat sessions replace inline images with text markers. Text file contents can be retained in history. Coding mode can save photos under `~/.cache/telegram-ai-frontend/photos/` and files in the working directory.
- Telegram, recording proxies, model servers and ComfyUI control their own retention. Deleting local chat history cannot erase those copies or files saved to the working directory.

## Optional terminal client

The terminal coding client shares the agent core. It has its own tool permissions and can access the host even when Telegram coding tools are disabled. Run only in a trusted workspace.

```bash
.venv/bin/python -m pip install -r requirements/terminal.txt
CODE_PROFILE=qwen .venv/bin/python frontend/agent.py --help
```
