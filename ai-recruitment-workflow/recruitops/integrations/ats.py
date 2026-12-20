"""Delivering a submission to the employer: their Greenhouse (Harvest v3) or the agency's employer portal.

Greenhouse retired Harvest v1/v2 on 31 August 2026. Harvest v3 uses OAuth 2.0 client credentials: the employer
creates "Harvest V3 (OAuth)" credentials scoped to candidates:create, applications:create and attachments:create,
and the agency stores them in Secrets Manager (RECRUITOPS_GREENHOUSE_CREDENTIALS, JSON keyed by employer id).
"""

from __future__ import annotations

import base64
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

import httpx


@dataclass
class SubmissionPackage:
    first_name: str
    last_name: str
    email: str
    phone: str | None
    title: str | None
    resume_filename: str | None
    resume_bytes: bytes | None
    summary: str
    job_ref: str | None  # employer's job id in their ATS


class ATSError(Exception):
    pass


class ATS(ABC):
    channel = "base"

    @abstractmethod
    def submit(self, pkg: SubmissionPackage, idempotency_key: str) -> dict:
        """Deliver the candidate; return external ids."""


class PortalATS(ATS):
    """The employer reviews the candidate in the agency's employer portal (no external call)."""

    channel = "portal"

    def submit(self, pkg, idempotency_key):
        return {"portal": True}


class FakeGreenhouse(ATS):
    channel = "greenhouse"
    submitted: list[dict] = []

    def submit(self, pkg, idempotency_key):
        for s in self.submitted:
            if s["key"] == idempotency_key:
                return s["ids"]
        ids = {"candidate_id": 1000 + len(self.submitted), "application_id": 5000 + len(self.submitted)}
        self.submitted.append({"key": idempotency_key, "ids": ids, "email": pkg.email, "job_ref": pkg.job_ref})
        return ids


class GreenhouseHarvestV3(ATS):
    channel = "greenhouse"

    def __init__(self, client_id: str, client_secret: str, *, token_url: str, api_base: str,
                 source_id: int | None = None, client: httpx.Client | None = None):
        self.client_id, self.client_secret = client_id, client_secret
        self.token_url, self.api_base = token_url, api_base.rstrip("/")
        self.source_id = source_id
        self.http = client or httpx.Client(timeout=30)
        self._token: str | None = None
        self._expires = 0.0

    def _auth(self) -> dict:
        if not self._token or time.time() > self._expires - 60:
            r = self.http.post(self.token_url, auth=(self.client_id, self.client_secret),
                               data={"grant_type": "client_credentials"})
            if r.status_code != 200:
                raise ATSError(f"Greenhouse token request failed ({r.status_code})")
            body = r.json()
            self._token, self._expires = body["access_token"], time.time() + int(body.get("expires_in", 300))
        return {"Authorization": f"Bearer {self._token}"}

    def _post(self, path: str, body: dict) -> dict:
        r = self.http.post(f"{self.api_base}/{path}", json=body, headers=self._auth())
        if r.status_code == 401:  # token revoked or expired early: refresh once
            self._token = None
            r = self.http.post(f"{self.api_base}/{path}", json=body, headers=self._auth())
        if r.status_code >= 300:
            raise ATSError(f"Greenhouse {path} failed ({r.status_code}): {r.text[:300]}")
        return r.json()

    def submit(self, pkg, idempotency_key):
        if not pkg.job_ref or not str(pkg.job_ref).isdigit():
            raise ATSError("the requisition has no Greenhouse job id (Employer ats_config / requisition job_ref)")
        application = {"job_id": int(pkg.job_ref)}
        if self.source_id:
            application["source_id"] = self.source_id
        body = {"first_name": pkg.first_name, "last_name": pkg.last_name,
                "email_addresses": [{"value": pkg.email, "type": "personal"}], "application": application}
        if pkg.phone:
            body["phone_numbers"] = [{"value": pkg.phone, "type": "mobile"}]
        if pkg.title:
            body["title"] = pkg.title[:255]
        created = self._post("candidates", body)
        ids = {"candidate_id": created["candidate"]["id"], "application_id": created["application"]["id"]}
        if pkg.resume_bytes and pkg.resume_filename:
            self._post("attachments", {"application_id": ids["application_id"], "filename": pkg.resume_filename,
                                       "type": "resume", "content": base64.b64encode(pkg.resume_bytes).decode()})
        return ids
