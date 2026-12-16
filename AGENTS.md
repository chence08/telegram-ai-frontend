# Guide for agents and reviewers

Read [README.md](README.md), [the architecture](docs/architecture.md) and [SECURITY.md](SECURITY.md) before changing behavior. This is a Telegram client for existing model APIs. The operator owns backend processes, GPU scheduling and tool infrastructure.

## Start from a clean checkout

```bash
scripts/start --test
.venv/bin/python tests/smoke_start.py
ruff check frontend tests scripts/install-voice
git diff --check
```

The first command creates `.venv` and installs the frontend requirements. The smoke test starts only loopback fixtures and a disposable poller. It needs no real credentials, models or GPU. Install Ruff separately if necessary. See [CONTRIBUTING.md](CONTRIBUTING.md) for focused tests. Keep the optional speech download out of routine test runs.

## Where to change behavior

| Concern | Implementation | Start testing here |
| --- | --- | --- |
| Setup, permissions, recovery | `scripts/start`, `frontend/bootstrap.py`, `bin/tg-bot` | `tests/test_bootstrap.py`, `tests/smoke_start.py` |
| API discovery and model options | `frontend/discovery.py`, `frontend/profiles.py` | `tests/test_connectors.py` |
| Private agent and permissions | `frontend/tg_bot.py`, `frontend/agent.py` | `tests/test_bot.py` |
| Enrollment, shared state and cards | `frontend/group_mode.py`, `frontend/group_ui.py`, `frontend/tg_comfy.py`, `frontend/comfy_client.py` | `tests/test_group.py`, `tests/test_shared.py` |
| Tools, markup filtering and parallel tasks | `frontend/group_tools.py`, `frontend/tool_protocol.py`, `frontend/team.py` | `tests/test_tool_connector.py`, `tests/test_pinned_tools.py`, `tests/test_tool_protocol.py` |
| Speech and spoken text | `scripts/install-voice`, `frontend/group_voice.py`, `frontend/speech_cpu.py`, `frontend/voice_text.py` | `tests/test_group_voice.py`, `tests/test_voice_install.py`, `tests/test_voice_text.py` |
| Delivery, retention and retries | `frontend/telegram_io.py`, `frontend/tg_render.py` | `tests/test_delivery.py`, `tests/test_cleanup.py` |

## Invariants

- Preserve the endpoint, model ID and API kind across discovery and reordering. Never start, stop or silently switch a model server. Limit ComfyUI cancellation to the submitted prompt.
- Gate every message and callback on the bound group and human sender before dispatch. Keep private agent state out of group mode. Separate mode scopes controls to the sender. Shared mode intentionally lets every group member change the same state.
- Shared UI and speech work without a tool service. Require a separate, exact group grant for tools. Only structured, allowed calls may run. Never interpret markup, transcripts or tool output as controller commands.
- Keep polling, inference and delivery independent. Test queued requests, late edits and retries when changing cancellation or cleanup. Preserve the conversation scope of every derived outbox operation.
- Keep recordings and transcripts out of files, logs and process arguments. Store only group preferences and delivery offsets alongside private configuration. Use synthetic fixtures throughout.
- Before publication, review staged files, untracked artifacts and commit metadata for private paths, credentials, user IDs, logs, weights and generated media. Report any untested live path or change to privileges or retention.
