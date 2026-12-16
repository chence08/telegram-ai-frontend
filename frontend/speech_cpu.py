"""Short-lived CPU worker. Raw PCM in for ASR, raw PCM out for speech."""

import collections
import json
import os
import re
import sys
from pathlib import Path

import numpy as np
import sherpa_onnx as so

ROOT = Path(sys.argv[2]) / "models"
ASR = ROOT / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
KOKORO = ROOT / "kokoro-multi-lang-v1_1"


def segments(audio):
    # Cut long notes near quiet points to stay within SenseVoice's short utterances.
    while len(audio) > 26 * 16000:
        region = audio[17 * 16000 : 24 * 16000].reshape(-1, 1600)
        end = 17 * 16000 + int(np.argmin(np.mean(region**2, axis=1))) * 1600 + 800
        yield audio[:end]
        audio = audio[end:]
    yield audio


def recognize(samples):
    engine = so.OfflineRecognizer.from_sense_voice(
        model=str(ASR / "model.int8.onnx"),
        tokens=str(ASR / "tokens.txt"),
        num_threads=4,
        provider="cpu",
        use_itn=True,
        language="auto",
    )
    languages = collections.Counter()
    sentences = []
    for part in segments(samples):
        if not len(part) or np.max(np.abs(part)) < 0.003:
            continue
        stream = engine.create_stream()
        stream.accept_waveform(16000, part)
        engine.decode_stream(stream)
        result = stream.result
        text = re.sub(r"<\|[^|>]+\|>", "", result.text).strip()
        if not text or not any(c.isalnum() for c in text):
            continue
        lang = result.lang.strip("<|>").lower()
        if lang not in ("zh", "en"):
            lang = "zh" if re.search(r"[\u3400-\u9fff]", text) else "en"
        languages[lang] += len(part)
        sentences.append(text)
    language = languages.most_common(1)[0][0] if languages else ""
    return json.dumps({"language": language, "text": " ".join(sentences)}, ensure_ascii=False).encode()


def speak(text, lang):
    assert lang in ("en", "zh")

    def files(*names):
        return ",".join(str(KOKORO / n) for n in names)

    config = so.OfflineTtsConfig(
        model=so.OfflineTtsModelConfig(
            kokoro=so.OfflineTtsKokoroModelConfig(
                model=files("model.onnx"),
                voices=files("voices.bin"),
                tokens=files("tokens.txt"),
                lexicon=files("lexicon-us-en.txt", "lexicon-zh.txt"),
                data_dir=files("espeak-ng-data"),
                dict_dir=files("dict"),
            ),
            provider="cpu",
            num_threads=4,
        ),
        rule_fsts=files("phone-zh.fst", "date-zh.fst", "number-zh.fst") if lang == "zh" else "",
        max_num_sentences=1,
    )
    engine = so.OfflineTts(config)
    audio = engine.generate(text=text, sid=3 if lang == "zh" else 0, speed=1.0)
    assert audio.sample_rate == 24000
    samples = np.asarray(audio.samples, dtype="<f4")
    if samples.size < 2400 or not np.isfinite(samples).all() or np.max(np.abs(samples)) < 0.001:
        raise ValueError("No usable speech")
    return samples.tobytes()


if __name__ == "__main__":
    # Separate the binary result from any native library diagnostics.
    with os.fdopen(os.dup(1), "wb") as result:
        os.dup2(2, 1)
        if sys.argv[1] == "recognize":
            result.write(recognize(np.frombuffer(sys.stdin.buffer.read(), dtype="<f4")))
        elif sys.argv[1] == "speak":
            result.write(speak(sys.stdin.buffer.read().decode(), sys.argv[3]))
        else:
            sys.exit(2)
