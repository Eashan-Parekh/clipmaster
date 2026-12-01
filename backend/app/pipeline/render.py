"""Render a 1080x1920 short: vertical framing, a headline, and word-by-word captions.

Frames are decoded by ffmpeg, framed and captioned here with NumPy and Pillow,
and piped back to ffmpeg for hardware H.264 encoding (VideoToolbox on a Mac).
The output follows Instagram Reels, TikTok and YouTube Shorts specs: H.264,
AAC 48 kHz, 30 fps, moov atom first, loudness normalised to -14 LUFS.
"""
from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from app.pipeline.framing import Framing
from app.pipeline.media import MediaError, ffmpeg

logger = logging.getLogger(__name__)
WIDTH, HEIGHT, FPS = 1080, 1920, 30
CAPTION_Y = 0.70  # caption centre, as a fraction of the height
HOOK_Y = 0.09  # below the apps' top bar, clear of most heads
MAX_SOURCE_WIDTH = 3414  # 1920 tall at 16:9: no output pixel needs more than this
HARDWARE = ["-c:v", "h264_videotoolbox", "-b:v", "9M", "-maxrate", "14M"]
SOFTWARE = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-maxrate", "14M", "-bufsize", "28M"]
# The Mac's encoder now and then refuses a session when several are busy, so it gets a second try.
# The processor takes over if it still fails, or where there is no hardware encoder.
ENCODERS = (HARDWARE, HARDWARE, SOFTWARE)
MAX_CHUNK_WORDS = 3
ACTIVE = (255, 225, 64)
WHITE = (255, 255, 255)


# ---------------------------------------------------------------- captions


@dataclass
class Chunk:
    start: float
    end: float
    words: list[dict[str, Any]]


def chunk_words(words: list[dict[str, Any]], max_words: int = MAX_CHUNK_WORDS, max_chars: int = 16) -> list[Chunk]:
    """Group words into short on-screen phrases, breaking at pauses and punctuation."""
    merged: list[dict[str, Any]] = []
    for word in words:  # Whisper splits "drive-thru" and "that's" into pieces: join them back up
        text = word["word"].strip()
        if merged and (text[:1] in "-'’" or not any(ch.isalnum() for ch in text)):
            merged[-1] = {**merged[-1], "word": merged[-1]["word"] + text, "end": word["end"]}
        elif text:
            merged.append({**word, "word": text})
    chunks: list[Chunk] = []
    current: list[dict[str, Any]] = []
    for word in merged:
        if current:
            text = " ".join(w["word"] for w in current + [word])
            pause = word["start"] - current[-1]["end"]
            if len(current) >= max_words or len(text) > max_chars or pause > 0.6 or current[-1]["word"][-1:] in ".!?,":
                chunks.append(Chunk(current[0]["start"], current[-1]["end"], current))
                current = []
        current.append(word)
    if current:
        chunks.append(Chunk(current[0]["start"], current[-1]["end"], current))
    for this, following in zip(chunks, chunks[1:]):  # hold each phrase until the next, across short gaps
        if following.start - this.end < 0.5:
            this.end = following.start
    if chunks:
        chunks[-1].end += 0.3
    return chunks


@lru_cache(maxsize=8)
def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default(size)


@dataclass
class Overlay:
    """Text ready to lay over frames: cropped to what it covers, in whole numbers so blending is quick."""
    left: int
    top: int  # offset inside the drawn image
    height: int  # height of the drawn image, before cropping
    colour: np.ndarray  # colour already multiplied by opacity (0-256 scale)
    keep: np.ndarray  # how much of the frame shows through (0-256 scale)


def _overlay(image: Image.Image) -> Overlay:
    left, top, right, bottom = image.getbbox() or (0, 0, 1, 1)
    array = np.asarray(image.crop((left, top, right, bottom)), dtype=np.uint16)
    alpha = (array[:, :, 3:4] * 256 + 127) // 255
    return Overlay(left, top, image.height, array[:, :, :3] * alpha, 256 - alpha)


class Captions:
    def __init__(self, font_path: str, words: list[dict[str, Any]]):
        self.font_path = font_path
        self.chunks = chunk_words(words)
        self._cache: dict[tuple[int, int], Overlay] = {}

    def at(self, t: float) -> Overlay | None:
        for index, chunk in enumerate(self.chunks):
            if chunk.start <= t < chunk.end:
                active = next((i for i, w in enumerate(chunk.words) if w["start"] <= t < w["end"] + 0.05),
                              max((i for i, w in enumerate(chunk.words) if w["start"] <= t), default=0))
                key = (index, active)
                if key not in self._cache:
                    self._cache = {k: v for k, v in self._cache.items() if k[0] >= index}  # drop past phrases
                    self._cache[key] = self._draw(chunk, active)
                return self._cache[key]
        return None

    def _draw(self, chunk: Chunk, active: int) -> Overlay:
        texts = [w["word"].upper().strip(",.") for w in chunk.words]
        size = 96
        font = _font(self.font_path, size)
        space = font.getlength(" ")
        widths = [font.getlength(t) for t in texts]
        while sum(widths) + space * (len(texts) - 1) > WIDTH - 140 and size > 48:
            size -= 6
            font = _font(self.font_path, size)
            space, widths = font.getlength(" "), [font.getlength(t) for t in texts]
        stroke = max(6, size // 9)
        total = sum(widths) + space * (len(texts) - 1)
        height = int(size * 1.5) + stroke * 2
        image = Image.new("RGBA", (WIDTH, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        x = (WIDTH - total) / 2
        for i, (text, width) in enumerate(zip(texts, widths)):
            # soft shadow, then the word with a heavy outline
            draw.text((x + 4, stroke + 8), text, font=font, fill=(0, 0, 0, 110))
            draw.text((x, stroke), text, font=font, fill=ACTIVE if i == active else WHITE,
                      stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
            x += width + space
        return _overlay(image)


def hook_overlay(font_path: str, text: str) -> Overlay | None:
    text = text.strip().upper()
    if not text:
        return None
    size = 64
    font = _font(font_path, size)
    lines = _wrap(text, font, WIDTH - 200)
    while len(lines) > 2 and size > 40:
        size -= 6
        font = _font(font_path, size)
        lines = _wrap(text, font, WIDTH - 200)
    lines = lines[:2]
    line_height = int(size * 1.25)
    box_w = int(max(font.getlength(line) for line in lines)) + 80
    box_h = line_height * len(lines) + 50
    image = Image.new("RGBA", (WIDTH, box_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    left = (WIDTH - box_w) // 2
    draw.rounded_rectangle((left, 0, left + box_w, box_h), radius=28, fill=(255, 255, 255, 245))
    for i, line in enumerate(lines):
        draw.text((WIDTH / 2, 25 + i * line_height + line_height / 2), line, font=font, fill=(10, 10, 10, 255), anchor="mm")
    return _overlay(image)


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: float) -> list[str]:
    lines: list[str] = []
    for word in text.split():
        if lines and font.getlength(lines[-1] + " " + word) <= width:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


def _blend(frame: np.ndarray, overlay: Overlay, top: int) -> None:
    y, x = top + overlay.top, overlay.left
    h = max(0, min(overlay.colour.shape[0], HEIGHT - y))
    region = frame[y:y + h, x:x + overlay.colour.shape[1]]
    region[:] = (overlay.colour[:h] + region * overlay.keep[:h]) >> 8


# ----------------------------------------------------------------- framing


def _fit(frame: np.ndarray, cv2) -> np.ndarray:
    """The whole frame, centred over a blurred, darkened copy that fills 9:16."""
    h, w = frame.shape[:2]
    scale = max(WIDTH / w, HEIGHT / h)
    small = cv2.resize(frame, (max(1, int(w * scale / 8)), max(1, int(h * scale / 8))), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (0, 0), 6)
    background = cv2.resize(small, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_LINEAR)
    y0, x0 = (background.shape[0] - HEIGHT) // 2, (background.shape[1] - WIDTH) // 2
    out = (background[y0:y0 + HEIGHT, x0:x0 + WIDTH].astype(np.float32) * 0.55).astype(np.uint8)
    fg_scale = min(WIDTH / w, HEIGHT / h)
    fw, fh = int(w * fg_scale) // 2 * 2, int(h * fg_scale) // 2 * 2
    foreground = cv2.resize(frame, (fw, fh), interpolation=cv2.INTER_AREA)
    top, left = (HEIGHT - fh) // 2, (WIDTH - fw) // 2
    out[top:top + fh, left:left + fw] = foreground
    return np.ascontiguousarray(out)


def _follow(frame: np.ndarray, center: float, cv2) -> np.ndarray:
    h, w = frame.shape[:2]
    crop_w = int(round(h * 9 / 16))
    x0 = int(round(min(max(center - crop_w / 2, 0), w - crop_w)))
    return cv2.resize(frame[:, x0:x0 + crop_w], (WIDTH, HEIGHT), interpolation=cv2.INTER_LINEAR)


# ------------------------------------------------------------------ render


def render(source: Path, start: float, end: float, framing: Framing, words: list[dict[str, Any]], hook: str,
           font_path: str, width: int, height: int, target: Path, has_audio: bool = True,
           progress: Callable[[float], None] | None = None, cancelled: Callable[[], bool] | None = None) -> None:
    for attempt, encoder in enumerate(ENCODERS, 1):
        try:
            return _render(source, start, end, framing, words, hook, font_path, width, height, target, encoder,
                           has_audio, progress, cancelled)
        except MediaError:
            if attempt == len(ENCODERS):
                raise
            time.sleep(attempt)


def _render(source: Path, start: float, end: float, framing: Framing, words: list[dict[str, Any]], hook: str,
            font_path: str, width: int, height: int, target: Path, codec: list[str], has_audio: bool,
            progress: Callable[[float], None] | None, cancelled: Callable[[], bool] | None) -> None:
    import cv2

    duration = end - start
    frames_total = max(1, int(round(duration * FPS)))
    captions = Captions(font_path, [{**w, "start": w["start"] - start, "end": w["end"] - start} for w in words])
    hook_image = hook_overlay(font_path, hook)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".part.mp4")

    # 4K and larger sources are shrunk while decoding: much faster, and no sharper on a 1080x1920 screen.
    shrink = min(1.0, HEIGHT / height, MAX_SOURCE_WIDTH / width)
    filters = f"fps={FPS}"
    if shrink < 1:
        original = width
        width, height = int(width * shrink) // 2 * 2, int(height * shrink) // 2 * 2
        filters += f",scale={width}:{height}"
        framing = Framing(framing.layout, framing.centers * (width / original), framing.face_ratio)
    decode = [ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
              "-i", str(source), "-vf", filters, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    encode = [ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
              "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}", "-r", str(FPS), "-i", "-"]
    if has_audio:
        encode += ["-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(source), "-map", "0:v", "-map", "1:a:0",
                   "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11"]
    encode += [*codec, "-profile:v", "high", "-g", str(FPS * 2),
               "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-shortest", str(temporary)]

    decoder = subprocess.Popen(decode, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    encoder = subprocess.Popen(encode, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    frame_size = width * height * 3
    written = 0
    try:
        while True:
            data = decoder.stdout.read(frame_size)
            if len(data) < frame_size:
                break
            if cancelled and cancelled():
                raise InterruptedError
            frame = np.frombuffer(data, np.uint8).reshape(height, width, 3)
            if framing.layout == "follow" and framing.centers.size:
                out = _follow(frame, framing.centers[min(written, framing.centers.size - 1)], cv2)
            else:
                out = _fit(frame, cv2)
            t = written / FPS
            if hook_image is not None:
                _blend(out, hook_image, int(HEIGHT * HOOK_Y))
            caption = captions.at(t)
            if caption is not None:
                _blend(out, caption, int(HEIGHT * CAPTION_Y) - caption.height // 2)
            try:
                encoder.stdin.write(out.tobytes())
            except BrokenPipeError:  # the encoder quit early; its message is read below
                break
            written += 1
            if progress and written % 15 == 0:
                progress(min(written / frames_total, 1.0))
        try:
            encoder.stdin.close()
        except BrokenPipeError:
            pass
        error = encoder.stderr.read().decode(errors="replace")
        if encoder.wait() != 0 or written == 0:
            logger.warning("render_encode_failed codec=%s frames=%s error=%s", codec[1], written, error[-500:])
            raise MediaError("Rendering failed while encoding the clip.")
        temporary.replace(target)
    except BaseException:
        encoder.kill()
        temporary.unlink(missing_ok=True)
        raise
    finally:
        decoder.kill()
        decoder.wait()
        if decoder.stdout:
            decoder.stdout.close()


def thumbnail(video: Path, target: Path, at: float = 1.0) -> None:
    subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{at:.2f}", "-i", str(video),
                    "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", str(target)], capture_output=True)
