"""Problems with YouTube, sorted by what should happen next. Messages never contain tokens or upload URLs."""
from __future__ import annotations


class YouTubeError(RuntimeError):
    """Permanent: the user has to change something."""


class NotConnected(YouTubeError):
    """Uploads wait until the account is connected again."""


class TransientError(YouTubeError):
    """Worth trying again after a pause."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class QuotaExceeded(YouTubeError):
    """Today's allowance is used up."""


class SessionExpired(YouTubeError):
    """The resumable upload session no longer exists."""
