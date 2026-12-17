"""Twitch: EventSub webhook verification and the Clips API (proposal section 04).

EventSub messages are verified with HMAC-SHA256 over message id + timestamp + body, rejected if older than
10 minutes, and deduplicated by message id by the caller. Chat messages are only counted (per creator per
minute) for velocity; their text is not stored.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta

MAX_AGE = timedelta(minutes=10)


class InvalidSignature(Exception):
    pass


def verify_eventsub(secret: str, headers: dict[str, str], body: bytes, now: datetime | None = None) -> None:
    h = {k.lower(): v for k, v in headers.items()}
    msg_id = h.get("twitch-eventsub-message-id", "")
    ts = h.get("twitch-eventsub-message-timestamp", "")
    sig = h.get("twitch-eventsub-message-signature", "")
    if not (msg_id and ts and sig):
        raise InvalidSignature("missing EventSub headers")
    expected = "sha256=" + hmac.new(secret.encode(), (msg_id + ts).encode() + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise InvalidSignature("bad signature")
    # Twitch sends RFC 3339 with up to nanoseconds; Python parses up to microseconds.
    sent = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", ts).replace("Z", "+00:00"))
    if (now or datetime.now(UTC)) - sent > MAX_AGE:
        raise InvalidSignature("message too old (possible replay)")


def sign_eventsub(secret: str, msg_id: str, ts: str, body: bytes) -> str:
    """For tests and local simulation."""
    return "sha256=" + hmac.new(secret.encode(), (msg_id + ts).encode() + body, hashlib.sha256).hexdigest()


class TwitchClips:
    """Helix Clips API with an app access token (client credentials)."""

    def __init__(self, client_id: str, client_secret: str):
        import httpx

        self.http = httpx.Client(timeout=20)
        self.client_id = client_id
        tok = self.http.post("https://id.twitch.tv/oauth2/token", params={
            "client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials"})
        tok.raise_for_status()
        self.token = tok.json()["access_token"]

    def recent_clips(self, broadcaster_id: str, since: datetime) -> list[dict]:
        r = self.http.get("https://api.twitch.tv/helix/clips", params={
            "broadcaster_id": broadcaster_id, "started_at": since.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "first": 50}, headers={"Client-Id": self.client_id, "Authorization": f"Bearer {self.token}"})
        r.raise_for_status()
        return [{"id": c["id"], "created_at": c["created_at"], "views": c["view_count"], "vod_offset": c.get("vod_offset"),
                 "title": c["title"]} for c in r.json().get("data", [])]
