"""The upload queue: what gets uploaded, with whose permission, and what happened.

Nothing is made public without an approval recorded for exactly that video,
text and channel. Change any of them and the approval no longer counts.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from app.youtube import metadata
from app.youtube.auth import YouTubeAuth
from app.youtube.client import CHUNK_UNIT, Progress, Unauthorized, UploadClient
from app.youtube.errors import NotConnected, QuotaExceeded, SessionExpired, TransientError, YouTubeError
from app.youtube.store import UploadStore

logger = logging.getLogger(__name__)
Privacy = Literal["private", "unlisted", "public"]
MAX_ATTEMPTS = 8  # in a row, without the upload getting any further
MAX_BACKOFF = 900
RECONNECT_CHECK = 60
CHANGEABLE = ("approval", "queued", "failed", "cancelled")  # states in which a row may be edited


class UploadSettings(BaseModel):
    auto_upload: bool = False  # upload every finished project, whatever the project's own switch says
    privacy: Privacy = "private"
    category_id: str = Field("24", pattern=r"^\d{1,3}$")  # 24 = Entertainment
    made_for_kids: bool = False
    notify_subscribers: bool = False
    description_footer: str = Field("", max_length=1000)
    extra_tags: list[str] = Field(default_factory=list, max_length=30)


class UploadEdit(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=100)
    description: str | None = Field(None, max_length=5000)
    tags: list[str] | None = Field(None, max_length=60)
    category_id: str | None = Field(None, pattern=r"^\d{1,3}$")
    privacy: Privacy | None = None
    made_for_kids: bool | None = None
    notify_subscribers: bool | None = None


class ClipFile(BaseModel):
    """What the queue needs to know about a clip, supplied by the project that owns it."""

    job_name: str
    clip: dict[str, Any]
    path: Path | None  # None while it is rendering or if it failed


def quota_reset(now: float) -> int:
    """YouTube's daily quota resets at midnight Pacific time."""
    pacific = datetime.fromtimestamp(now, ZoneInfo("America/Los_Angeles"))
    midnight = (pacific + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    return int(midnight.timestamp())


def _stamp(path: Path) -> str:
    info = path.stat()
    return f"{info.st_size}:{info.st_mtime_ns}"


class Uploads:
    def __init__(self, store: UploadStore, auth: YouTubeAuth, client: UploadClient, chunk_bytes: int = 4 * 1024 * 1024,
                 check_seconds: float = 3, clock: Callable[[], float] = time.time):
        self.store, self.auth, self.client = store, auth, client
        self.chunk_bytes = max(1, chunk_bytes // CHUNK_UNIT) * CHUNK_UNIT
        self.check_seconds = check_seconds
        self.clock = clock
        # Set by the application: where clips live, and who to tell when an upload changes.
        self.find_clip: Callable[[str, str], ClipFile | None] = lambda job_id, clip_id: None
        self.on_change: Callable[[str, str, dict[str, Any] | None], None] = lambda job_id, clip_id, state: None
        self._lock = threading.RLock()  # guards decisions about rows; never held while calling out
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        for row in store.list(("uploading",)):  # the app stopped mid-upload: carry on from where YouTube got to
            store.update(row["id"], status="queued", next_attempt_at=0)

    # ------------------------------------------------------------ settings

    def settings(self) -> UploadSettings:
        return UploadSettings.model_validate(self.store.settings())

    def save_settings(self, settings: UploadSettings) -> UploadSettings:
        settings.extra_tags = metadata.tags(settings.extra_tags)
        self.store.save_settings(settings.model_dump())
        return settings

    # ------------------------------------------------------------ approval

    def _fingerprint(self, row: dict[str, Any], file_stamp: str) -> str:
        agreed = [row["title"], row["description"], row["tags"], row["category_id"], row["privacy"],
                  row["made_for_kids"], row["notify_subscribers"], file_stamp, self.auth.channel_id]
        return hashlib.sha256(json.dumps(agreed).encode()).hexdigest()

    def _gate(self, row: dict[str, Any]) -> str:
        """The state a row that wants to upload belongs in."""
        if row["privacy"] != "public":
            return "queued"
        found = self.find_clip(row["job_id"], row["clip_id"])
        if row["approval"] and found and found.path and row["approval"] == self._fingerprint(row, _stamp(found.path)):
            return "queued"
        return "approval"

    def approve(self, upload_ids: list[str]) -> list[dict[str, Any]]:
        """Record the user's permission to publish these videos publicly, as they are right now."""
        if not self.auth.status()["connected"]:
            raise YouTubeError("Connect YouTube first, so you know which channel you're publishing to.")
        approved = []
        for upload_id in dict.fromkeys(upload_ids):
            row = self._require(upload_id)
            found = self.find_clip(row["job_id"], row["clip_id"])
            if row["status"] != "approval":
                continue
            if not found or not found.path:
                raise YouTubeError(f"“{row['title']}” has no finished video yet.")
            changed = self.store.update(upload_id, only_if=("approval",), status="queued", error=None, attempts=0,
                                        approval=self._fingerprint(row, _stamp(found.path)),
                                        approved_at=int(self.clock()), channel_id=self.auth.channel_id)
            if changed:
                approved.append(changed)
        for row in approved:
            self._announce(row)
        self._wake.set()
        return approved

    # --------------------------------------------------------------- queue

    def enqueue(self, job_id: str, clip_id: str, privacy: Privacy | None = None, spacing: int = 0) -> dict[str, Any] | None:
        """Queue a finished clip. A clip that is already queued or uploaded is left alone."""
        found = self.find_clip(job_id, clip_id)
        if not found or not found.path:
            return None
        defaults = self.settings()
        with self._lock:
            existing = self.store.for_clip(job_id, clip_id)
            if existing and existing["status"] not in ("failed", "cancelled"):
                return existing
            last = self.store.last_scheduled() if spacing else None
            values = {
                **metadata.from_clip(found.clip, defaults.description_footer, defaults.extra_tags),
                "job_id": job_id, "clip_id": clip_id, "job_name": found.job_name,
                "clip_index": int(found.clip.get("index", 0)), "category_id": defaults.category_id,
                "privacy": privacy or defaults.privacy, "made_for_kids": defaults.made_for_kids,
                "notify_subscribers": defaults.notify_subscribers, "custom": False, "status": "queued",
                "approval": None, "approved_at": None, "bytes_sent": 0, "bytes_total": found.path.stat().st_size,
                "session_url": None, "file_stamp": None, "attempts": 0,
                "next_attempt_at": max(int(self.clock()), last + spacing) if last is not None else int(self.clock()),
                "error": None, "channel_id": self.auth.channel_id,
            }
            values["status"] = "approval" if values["privacy"] == "public" else "queued"
            if existing:
                if existing["session_url"] and existing["bytes_sent"] >= existing["bytes_total"] > 0:
                    raise YouTubeError("This clip may already be on YouTube. Check YouTube Studio, then remove "
                                       "the failed upload before trying again.")
                row = self.store.update(existing["id"], **values)
            else:
                row = self.store.insert(values)
        self._announce(row)
        self._wake.set()
        return row

    def edit(self, upload_id: str, edit: UploadEdit) -> dict[str, Any]:
        changes = edit.model_dump(exclude_none=True)
        if "title" in changes:
            changes["title"] = metadata.title(changes["title"])
        if "description" in changes:
            changes["description"] = metadata.description(changes["description"])
        if "tags" in changes:
            changes["tags"] = metadata.tags(changes["tags"])
        with self._lock:
            row = self._require(upload_id)
            if row["status"] not in CHANGEABLE:
                raise YouTubeError("This upload is already under way or finished. Edit it in YouTube Studio.")
            changes = {k: v for k, v in changes.items() if row[k] != v}
            if not changes:
                return row
            # The old session carries the old details, and the old approval was for the old details.
            row = {**row, **changes, "approval": None}
            status = row["status"] if row["status"] in ("failed", "cancelled") else self._gate(row)
            row = self.store.update(upload_id, only_if=CHANGEABLE, **changes, custom=True, approval=None,
                                    approved_at=None, session_url=None, bytes_sent=0, status=status, attempts=0)
            if row is None:
                raise YouTubeError("This upload just started, so it can't be changed.")
        self._announce(row)
        self._wake.set()
        return row

    def clip_changed(self, job_id: str, clip_id: str) -> None:
        """The clip's words or video changed: refresh a waiting upload, and ask again if it was to be public."""
        found = self.find_clip(job_id, clip_id)
        defaults = self.settings()
        with self._lock:
            row = self.store.for_clip(job_id, clip_id)
            if not row or not found or row["status"] not in ("approval", "queued", "failed"):
                return
            changes: dict[str, Any] = {}
            if not row["custom"]:
                fresh = metadata.from_clip(found.clip, defaults.description_footer, defaults.extra_tags)
                changes = {k: v for k, v in fresh.items() if row[k] != v}
            replaced = bool(found.path and row["file_stamp"] and row["file_stamp"] != _stamp(found.path))
            if changes or replaced:
                changes.update(session_url=None, bytes_sent=0, file_stamp=None)
            row = {**row, **changes}
            if row["status"] != "failed":
                changes["status"] = self._gate(row)
            if row["approval"] and changes.get("status") == "approval":
                changes.update(approval=None, approved_at=None)
            row = self.store.update(row["id"], only_if=("approval", "queued", "failed"), **changes) if changes else None
        if row:
            self._announce(row)

    def retry(self, upload_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._require(upload_id)
            if row["status"] not in ("failed", "cancelled", "queued"):
                raise YouTubeError("Only waiting, failed or cancelled uploads can be retried.")
            row = self.store.update(upload_id, status=self._gate(row), attempts=0, error=None,
                                    next_attempt_at=int(self.clock()))
        self._announce(row)
        self._wake.set()
        return row

    def cancel(self, upload_id: str) -> dict[str, Any]:
        with self._lock:
            self._require(upload_id)
            row = self.store.update(upload_id, only_if=("approval", "queued", "uploading", "failed"),
                                    status="cancelled", approval=None, approved_at=None, error=None)
        if row is None:
            raise YouTubeError("This upload already finished. Remove the video in YouTube Studio.")
        self._announce(row)
        return row

    def remove(self, upload_id: str) -> None:
        """Take a failed or cancelled entry off the list. Records of uploaded videos are kept."""
        with self._lock:
            row = self._require(upload_id)
            if row["status"] not in ("failed", "cancelled"):
                raise YouTubeError("Only failed or cancelled uploads can be removed from the list.")
            self.store.delete(upload_id)
        self.on_change(row["job_id"], row["clip_id"], None)

    def cancel_clip(self, job_id: str, clip_id: str) -> None:
        row = self.store.for_clip(job_id, clip_id)
        if row and row["status"] in ("approval", "queued", "failed"):
            self.cancel(row["id"])

    def forget_job(self, job_id: str) -> None:
        """A project was deleted. Stop its uploads; keep the record of what reached YouTube."""
        for row in self.store.list(("approval", "queued", "uploading", "failed"), job_id=job_id):
            self.store.update(row["id"], status="cancelled", approval=None, error="The project was deleted.")

    def _require(self, upload_id: str) -> dict[str, Any]:
        row = self.store.get(upload_id)
        if row is None:
            raise YouTubeError("Unknown upload.")
        return row

    # ----------------------------------------------------------- reporting

    @staticmethod
    def public(row: dict[str, Any]) -> dict[str, Any]:
        """What the browser may see: never the upload session address."""
        return {k: v for k, v in row.items() if k not in ("session_url", "approval", "file_stamp")}

    def list(self) -> list[dict[str, Any]]:
        return [self.public(r) for r in self.store.list()]

    @staticmethod
    def clip_state(row: dict[str, Any]) -> dict[str, Any] | None:
        """The same upload, in the shape a project's clip uses for its posts."""
        if row["status"] == "cancelled":
            return None
        state: dict[str, Any] = {"status": {"uploading": "posting", "uploaded": "posted"}.get(row["status"], row["status"]),
                                 "upload_id": row["id"], "error": row["error"]}
        if row["status"] == "queued":
            state["due_at"] = row["next_attempt_at"]
        if row["status"] == "uploaded":
            state.update(id=row["video_id"], url=row["video_url"], visibility=row["actual_privacy"],
                         posted_at=row["uploaded_at"])
        return state

    def _announce(self, row: dict[str, Any]) -> None:
        self.on_change(row["job_id"], row["clip_id"], self.clip_state(row))

    # -------------------------------------------------------------- worker

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="youtube-uploads")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.run_once()
            except Exception:
                logger.exception("youtube_worker_error")
                worked = False
            if not worked:
                self._wake.wait(self.check_seconds)
                self._wake.clear()

    def run_once(self) -> bool:
        """Upload the next video that is due. Returns False if there was nothing to do."""
        row = self.store.next_due(int(self.clock()))
        if row is None:
            return False
        found = self.find_clip(row["job_id"], row["clip_id"])
        if found is None:
            self._finish(row, ("queued",), status="failed", error="The clip no longer exists.")
        elif found.clip.get("skipped"):
            self._finish(row, ("queued",), status="cancelled", error=None)
        elif found.path is None or not found.path.is_file():
            if found.clip.get("status") in ("pending", "rendering"):
                self._finish(row, ("queued",), next_attempt_at=int(self.clock()) + 20)
            else:
                self._finish(row, ("queued",), status="failed", error="The clip's video is missing. Render it again.")
        elif not self.auth.status()["connected"]:
            self._finish(row, ("queued",), next_attempt_at=int(self.clock()) + RECONNECT_CHECK,
                         error="Waiting for you to connect YouTube.")
        else:
            self._upload(row, found.path)
        return True

    def _finish(self, row: dict[str, Any], only_if: tuple[str, ...], **values: Any) -> None:
        changed = self.store.update(row["id"], only_if=only_if, **values)
        if changed:
            self._announce(changed)

    def _upload(self, row: dict[str, Any], path: Path) -> None:
        with self._lock:
            row = self.store.get(row["id"])
            if not row or row["status"] != "queued":
                return
            stamp = _stamp(path)
            # The last check before anything leaves this computer.
            if row["privacy"] == "public" and row["approval"] != self._fingerprint(row, stamp):
                waiting = self.store.update(row["id"], only_if=("queued",), status="approval", approval=None,
                                            approved_at=None, session_url=None, bytes_sent=0)
                row_to_announce, row = waiting, None
            elif row["channel_id"] and self.auth.channel_id and row["channel_id"] != self.auth.channel_id:
                row_to_announce = self.store.update(
                    row["id"], only_if=("queued",), status="failed", session_url=None, bytes_sent=0, channel_id=None,
                    error="This was queued for a different channel. Retry to upload it to the one connected now.")
                row = None
            else:
                if row["session_url"] and row["file_stamp"] != stamp:  # re-rendered since the session began
                    row.update(session_url=None, bytes_sent=0)
                channel = self.auth.status()["channel"] or {}
                row = self.store.update(row["id"], only_if=("queued",), status="uploading", error=None,
                                        file_stamp=stamp, bytes_total=path.stat().st_size,
                                        session_url=row["session_url"], bytes_sent=row["bytes_sent"],
                                        channel_id=channel.get("id"), channel_title=channel.get("title"))
                row_to_announce = row
        if row_to_announce:
            self._announce(row_to_announce)
        if row is None:
            return
        try:
            try:
                self._transfer(row, path, self.auth.access_token())
            except Unauthorized:
                self._transfer(self.store.get(row["id"]), path, self.auth.access_token(refresh=True))
        except TransientError as error:
            self._retry_later(row["id"], str(error), error.retry_after)
        except QuotaExceeded as error:
            self._hold_for_quota(row["id"], str(error))
        except SessionExpired:
            current = self.store.get(row["id"])
            if current["bytes_sent"] >= current["bytes_total"]:
                # Everything was sent and the answer was lost: uploading again could publish it twice.
                self._finish(current, ("uploading",), status="failed",
                             error="YouTube's confirmation was lost. Check YouTube Studio before trying again.")
            else:
                self._retry_later(row["id"], "The upload session expired, so it starts again.", None, session_url=None,
                                  bytes_sent=0)
        except NotConnected as error:
            self._finish(row, ("uploading",), status="queued", error=str(error),
                         next_attempt_at=int(self.clock()) + RECONNECT_CHECK)
        except (YouTubeError, OSError) as error:
            message = str(error) if isinstance(error, YouTubeError) else "The video file couldn't be read."
            self._finish(row, ("uploading",), status="failed", error=message, session_url=None, bytes_sent=0)

    def _transfer(self, row: dict[str, Any], path: Path, token: str) -> None:
        size = row["bytes_total"]
        session = row["session_url"]
        if session:
            progress = self.client.query(token, session, size)  # ask before sending: it may have finished
        else:
            body = {"snippet": {"title": row["title"], "description": row["description"], "tags": row["tags"],
                                "categoryId": row["category_id"]},
                    "status": {"privacyStatus": row["privacy"], "selfDeclaredMadeForKids": row["made_for_kids"]}}
            session = self.client.start_session(token, body, size, row["notify_subscribers"])
            progress = Progress(0)
            if not self.store.update(row["id"], only_if=("uploading",), session_url=session, bytes_sent=0):
                return
        with path.open("rb") as handle:
            while progress.video is None:
                if self._stop.is_set():
                    return  # stays "uploading", and resumes at the next start
                handle.seek(progress.offset)
                data = handle.read(min(self.chunk_bytes, size - progress.offset))
                if not data:
                    raise TransientError("YouTube is still processing the upload.")
                before = progress.offset
                # Recorded before the last piece goes, so a lost reply is never mistaken for "not sent".
                if before + len(data) >= size and not self.store.update(row["id"], only_if=("uploading",), bytes_sent=size):
                    return
                progress = self.client.send_chunk(token, session, data, before, size)
                if progress.video is None:
                    if progress.offset <= before:
                        self.store.update(row["id"], only_if=("uploading",), bytes_sent=progress.offset)
                        raise TransientError("YouTube didn't accept the last piece.")
                    if not self.store.update(row["id"], only_if=("uploading",), bytes_sent=progress.offset, attempts=0):
                        return  # cancelled
        self._succeed(row["id"], progress.video, size)

    def _succeed(self, upload_id: str, video: dict[str, Any], size: int) -> None:
        video_id = video["id"]
        # No "only_if": the video exists on YouTube now, even if a cancel arrived during the last piece.
        row = self.store.update(upload_id, status="uploaded", video_id=video_id, bytes_sent=size, error=None,
                                video_url=f"https://www.youtube.com/watch?v={video_id}", session_url=None,
                                actual_privacy=(video.get("status") or {}).get("privacyStatus"),
                                uploaded_at=int(self.clock()))
        logger.info("youtube_uploaded upload=%s video=%s", upload_id, video_id)
        self._announce(row)

    def _retry_later(self, upload_id: str, message: str, retry_after: float | None, **values: Any) -> None:
        row = self.store.get(upload_id)
        attempts = row["attempts"] + 1
        if attempts >= MAX_ATTEMPTS:
            self._finish(row, ("uploading",), status="failed", attempts=attempts,
                         error=f"{message} Gave up after {attempts} tries.")
            return
        # Exponential backoff with jitter, and never sooner than YouTube asks.
        delay = max(min(MAX_BACKOFF, 2 ** attempts) + random.uniform(0, 1), retry_after or 0)
        self._finish(row, ("uploading",), status="queued", attempts=attempts, error=message,
                     next_attempt_at=int(self.clock() + delay + 0.999), **values)

    def _hold_for_quota(self, upload_id: str, message: str) -> None:
        until = quota_reset(self.clock())
        note = f"{message} It will continue after the limit resets."
        self._finish(self.store.get(upload_id), ("uploading",), status="queued", error=note, next_attempt_at=until,
                     session_url=None, bytes_sent=0)
        for row in self.store.list(("queued",)):
            if row["next_attempt_at"] < until:
                self._finish(row, ("queued",), next_attempt_at=until, error=note)
