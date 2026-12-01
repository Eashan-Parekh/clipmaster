from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api import router
from app.config import PROJECT_DIR, Settings, get_settings
from app.logging_config import configure_logging
from app.pipeline.jobs import ClipJobs
from app.pipeline.publish import Instagram
from app.pipeline.writer import Writer
from app.youtube.api import router as youtube_router
from app.youtube.auth import YouTubeAuth
from app.youtube.client import UploadClient
from app.youtube.store import UploadStore
from app.youtube.uploads import Uploads

logger = logging.getLogger(__name__)
FRONTEND_DIST = PROJECT_DIR / "frontend" / "dist"
LOCAL_HOSTS = ["localhost", "127.0.0.1", "testserver"]


@dataclass
class Services:
    settings: Settings
    writer: Writer
    instagram: Instagram
    youtube: YouTubeAuth
    uploads: Uploads
    jobs: ClipJobs


def origin_allowed(origin: str | None) -> bool:
    """Only pages served from this machine may drive the API from a browser."""
    return origin is None or urlsplit(origin).hostname in LOCAL_HOSTS


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    writer, instagram = Writer(settings.ollama_url, settings.ollama_model), Instagram(settings)
    youtube = YouTubeAuth(settings)
    uploads = Uploads(UploadStore(settings.database_path), youtube, UploadClient(),
                      chunk_bytes=settings.youtube_chunk_mb * 1024 * 1024)
    jobs = ClipJobs(settings, writer, instagram, uploads)
    app.state.services = Services(settings, writer, instagram, youtube, uploads, jobs)
    jobs.start_workers()
    uploads.start()
    logger.info("application_started media_dir=%s", settings.media_dir)
    try:
        yield
    finally:
        uploads.stop()
        jobs.stop()
        logger.info("application_stopped")


app = FastAPI(title="ClipMaster API", version="0.1.0", lifespan=lifespan)
# Rejects DNS-rebinding requests that reach 127.0.0.1 under a foreign host name.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)


@app.middleware("http")
async def guard_and_log(request: Request, call_next):  # type: ignore[no-untyped-def]
    if request.method not in ("GET", "HEAD", "OPTIONS") and not origin_allowed(request.headers.get("origin")):
        return JSONResponse(status_code=403, content={"detail": "Cross-site requests are not allowed."})
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("unhandled_request_error method=%s path=%s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": "Internal server error."})
    elapsed_ms = (time.perf_counter() - started) * 1000
    logger.info("request_completed method=%s path=%s status=%s duration_ms=%.1f", request.method, request.url.path, response.status_code, elapsed_ms)
    return response


@app.get("/health", tags=["system"])
def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "clipmaster-api"}


app.include_router(router)
app.include_router(youtube_router)


# The built React app, when present (`npm run build`).
if (FRONTEND_DIST / "index.html").is_file():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def single_page_app(path: str):
        if path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not found."})
        return FileResponse(FRONTEND_DIST / "index.html")
