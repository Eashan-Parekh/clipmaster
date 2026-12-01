from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_DIR = BACKEND_DIR.parent


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and an optional .env file."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_DIR / ".env",
        env_prefix="CLIPMASTER_",
        case_sensitive=False,
        extra="ignore",
    )

    log_level: str = "INFO"
    media_dir: Path = Field(default_factory=lambda: PROJECT_DIR / "media")
    private_dir: Path = Field(default_factory=lambda: PROJECT_DIR / "data")  # sign-in tokens

    whisper_model: str = "small"  # tiny, base, small, medium; larger is slower and more accurate
    whisper_device: Literal["auto", "cpu", "mps"] = "auto"  # auto: the Apple GPU if it works, else the processor
    render_workers: int = Field(3, ge=1, le=8)  # clips rendered at the same time
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "llama3.2:3b"
    caption_font: str = "/System/Library/Fonts/Supplemental/Arial Black.ttf"

    # Posting accounts use their conventional names, without the CLIPMASTER_ prefix.
    instagram_access_token: SecretStr = Field(SecretStr(""), validation_alias="INSTAGRAM_ACCESS_TOKEN")
    instagram_user_id: str = Field("", validation_alias="INSTAGRAM_USER_ID")
    youtube_client_id: str = Field("", validation_alias="YOUTUBE_CLIENT_ID")
    youtube_client_secret: SecretStr = Field(SecretStr(""), validation_alias="YOUTUBE_CLIENT_SECRET")
    youtube_token_store: Literal["auto", "keychain", "file"] = "auto"  # auto: the macOS Keychain, else a private file
    youtube_chunk_mb: int = Field(4, ge=1, le=64)  # upload piece size; progress updates after each piece

    @field_validator("media_dir", "private_dir", mode="before")
    @classmethod
    def resolve_relative_dirs(cls, value: str | Path) -> Path:
        path = Path(value).expanduser()
        return path if path.is_absolute() else PROJECT_DIR / path

    @property
    def jobs_dir(self) -> Path:
        return self.media_dir.expanduser().resolve() / "jobs"

    @property
    def models_dir(self) -> Path:
        return self.media_dir.expanduser().resolve() / "models"

    @property
    def youtube_token_path(self) -> Path:
        return self.private_dir.expanduser().resolve() / ".youtube_token.json"

    @property
    def database_path(self) -> Path:
        return self.private_dir.expanduser().resolve() / "clipmaster.sqlite3"

    @property
    def instagram_token_path(self) -> Path:
        return self.private_dir.expanduser().resolve() / ".instagram_token.json"


@lru_cache
def get_settings() -> Settings:
    return Settings()
