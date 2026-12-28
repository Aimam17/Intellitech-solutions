"""Operator alerts to Microsoft Teams (a Teams Workflows webhook that accepts an adaptive card).

Alerts carry ids, job types, counts and error classes only, never student names, contact details, answers or document text:
Teams channels are wider audiences than the teachers who own the data. ``redact`` strips anything that looks like an email
address or phone number before posting, as a second line of defence.
"""

from __future__ import annotations

import logging
import re

import httpx

log = logging.getLogger("eduflow.alerts")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")


def redact(text: str) -> str:
    return _PHONE.sub("[phone]", _EMAIL.sub("[email]", text))


class Alerts:
    sent: list[dict] = []  # recent alerts (tests and the command center)

    def __init__(self, url: str | None, client: httpx.Client | None = None):
        self.url = url
        self.http = client or (httpx.Client(timeout=10) if url else None)

    def notify(self, title: str, text: str, severity: str = "warning") -> None:
        title, text = redact(title), redact(text)
        log.warning("ALERT [%s] %s: %s", severity, title, text)
        Alerts.sent = [*Alerts.sent[-49:], {"title": title, "text": text, "severity": severity}]
        if not self.url:
            return
        card = {"type": "message", "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
                        "version": "1.4", "body": [
                            {"type": "TextBlock", "text": f"[{severity.upper()}] {title}", "weight": "Bolder", "wrap": True},
                            {"type": "TextBlock", "text": text[:2000], "wrap": True}]}}]}
        try:
            self.http.post(self.url, json=card).raise_for_status()
        except httpx.HTTPError as e:  # alerting must never break the work that raised it
            log.error("Teams alert failed: %s", type(e).__name__)
