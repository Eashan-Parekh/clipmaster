from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def isolate_from_real_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Tests must never use the real .env credentials, saved tokens or projects."""
    monkeypatch.setenv("CLIPMASTER_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("CLIPMASTER_PRIVATE_DIR", str(tmp_path / "private"))
    for name in ("INSTAGRAM_ACCESS_TOKEN", "INSTAGRAM_USER_ID", "YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("CLIPMASTER_YOUTUBE_TOKEN_STORE", "file")  # tests never touch the real Keychain
    monkeypatch.setenv("CLIPMASTER_OLLAMA_URL", "http://127.0.0.1:9")  # tests never use the real local model
    from app.config import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def client() -> TestClient:
    from app.main import app
    with TestClient(app) as test_client:
        yield test_client
