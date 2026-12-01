"""OAuth 2.0 for installed apps (loopback redirect with PKCE).

The client secret comes from .env, the refresh token goes to the token store,
and neither is ever logged or returned to the browser.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import Settings
from app.youtube.errors import NotConnected, TransientError, YouTubeError
from app.youtube.tokens import TokenStore, TokenStoreError, token_store

logger = logging.getLogger(__name__)
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
READ_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"  # only to show which channel you connected
SIGN_IN_SECONDS = 600


class YouTubeAuth:
    def __init__(self, settings: Settings, client: httpx.Client | None = None, store: TokenStore | None = None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=30)
        self.store = store or token_store(settings)
        self._lock = threading.RLock()
        self._pending: dict[str, dict[str, Any]] = {}  # state -> verifier, redirect and age
        self._access: tuple[str, float] | None = None
        self._stored: dict[str, Any] | None = None  # cached so the Keychain isn't asked on every page refresh

    @property
    def configured(self) -> bool:
        return bool(self.settings.youtube_client_id and self.settings.youtube_client_secret.get_secret_value().strip())

    def _credentials(self) -> dict[str, str]:
        return {"client_id": self.settings.youtube_client_id,
                "client_secret": self.settings.youtube_client_secret.get_secret_value().strip()}

    def stored(self) -> dict[str, Any]:
        with self._lock:
            if self._stored is None:
                self._stored = self.store.load()
            return self._stored

    def _remember(self, payload: dict[str, Any]) -> None:
        try:
            self.store.save(payload)
        except (TokenStoreError, OSError):
            raise YouTubeError("The sign-in couldn't be saved on this computer.") from None
        self._stored = payload

    @property
    def channel_id(self) -> str | None:
        return (self.stored().get("channel") or {}).get("id")

    def status(self) -> dict[str, Any]:
        """Safe for the browser: never contains a token or the client secret."""
        stored = self.stored()
        connected = bool(stored.get("refresh_token")) and not stored.get("expired")
        return {"configured": self.configured, "connected": connected,
                "needs_reconnect": bool(stored.get("expired")),
                "channel": stored.get("channel") if stored.get("refresh_token") else None,
                "connected_at": stored.get("saved_at"),
                "token_storage": self.store.kind, "error": None}

    # -------------------------------------------------------------- sign-in

    def authorization_url(self, redirect_uri: str) -> str:
        if not self.configured:
            raise YouTubeError("Add YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET to .env, then restart ClipMaster.")
        verifier = secrets.token_urlsafe(64)[:96]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(32)
        with self._lock:
            now = time.time()
            self._pending = {k: v for k, v in self._pending.items() if now - v["created"] < SIGN_IN_SECONDS}
            self._pending[state] = {"verifier": verifier, "redirect_uri": redirect_uri, "created": now}
        return f"{AUTH_URL}?" + urlencode({
            "client_id": self.settings.youtube_client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "scope": f"{UPLOAD_SCOPE} {READ_SCOPE}", "code_challenge": challenge, "code_challenge_method": "S256",
            "state": state, "access_type": "offline", "prompt": "consent"})

    def finish(self, state: str, code: str) -> None:
        with self._lock:
            pending = self._pending.pop(state, None)
        if pending is None or time.time() - pending["created"] >= SIGN_IN_SECONDS:
            raise YouTubeError("This sign-in link expired or didn't come from ClipMaster. Start again from the Uploads page.")
        try:
            response = self.client.post(TOKEN_URL, data={
                **self._credentials(), "code": code, "code_verifier": pending["verifier"],
                "grant_type": "authorization_code", "redirect_uri": pending["redirect_uri"]})
        except httpx.HTTPError:
            raise YouTubeError("Couldn't reach Google to finish signing in. Try again.") from None
        if response.status_code != 200:
            raise YouTubeError(f"Google rejected the sign-in (HTTP {response.status_code}).")
        payload = response.json()
        if UPLOAD_SCOPE not in str(payload.get("scope", UPLOAD_SCOPE)).split():
            raise YouTubeError("Upload permission wasn't granted. Connect again and tick every box Google shows.")
        if not payload.get("refresh_token"):
            raise YouTubeError("Google didn't return a refresh token. Remove ClipMaster's access in your Google account, "
                               "then connect again.")
        with self._lock:
            self._access = (payload["access_token"], time.time() + int(payload.get("expires_in", 3600)) - 60)
            self._remember({"refresh_token": payload["refresh_token"], "saved_at": int(time.time()),
                            "channel": self._channel(payload["access_token"])})
        logger.info("youtube_connected")

    def _channel(self, token: str) -> dict[str, str] | None:
        """Which channel uploads will go to. Not knowing it doesn't stop the connection."""
        try:
            response = self.client.get(CHANNELS_URL, params={"part": "snippet", "mine": "true"},
                                       headers={"Authorization": f"Bearer {token}"})
            item = response.json()["items"][0] if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError, KeyError, IndexError):
            return None
        return {"id": item["id"], "title": item.get("snippet", {}).get("title", "Your channel")} if item else None

    def disconnect(self) -> bool:
        """Forget the sign-in here and ask Google to revoke it. Returns whether Google confirmed."""
        with self._lock:
            token = self.stored().get("refresh_token")
            self.store.delete()
            self._stored, self._access = {}, None
        if not token:
            return True
        try:
            return self.client.post(REVOKE_URL, data={"token": token}).status_code == 200
        except httpx.HTTPError:
            return False

    # --------------------------------------------------------------- tokens

    def access_token(self, refresh: bool = False) -> str:
        with self._lock:
            if self._access and not refresh and self._access[1] > time.time():
                return self._access[0]
            stored = self.stored()
            if not stored.get("refresh_token") or stored.get("expired"):
                raise NotConnected("Connect YouTube to continue.")
            if not self.configured:
                raise NotConnected("The YouTube client ID or secret is missing from .env.")
            try:
                response = self.client.post(TOKEN_URL, data={
                    **self._credentials(), "grant_type": "refresh_token", "refresh_token": stored["refresh_token"]})
            except httpx.HTTPError:
                raise TransientError("Couldn't reach Google.") from None
            if response.status_code >= 500 or response.status_code == 429:
                raise TransientError(f"Google's sign-in service returned HTTP {response.status_code}.")
            if response.status_code != 200:
                if _error_code(response) == "invalid_grant":  # revoked, or the 7-day test-mode limit
                    self._remember({**stored, "expired": True})
                    raise NotConnected("YouTube access expired. Connect YouTube again.")
                raise NotConnected("Google refused the app's credentials. Check YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET.")
            payload = response.json()
            self._access = (payload["access_token"], time.time() + int(payload.get("expires_in", 3600)) - 60)
            return self._access[0]


def _error_code(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", ""))
    except (ValueError, AttributeError):
        return ""
