"""The resumable upload protocol:
https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.youtube.errors import NotConnected, QuotaExceeded, SessionExpired, TransientError, YouTubeError

UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
CHUNK_UNIT = 256 * 1024  # every chunk but the last must be a multiple of this
QUOTA_REASONS = ("quotaExceeded", "uploadLimitExceeded", "dailyLimitExceeded")


class Unauthorized(YouTubeError):
    """The access token was refused; refresh it and try once more."""


@dataclass
class Progress:
    offset: int = 0  # bytes YouTube has confirmed
    video: dict[str, Any] | None = None  # set once the upload is complete


def _check_session_url(url: str) -> str:
    """The access token is only ever sent to Google over HTTPS."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not (parts.hostname or "").endswith(".googleapis.com"):
        raise YouTubeError("YouTube returned an unexpected upload address.")
    return url


def _failure(response: httpx.Response) -> YouTubeError:
    reason, message = "", ""
    try:
        error = response.json().get("error", {})
        reason = (error.get("errors") or [{}])[0].get("reason", "")
        message = error.get("message", "")
    except (ValueError, AttributeError, IndexError):
        pass
    status = response.status_code
    if status == 401:
        return Unauthorized("YouTube refused the sign-in.")
    if reason in QUOTA_REASONS:
        return QuotaExceeded("YouTube's daily upload limit for this app or channel is used up.")
    if status in (429, 500, 502, 503, 504) or reason in ("rateLimitExceeded", "userRateLimitExceeded"):
        try:
            retry_after = float(response.headers.get("retry-after", ""))
        except ValueError:
            retry_after = None
        return TransientError(f"YouTube returned HTTP {status}.", retry_after)
    if reason == "youtubeSignupRequired":
        return NotConnected("This Google account has no YouTube channel. Create one, then connect again.")
    return YouTubeError(f"YouTube returned HTTP {status}. {message}".strip()[:400])


class UploadClient:
    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=httpx.Timeout(30, read=300, write=300))

    def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            return self.client.request(method, url, **kwargs)
        except httpx.HTTPError as error:
            raise TransientError(f"The connection to YouTube dropped ({type(error).__name__}).") from None

    def start_session(self, token: str, body: dict[str, Any], size: int, notify_subscribers: bool) -> str:
        response = self._send("POST", UPLOAD_URL, json=body, params={
            "uploadType": "resumable", "part": "snippet,status", "notifySubscribers": str(notify_subscribers).lower()},
            headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Length": str(size),
                     "X-Upload-Content-Type": "video/mp4"})
        if response.status_code != 200 or "location" not in response.headers:
            raise _failure(response)
        return _check_session_url(response.headers["location"])

    def query(self, token: str, session_url: str, size: int) -> Progress:
        """How far did the upload get? Also returns the video if it had already finished."""
        return self._read(self._send("PUT", _check_session_url(session_url), headers={
            "Authorization": f"Bearer {token}", "Content-Range": f"bytes */{size}", "Content-Length": "0"}), size)

    def send_chunk(self, token: str, session_url: str, data: bytes, offset: int, size: int) -> Progress:
        return self._read(self._send("PUT", _check_session_url(session_url), content=data, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "video/mp4",
            "Content-Range": f"bytes {offset}-{offset + len(data) - 1}/{size}"}), size)

    @staticmethod
    def _read(response: httpx.Response, size: int) -> Progress:
        if response.status_code in (200, 201):
            try:
                video = response.json()
                video["id"]
            except (ValueError, KeyError, TypeError):
                raise TransientError("YouTube's reply couldn't be read.") from None
            return Progress(size, video)
        if response.status_code == 308:  # "resume incomplete"; no Range header means nothing has arrived
            received = response.headers.get("range", "")
            try:
                offset = int(received.rsplit("-", 1)[1]) + 1 if received else 0
            except (IndexError, ValueError):
                raise TransientError("YouTube's reply couldn't be read.") from None
            return Progress(offset)
        if response.status_code in (404, 410):
            raise SessionExpired("The upload session expired.")
        raise _failure(response)
