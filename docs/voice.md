# English and Mandarin voice notes

Voice is optional in a shared group. A member can reply to any bot message with a recording, or send `/voice` to get a reply prompt. A typed question such as `/voice How do tides work?` also gets a spoken answer. A regular text prompt gets a text answer. The bot handles recorded notes only.

## Install and enable

Use Linux with Python 3.12, the Python venv module, and FFmpeg with the `libopus` encoder on your path. On Debian and Ubuntu, the package for FFmpeg is `ffmpeg`. Allow about 2 GiB of free disk space. Review the [model terms](#model-terms) before installing.

From the repository root, run the following as the unprivileged account that will run the bot. Stop any existing poller using the same token first.

```bash
scripts/start --shared --voice
```

The installer downloads about 504 MiB of model archives and installs binary Python wheels in a separate environment. It verifies the archive sizes and SHA-256 digests, extracts each model into a temporary directory and publishes the completed directory. On interruption, repeat the command to reuse verified downloads and resume partial downloads where the server supports it. If verification fails, investigate the upstream release before changing a digest.

Before the bot starts, the installer synthesizes two sample questions, encodes them as Ogg Opus and transcribes the results. It checks both detected languages without contacting Telegram or the chat model. Follow the pairing and group enrollment prompts on first use. Choose a chat model in `/model` if needed. A media card cannot take voice input.

The service uses `~/.local/share/telegram-ai-frontend/speech-v1` by default. To use another private location, export `TG_SPEECH_DIR` as an absolute path for both the installer and the bot. Keep the directory outside the checkout and writable only by the bot account. It contains executable dependencies. Run `scripts/start --no-voice` to turn off voice in the saved configuration. The installed models remain available for later use.

## Test or stage an installation

```bash
# Install and test speech independently of Telegram and the frontend environment.
PYTHON=python3.12 scripts/install-voice

# Test the installed models entirely offline. No credentials or GPU required.
scripts/install-voice --check
```

Both commands use the same runtime as the bot. If a service fails but these checks pass, compare the service user's home directory, `PATH` and `TG_SPEECH_DIR` with your shell. If a directory was manually edited or damaged, move the affected model directory aside while the bot is stopped. Rerunning the installer extracts a fresh copy from the verified archive. A missing wheel usually means the interpreter or platform differs from those supported by the pinned packages.

## What gets shared

- The bot accepts notes up to two minutes and 20 MiB. It uses the dominant detected language for English or Mandarin replies. Mixed languages and noisy recordings can cause mistakes.
- Local CPU workers process audio through pipes. The selected model receives the transcript, which joins the group's shared history and can appear in chat titles and exports. Enabled tools may receive parts of the request. Verify important details before acting on spoken instructions.
- Members receive the full written answer. Audio uses a short prose excerpt for long answers and skips links, tables, code blocks, tool annotations and reasoning. A failed voice reply leaves the written answer available.
- `/stop` cancels the current request. Use `/delete` and choose **Delete** to discard a conversation's local history, retries and pending replies. A request already handed to Telegram can still arrive. Telegram messages, exported copies and any logs kept by separate model or tool servers follow their own retention policies.

## Model terms

This project downloads the speech assets on demand. Review the upstream terms for your intended deployment and any redistribution.

| Component | Source and terms |
| --- | --- |
| Speech recognition | [SenseVoice Small, int8 conversion](https://k2-fsa.github.io/sherpa/onnx/sense-voice/pretrained.html). The [model card](https://huggingface.co/FunAudioLLM/SenseVoiceSmall) lists a model-specific license. Read the [FunASR model agreement](https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE). |
| Speech synthesis | [Kokoro v1.1-zh conversion](https://k2-fsa.github.io/sherpa/onnx/tts/all/Chinese-English/kokoro-multi-lang-v1_1.html). The [model card](https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh) lists Apache 2.0. The worker selects speaker 0 for English and speaker 3 for Mandarin. |
| Execution | [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx), [NumPy](https://numpy.org/) and the host's [FFmpeg build](https://ffmpeg.org/legal.html). Check component licenses before bundling a runtime. |

The [installer](../scripts/install-voice) records the upstream release names, pinned package versions and SHA-256 digests. To upgrade, verify each release independently, review its license and file layout, and repeat both the offline suite and the bilingual smoke test.
