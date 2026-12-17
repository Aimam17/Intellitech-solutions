"""Mailbox adapters: Gmail via the official API with scoped OAuth, and an in-memory fake."""

from __future__ import annotations

import base64
import fcntl
import json
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage as MimeMessage
from email.utils import parseaddr
from pathlib import Path

# Minimum scopes: read and label mail, create drafts, send drafts. No delete, no settings access.
GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
]


@dataclass
class Attachment:
    filename: str
    mime_type: str
    data: bytes


@dataclass
class InboundEmail:
    message_id: str
    thread_id: str | None
    sender: str
    subject: str
    body: str
    received_at: datetime
    attachments: list[Attachment] = field(default_factory=list)

    @property
    def sender_address(self) -> str:
        return parseaddr(self.sender)[1].lower()


class MailProvider(ABC):
    @abstractmethod
    def fetch_new(self, limit: int = 50) -> list[InboundEmail]:
        """Messages not yet picked up. Must be safe to call repeatedly (dedupe happens by message id)."""

    @abstractmethod
    def get(self, message_id: str) -> InboundEmail: ...

    @abstractmethod
    def create_draft(self, to: str, subject: str, body: str, thread_id: str | None = None) -> str: ...

    @abstractmethod
    def send_draft(self, draft_id: str) -> str:
        """Send a draft; return the provider's sent message id (the delivery confirmation)."""

    @abstractmethod
    def quarantine(self, message_id: str) -> None: ...


class FakeMailProvider(MailProvider):
    """Stand-in mailbox for local runs and tests. With ``state_file`` set, state is kept in a JSON file so
    the API process and worker processes see the same mailbox."""

    def __init__(self, state_file: str | None = None):
        self.state_file = Path(state_file) if state_file else None
        self.inbox: dict[str, InboundEmail] = {}
        self._fetched: set[str] = set()
        self.drafts: dict[str, dict] = {}
        self.sent: list[dict] = []
        self.quarantined: set[str] = set()

    # -- persistence (only when state_file is set) -------------------------------------------
    @contextmanager
    def _state(self, write: bool = False):
        if not self.state_file:
            yield
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.state_file, "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.seek(0)
            raw = fh.read()
            self._load(json.loads(raw) if raw.strip() else {})
            yield
            if write:
                fh.seek(0)
                fh.truncate()
                json.dump(self._dump(), fh)
            fcntl.flock(fh, fcntl.LOCK_UN)

    def _dump(self) -> dict:
        return {
            "inbox": [{**{k: v for k, v in vars(m).items() if k != "attachments"},
                       "received_at": m.received_at.isoformat(),
                       "attachments": [{"filename": a.filename, "mime_type": a.mime_type,
                                        "data": base64.b64encode(a.data).decode()} for a in m.attachments]}
                      for m in self.inbox.values()],
            "fetched": sorted(self._fetched), "drafts": self.drafts, "sent": self.sent,
            "quarantined": sorted(self.quarantined),
        }

    def _load(self, d: dict) -> None:
        self.inbox = {}
        for m in d.get("inbox", []):
            atts = [Attachment(a["filename"], a["mime_type"], base64.b64decode(a["data"])) for a in m["attachments"]]
            self.inbox[m["message_id"]] = InboundEmail(m["message_id"], m["thread_id"], m["sender"], m["subject"],
                                                       m["body"], datetime.fromisoformat(m["received_at"]), atts)
        self._fetched = set(d.get("fetched", []))
        self.drafts = d.get("drafts", {})
        self.sent = d.get("sent", [])
        self.quarantined = set(d.get("quarantined", []))

    # -- MailProvider ------------------------------------------------------------------------
    def deliver(self, sender: str, subject: str, body: str, attachments: list[Attachment] | None = None,
                message_id: str | None = None) -> InboundEmail:
        with self._state(write=True):
            msg = InboundEmail(
                message_id=message_id or f"msg-{uuid.uuid4().hex[:12]}",
                thread_id=f"thr-{uuid.uuid4().hex[:8]}",
                sender=sender,
                subject=subject,
                body=body,
                received_at=datetime.now(UTC).replace(tzinfo=None),
                attachments=attachments or [],
            )
            self.inbox[msg.message_id] = msg
        return msg

    def fetch_new(self, limit=50):
        with self._state(write=True):
            new = [m for mid, m in self.inbox.items() if mid not in self._fetched][:limit]
            self._fetched.update(m.message_id for m in new)
        return new

    def get(self, message_id):
        with self._state():
            return self.inbox[message_id]

    def create_draft(self, to, subject, body, thread_id=None):
        with self._state(write=True):
            draft_id = f"draft-{uuid.uuid4().hex[:10]}"
            self.drafts[draft_id] = {"to": to, "subject": subject, "body": body, "thread_id": thread_id}
        return draft_id

    def send_draft(self, draft_id):
        with self._state(write=True):
            draft = self.drafts.pop(draft_id)
            sent_id = f"sent-{uuid.uuid4().hex[:10]}"
            self.sent.append({**draft, "id": sent_id})
        return sent_id

    def quarantine(self, message_id):
        with self._state(write=True):
            self.quarantined.add(message_id)


class GmailProvider(MailProvider):
    """Gmail through the official API. Requires the ``google`` extra and an OAuth token file.

    New mail is found with a label-based cursor: processed messages get the label
    ``Intellitech/Processed`` so polling is idempotent across restarts.
    """

    PROCESSED_LABEL = "Intellitech/Processed"
    QUARANTINE_LABEL = "Intellitech/Quarantine"

    def __init__(self, credentials_file: str | None, token_file: str, user_id: str = "me"):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        creds = Credentials.from_authorized_user_file(token_file, GMAIL_SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        self.svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        self.user = user_id
        self._labels: dict[str, str] = {}

    def _label_id(self, name: str) -> str:
        if name not in self._labels:
            existing = self.svc.users().labels().list(userId=self.user).execute().get("labels", [])
            for lab in existing:
                self._labels[lab["name"]] = lab["id"]
            if name not in self._labels:
                created = self.svc.users().labels().create(userId=self.user, body={"name": name}).execute()
                self._labels[name] = created["id"]
        return self._labels[name]

    def fetch_new(self, limit=50):
        q = f"in:inbox -label:{self.PROCESSED_LABEL.replace('/', '-')} newer_than:14d"
        resp = self.svc.users().messages().list(userId=self.user, q=q, maxResults=limit).execute()
        out = []
        processed = self._label_id(self.PROCESSED_LABEL)
        for ref in resp.get("messages", []):
            out.append(self.get(ref["id"]))
            self.svc.users().messages().modify(userId=self.user, id=ref["id"],
                                               body={"addLabelIds": [processed]}).execute()
        return out

    def get(self, message_id):
        msg = self.svc.users().messages().get(userId=self.user, id=message_id, format="full").execute()
        headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
        body_parts: list[str] = []
        attachments: list[Attachment] = []
        self._walk(message_id, msg["payload"], body_parts, attachments)
        return InboundEmail(
            message_id=msg["id"],
            thread_id=msg.get("threadId"),
            sender=headers.get("from", ""),
            subject=headers.get("subject", ""),
            body="\n".join(body_parts),
            received_at=datetime.fromtimestamp(int(msg["internalDate"]) / 1000, UTC).replace(tzinfo=None),
            attachments=attachments,
        )

    def _walk(self, message_id, part, body_parts, attachments):
        mime = part.get("mimeType", "")
        body = part.get("body", {})
        if part.get("filename"):
            data = body.get("data")
            if not data and body.get("attachmentId"):
                data = (self.svc.users().messages().attachments()
                        .get(userId=self.user, messageId=message_id, id=body["attachmentId"]).execute()["data"])
            if data:
                attachments.append(Attachment(part["filename"], mime, base64.urlsafe_b64decode(data)))
        elif mime == "text/plain" and body.get("data"):
            body_parts.append(base64.urlsafe_b64decode(body["data"]).decode("utf-8", "replace"))
        for sub in part.get("parts", []) or []:
            self._walk(message_id, sub, body_parts, attachments)

    def create_draft(self, to, subject, body, thread_id=None):
        mime = MimeMessage()
        mime["To"] = to
        mime["Subject"] = subject
        mime.set_content(body)
        raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
        message = {"raw": raw}
        if thread_id:
            message["threadId"] = thread_id
        draft = self.svc.users().drafts().create(userId=self.user, body={"message": message}).execute()
        return draft["id"]

    def send_draft(self, draft_id):
        sent = self.svc.users().drafts().send(userId=self.user, body={"id": draft_id}).execute()
        return sent["id"]

    def quarantine(self, message_id):
        label = self._label_id(self.QUARANTINE_LABEL)
        self.svc.users().messages().modify(
            userId=self.user, id=message_id, body={"addLabelIds": [label], "removeLabelIds": ["INBOX"]}
        ).execute()
