"""Calendar adapters: Google Calendar via the official API, and an in-memory fake."""

from __future__ import annotations

import json
import uuid
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from pathlib import Path

CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar.events", "https://www.googleapis.com/auth/calendar.readonly"]


class CalendarProvider(ABC):
    @abstractmethod
    def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        """Busy intervals (naive UTC) between start and end."""

    @abstractmethod
    def create_event(self, title: str, start: datetime, end: datetime, attendees: list[str]) -> str: ...

    @abstractmethod
    def cancel_event(self, event_id: str) -> None:
        """Remove an event (rescheduling or cancellation). A missing event is not an error."""


class FakeCalendarProvider(CalendarProvider):
    """Stand-in calendar. With ``state_file`` set, events are shared between processes through a JSON file."""

    def __init__(self, state_file: str | None = None):
        self.state_file = Path(state_file) if state_file else None
        self.events: dict[str, dict] = {}

    def _load(self) -> None:
        if self.state_file and self.state_file.exists():
            raw = json.loads(self.state_file.read_text() or "{}")
            self.events = {k: {**v, "start": datetime.fromisoformat(v["start"]), "end": datetime.fromisoformat(v["end"])}
                           for k, v in raw.items()}

    def _save(self) -> None:
        if self.state_file:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps(
                {k: {**v, "start": v["start"].isoformat(), "end": v["end"].isoformat()} for k, v in self.events.items()}))

    def add_busy(self, start: datetime, end: datetime, title: str = "Busy") -> str:
        return self.create_event(title, start, end, [])

    def busy(self, start, end):
        self._load()
        return sorted((e["start"], e["end"]) for e in self.events.values() if e["start"] < end and e["end"] > start)

    def create_event(self, title, start, end, attendees):
        self._load()
        event_id = f"evt-{uuid.uuid4().hex[:10]}"
        self.events[event_id] = {"title": title, "start": start, "end": end, "attendees": attendees}
        self._save()
        return event_id

    def cancel_event(self, event_id):
        self._load()
        self.events.pop(event_id, None)
        self._save()


class GoogleCalendarProvider(CalendarProvider):
    def __init__(self, token_file: str, calendar_id: str = "primary"):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        creds = Credentials.from_authorized_user_file(token_file, CALENDAR_SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        self.svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        self.calendar_id = calendar_id

    @staticmethod
    def _iso(dt: datetime) -> str:
        return dt.replace(tzinfo=UTC).isoformat()

    def busy(self, start, end):
        body = {"timeMin": self._iso(start), "timeMax": self._iso(end), "items": [{"id": self.calendar_id}]}
        resp = self.svc.freebusy().query(body=body).execute()
        out = []
        for b in resp["calendars"][self.calendar_id].get("busy", []):
            s = datetime.fromisoformat(b["start"].replace("Z", "+00:00")).astimezone(UTC).replace(tzinfo=None)
            e = datetime.fromisoformat(b["end"].replace("Z", "+00:00")).astimezone(UTC).replace(tzinfo=None)
            out.append((s, e))
        return out

    def create_event(self, title, start, end, attendees):
        body = {
            "summary": title,
            "start": {"dateTime": self._iso(start)},
            "end": {"dateTime": self._iso(end)},
            "attendees": [{"email": a} for a in attendees],
        }
        event = self.svc.events().insert(calendarId=self.calendar_id, body=body, sendUpdates="none").execute()
        return event["id"]

    def cancel_event(self, event_id):
        from googleapiclient.errors import HttpError

        try:
            self.svc.events().delete(calendarId=self.calendar_id, eventId=event_id, sendUpdates="all").execute()
        except HttpError as e:
            if e.resp.status not in (404, 410):  # already gone
                raise
