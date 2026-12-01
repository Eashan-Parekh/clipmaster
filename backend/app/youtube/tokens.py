"""Where the YouTube refresh token is kept.

On macOS it goes in the login Keychain, which encrypts it at rest. Elsewhere, or
if the Keychain can't be used, it goes in a file only this user can read. Only
the long-lived refresh token is stored; access tokens live in memory.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Protocol

from app.config import Settings

logger = logging.getLogger(__name__)
SECURITY = "/usr/bin/security"


class TokenStoreError(RuntimeError):
    pass


class TokenStore(Protocol):
    kind: str

    def load(self) -> dict[str, Any]: ...
    def save(self, payload: dict[str, Any]) -> None: ...
    def delete(self) -> None: ...


class FileTokenStore:
    kind = "file"

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.unlink(missing_ok=True)  # so the new file is created with the private mode
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temporary, self.path)

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)


class KeychainTokenStore:
    kind = "keychain"
    SERVICE = "ClipMaster YouTube"

    def __init__(self, account: str, run=subprocess.run):
        self.account = account
        self._run = run

    def _command(self, arguments: list[str], text: str | None = None) -> subprocess.CompletedProcess:
        try:
            return self._run([SECURITY, *arguments], input=text, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            raise TokenStoreError("The macOS Keychain didn't respond.") from None

    def load(self) -> dict[str, Any]:
        found = self._command(["find-generic-password", "-s", self.SERVICE, "-a", self.account, "-w"])
        if found.returncode != 0:
            return {}
        try:
            return json.loads(base64.b64decode(found.stdout.strip()))
        except ValueError:
            return {}

    def save(self, payload: dict[str, Any]) -> None:
        secret = base64.b64encode(json.dumps(payload).encode()).decode()  # no spaces or quotes to escape
        # Sent on stdin: a command-line argument would be visible to other processes.
        self._command(["-i"], f'add-generic-password -U -s "{self.SERVICE}" -a "{self.account}" -w {secret}\n')
        if self.load() != payload:  # interactive mode doesn't report failures, so read it back
            raise TokenStoreError("Couldn't save the sign-in to the macOS Keychain.")

    def delete(self) -> None:
        self._command(["delete-generic-password", "-s", self.SERVICE, "-a", self.account])


class FallbackTokenStore:
    """Keychain first; the private file if the Keychain refuses (for example in a session with no login keychain)."""

    def __init__(self, primary: TokenStore, fallback: TokenStore):
        self.primary, self.fallback = primary, fallback

    @property
    def kind(self) -> str:
        return self.fallback.kind if self.fallback.load() else self.primary.kind

    def load(self) -> dict[str, Any]:
        stored = self.fallback.load()
        if stored:
            return stored
        try:
            return self.primary.load()
        except TokenStoreError:
            return {}

    def save(self, payload: dict[str, Any]) -> None:
        try:
            self.primary.save(payload)
        except TokenStoreError as error:
            logger.warning("keychain_unavailable using_private_file reason=%s", error)
            self.fallback.save(payload)
        else:
            self.fallback.delete()

    def delete(self) -> None:
        self.fallback.delete()
        try:
            self.primary.delete()
        except TokenStoreError:
            logger.warning("keychain_delete_failed")


def token_store(settings: Settings) -> TokenStore:
    file = FileTokenStore(settings.youtube_token_path)
    if settings.youtube_token_store == "file" or (settings.youtube_token_store == "auto" and sys.platform != "darwin"):
        return file
    # One Keychain entry per installation, so two copies of the app don't overwrite each other.
    keychain = KeychainTokenStore(hashlib.sha256(str(settings.youtube_token_path).encode()).hexdigest()[:16])
    return keychain if settings.youtube_token_store == "keychain" else FallbackTokenStore(keychain, file)
