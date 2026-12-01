"""Posting finished clips to Instagram. YouTube lives in app/youtube/.

Instagram: the Instagram Graph API through Facebook Login for Business, the only
variant Meta documents for uploading a local file. Needs a professional
(Business or Creator) Instagram account linked to a Facebook Page, and a token
with instagram_basic and instagram_content_publish, in .env.

TikTok: TikTok's API only posts privately until TikTok audits the app, so
ClipMaster prepares the video and caption for you to post from your phone.

Tokens are never logged or sent to the browser.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)
GRAPH = "https://graph.facebook.com/v27.0"


class PublishError(RuntimeError):
    """A problem the user can act on. Never contains a token."""


def _graph_error(response: httpx.Response) -> str:
    try:
        error = response.json().get("error", {})
        message = error.get("error_user_msg") or error.get("message") or ""
    except ValueError:
        message = ""
    return f"Instagram returned HTTP {response.status_code}. {message}".strip()


# ---------------------------------------------------------------- Instagram


class Instagram:
    def __init__(self, settings: Settings, client: httpx.Client | None = None, poll_seconds: float = 10):
        self.settings = settings
        self.client = client or httpx.Client(timeout=120)
        self.poll_seconds = poll_seconds
        self._user_id: str | None = None

    @property
    def token(self) -> str:
        return self.settings.instagram_access_token.get_secret_value().strip()

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"OAuth {self.token}"}

    def user_id(self) -> str:
        if self.settings.instagram_user_id:
            return self.settings.instagram_user_id
        if self._user_id:
            return self._user_id
        response = self.client.get(f"{GRAPH}/me/accounts", params={"fields": "instagram_business_account{id,username}"},
                                   headers=self._auth())
        if response.status_code != 200:
            raise PublishError(_graph_error(response))
        for page in response.json().get("data", []):
            account = page.get("instagram_business_account")
            if account and account.get("id"):
                self._user_id = account["id"]
                return self._user_id
        raise PublishError("No Instagram professional account is linked to a Facebook Page on this token. "
                           "See the Instagram section of the README.")

    def status(self) -> dict[str, Any]:
        if not self.token:
            return {"configured": False, "connected": False, "username": None, "error": None}
        try:
            user_id = self.user_id()
            response = self.client.get(f"{GRAPH}/{user_id}", params={"fields": "username"}, headers=self._auth(), timeout=10)
            if response.status_code != 200:
                raise PublishError(_graph_error(response))
            return {"configured": True, "connected": True, "username": response.json().get("username"), "error": None}
        except (PublishError, httpx.HTTPError) as error:
            message = str(error) if isinstance(error, PublishError) else "Could not reach Instagram."
            return {"configured": True, "connected": False, "username": None, "error": message}

    def post(self, video: Path, caption: str) -> dict[str, Any]:
        if not self.token:
            raise PublishError("Add INSTAGRAM_ACCESS_TOKEN to .env to post to Instagram.")
        user_id = self.user_id()
        size = video.stat().st_size
        if size > 300 * 1024 * 1024:
            raise PublishError("Instagram's limit is 300 MB per reel.")
        try:
            create = self.client.post(f"{GRAPH}/{user_id}/media", headers=self._auth(), data={
                "media_type": "REELS", "upload_type": "resumable", "caption": caption[:2200]})
            if create.status_code != 200:
                raise PublishError(_graph_error(create))
            container = create.json()["id"]
            upload_uri = create.json().get("uri") or f"https://rupload.facebook.com/ig-api-upload/v27.0/{container}"
            with video.open("rb") as handle:
                upload = self.client.post(upload_uri, content=handle.read(), timeout=600,
                                          headers={**self._auth(), "offset": "0", "file_size": str(size)})
            if upload.status_code != 200:
                raise PublishError(_graph_error(upload))
            deadline = time.time() + 600
            while True:
                check = self.client.get(f"{GRAPH}/{container}", params={"fields": "status_code,status"}, headers=self._auth())
                state = check.json().get("status_code") if check.status_code == 200 else None
                if state == "FINISHED":
                    break
                if state in ("ERROR", "EXPIRED"):
                    raise PublishError(f"Instagram could not process the video: {check.json().get('status', state)}")
                if time.time() > deadline:
                    raise PublishError("Instagram took too long to process the video. Try posting it again later.")
                time.sleep(self.poll_seconds)
            publish = self.client.post(f"{GRAPH}/{user_id}/media_publish", headers=self._auth(), data={"creation_id": container})
            if publish.status_code != 200:
                raise PublishError(_graph_error(publish))
            media_id = publish.json()["id"]
            link = self.client.get(f"{GRAPH}/{media_id}", params={"fields": "permalink"}, headers=self._auth())
            url = link.json().get("permalink") if link.status_code == 200 else None
            return {"id": media_id, "url": url, "visibility": "public"}
        except httpx.HTTPError as error:
            raise PublishError(f"Could not reach Instagram ({type(error).__name__}).") from None
