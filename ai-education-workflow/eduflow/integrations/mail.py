"""Outbound email to parents and staff: Amazon SES (production) and a file-backed fake (development and tests).

Only messages a teacher approved are sent (policy: message.* needs approval). Each send carries an idempotency key
so a retried job never emails twice. There is no inbound mail handling: parents reply through their school's
usual channels, and the portal shows approved reports.
"""

from __future__ import annotations

import fcntl
import json
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class OutboundEmail:
    to: str
    subject: str
    body: str
    key: str
    message_id: str = ""


class MailProvider(ABC):
    @abstractmethod
    def send(self, to: str, subject: str, body: str, key: str) -> str: ...


class FakeMailProvider(MailProvider):
    def __init__(self, path: str | None = None):
        self.path = Path(path) if path else None
        self.sent: list[OutboundEmail] = []
        if self.path and self.path.exists():
            self.sent = [OutboundEmail(**m) for m in json.loads(self.path.read_text() or "[]")]

    @contextmanager
    def _locked(self):
        if not self.path:
            yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.path.exists():
                self.sent = [OutboundEmail(**m) for m in json.loads(self.path.read_text() or "[]")]
            yield
            self.path.write_text(json.dumps([asdict(m) for m in self.sent]))

    def send(self, to, subject, body, key):
        with self._locked():
            for m in self.sent:
                if m.key == key:
                    return m.message_id
            mid = f"fake-{uuid.uuid4().hex[:12]}"
            self.sent.append(OutboundEmail(to, subject, body, key, mid))
            return mid


class SesMailProvider(MailProvider):  # pragma: no cover - needs AWS
    def __init__(self, sender: str, region: str, client=None):
        import boto3

        self.sender = sender
        self.client = client or boto3.client("sesv2", region_name=region)
        self._sent: dict[str, str] = {}

    def send(self, to, subject, body, key):
        if key in self._sent:
            return self._sent[key]
        r = self.client.send_email(FromEmailAddress=self.sender, Destination={"ToAddresses": [to]},
                                   Content={"Simple": {"Subject": {"Data": subject[:200]}, "Body": {"Text": {"Data": body}}}},
                                   EmailTags=[{"Name": "idempotency", "Value": key[:64].replace(":", "_")}])
        self._sent[key] = r["MessageId"]
        return r["MessageId"]
