"""Vertical framing: find faces and move a 9:16 window to keep the speaker in shot.

Faces are found a few times a second with OpenCV's YuNet detector, then a
"lazy camera" follows them: it stays still while the face is near the middle
and glides when it drifts, so the crop never jitters. Without enough faces
(gameplay, slides, screen shares) the clip uses the whole frame over a
blurred copy instead, so nothing is cut off.
"""
from __future__ import annotations

import logging
import subprocess
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.pipeline.media import ffmpeg

logger = logging.getLogger(__name__)
YUNET_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx"
SAMPLE_FPS = 3
DETECT_WIDTH = 640


@dataclass
class Framing:
    layout: str  # "follow" (face-following crop) or "fit" (whole frame on a blurred background)
    centers: np.ndarray  # crop centre (source pixels, x) for every output frame; empty for "fit"
    face_ratio: float


def detector_model(models_dir: Path) -> Path | None:
    path = models_dir / "face_detection_yunet_2023mar.onnx"
    if path.is_file() and path.stat().st_size > 100_000:
        return path
    try:
        models_dir.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".part")
        urllib.request.urlretrieve(YUNET_URL, temporary)  # ~230 KB, OpenCV's official model zoo
        temporary.replace(path)
        return path
    except Exception as error:
        logger.warning("face_model_download_failed error=%s", type(error).__name__)
        return None


class FaceFinder:
    def __init__(self, models_dir: Path):
        import cv2

        self.cv2 = cv2
        model = detector_model(models_dir)
        # Without the model file (offline on first use) there is no face detection, and clips use the "fit" layout.
        self.yunet = cv2.FaceDetectorYN.create(str(model), "", (320, 320), 0.7, 0.3, 50) if model else None

    def faces(self, frame: np.ndarray) -> list[tuple[float, float, float]]:
        """(centre x, centre y, area) for each face, in this frame's pixels."""
        if self.yunet is None:
            return []
        height, width = frame.shape[:2]
        self.yunet.setInputSize((width, height))
        _, found = self.yunet.detect(frame[:, :, ::-1].copy())  # expects BGR
        rows = [] if found is None else found
        return [(float(x + w / 2), float(y + h / 2), float(w * h)) for x, y, w, h, *_ in rows]


def sample_frames(source: Path, start: float, duration: float, width: int, height: int):
    """Decoded frames at SAMPLE_FPS, scaled to DETECT_WIDTH wide."""
    scaled_h = int(round(height * DETECT_WIDTH / width / 2)) * 2
    command = [ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
               "-i", str(source), "-vf", f"fps={SAMPLE_FPS},scale={DETECT_WIDTH}:{scaled_h}",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    size = DETECT_WIDTH * scaled_h * 3
    try:
        while True:
            data = process.stdout.read(size)
            if len(data) < size:
                break
            yield np.frombuffer(data, np.uint8).reshape(scaled_h, DETECT_WIDTH, 3)
    finally:
        process.stdout.close()
        process.wait()


def plan(finder: FaceFinder, source: Path, start: float, duration: float, width: int, height: int,
         out_fps: float) -> Framing:
    crop_width = height * 9 / 16
    if crop_width >= width * 0.95:  # already vertical (or close): scale to fit, nothing to follow
        return Framing("fit", np.zeros(0), 1.0)
    scale = width / DETECT_WIDTH
    targets: list[float | None] = []
    current: float | None = None
    for frame in sample_frames(source, start, duration, width, height):
        faces = finder.faces(frame)
        if not faces:
            targets.append(None)
            continue
        biggest = max(faces, key=lambda f: f[2])
        # Stay on the face we're on unless another is clearly bigger (the speaker leaning in).
        if current is not None:
            near = min(faces, key=lambda f: abs(f[0] * scale - current))
            if abs(near[0] * scale - current) < crop_width * 0.35 and near[2] >= biggest[2] * 0.6:
                biggest = near
        current = biggest[0] * scale
        targets.append(current)

    seen = [t for t in targets if t is not None]
    face_ratio = len(seen) / max(len(targets), 1)
    if face_ratio < 0.3:
        return Framing("fit", np.zeros(0), face_ratio)

    # Fill gaps with the nearest known position, then expand to output frames.
    filled, last = [], seen[0]
    for t in targets:
        last = t if t is not None else last
        filled.append(last)
    frame_count = max(1, int(round(duration * out_fps)))
    index = np.minimum((np.arange(frame_count) / out_fps * SAMPLE_FPS).astype(int), len(filled) - 1)
    raw = np.array(filled, dtype=float)[index]  # steps, so a switch is one clean cut

    # Lazy camera: hold still inside a dead zone, otherwise ease toward the target.
    half = crop_width / 2
    centers = np.empty(frame_count)
    camera = float(np.median(raw[: int(out_fps)]))  # start where the face is, not mid-glide
    dead_zone = crop_width * 0.12
    for i, target in enumerate(raw):
        gap = target - camera
        if abs(gap) > crop_width * 0.8:
            camera = target  # a different person or a camera cut: cut, don't pan across the room
        elif abs(gap) > dead_zone:
            camera += (gap - np.sign(gap) * dead_zone) * 0.12
        camera = min(max(camera, half), width - half)
        centers[i] = camera
    return Framing("follow", centers, face_ratio)
