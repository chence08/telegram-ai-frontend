# Working in this repository

Read [README.md](README.md), [the architecture](docs/architecture.md) and [SECURITY.md](SECURITY.md) first. Private and group-only modes are mutually exclusive. Model loading, GPU scheduling, server cleanup and the operator's external swarm stack live outside this checkout.

## Invariants

- Preserve endpoint identity across discovery and reordering. Never route an existing conversation to another model solely because its server went away.
- Keep polling, queued work and Telegram delivery independent. The worker owns inference. Model selection must respect active jobs, uploads and permission prompts.
- Gate every group update before dispatch. Scope controls and cancellation to the sender. Group mode must never instantiate the private agent or expose stored chats. Cover both allowed and denied paths in `tests/test_group.py`.
- Keep chat-only mode free of host tools. Every new tool path must consider unsolicited model tool calls, stale callbacks and the default disabled state.
- Keep ComfyUI operations scoped to the submitted prompt. Avoid global interrupt, queue clearing and server lifecycle calls.
- Use synthetic fixtures. Keep tokens, host names, private workflows, media, model files and runtime state out of fixtures, examples, screenshots and Git history.

## Navigation and checks

Read [CONTRIBUTING.md](CONTRIBUTING.md) for the local workflow. The profile table and request options live in `frontend/profiles.py`. Discovery is in `frontend/discovery.py`. Prompt cards and graphs live in `frontend/tg_comfy.py` and `frontend/comfy_client.py`. Start with the matching test in `tests/`.

Run `scripts/check` and `ruff check frontend tests` after changes. Run `git diff --check` before handing off. A normal test run requires no live Telegram calls or GPU. Report any untested live paths and significant changes to data retention or privileges.
