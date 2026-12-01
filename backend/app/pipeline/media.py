"""ffmpeg and ffprobe helpers: probing, audio extraction and loudness."""
from __future__ import annotations

import json
import shutil
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

VIDEO_SUFFIXES = (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".ts", ".mts", ".m2ts", ".flv", ".wmv",
                  ".mpg", ".mpeg", ".3gp")
LOUDNESS_STEP = 0.25  # seconds per loudness sample
MOTION_STEP = 0.5  # seconds per movement sample


class MediaError(RuntimeError):
    """A problem with the video file or the ffmpeg install that the user can act on."""


def ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise MediaError("ffmpeg is not installed. Run: brew install ffmpeg")
    return path


def ffprobe() -> str:
    path = shutil.which("ffprobe")
    if not path:
        raise MediaError("ffprobe is not installed. Run: brew install ffmpeg")
    return path


@dataclass
class Probe:
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    rotation: int = 0

    @property
    def display_size(self) -> tuple[int, int]:
        """Width and height after the rotation phones record into the file."""
        return (self.height, self.width) if self.rotation % 180 else (self.width, self.height)


def probe(path: Path) -> Probe:
    result = subprocess.run(
        [ffprobe(), "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise MediaError("This file could not be read as a video.")
    data = json.loads(result.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise MediaError("This file has no video track.")
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        raise MediaError("Could not read the video's length.")
    num, _, den = str(video.get("avg_frame_rate") or "30/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 30.0
    rotation = 0
    for side in video.get("side_data_list", []) or []:
        if "rotation" in side:
            rotation = abs(int(side["rotation"]))
    rotation = rotation or abs(int(video.get("tags", {}).get("rotate", 0) or 0))
    return Probe(duration, int(video["width"]), int(video["height"]), fps or 30.0,
                 any(s.get("codec_type") == "audio" for s in streams), rotation)


def extract_audio(source: Path, target: Path) -> None:
    """16 kHz mono WAV: what Whisper wants, and cheap to scan for loudness."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp.wav")
    result = subprocess.run(
        [ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", str(temporary)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        temporary.unlink(missing_ok=True)
        raise MediaError("Could not extract the audio track.")
    temporary.replace(target)


def loudness(wav_path: Path, step: float = LOUDNESS_STEP) -> np.ndarray:
    """RMS level in dBFS for each `step` seconds of audio."""
    with wave.open(str(wav_path), "rb") as handle:
        rate = handle.getframerate()
        frames = handle.getnframes()
        hop = int(rate * step)
        levels = []
        while frames > 0:
            chunk = handle.readframes(min(hop * 240, frames))  # one minute at a time
            if not chunk:
                break
            frames -= len(chunk) // 2
            samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
            usable = len(samples) // hop * hop
            if usable:
                blocks = samples[:usable].reshape(-1, hop)
                levels.append(10 * np.log10(np.mean(blocks ** 2, axis=1) + 1e-10))
    return np.concatenate(levels) if levels else np.zeros(0, dtype=np.float32)


def motion(source: Path, start: float, duration: float) -> np.ndarray:
    """How much the picture changes, one value per MOTION_STEP seconds, from tiny grey frames."""
    width, height = 64, 36
    result = subprocess.run(
        [ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
         "-i", str(source), "-an", "-vf", f"fps={1 / MOTION_STEP},scale={width}:{height}",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True,
    )
    count = len(result.stdout) // (width * height)
    if count < 2:
        return np.zeros(0)
    frames = np.frombuffer(result.stdout[:count * width * height], np.uint8).reshape(count, -1).astype(np.int16)
    return np.abs(np.diff(frames, axis=0)).mean(axis=1)


def free_bytes(path: Path) -> int:
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free
