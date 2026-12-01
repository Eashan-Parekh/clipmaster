"""Clip jobs API: long videos in, captioned vertical shorts out, then posting."""
from __future__ import annotations

import shutil
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.pipeline.jobs import PLATFORMS, ClipEdit, JobError, JobRequest
from app.pipeline.media import free_bytes
from app.pipeline.transcribe import model_downloaded

router = APIRouter(prefix="/api", tags=["clipmaster"])
MAX_REFERENCE_BYTES = 10 * 1024 * 1024


def jobs(request: Request):
    return request.app.state.services.jobs


def _call(function, *args):
    try:
        return function(*args)
    except JobError as error:
        raise HTTPException(400, str(error)) from None


class PathRequest(BaseModel):
    path: str = Field(..., max_length=2000)


class PostRequest(BaseModel):
    platforms: list[str] = Field(..., min_length=1)
    clip_ids: list[str] | None = None


@router.get("/status")
async def status(request: Request):
    s = request.app.state.services
    writer = await run_in_threadpool(s.writer.status)
    instagram = await run_in_threadpool(s.instagram.status)
    return {
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "whisper": {"model": s.settings.whisper_model, "downloaded": model_downloaded(s.settings.whisper_model)},
        "writer": writer,
        "font": Path(s.settings.caption_font).is_file(),
        "free_bytes": free_bytes(s.settings.jobs_dir),
        "instagram": instagram,
        "youtube": s.youtube.status(),
    }


@router.get("/jobs")
def list_jobs(request: Request):
    return {"jobs": jobs(request).list()}


@router.post("/jobs")
def create_job(request: Request, body: JobRequest):
    return jobs(request).create(body)


@router.get("/jobs/{job_id}")
def get_job(request: Request, job_id: str):
    return _call(jobs(request).get, job_id)


@router.put("/jobs/{job_id}")
def update_job(request: Request, job_id: str, body: JobRequest):
    return _call(jobs(request).update, job_id, body)


@router.delete("/jobs/{job_id}")
def delete_job(request: Request, job_id: str):
    _call(jobs(request).delete, job_id)
    return {"ok": True}


@router.post("/jobs/{job_id}/source-path")
async def source_path(request: Request, job_id: str, body: PathRequest):
    return await run_in_threadpool(_call, jobs(request).set_source_path, job_id, body.path)


@router.put("/jobs/{job_id}/source")
async def upload_source(request: Request, job_id: str, filename: str = Query(..., max_length=300)):
    """Raw request body straight to disk: a long video is never held in memory or copied twice."""
    manager = jobs(request)
    target = _call(manager.upload_target, job_id, filename)
    length = int(request.headers.get("content-length") or 0)
    if length and free_bytes(target.parent) < length + 2 * 1024**3:
        raise HTTPException(400, "Not enough free disk space for this upload plus its clips. "
                                 "Use 'Choose a file on this Mac' instead to skip the copy.")
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".part")
    try:
        with partial.open("wb") as handle:
            async for chunk in request.stream():
                handle.write(chunk)
        partial.replace(target)
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    return await run_in_threadpool(_call, manager.attach_upload, job_id, target, Path(filename).name)


@router.post("/jobs/{job_id}/references")
async def add_reference(request: Request, job_id: str, file: UploadFile):
    data = await file.read(MAX_REFERENCE_BYTES + 1)
    if len(data) > MAX_REFERENCE_BYTES:
        raise HTTPException(400, "Reference files can be at most 10 MB.")
    return _call(jobs(request).add_reference, job_id, file.filename or "reference", data)


@router.delete("/jobs/{job_id}/references/{name}")
def remove_reference(request: Request, job_id: str, name: str):
    return _call(jobs(request).remove_reference, job_id, name)


@router.post("/jobs/{job_id}/start")
def start_job(request: Request, job_id: str):
    return _call(jobs(request).start, job_id)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(request: Request, job_id: str):
    return _call(jobs(request).cancel, job_id)


@router.patch("/jobs/{job_id}/clips/{clip_id}")
def edit_clip(request: Request, job_id: str, clip_id: str, body: ClipEdit):
    return _call(jobs(request).edit_clip, job_id, clip_id, body)


@router.get("/jobs/{job_id}/clips/{clip_id}/video")
def clip_video(request: Request, job_id: str, clip_id: str, download: bool = False):
    path = _call(jobs(request).clip_file, job_id, clip_id, "video")
    if not path.is_file():
        raise HTTPException(404, "Video not found.")
    return FileResponse(path, media_type="video/mp4", filename=path.name if download else None,
                        content_disposition_type="attachment" if download else "inline")


@router.get("/jobs/{job_id}/clips/{clip_id}/thumb")
def clip_thumb(request: Request, job_id: str, clip_id: str):
    path = _call(jobs(request).clip_file, job_id, clip_id, "thumb")
    if not path.is_file():
        raise HTTPException(404, "Thumbnail not found.")
    return FileResponse(path, media_type="image/jpeg")


@router.post("/jobs/{job_id}/post")
def post(request: Request, job_id: str, body: PostRequest):
    unknown = [p for p in body.platforms if p not in PLATFORMS]
    if unknown:
        raise HTTPException(400, f"Unknown platform: {unknown[0]}")
    return _call(jobs(request).post, job_id, body.clip_ids, body.platforms)


@router.delete("/jobs/{job_id}/clips/{clip_id}/posts/{platform}")
def unqueue(request: Request, job_id: str, clip_id: str, platform: str):
    return _call(jobs(request).unqueue, job_id, clip_id, platform)


@router.get("/jobs/{job_id}/kit.txt")
def kit(request: Request, job_id: str):
    text = _call(jobs(request).kit_text, job_id)
    return PlainTextResponse(text, headers={"Content-Disposition": 'attachment; filename="tiktok-captions.txt"'})
