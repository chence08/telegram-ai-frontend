"""Offline bilingual Telegram notes. All decoders and inference run on the job worker."""

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = (
    Path(os.environ.get("TG_SPEECH_DIR") or "~/.local/share/telegram-ai-frontend/speech-v1")
    .expanduser()
    .resolve()
)
ASR = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
TTS = "kokoro-multi-lang-v1_1"
ENGINE = Path(__file__).with_name("speech_cpu.py")
FFMPEG = [
    shutil.which("ffmpeg") or "/usr/bin/ffmpeg",
    "-hide_banner",
    "-loglevel",
    "error",
    "-nostdin",
    "-threads",
    "1",
    "-protocol_whitelist",
    "pipe",
]
MAX_SECONDS = 120
MAX_BYTES = 20 * 1024 * 1024
WELCOME = (
    "🎙 Reply to this message with an English or Mandarin voice note (up to two minutes). "
    "You'll get a voice note and a full text reply. The transcript joins the shared chat.\n\n"
    "请直接回复这条消息，发送两分钟以内的普通话或英语语音。我会用相应的语言回复语音和文字。转写内容会加入群聊上下文。"
)
UNREADABLE = (
    "I couldn't understand that recording. Try a clearer voice note or send text. 没听清，请重录或发送文字。"
)
TOO_LONG = "Please keep voice notes under two minutes and 20 MB. 语音请控制在两分钟和 20 MB 以内。"


def available():
    """Check locally installed components without loading either model."""
    return (
        os.access(FFMPEG[0], os.X_OK)
        and os.access(ROOT / "env/bin/python", os.X_OK)
        and (ROOT / "models" / ASR / "model.int8.onnx").is_file()
        and (ROOT / "models" / TTS / "model.onnx").is_file()
    )


class SpeechError(Exception):
    pass


@dataclass(frozen=True)
class Clip:
    file_id: str


def check_note(note):
    if note.get("duration", 0) > MAX_SECONDS or note.get("file_size", 0) > MAX_BYTES:
        raise SpeechError(TOO_LONG)
    if not note.get("file_id"):
        raise SpeechError(UNREADABLE)
    return Clip(note["file_id"])


def language(text):
    return "zh" if re.search(r"[\u3400-\u9fff]", text) else "en"


def _run(cmd, data, cancel, seconds):
    if cancel.is_set():
        raise InterruptedError
    # Avoid inheriting tokens or shared agent settings. No audio or prompts in argv/logs.
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(Path.home()),
        "LANG": "C.UTF-8",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "4",
        "MKL_NUM_THREADS": "1",
    }
    with subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, close_fds=True
    ) as proc:
        deadline = time.monotonic() + seconds
        try:
            while True:
                if cancel.is_set():
                    raise InterruptedError
                if time.monotonic() > deadline:
                    raise TimeoutError
                try:
                    out, _ = proc.communicate(input=data, timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    data = None
            if cancel.is_set():
                raise InterruptedError
            if proc.returncode or not out:
                raise SpeechError(UNREADABLE)
            return out
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def _engine(task):
    return [str(ROOT / "env/bin/python"), "-I", "-B", str(ENGINE), task, str(ROOT)]


def transcribe(data, cancel):
    if len(data) > MAX_BYTES:
        raise SpeechError(TOO_LONG)
    if data.startswith(b"OggS"):
        fmt = "ogg"
    elif data[4:8] == b"ftyp":
        fmt = "mov"
    elif data.startswith(b"ID3") or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224):
        fmt = "mp3"
    else:
        raise SpeechError(UNREADABLE)
    pcm = _run(
        FFMPEG
        + [
            "-f",
            fmt,
            "-i",
            "pipe:0",
            "-map",
            "0:a:0",
            "-t",
            str(MAX_SECONDS + 1),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "f32le",
            "pipe:1",
        ],
        data,
        cancel,
        18,
    )
    if len(pcm) > (MAX_SECONDS + 0.5) * 16000 * 4:
        raise SpeechError(TOO_LONG)
    if len(pcm) < 0.15 * 16000 * 4:
        raise SpeechError(UNREADABLE)
    result = json.loads(_run(_engine("recognize"), pcm, cancel, 65))
    text, lang = result["text"].strip(), result["language"]
    if not text or lang not in ("zh", "en"):
        raise SpeechError(UNREADABLE)
    return text, lang


def synthesize(answer, lang, cancel):
    from voice_text import spoken_text

    return synthesize_text(spoken_text(answer, lang), lang, cancel)


def synthesize_text(text, lang, cancel):
    """Encode already prepared speech without requiring Telegram renderer dependencies."""
    if not text or lang not in ("zh", "en"):
        raise SpeechError(UNREADABLE)
    pcm = _run(_engine("speak") + [lang], text.encode(), cancel, 90)
    ogg = _run(
        FFMPEG
        + [
            "-f",
            "f32le",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-c:a",
            "libopus",
            "-b:a",
            "32k",
            "-application",
            "voip",
            "-f",
            "ogg",
            "pipe:1",
        ],
        pcm,
        cancel,
        20,
    )
    if not ogg.startswith(b"OggS") or b"OpusHead" not in ogg[:100]:
        raise SpeechError(UNREADABLE)
    return ogg
