"""Text messages for opt-in interview reminders.

``FakeSMS`` keeps what would have been sent in memory (tests, local runs, demo agencies). ``TwilioSMS`` sends through
Twilio's Messages API with credentials from the integrations secret (RECRUITOPS_TWILIO_ACCOUNT_SID,
RECRUITOPS_TWILIO_AUTH_TOKEN, RECRUITOPS_TWILIO_FROM_NUMBER). Inbound replies (STOP) arrive at
``/webhooks/sms/twilio``; ``verify_twilio_signature`` checks Twilio's X-Twilio-Signature header.

Logs never carry a phone number or message text.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import uuid
from typing import Protocol

import httpx

log = logging.getLogger("recruitops.sms")

# Replies that end text messages, per the CTIA guidelines carriers enforce.
STOP_WORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}


class SMSError(Exception):
    pass


class SMSProvider(Protocol):
    def send(self, to: str, body: str) -> str: ...


def normalize_us_phone(raw: str) -> str | None:
    """+1XXXXXXXXXX for a 10-digit US or Canadian number, else None."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] in "01" or digits[3] in "01":
        return None
    return "+1" + digits


def mask(phone: str | None) -> str | None:
    return f"•••-•••-{phone[-4:]}" if phone else None


class FakeSMS:
    sent: list[dict] = []  # shared across instances, like a carrier's log

    def send(self, to: str, body: str) -> str:
        sid = "SMfake" + uuid.uuid4().hex[:24]
        FakeSMS.sent = [*FakeSMS.sent[-199:], {"to": to, "body": body, "sid": sid}]
        log.info("fake text message %s queued", sid)
        return sid


class TwilioSMS:
    def __init__(self, account_sid: str, auth_token: str, from_number: str, client: httpx.Client | None = None,
                 base_url: str = "https://api.twilio.com"):
        self.sid, self.token, self.sender = account_sid, auth_token, from_number
        self.url = f"{base_url}/2010-04-01/Accounts/{account_sid}/Messages.json"
        self.http = client or httpx.Client(timeout=15)

    def send(self, to: str, body: str) -> str:
        try:
            r = self.http.post(self.url, data={"To": to, "From": self.sender, "Body": body}, auth=(self.sid, self.token))
        except httpx.HTTPError as e:
            raise SMSError(f"text provider unreachable: {type(e).__name__}") from e
        if r.status_code >= 400:
            raise SMSError(f"text provider refused the message: HTTP {r.status_code}")
        sid = str(r.json().get("sid", ""))
        log.info("text message %s queued", sid)
        return sid


def verify_twilio_signature(url: str, params: dict[str, str], signature: str, auth_token: str) -> bool:
    """Twilio signs the full URL followed by each POST parameter name and value, sorted by name (HMAC-SHA1)."""
    payload = url + "".join(k + params[k] for k in sorted(params))
    expected = base64.b64encode(hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()).decode()
    return bool(signature) and hmac.compare_digest(expected, signature)
