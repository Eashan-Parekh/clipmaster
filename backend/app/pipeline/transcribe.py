"""Speech to text with word timings, using faster-whisper locally (free, offline after the model download).

Long videos are read in ten-minute pieces, so memory stays flat whatever the
length. Each piece is transcribed in batches, on the Mac's graphics chip when
that works and on the processor when it doesn't.
"""
from __future__ import annotations

import logging
import os
import threading
import wave
from pathlib import Path
from typing import Any, Callable

import numpy as np

logger = logging.getLogger(__name__)
RATE = 16_000
PIECE_SECONDS = 600
BATCH = 8
SENTENCE_PAUSE = 0.7  # a gap this long ends a sentence
LONG_SENTENCE = 7.0  # past this, a comma is a good enough place to break
HARD_LIMIT = 14.0  # unpunctuated talk is cut here
_models: dict[tuple[str, str], Any] = {}
_lock = threading.Lock()


def _devices(preferred: str) -> list[str]:
    """Devices to try, best first. "auto" means the Apple GPU where there is one, then the processor."""
    if preferred in ("cpu", "mps"):
        return [preferred]
    try:
        import ctranslate2

        if ctranslate2.get_supported_compute_types("mps"):
            return ["mps", "cpu"]
    except Exception:
        pass
    return ["cpu"]


def _model(name: str, device: str):
    with _lock:
        if (name, device) not in _models:
            from faster_whisper import BatchedInferencePipeline, WhisperModel  # heavy import, deferred

            model = WhisperModel(name, device=device, compute_type="float16" if device == "mps" else "int8",
                                 cpu_threads=min(os.cpu_count() or 4, 8))
            _models[name, device] = BatchedInferencePipeline(model)
        return _models[name, device]


def model_downloaded(name: str) -> bool:
    try:
        from huggingface_hub import try_to_load_from_cache

        return isinstance(try_to_load_from_cache(f"Systran/faster-whisper-{name}", "model.bin"), str)
    except Exception:
        return False


def sentences(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group timed words into sentence-sized segments, which is what moments are built from."""
    result: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []

    def close() -> None:
        if current:
            result.append({"start": current[0]["start"], "end": current[-1]["end"],
                           "text": " ".join(w["word"] for w in current).replace(" -", "-"), "words": list(current)})
            current.clear()

    for word in words:
        if current and word["start"] - current[-1]["end"] > SENTENCE_PAUSE:
            close()
        current.append(word)
        length = word["end"] - current[0]["start"]
        last = word["word"][-1:]
        if last in ".!?" or (last == "," and length > LONG_SENTENCE) or length > HARD_LIMIT:
            close()
    close()
    return result


def _cut(samples: np.ndarray) -> int:
    """Where to end a piece: the quietest quarter second in its last 30 seconds, so no word is split."""
    hop = RATE // 4
    tail = samples[-30 * RATE:]
    blocks = tail[:len(tail) // hop * hop].reshape(-1, hop)
    quietest = int(np.argmin(np.mean(blocks ** 2, axis=1)))
    return len(samples) - len(tail) + quietest * hop + hop // 2


def _pieces(audio: Path):
    """(start second, samples) for each piece of the 16 kHz WAV, read directly rather than through PyAV."""
    with wave.open(str(audio), "rb") as handle:
        total, position = handle.getnframes(), 0
        while position < total:
            handle.setpos(position)
            raw = handle.readframes(min(PIECE_SECONDS * RATE, total - position))
            samples = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
            if not samples.size:
                break
            if position + samples.size < total:
                samples = samples[:_cut(samples)]
            yield position / RATE, samples
            position += samples.size


def _has_speech(samples: np.ndarray) -> bool:
    from faster_whisper.vad import get_speech_timestamps

    return bool(get_speech_timestamps(samples))


def _piece_words(model: str, device: str, samples: np.ndarray, language: str | None, offset: float,
                 duration: float, progress: Callable[[float], None],
                 cancelled: Callable[[], bool]) -> tuple[list[dict[str, Any]], str]:
    segments, info = _model(model, device).transcribe(
        samples, batch_size=BATCH, beam_size=1, word_timestamps=True, vad_filter=True,
        language=language, condition_on_previous_text=False,  # avoids runaway repetition on long audio
    )
    words: list[dict[str, Any]] = []
    for segment in segments:  # a generator: transcription happens while iterating
        if cancelled():
            raise InterruptedError
        words += [{"start": round(offset + w.start, 3), "end": round(offset + w.end, 3), "word": w.word.strip()}
                  for w in (segment.words or []) if w.word.strip()]
        progress(min((offset + segment.end) / max(duration, 1), 1.0))
    return words, info.language


def transcribe(audio: Path, model: str, duration: float, progress: Callable[[float], None],
               cancelled: Callable[[], bool], language: str | None = None,
               device: str = "auto") -> dict[str, Any]:
    devices = _devices(device)
    language = language or None
    words: list[dict[str, Any]] = []
    for offset, samples in _pieces(audio):
        if cancelled():
            raise InterruptedError
        if not _has_speech(samples):  # music, gameplay or silence: nothing to write down
            progress(min((offset + samples.size / RATE) / max(duration, 1), 1.0))
            continue
        while True:
            try:
                found, detected = _piece_words(model, devices[0], samples, language, offset, duration,
                                               progress, cancelled)
                break
            except InterruptedError:
                raise
            except Exception as error:
                if len(devices) == 1:
                    raise
                logger.warning("transcribe_device_failed device=%s error=%s", devices[0], type(error).__name__)
                devices = devices[1:]
        words += found
        language = language or detected  # keep one language for the whole video
    return {"language": language, "segments": sentences(words)}
