"""Publishing adapters (proposal section 08).

* YouTube Shorts: ``youtube.py`` (Data API v3).
* Instagram Reels: ``instagram.py`` (Graph API content publishing) once Meta access is verified; manual until then.
* TikTok: manual queue (``tiktok.py`` builds the export package). Direct Post excludes internal-only tools.

Every upload carries a reference tag (``cf-<publication id>``) so an ambiguous response can be reconciled
by looking the upload up before any retry.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from clipflow.shared.config import Settings


class AmbiguousResponse(Exception):
    """The platform may or may not have accepted the upload (timeout, 5xx after upload)."""


@dataclass
class UploadRequest:
    reference: str
    path: str
    title: str
    description: str
    tags: list[str] = field(default_factory=list)
    privacy: str = "private"
    paid_promotion: bool = False
    media_url: str | None = None  # public, time-limited URL (Instagram fetches the video itself)


@dataclass
class UploadResult:
    platform_id: str
    url: str


class Publisher(ABC):
    platform = "base"

    @abstractmethod
    def upload(self, req: UploadRequest, progress: dict | None = None) -> UploadResult:
        """Publish. Multi-step platforms record intermediate ids in ``progress`` (persisted by the caller)."""

    @abstractmethod
    def find_by_reference(self, reference: str) -> UploadResult | None: ...

    @abstractmethod
    def is_live(self, platform_id: str) -> bool: ...

    @abstractmethod
    def metrics(self, platform_id: str) -> dict: ...

    def reconcile(self, reference: str, progress: dict, req: UploadRequest | None = None) -> UploadResult | None:
        """After an ambiguous attempt: did it actually publish? Default: look it up by reference."""
        return self.find_by_reference(reference)


def publisher_for(platform: str, account_id: str, settings: Settings) -> Publisher | None:
    """API publisher for an account, or None when it publishes through the manual queue."""
    if platform == "youtube":
        from clipflow.integrations import youtube

        if settings.youtube_provider == "google":
            return youtube.YouTubePublisher(f"{settings.google_token_dir}/youtube_{account_id}.json")
        key = f"{settings.storage_path}/_fake/youtube_{account_id}.json"
        return _fake.setdefault(key, youtube.FakeYouTube(key))
    if platform == "instagram":
        from clipflow.integrations import instagram

        if settings.instagram_provider == "graph":
            return instagram.InstagramPublisher.from_token_file(
                f"{settings.google_token_dir}/instagram_{account_id}.json", settings.instagram_graph_version)
        key = f"{settings.storage_path}/_fake/instagram_{account_id}.json"
        return _fake.setdefault(key, instagram.FakeInstagram(key))
    return None  # TikTok and Facebook: manual queue (see tiktok.py for the export package)


_fake: dict[str, Publisher] = {}


def __getattr__(name):  # backwards-compatible access: publishers.FakeYouTube
    if name in ("FakeYouTube", "YouTubePublisher"):
        from clipflow.integrations import youtube

        return getattr(youtube, name)
    raise AttributeError(name)
