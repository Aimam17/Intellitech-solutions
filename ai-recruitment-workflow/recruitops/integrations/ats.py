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

    def status(self, external_ids: dict) -> dict | None:
        """Where the employer's system has the candidate now: {"state": active|rejected|hired|withdrawn, "stage"}.
        None when the channel has nothing to read (the agency's own portal)."""
        return None


class PortalATS(ATS):
    """The employer reviews the candidate in the agency's employer portal (no external call)."""

    channel = "portal"

    def submit(self, pkg, idempotency_key):
        return {"portal": True}


class FakeGreenhouse(ATS):
    channel = "greenhouse"
    submitted: list[dict] = []
    states: dict[str, dict] = {}  # application_id -> {"state", "stage"}; tests set these
    down = False  # tests: simulate an outage

    def status(self, external_ids):
        if FakeGreenhouse.down:
            raise ATSError("Greenhouse is unavailable")
        return FakeGreenhouse.states.get(str(external_ids.get("application_id")), {"state": "active", "stage": "Application Review"})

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

    def status(self, external_ids):
        app_id = external_ids.get("application_id")
        if not app_id:
            return None
        r = self.http.get(f"{self.api_base}/applications/{app_id}", headers=self._auth())
        if r.status_code >= 300:
            raise ATSError(f"Greenhouse applications/{app_id} failed ({r.status_code})")
        body = r.json()
        stage = (body.get("current_stage") or {}).get("name")
        return {"state": body.get("status", "active"), "stage": stage}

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


class FakeATS(ATS):
    """Stand-in for Lever or Bullhorn in development and tests."""

    submitted: list[dict] = []

    states: dict[str, dict] = {}

    def __init__(self, channel: str):
        self.channel = channel

    def status(self, external_ids):
        return FakeATS.states.get(str(external_ids.get("candidate_id")), {"state": "active", "stage": "Submitted"})

    def submit(self, pkg, idempotency_key):
        for s in FakeATS.submitted:
            if s["key"] == idempotency_key:
                return s["ids"]
        ids = {"candidate_id": f"{self.channel}-{len(FakeATS.submitted) + 1}"}
        FakeATS.submitted.append({"key": idempotency_key, "ids": ids, "channel": self.channel, "job_ref": pkg.job_ref})
        return ids


class LeverATS(ATS):
    """Lever: ``POST /opportunities?perform_as=<user>`` with the résumé as ``resumeFile`` (multipart). Lever
    deduplicates by email (a match adds an opportunity to the existing contact), and one request covers one posting.
    Credentials: an API key with opportunities write access (Basic auth, key as user) or an OAuth bearer token."""

    channel = "lever"

    def __init__(self, *, api_key: str | None = None, bearer: str | None = None, perform_as: str,
                 api_base: str = "https://api.lever.co/v1", client: httpx.Client | None = None):
        if not (api_key or bearer):
            raise ATSError("Lever needs an API key or an OAuth token")
        self.perform_as, self.api_base = perform_as, api_base.rstrip("/")
        auth = (api_key, "") if api_key else None
        headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        self.http = client or httpx.Client(timeout=30, auth=auth, headers=headers)

    def status(self, external_ids):
        opp = external_ids.get("opportunity_id") or external_ids.get("candidate_id")
        if not opp:
            return None
        r = self.http.get(f"{self.api_base}/opportunities/{opp}")
        if r.status_code >= 300:
            raise ATSError(f"Lever opportunities/{opp} failed ({r.status_code})")
        data = r.json().get("data") or {}
        archived = data.get("archived")  # Lever archives both hires and rejections; a person reads the reason
        return {"state": "closed" if archived else "active", "stage": data.get("stage")}

    def submit(self, pkg, idempotency_key):
        if not pkg.job_ref:
            raise ATSError("the requisition has no Lever posting id (Employer ats_config jobs)")
        data = {"name": f"{pkg.first_name} {pkg.last_name}".strip(), "emails[]": [pkg.email], "origin": "agency",
                "postings[]": [pkg.job_ref], "sources[]": ["Agency submission"], "tags[]": [f"ref:{idempotency_key}"]}
        if pkg.phone:
            data["phones[][value]"] = [pkg.phone]
        if pkg.title:
            data["headline"] = pkg.title[:255]
        files = {"resumeFile": (pkg.resume_filename, pkg.resume_bytes)} if pkg.resume_bytes and pkg.resume_filename else None
        r = self.http.post(f"{self.api_base}/opportunities", params={"perform_as": self.perform_as}, data=data, files=files)
        if r.status_code >= 300:
            raise ATSError(f"Lever opportunities failed ({r.status_code}): {r.text[:300]}")
        return {"opportunity_id": (r.json().get("data") or {}).get("id")}


class BullhornATS(ATS):
    """Bullhorn REST: OAuth refresh token -> access token -> ``/rest-services/login`` for a BhRestToken and the
    corporation's restUrl; then ``PUT entity/Candidate`` and ``PUT entity/JobSubmission`` for the JobOrder.
    The access token lasts minutes, so each submission logs in afresh. Credentials: client id/secret and a
    refresh token issued to the agency's API user."""

    channel = "bullhorn"

    def __init__(self, *, client_id: str, client_secret: str, refresh_token: str, token_url: str, login_url: str,
                 client: httpx.Client | None = None):
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self.token_url, self.login_url = token_url, login_url
        self.http = client or httpx.Client(timeout=30)

    CLOSED = {"Placed": "hired", "Client Rejected": "rejected", "Candidate Not Interested": "withdrawn"}

    def status(self, external_ids):
        sub_id = external_ids.get("submission_id")
        if not sub_id:
            return None
        token, base = self._session()
        r = self.http.get(f"{base}entity/JobSubmission/{sub_id}", params={"fields": "status"}, headers={"BhRestToken": token})
        if r.status_code >= 300:
            raise ATSError(f"Bullhorn JobSubmission/{sub_id} failed ({r.status_code})")
        raw = (r.json().get("data") or {}).get("status", "")
        return {"state": self.CLOSED.get(raw, "active"), "stage": raw}

    def _session(self) -> tuple[str, str]:
        r = self.http.post(self.token_url, params={"grant_type": "refresh_token", "refresh_token": self.refresh_token,
                                                   "client_id": self.client_id, "client_secret": self.client_secret})
        if r.status_code != 200:
            raise ATSError(f"Bullhorn token request failed ({r.status_code})")
        tok = r.json()
        self.refresh_token = tok.get("refresh_token", self.refresh_token)  # Bullhorn rotates refresh tokens
        r = self.http.post(self.login_url, params={"version": "2.0", "access_token": tok["access_token"]})
        if r.status_code != 200:
            raise ATSError(f"Bullhorn login failed ({r.status_code})")
        body = r.json()
        return body["BhRestToken"], body["restUrl"].rstrip("/") + "/"

    def submit(self, pkg, idempotency_key):
        if not pkg.job_ref or not str(pkg.job_ref).isdigit():
            raise ATSError("the requisition has no Bullhorn JobOrder id (Employer ats_config jobs)")
        token, base = self._session()
        headers = {"BhRestToken": token}
        cand = {"firstName": pkg.first_name, "lastName": pkg.last_name, "name": f"{pkg.first_name} {pkg.last_name}".strip(),
                "email": pkg.email, "source": "Agency submission", "description": pkg.summary[:4000]}
        if pkg.phone:
            cand["phone"] = pkg.phone
        r = self.http.put(f"{base}entity/Candidate", json=cand, headers=headers)
        if r.status_code >= 300:
            raise ATSError(f"Bullhorn Candidate failed ({r.status_code}): {r.text[:300]}")
        candidate_id = r.json()["changedEntityId"]
        r = self.http.put(f"{base}entity/JobSubmission", headers=headers,
                          json={"candidate": {"id": candidate_id}, "jobOrder": {"id": int(pkg.job_ref)},
                                "status": "Submitted", "source": "Agency submission",
                                "dateWebResponse": int(time.time() * 1000)})
        if r.status_code >= 300:
            raise ATSError(f"Bullhorn JobSubmission failed ({r.status_code}): {r.text[:300]}")
        ids = {"candidate_id": candidate_id, "submission_id": r.json()["changedEntityId"]}
        if pkg.resume_bytes and pkg.resume_filename:
            self.http.put(f"{base}file/Candidate/{candidate_id}", headers=headers,
                          json={"externalID": "resume", "fileType": "SAMPLE", "name": pkg.resume_filename,
                                "fileContent": base64.b64encode(pkg.resume_bytes).decode(), "type": "Resume"})
        return ids
