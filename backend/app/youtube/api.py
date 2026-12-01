"""YouTube API routes. Responses never include tokens, the client secret or upload session addresses."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.youtube.errors import YouTubeError
from app.youtube.uploads import Privacy, UploadEdit, UploadSettings

router = APIRouter(prefix="/api/youtube", tags=["youtube"])


class QueueRequest(BaseModel):
    job_id: str
    clip_ids: list[str] | None = None
    privacy: Privacy | None = None


class ApproveRequest(BaseModel):
    ids: list[str] = Field(..., min_length=1, max_length=500)
    # The request has to say it outright, so nothing publishes by accident.
    confirm: Literal["publish-publicly"]


def _services(request: Request):
    return request.app.state.services


def _call(function, *args):
    try:
        return function(*args)
    except YouTubeError as error:
        raise HTTPException(400, str(error)) from None


@router.get("/status")
def status(request: Request):
    return _services(request).youtube.status()


@router.get("/connect")
def connect(request: Request):
    host = request.url.hostname if request.url.hostname in ("127.0.0.1", "localhost") else "127.0.0.1"
    redirect = f"http://{host}:{request.url.port or 8100}/api/youtube/callback"
    return RedirectResponse(_call(_services(request).youtube.authorization_url, redirect))


@router.get("/callback", response_class=HTMLResponse)
async def callback(request: Request, state: str = "", code: str = "", error: str = ""):
    if error:
        message = "You cancelled the YouTube sign-in." if error == "access_denied" else "Google reported a problem signing in."
    else:
        try:
            await run_in_threadpool(_services(request).youtube.finish, state, code)
            # A redirect, so the one-time code doesn't stay in the address bar.
            return RedirectResponse("/uploads?youtube=connected")
        except YouTubeError as failure:
            message = str(failure)
    return HTMLResponse(f"<p style='font-family:sans-serif'>{_escape(message)} <a href='/uploads'>Back to ClipMaster</a></p>", 400)


@router.delete("/token")
def disconnect(request: Request):
    return {"ok": True, "revoked": _services(request).youtube.disconnect()}


@router.get("/settings")
def get_settings(request: Request):
    return _services(request).uploads.settings()


@router.put("/settings")
def put_settings(request: Request, body: UploadSettings):
    return _services(request).uploads.save_settings(body)


@router.get("/uploads")
def list_uploads(request: Request):
    return {"uploads": _services(request).uploads.list()}


@router.post("/uploads")
def queue_uploads(request: Request, body: QueueRequest):
    services = _services(request)
    return {"queued": _call(services.jobs.queue_youtube, body.job_id, body.clip_ids, body.privacy)}


@router.post("/uploads/approve")
def approve(request: Request, body: ApproveRequest):
    uploads = _services(request).uploads
    return {"approved": [uploads.public(r) for r in _call(uploads.approve, body.ids)]}


@router.patch("/uploads/{upload_id}")
def edit(request: Request, upload_id: str, body: UploadEdit):
    uploads = _services(request).uploads
    return uploads.public(_call(uploads.edit, upload_id, body))


@router.post("/uploads/{upload_id}/retry")
def retry(request: Request, upload_id: str):
    uploads = _services(request).uploads
    return uploads.public(_call(uploads.retry, upload_id))


@router.post("/uploads/{upload_id}/cancel")
def cancel(request: Request, upload_id: str):
    uploads = _services(request).uploads
    return uploads.public(_call(uploads.cancel, upload_id))


@router.delete("/uploads/{upload_id}")
def remove(request: Request, upload_id: str):
    _call(_services(request).uploads.remove, upload_id)
    return {"ok": True}


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
