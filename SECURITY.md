# Security and privacy

Run one trusted operator account, one private chat or one designated group, and trusted local inference servers. Run it under a dedicated, unprivileged account. Keep it away from production credentials, other users' data and privileged container sockets.

## Before pairing

- Create a dedicated bot token. Enter it at the `scripts/start` prompt or use a mode-0600 file outside the checkout via `TG_TOKEN_FILE`. Avoid terminal recording during enrollment. Keep the TOML file, pairing code, logs and backups private. The first private account presenting the pairing code becomes the owner. Rotate the token through BotFather if it leaks.
- Run one poller per token. The frontend uses outgoing connections. It needs no public webhook or incoming firewall exception.
- A local model does not make Telegram a private transport. Prompts, uploaded files, replies, diagnostics and generated media can reach Telegram. Avoid sending secrets.
- On a shared host, consider `detect_gpu = false`, explicit endpoints and an empty `scan_ports` list. Loopback ports can be reused by other processes. Discovery does not authenticate the service. Select only endpoints you trust. Chat context carries across manual selections.

## Group access

The local enrollment command stores a hash of a random code. Until the paired Telegram user or an explicitly configured binding admin sends the addressed command in a group or supergroup, no prompts are accepted. The controller saves the exact numeric chat ID and clears the hash before accepting work. Replaying the command, forwarding it, changing the group title or inviting the bot elsewhere cannot grant access. All private chats are ignored, including the owner's. Anonymous senders, channel posts and other bots cannot prompt.

Treat membership as permission to consume inference capacity and see the group's prompts, reasoning previews, media, available models, ports and backend notifications. Review invite links and group membership. Keep Telegram privacy mode on. The group controller rejects private coding tools and never loads the paired user's private agent.

- **Separate controls** scope model selections, jobs and media cards to the sender. Group members can still read what appears in Telegram.
- **Shared controls** let every member continue the same chat, change the model, adjust tools and effort, export or delete conversations, retry an answer, stop work and operate shared media cards. Enable this only in a trusted group. Start a new conversation before switching to a backend that should not see previous turns.
- **Voice** sends recordings through Telegram. Local CPU workers use pipes. Transcripts enter shared history, retry state, model inputs, chat titles and exports. Speech recognition can be wrong. Verify consequential instructions in text.
- **External tools** require an explicit loopback URL and the exact bound group. Granting access makes all eight supported functions offered by that service available to members. The Telegram switches are preferences. Restrict capabilities on the service itself. Use a separate sandbox for code, restrict network destinations, isolate browser state and keep secrets out of tool responses. External pages, model text and tool responses are untrusted. Never give the tool service a privileged host socket.

`/delete` clears one local shared conversation and revokes unsent replies. A service restart clears group memory, queued work and speech workers. Neither action removes messages from Telegram, copies held by other members, previously submitted requests, shared swarm storage, or logs and files retained by tools, inference servers or ComfyUI. An upload already in flight can complete. Stop the poller before changing policy or restoring backups. Restoring a private configuration can reopen private access with a generic runner.

## Private tools and permissions

`coding_tools = false` is the Telegram default. Plain chat and `/swarm` do not need host access. Plain chat accepts photos and UTF-8 documents. It does not execute shell shortcuts or expand host file mentions.

Enabling `coding_tools` grants the paired account substantial control over the OS account. It enables file reads, file uploads to the working directory, persistent memory, coding tools, subagents and direct shell commands via `!command`. The shell shortcut runs directly. The agent's default permission prompts apply to model-requested edits and commands. Some reads and external lookups do not prompt. The bypass mode suppresses confirmations. The working directory is not an access boundary. Treat model replies, web results, uploaded files and repository instructions as untrusted.

When enabled, the coding agent can discover a separate local tool API on port 8400. Review that service before using it. Neither the user service nor the terminal client is a sandbox. Use an isolated account or VM for coding work and avoid passwordless administrative privileges.

## Reporting

Do not put tokens, prompts, user IDs, chat screenshots, real server logs or model files in a public issue. Report sensitive findings to the maintainer privately. Share a minimal synthetic reproduction, the commit ID and relevant component names.
