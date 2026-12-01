"""Clip jobs: one long video and a campaign brief in, a set of ready-to-post shorts out.

Each job lives in media/jobs/<job id>/ as job.json plus its working files
(audio, transcript, clips). Jobs run one at a time in a background thread, and
the slow steps are cached, so an interrupted job picks up where it stopped.
Posting runs in a second thread, spaced out so a batch doesn't land at once.
"""
from __future__ import annotations

import json
import logging
import queue
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
from pydantic import BaseModel, Field

from app.config import Settings
from app.pipeline import framing as framing_module
from app.pipeline.media import (MOTION_STEP, VIDEO_SUFFIXES, MediaError, extract_audio, free_bytes, loudness, motion,
                              probe)
from app.pipeline.moments import (MAX_GAP, Moment, candidate_moments, clip_lengths, cover, quiet_moment, shortlist,
                                slots, trim, usable_segments)
from app.pipeline.publish import Instagram, PublishError
from app.pipeline.render import FPS, render, thumbnail
from app.pipeline.transcribe import transcribe
from app.pipeline.writer import Writer, campaign_tags, keywords_from, post_text
from app.youtube.errors import YouTubeError
from app.youtube.uploads import ClipFile, Uploads

logger = logging.getLogger(__name__)
TEXT_REFERENCES = (".txt", ".md", ".json", ".csv")
PLATFORMS = ("instagram", "youtube", "tiktok")
AUTO_PLATFORMS = ("instagram",)  # YouTube has its own queue (app/youtube); TikTok is posted by hand
DEFAULT_INTERVAL = 150  # one clip about every this many seconds
MIN_WORDS = 8  # fewer than this and there is nothing for the AI model to judge or title


class JobOptions(BaseModel):
    seconds_per_clip: int = Field(DEFAULT_INTERVAL, ge=30, le=int(MAX_GAP))
    min_seconds: float = Field(20, ge=5, le=170)
    max_seconds: float = Field(55, ge=10, le=180)
    language: str | None = Field(None, max_length=8)
    platforms: list[str] = Field(default_factory=lambda: ["instagram", "youtube", "tiktok"])
    auto_post: bool = False  # nothing is posted unless it is asked for
    post_interval_minutes: int = Field(30, ge=0, le=1440)


class JobRequest(BaseModel):
    name: str = Field("", max_length=120)
    brief: str = Field("", max_length=20000)
    options: JobOptions = Field(default_factory=JobOptions)


class ClipEdit(BaseModel):
    title: str | None = Field(None, max_length=100)
    hook: str | None = Field(None, max_length=60)
    caption: str | None = Field(None, max_length=2000)
    hashtags: list[str] | None = Field(None, max_length=30)
    skipped: bool | None = None


class JobError(RuntimeError):
    pass


def _now() -> int:
    return int(time.time())


class ClipJobs:
    def __init__(self, settings: Settings, writer: Writer, instagram: Instagram, uploads: Uploads,
                 post_check_seconds: float = 15):
        self.settings = settings
        self.root = settings.jobs_dir
        self.root.mkdir(parents=True, exist_ok=True)
        self.writer, self.instagram, self.uploads = writer, instagram, uploads
        self.post_check_seconds = post_check_seconds
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._queue: queue.Queue[tuple[str, str, str | None]] = queue.Queue()
        self._cancel: set[str] = set()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._finders = threading.local()  # the face detector can't be shared between render threads
        for path in sorted(self.root.glob("*/job.json")):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if job.get("status") in ("queued", "running"):
                job.update(status="interrupted", stage=None, error="ClipMaster stopped while this job was running. Start it again to continue.")
            for clip in job.get("clips", []):
                if clip.get("status") == "rendering":
                    clip["status"] = "failed"
                for name, post in clip.get("posts", {}).items():
                    if name != "youtube" and post.get("status") == "posting":
                        post.update(status="queued", due_at=_now())
            self._jobs[job["id"]] = job
        uploads.find_clip, uploads.on_change = self.clip_for_upload, self.set_youtube_state
        for row in uploads.store.list():  # the database is the record; bring each project up to date with it
            self.set_youtube_state(row["job_id"], row["clip_id"], uploads.clip_state(row))

    # ------------------------------------------------------------- YouTube

    def clip_for_upload(self, job_id: str, clip_id: str) -> ClipFile | None:
        with self._lock:
            job = self._jobs.get(job_id)
            clip = next((c for c in job.get("clips", []) if c["id"] == clip_id), None) if job else None
            if clip is None:
                return None
            ready = clip.get("status") == "ready" and clip.get("video")
            return ClipFile(job_name=job["name"], clip=json.loads(json.dumps(clip)),
                            path=self._dir(job_id) / "clips" / clip["video"] if ready else None)

    def set_youtube_state(self, job_id: str, clip_id: str, state: dict[str, Any] | None) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            clip = next((c for c in job.get("clips", []) if c["id"] == clip_id), None) if job else None
            if clip is None:
                return
            if state is None:
                if clip["posts"].pop("youtube", None) is None:
                    return
            elif clip["posts"].get("youtube") == state:
                return
            else:
                clip["posts"]["youtube"] = state
            self._save(job)

    def queue_youtube(self, job_id: str, clip_ids: list[str] | None, privacy: str | None = None) -> int:
        """Add finished clips to the YouTube queue, spaced like the project's other posts."""
        try:
            job = self.get(job_id)
        except JobError as error:
            raise YouTubeError(str(error)) from None
        spacing = int(job["options"].get("post_interval_minutes", 30)) * 60
        queued = 0
        for clip in job.get("clips", []):
            if (clip_ids is not None and clip["id"] not in clip_ids) or clip.get("status") != "ready" or clip.get("skipped"):
                continue
            existing = self.uploads.store.for_clip(job_id, clip["id"])
            if existing and existing["status"] not in ("failed", "cancelled"):
                continue
            queued += self.uploads.enqueue(job_id, clip["id"], privacy, spacing) is not None
        return queued

    # ---------------------------------------------------------- lifecycle

    def start_workers(self) -> None:
        for target in (self._work, self._post_loop):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        self._cancel.update(self._jobs)
        self._queue.put(("", "stop", None))

    # ------------------------------------------------------------- storage

    def _dir(self, job_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise JobError("Unknown job.")
        return self.root / job_id

    def _save(self, job: dict[str, Any]) -> None:
        with self._lock:
            if job["id"] not in self._jobs:  # deleted while a worker was still busy with it
                return
            folder = self._dir(job["id"])
            folder.mkdir(parents=True, exist_ok=True)
            temporary = folder / "job.json.tmp"
            temporary.write_text(json.dumps(job, indent=1), encoding="utf-8")
            temporary.replace(folder / "job.json")

    def _get(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobError("Unknown job.")
        return job

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._summary(j) for j in sorted(self._jobs.values(), key=lambda j: -j["created_at"])]

    def get(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._get(job_id)))

    @staticmethod
    def _summary(job: dict[str, Any]) -> dict[str, Any]:
        clips = job.get("clips", [])
        posted = sum(1 for c in clips for p in c.get("posts", {}).values() if p.get("status") == "posted")
        return {k: job.get(k) for k in ("id", "name", "status", "stage", "progress", "error", "created_at", "source")} | {
            "clip_count": sum(1 for c in clips if c.get("status") == "ready"), "posted_count": posted,
            "thumbs": [{"id": c["id"], "rendered_at": c.get("rendered_at", 0)} for c in clips if c.get("thumb")][:12]}

    # ------------------------------------------------------------- intake

    def create(self, request: JobRequest) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        job = {"id": job_id, "name": request.name.strip() or "Untitled job", "brief": request.brief,
               "options": request.options.model_dump(), "status": "draft", "stage": None, "progress": 0.0,
               "error": None, "created_at": _now(), "source": None, "references": [], "clips": []}
        with self._lock:
            self._jobs[job_id] = job
            self._save(job)
        return self.get(job_id)

    def update(self, job_id: str, request: JobRequest) -> dict[str, Any]:
        with self._lock:
            job = self._get(job_id)
            job.update(name=request.name.strip() or job["name"], brief=request.brief, options=request.options.model_dump())
            self._save(job)
        return self.get(job_id)

    def set_source_path(self, job_id: str, raw_path: str) -> dict[str, Any]:
        path = Path(raw_path.strip().strip("'\"")).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise JobError("That file doesn't exist. Use the full path, for example /Users/you/Movies/podcast.mp4.")
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            raise JobError(f"Use a video file ({', '.join(VIDEO_SUFFIXES)}).")
        return self._attach_source(job_id, path.resolve(), copied=False)

    def upload_target(self, job_id: str, filename: str) -> Path:
        suffix = Path(filename).suffix.lower()
        if suffix not in VIDEO_SUFFIXES:
            raise JobError(f"Use a video file ({', '.join(VIDEO_SUFFIXES)}).")
        self._get(job_id)
        return self._dir(job_id) / f"source{suffix}"

    def attach_upload(self, job_id: str, path: Path, filename: str) -> dict[str, Any]:
        return self._attach_source(job_id, path, copied=True, name=filename)

    def _attach_source(self, job_id: str, path: Path, copied: bool, name: str | None = None) -> dict[str, Any]:
        try:
            info = probe(path)
        except MediaError as error:
            raise JobError(str(error)) from None
        width, height = info.display_size
        with self._lock:
            job = self._get(job_id)
            if job["status"] in ("queued", "running"):
                raise JobError("Wait for the job to finish or cancel it first.")
            job["source"] = {"path": str(path), "name": name or path.name, "copied": copied, "duration": info.duration,
                             "width": width, "height": height, "fps": info.fps, "has_audio": info.has_audio}
            for cached in ("audio.wav", "transcript.json"):
                (self._dir(job_id) / cached).unlink(missing_ok=True)
            self._save(job)
        return self.get(job_id)

    def add_reference(self, job_id: str, filename: str, data: bytes) -> dict[str, Any]:
        safe = re.sub(r"[^A-Za-z0-9._ -]", "_", Path(filename).name)[:120] or "reference"
        with self._lock:
            job = self._get(job_id)
            folder = self._dir(job_id) / "references"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / safe).write_bytes(data)
            if safe not in job["references"]:
                job["references"].append(safe)
            self._save(job)
        return self.get(job_id)

    def remove_reference(self, job_id: str, name: str) -> dict[str, Any]:
        with self._lock:
            job = self._get(job_id)
            if name in job["references"]:
                (self._dir(job_id) / "references" / name).unlink(missing_ok=True)
                job["references"].remove(name)
                self._save(job)
        return self.get(job_id)

    def _brief_text(self, job: dict[str, Any]) -> str:
        parts = [job.get("brief", "")]
        for name in job.get("references", []):
            path = self._dir(job["id"]) / "references" / name
            if path.suffix.lower() in TEXT_REFERENCES:
                try:
                    parts.append(path.read_text(encoding="utf-8", errors="replace")[:6000])
                except OSError:
                    pass
        return "\n\n".join(p for p in parts if p.strip())

    # ------------------------------------------------------------ control

    def start(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._get(job_id)
            if not job.get("source"):
                raise JobError("Add the video first.")
            if job["status"] in ("queued", "running"):
                return self.get(job_id)
            if not Path(job["source"]["path"]).is_file():
                raise JobError("The video file has moved or been deleted. Choose it again.")
            job.update(status="queued", stage="Waiting to start", progress=0.0, error=None)
            self._cancel.discard(job_id)
            self._save(job)
        self._queue.put((job_id, "run", None))
        return self.get(job_id)

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._get(job_id)
            if job["status"] in ("queued", "running"):
                self._cancel.add(job_id)
                if job["status"] == "queued":
                    job.update(status="cancelled", stage=None)
                    self._save(job)
        return self.get(job_id)

    def delete(self, job_id: str) -> None:
        """Removes ClipMaster's working files for the job. A video you chose by path is left where it is."""
        with self._lock:
            self._get(job_id)
            self._cancel.add(job_id)
            folder = self._dir(job_id)
            self._jobs.pop(job_id)
        self.uploads.forget_job(job_id)
        if folder.resolve().parent == self.root.resolve():
            shutil.rmtree(folder, ignore_errors=True)

    def edit_clip(self, job_id: str, clip_id: str, edit: ClipEdit) -> dict[str, Any]:
        with self._lock:
            job = self._get(job_id)
            clip = self._clip(job, clip_id)
            changes = edit.model_dump(exclude_none=True)
            if "hashtags" in changes:
                changes["hashtags"] = [t for t in (re.sub(r"[^a-z0-9_]", "", h.lower().lstrip("#")) for h in changes["hashtags"]) if t]
            hook_changed = "hook" in changes and changes["hook"] != clip.get("hook")
            clip.update(changes)
            if hook_changed and clip.get("status") == "ready":
                clip["status"] = "rendering"
                self._queue.put((job_id, "render", clip_id))
            self._save(job)
        self.uploads.clip_changed(job_id, clip_id)
        return self.get(job_id)

    @staticmethod
    def _clip(job: dict[str, Any], clip_id: str) -> dict[str, Any]:
        clip = next((c for c in job.get("clips", []) if c["id"] == clip_id), None)
        if clip is None:
            raise JobError("Unknown clip.")
        return clip

    def clip_file(self, job_id: str, clip_id: str, kind: str) -> Path:
        with self._lock:
            clip = self._clip(self._get(job_id), clip_id)
            name = clip.get("video" if kind == "video" else "thumb")
        if not name:
            raise JobError("This clip isn't rendered yet.")
        return self._dir(job_id) / "clips" / name

    # ------------------------------------------------------------- worker

    def _work(self) -> None:
        while not self._stop.is_set():
            job_id, action, clip_id = self._queue.get()
            if action == "stop":
                return
            try:
                if action == "run":
                    self._run(job_id)
                elif action == "render" and clip_id:
                    self._rerender(job_id, clip_id)
            except Exception:
                logger.exception("clip_job_failed job=%s action=%s", job_id, action)
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job and action == "run":
                        job.update(status="failed", stage=None, error="Something went wrong. See the backend log for details.")
                        self._save(job)

    def _stage(self, job: dict[str, Any], stage: str, progress: float) -> None:
        if job["id"] in self._cancel:
            raise InterruptedError
        with self._lock:
            job.update(stage=stage, progress=round(progress, 4))
            self._save(job)

    def _progress(self, job: dict[str, Any], low: float, high: float):
        last = [0.0]

        def update(fraction: float) -> None:
            value = low + (high - low) * fraction
            job["progress"] = round(value, 4)
            if value - last[0] > 0.01:  # don't rewrite job.json for every frame
                last[0] = value
                with self._lock:
                    self._save(job)
        return update

    def _run(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None or job["status"] != "queued":
            return
        folder = self._dir(job_id)
        source = job["source"]
        cancelled = lambda: job_id in self._cancel or self._stop.is_set()  # noqa: E731
        began = time.monotonic()
        try:
            with self._lock:
                job.update(status="running", error=None)
            duration = float(source["duration"])
            options = job["options"]
            interval = options.get("seconds_per_clip") or DEFAULT_INTERVAL
            parts = slots(duration, interval)
            needed = int(duration * 32_000) + (len(parts) * 35 + 200) * 1024 * 1024  # audio + the clips
            if free_bytes(self.root) < needed:
                raise JobError(f"Not enough free disk space. This job needs about {needed / 1e9:.1f} GB.")

            levels = np.zeros(0)
            transcript: dict[str, Any] = {"language": None, "segments": []}
            if source.get("has_audio"):
                audio = folder / "audio.wav"
                if not audio.is_file():
                    self._stage(job, "Extracting audio", 0.01)
                    extract_audio(Path(source["path"]), audio)
                transcript_path = folder / "transcript.json"
                if transcript_path.is_file():
                    transcript = json.loads(transcript_path.read_text(encoding="utf-8"))
                else:
                    self._stage(job, "Transcribing speech", 0.03)
                    transcript = transcribe(audio, self.settings.whisper_model, duration,
                                            self._progress(job, 0.03, 0.4), cancelled, options.get("language"),
                                            self.settings.whisper_device)
                    transcript_path.write_text(json.dumps(transcript), encoding="utf-8")
                self._stage(job, "Finding the best moments", 0.4)
                levels = loudness(audio)

            clips = self._choose(job, usable_segments(transcript["segments"]), levels, parts, cancelled)
            with self._lock:
                job["clips"] = clips
                self._save(job)

            self._make_clips(job, clips, cancelled)

            keep = {name for c in clips for name in (c.get("video"), c.get("thumb")) if name}
            for path in (folder / "clips").glob("clip-*"):
                if path.name not in keep:  # clips from an earlier run of this job
                    path.unlink(missing_ok=True)
            with self._lock:
                job.update(status="ready", stage=None, progress=1.0, finished_at=_now(),
                           took_seconds=round(time.monotonic() - began))
                self._save(job)
            self._after_processing(job_id, [c["id"] for c in clips])
            logger.info("clip_job_ready job=%s clips=%s seconds=%s", job_id, len(clips), job["took_seconds"])
        except InterruptedError:
            with self._lock:
                job.update(status="cancelled", stage=None)
                self._save(job)
        except (JobError, MediaError) as error:
            with self._lock:
                job.update(status="failed", stage=None, error=str(error))
                self._save(job)
        finally:
            self._cancel.discard(job_id)

    def _after_processing(self, job_id: str, clip_ids: list[str]) -> None:
        """Automatic posting. Public YouTube uploads still stop and wait for approval."""
        job = self._jobs.get(job_id)
        if job is None:
            return
        for clip_id in clip_ids:
            self.uploads.clip_changed(job_id, clip_id)  # a new render of a clip that was already waiting
        options = job["options"]
        if options.get("auto_post"):
            with self._lock:
                self._queue_posts(job, clip_ids, [p for p in options["platforms"] if p != "youtube"])
                self._save(job)
        wants_youtube = options.get("auto_post") and "youtube" in options["platforms"]
        try:
            if wants_youtube or self.uploads.settings().auto_upload:
                self.queue_youtube(job_id, clip_ids)
        except (YouTubeError, OSError) as error:
            logger.warning("youtube_auto_upload_failed job=%s error=%s", job_id, error)

    def _choose(self, job: dict[str, Any], segments: list[dict[str, Any]], levels: np.ndarray,
                parts: list[tuple[float, float]], cancelled) -> list[dict[str, Any]]:
        """One clip for every slot of the video: the best speech moment in it, or else the most active part."""
        source, options = job["source"], job["options"]
        duration = float(source["duration"])
        brief = self._brief_text(job)
        interval = options.get("seconds_per_clip") or DEFAULT_INTERVAL
        shortest, longest = clip_lengths(duration, interval, options["min_seconds"], options["max_seconds"])
        candidates = candidate_moments(segments, levels, min_seconds=shortest, max_seconds=longest,
                                       keywords=keywords_from(brief) if brief else [])

        trimmed = trim(candidates, segments, levels, duration, longest)
        if self.writer.available:
            asked = [m for m in shortlist(trimmed, parts) if len(m.text.split()) >= MIN_WORDS]
            if asked:
                rate = self._progress(job, 0.41, 0.5)
                self._stage(job, "Asking the AI model which moments are best", 0.41)
                for i, moment in enumerate(asked):
                    if cancelled():
                        raise InterruptedError
                    rated = self.writer.rate(moment.text, brief)
                    if rated:
                        moment.ai_score, moment.ai_reason = rated
                    rate((i + 1) / len(asked))
        top = max((m.score for m in candidates), default=0.0)
        top = top if top > 0 else 1.0

        def combined(moment: Moment) -> float:
            base = max(moment.score, 0) / top * 100
            # An unrated moment can't outrank a good rating just because nobody judged it.
            return base * 0.55 + (moment.ai_score or 0) * 10 * 0.45

        def quiet(earliest: float, latest: float, length: float) -> Moment:
            if cancelled():
                raise InterruptedError
            span = min(duration, latest + length) - earliest
            moved = motion(Path(source["path"]), earliest, span)
            return quiet_moment(levels, moved, MOTION_STEP, earliest, earliest, latest, length, duration)

        picks = cover(trimmed, combined, parts, segments, duration, longest, quiet)
        if not picks:
            raise JobError("No clips could be made from this video.")

        old = {c["id"]: c for c in job.get("clips", [])}
        everything = [w for s in segments for w in s.get("words", [])]
        clips: list[dict[str, Any]] = []
        for index, pick in enumerate(picks):
            moment, start, end = pick.moment, pick.start, pick.end
            clip_id = f"{int(start * 1000):09d}"
            words = [w for w in everything if start - 0.05 <= w["start"] and w["end"] <= end + 0.05]
            previous = old.get(clip_id, {})
            reasons = list(moment.reasons) + ([f"AI: {moment.ai_reason}"] if moment.ai_reason else [])
            spoken = moment.first >= 0
            score = moment.score
            if spoken:
                base = max(moment.score, 0) / top * 100
                score = base if moment.ai_score is None else combined(moment)
            clips.append({
                "id": clip_id, "index": index + 1, "start": round(start, 3), "end": round(end, 3),
                "duration": round(end - start, 2), "score": round(score, 1), "ai_score": moment.ai_score,
                "reasons": reasons, "signals": moment.signals,
                "transcript": " ".join(w["word"] for w in words), "words": words,
                "status": "pending", "error": None, "video": None, "thumb": None, "layout": None,
                "posts": previous.get("posts", {}), "skipped": previous.get("skipped", False),
            })
        return clips

    def _make_clips(self, job: dict[str, Any], clips: list[dict[str, Any]], cancelled) -> None:
        """Titles are written one at a time while finished ones are already rendering alongside."""
        brief = self._brief_text(job)
        required_tags, mentions = campaign_tags(brief)
        total = len(clips)
        written = [0]
        rendered = [0.0] * total
        done = [0]
        saved = [0.0]
        failed = threading.Event()
        stop = lambda: failed.is_set() or cancelled()  # noqa: E731

        def report() -> None:
            with self._lock:
                value = 0.5 + 0.05 * written[0] / total + 0.45 * sum(rendered) / total
                job.update(stage=f"Making clips: {done[0]} of {total} ready", progress=round(value, 4))
                if value - saved[0] > 0.01:
                    saved[0] = value
                    self._save(job)

        def make(index: int) -> None:
            def update(fraction: float) -> None:
                rendered[index] = fraction
                report()

            if stop():
                raise InterruptedError
            self._render_clip(job, clips[index], update, stop)
            with self._lock:
                rendered[index] = 1.0
                done[0] += 1
                self._save(job)
            report()

        with ThreadPoolExecutor(self.settings.render_workers, thread_name_prefix="render") as pool:
            try:
                report()
                futures = []
                for i, clip in enumerate(clips):
                    if cancelled():
                        raise InterruptedError
                    if len(clip["transcript"].split()) < MIN_WORDS:
                        package = self.writer.wordless(job["name"], i + 1, brief, required_tags, mentions)
                    else:
                        package = self.writer.package(clip["transcript"], brief, required_tags, mentions,
                                                      clip["reasons"])
                    with self._lock:
                        clip.update(package)
                        written[0] = i + 1
                    futures.append(pool.submit(make, i))
                    report()
                for future in futures:
                    future.result()
            except BaseException:
                failed.set()  # stop the other renders before the pool waits for them
                pool.shutdown(cancel_futures=True)
                raise

    def _render_clip(self, job: dict[str, Any], clip: dict[str, Any], progress, cancelled) -> None:
        source = job["source"]
        folder = self._dir(job["id"]) / "clips"
        try:
            finder = getattr(self._finders, "finder", None)
            if finder is None:
                with self._lock:  # one thread at a time, so the model is only downloaded once
                    finder = self._finders.finder = framing_module.FaceFinder(
                        self.settings.models_dir)
            with self._lock:
                clip["status"] = "rendering"
            plan = framing_module.plan(finder, Path(source["path"]), clip["start"], clip["duration"],
                                       source["width"], source["height"], FPS)
            name = f"clip-{clip['index']:02d}-{clip['id']}.mp4"
            render(Path(source["path"]), clip["start"], clip["end"], plan, clip["words"], clip.get("hook", ""),
                   self.settings.caption_font, source["width"], source["height"], folder / name,
                   has_audio=source.get("has_audio", True), progress=progress, cancelled=cancelled)
            thumbnail(folder / name, folder / f"{name}.jpg", min(1.5, clip["duration"] / 2))
            with self._lock:
                clip.update(status="ready", video=name, thumb=f"{name}.jpg", layout=plan.layout, error=None,
                            rendered_at=_now())
                self._save(job)
        except InterruptedError:  # cancelled: an OSError subclass, so it has to be caught first
            with self._lock:
                clip["status"] = "failed" if clip.get("video") is None else "ready"
                self._save(job)
            raise
        except (MediaError, OSError) as error:
            logger.warning("clip_render_failed job=%s clip=%s error=%s", job["id"], clip["id"], error)
            with self._lock:
                clip.update(status="failed", error=str(error) if isinstance(error, MediaError) else "Could not write the clip.")
                self._save(job)

    def _rerender(self, job_id: str, clip_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        clip = self._clip(job, clip_id)
        self._render_clip(job, clip, None, lambda: False)
        self.uploads.clip_changed(job_id, clip_id)

    # ------------------------------------------------------------- posting

    def _queue_posts(self, job: dict[str, Any], clip_ids: list[str], platforms: list[str]) -> int:
        """Queue posts, spaced post_interval_minutes apart per platform, after anything already queued."""
        interval = int(job["options"].get("post_interval_minutes", 30)) * 60
        queued = 0
        for platform in platforms:
            if platform not in AUTO_PLATFORMS:
                continue
            due = max([_now()] + [p["due_at"] + interval for j in self._jobs.values() for c in j.get("clips", [])
                                  for name, p in c.get("posts", {}).items()
                                  if name == platform and p.get("status") == "queued"])
            for clip in job.get("clips", []):
                if clip["id"] not in clip_ids or clip.get("status") != "ready" or clip.get("skipped"):
                    continue
                if clip["posts"].get(platform, {}).get("status") in ("queued", "posting", "posted"):
                    continue
                clip["posts"][platform] = {"status": "queued", "due_at": due, "error": None}
                due += interval
                queued += 1
        return queued

    def post(self, job_id: str, clip_ids: list[str] | None, platforms: list[str]) -> dict[str, Any]:
        if "youtube" in platforms:
            try:
                self.queue_youtube(job_id, clip_ids)
            except YouTubeError as error:
                raise JobError(str(error)) from None
        with self._lock:
            job = self._get(job_id)
            ids = clip_ids or [c["id"] for c in job.get("clips", [])]
            for platform in platforms:
                if platform == "tiktok":
                    for clip in job.get("clips", []):
                        if clip["id"] in ids:
                            clip["posts"]["tiktok"] = {"status": "posted", "manual": True, "posted_at": _now()}
            self._queue_posts(job, ids, platforms)
            self._save(job)
        return self.get(job_id)

    def unqueue(self, job_id: str, clip_id: str, platform: str) -> dict[str, Any]:
        if platform == "youtube":
            self.get(job_id)
            try:
                self.uploads.cancel_clip(job_id, clip_id)
            except YouTubeError as error:
                raise JobError(str(error)) from None
            return self.get(job_id)
        with self._lock:
            job = self._get(job_id)
            clip = self._clip(job, clip_id)
            if clip["posts"].get(platform, {}).get("status") in ("queued", "failed") or platform == "tiktok":
                clip["posts"].pop(platform, None)
                self._save(job)
        return self.get(job_id)

    def _post_loop(self) -> None:
        while not self._stop.wait(self.post_check_seconds):
            self.post_due()

    def post_due(self) -> None:
        with self._lock:
            due = [(j, c, name) for j in self._jobs.values() for c in j.get("clips", [])
                   for name, p in c.get("posts", {}).items()
                   if name in AUTO_PLATFORMS and p.get("status") == "queued" and p["due_at"] <= _now()]
        for job, clip, platform in due[:1]:  # one at a time; the loop comes back for the rest
            with self._lock:
                if job["id"] not in self._jobs:
                    continue
                clip["posts"][platform].update(status="posting")
                self._save(job)
            video = self._dir(job["id"]) / "clips" / (clip.get("video") or "")
            try:
                if not video.is_file():
                    raise PublishError("The clip's video file is missing. Render it again.")
                result = self.instagram.post(video, post_text(clip, "instagram"))
                update = {"status": "posted", "posted_at": _now(), "error": None, **result}
                logger.info("clip_posted platform=%s job=%s clip=%s", platform, job["id"], clip["id"])
            except PublishError as error:
                update = {"status": "failed", "error": str(error)}
            except Exception:
                logger.exception("clip_post_failed platform=%s", platform)
                update = {"status": "failed", "error": "Posting failed. See the backend log for details."}
            with self._lock:
                clip["posts"][platform].update(update)
                if update["status"] == "failed" and "daily upload limit" in (update["error"] or ""):
                    # Hold the rest of this platform's queue for a day instead of failing them all.
                    for c in (c for j in self._jobs.values() for c in j.get("clips", [])):
                        post = c.get("posts", {}).get(platform)
                        if post and post.get("status") == "queued":
                            post["due_at"] = max(post["due_at"], _now() + 86400)
                self._save(job)

    # --------------------------------------------------------------- kits

    def kit_text(self, job_id: str) -> str:
        job = self.get(job_id)
        lines = [f"{job['name']} - TikTok upload kit", ""]
        for clip in job.get("clips", []):
            if clip.get("status") != "ready" or clip.get("skipped"):
                continue
            lines += [f"=== {clip['video']} ===", f"Title: {clip.get('title', '')}", "", post_text(clip, "tiktok"), "", ""]
        return "\n".join(lines)
