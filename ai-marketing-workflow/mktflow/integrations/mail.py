"""Outbound email: Amazon SES (production) and a file-backed fake (development and tests).

Platform mail (alerts) goes from the platform sender. Outreach goes from the business's own verified identity, with
a List-Unsubscribe header (RFC 8058 one-click) and a footer holding the postal address and an unsubscribe link
(services/outreach.py builds them). Each send carries an idempotency key so a retried job never emails twice.
"""

from __future__ import annotations

import fcntl
import json
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class OutboundEmail:
    to: str
    subject: str
    body: str
    key: str
    message_id: str = ""
    sender: str = ""
    reply_to: str = ""
    headers: dict = field(default_factory=dict)


class MailProvider(ABC):
    @abstractmethod
    def send(self, to: str, subject: str, body: str, key: str, *, sender: str | None = None, reply_to: str | None = None,
             headers: dict | None = None) -> str: ...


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

    def send(self, to, subject, body, key, *, sender=None, reply_to=None, headers=None):
        with self._locked():
            for m in self.sent:
                if m.key == key:
                    return m.message_id
            mid = f"fake-{uuid.uuid4().hex[:12]}"
            self.sent.append(OutboundEmail(to, subject, body, key, mid, sender or "", reply_to or "", dict(headers or {})))
            return mid


class SesMailProvider(MailProvider):  # pragma: no cover - needs AWS
    def __init__(self, sender: str, region: str, client=None, configuration_set: str | None = None):
        import boto3

        self.sender = sender
        self.client = client or boto3.client("sesv2", region_name=region)
        self.configuration_set = configuration_set
        self._sent: dict[str, str] = {}

    def send(self, to, subject, body, key, *, sender=None, reply_to=None, headers=None):
        if key in self._sent:
            return self._sent[key]
        simple = {"Subject": {"Data": subject[:200]}, "Body": {"Text": {"Data": body}}}
        if headers:
            simple["Headers"] = [{"Name": k, "Value": v} for k, v in headers.items()]
        kwargs = {"FromEmailAddress": sender or self.sender, "Destination": {"ToAddresses": [to]},
                  "Content": {"Simple": simple},
                  "EmailTags": [{"Name": "idempotency", "Value": key[:64].replace(":", "_")}]}
        if reply_to:
            kwargs["ReplyToAddresses"] = [reply_to]
        if self.configuration_set:  # bounce and complaint events flow back through SNS
            kwargs["ConfigurationSetName"] = self.configuration_set
        r = self.client.send_email(**kwargs)
        self._sent[key] = r["MessageId"]
        return r["MessageId"]
