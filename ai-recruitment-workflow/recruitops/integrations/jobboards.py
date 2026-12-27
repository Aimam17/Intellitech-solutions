"""Business discovery from public job-board APIs that companies publish for this purpose.

Greenhouse Job Board API, Lever Postings API and Ashby Job Posting API are public, documented feeds of a
company's own open jobs. Nothing here scrapes LinkedIn or any site that prohibits it (policy: sourcing.scrape is
forbidden). Which companies to watch is the founder's list (Tenant.settings["watchlist"]).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

import httpx

FOCUS_KEYWORDS = {  # checked in order: a cleared DevOps role counts as government contracting
    "govcon": ["clearance", "cleared", "ts/sci", "top secret", "secret clearance", "public trust", "federal",
               "dod ", "govcon", "polygraph"],
    "cloud_devops": ["devops", "sre", "site reliability", "platform engineer", "cloud engineer", "infrastructure",
                     "kubernetes", "terraform", "aws", "azure", "gcp"],
    "security": ["security", "devsecops", "iam", "soc", "fedramp", "grc", "appsec"],
    "data_ml": ["data engineer", "machine learning", "ml engineer", "ai engineer", "analytics engineer", "llm",
                "mlops", "applied scientist"],
    "software": ["software engineer", "backend", "full stack", "golang", "python engineer"],
}


@dataclass
class Posting:
    source: str
    ref: str
    title: str
    url: str | None
    location: str | None


def focus_of(title: str) -> str | None:
    t = title.lower()
    for area, words in FOCUS_KEYWORDS.items():
        if any(w in t for w in words):
            return area
    return None


class JobBoards(ABC):
    @abstractmethod
    def postings(self, ats: str, token: str) -> list[Posting]: ...


class FakeJobBoards(JobBoards):
    boards: dict[tuple[str, str], list[Posting]] = {}

    def postings(self, ats, token):
        return self.boards.get((ats, token), [])


class LiveJobBoards(JobBoards):
    def __init__(self, client: httpx.Client | None = None):
        self.http = client or httpx.Client(timeout=20, headers={"User-Agent": "RecruitOps business-discovery"})

    def postings(self, ats, token):
        if ats == "greenhouse":
            r = self.http.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
            r.raise_for_status()
            return [Posting("greenhouse_board", str(j["id"]), j["title"], j.get("absolute_url"),
                            (j.get("location") or {}).get("name")) for j in r.json().get("jobs", [])]
        if ats == "lever":
            r = self.http.get(f"https://api.lever.co/v0/postings/{token}", params={"mode": "json"})
            r.raise_for_status()
            return [Posting("lever", p["id"], p["text"], p.get("hostedUrl"), (p.get("categories") or {}).get("location"))
                    for p in r.json()]
        if ats == "ashby":
            r = self.http.get(f"https://api.ashbyhq.com/posting-api/job-board/{token}")
            r.raise_for_status()
            return [Posting("ashby", j.get("id") or j.get("jobUrl", ""), j["title"], j.get("jobUrl"), j.get("location"))
                    for j in r.json().get("jobs", [])]
        raise ValueError(f"unsupported job board {ats}")
