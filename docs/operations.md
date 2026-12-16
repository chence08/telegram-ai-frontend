# Running the frontend

## Startup and upgrades

Use Python 3.12 on Linux. Start with the [first run](../README.md#first-run). The launcher resolves the checkout relative to itself. `TG_PY` overrides the default `.venv/bin/python`. `TG_CODE_DIR` overrides the private configuration directory. Set both before installing the service if required.

| Action | Command |
| --- | --- |
| Inspect local APIs without a token | `bin/tg-bot check` |
| Verify a token and issue a fresh pairing code | `bin/tg-bot setup` |
| Run interactively | `bin/tg-bot run` |
| Create and start the optional systemd user service | `bin/tg-bot install` |
| Inspect or follow the service | `bin/tg-bot status` or `bin/tg-bot logs` |
| Apply configuration changes | `bin/tg-bot restart` |
| Stop polling and disable automatic startup | `bin/tg-bot disable` |

Only one poller can use a token. Stop the foreground bot before using systemd. The user service follows the user manager's lifetime. Reinstall after moving the checkout or changing the environment path. Re-running setup resets the paired chat. Keep the same trusted owner or use a fresh OS account and state for a new owner.

For upgrades, save the current commit ID and back up private state outside the checkout. Wait for the queue to drain. Test a clean checkout, stop the old frontend, install dependencies and run `scripts/check` and `bin/tg-bot check` before enabling the new service. To roll back, stop the new process and start the previous checkout with its original environment and compatible state. Leave model servers alone throughout.

## Group-only mode

Follow [the group setup steps](../README.md#use-one-group-exclusively). Stop the process before running `bin/tg-bot group`. A running process holds its previous policy in memory. Reinstall the stopped service to pin its launcher to `group-run`, which refuses a private configuration. Keep the Telegram token, owner ID, binding hash and group ID in the private configuration directory.

- **Binding admins** are optional. With the service stopped, set `bind_admin_ids` in the private TOML file to a list of positive Telegram user IDs. The default is `[]`. Restart the service. Each listed account can use the same one-time command as the owner. The first successful binding consumes the code for everyone. This grants no Telegram moderation rights, private access or ability to change the bound group. To revoke a pending delegation, remove the ID while stopped and restart.
- **Before binding** the bot is silent except for a successful enrollment. If you lose the command, stop the service, run `bin/tg-bot group` again and start it. The previous code expires.
- **After binding** verify that `/model@YourBot` works in the group and that the same command in a private chat is ignored. The group has its own menu. The model picker shows the most recent discovery snapshot. Allow around 20 seconds after a backend starts.
- **To replace a group** stop the service and back up the TOML file privately. Remove `group_id`, `bind_hash` and `group_only` together while stopped. Keep the paired owner and token. Run `bin/tg-bot group` immediately, then `bin/tg-bot group-run` or reinstall the service and repeat enrollment. A group upgrade that changes the numeric ID also requires enrollment. Never run a private poller during recovery.
- **Capacity and state** one worker processes up to 12 waiting jobs, with at most one outstanding job per sender. The last 128 member sessions are held in memory. Restarting clears selections, cards and jobs. Only the shared polling offset is stored in `group-offset` beside the configuration. Private sessions stay separate. A running chat request may finish on the server after cancellation. The client drops its answer.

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
