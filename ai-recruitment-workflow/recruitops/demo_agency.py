"""``recruitops-admin seed-demo``: a ready-made demo agency for sales calls and for trying the platform.

It creates a Scale agency in test-data mode with three clients, five roles (three direct hire, two contract), twenty
invented candidates with PDF résumés, inbox inquiries, a candidate brief shared with a client, and a running contract
engagement with an approved timesheet. Everything goes through the real API and worker, so the demo shows what the
agents actually do.

A demo agency never contacts anyone:

* ``settings.demo`` makes ``providers`` give it fake mail, calendar and text-message providers, whatever the
  platform is configured with;
* it stays in test-data mode for good (``saas.refresh_sandbox`` never unlocks it), so only example.com, example.org,
  example.net and .test addresses can be added;
* the worker loop here runs only the demo agency's jobs.

Every person, company and figure in it is invented. Where a step needs a person's approval, the seed approves it as
the demo's lead or owner, so the story moves along; approvals raised later in the demo wait as usual.
"""

from __future__ import annotations

import io
from datetime import date, timedelta
from typing import Any

from fastapi import Request

DEMO_ADMIN = "platform@demo.example.com"
RECRUITER, LEAD = "alex.recruiter@demo.example.com", "jamie.lead@demo.example.com"

CLIENTS = [
    ("Northwind Health", "Priya Shah", "priya.shah@northwind.example.com", "VP Engineering"),
    ("Orbital Freight", "Marcus Lee", "marcus.lee@orbital.example.com", "Director of Platform"),
    ("Lakeside Credit Union", "Elena Ruiz", "elena.ruiz@lakeside.example.com", "CIO"),
]
# (client index, title, type, essential skills, teachable skills, location, mode, salary or hourly bill rate)
ROLES: list[tuple[int, str, str, list[str], list[str], str, str, tuple[int, int] | int]] = [
    (0, "Senior Platform Engineer", "direct_hire", ["Terraform", "Kubernetes in production", "Python"], ["CKA"],
     "Denver, CO", "hybrid", (150000, 175000)),
    (0, "Data Engineer", "direct_hire", ["SQL", "Spark", "Airflow"], ["dbt"], "Remote", "remote", (130000, 155000)),
    (1, "Site Reliability Engineer (contract)", "contract", ["Linux", "Prometheus", "on-call experience"], ["Go"],
     "Austin, TX", "hybrid", 115),
    (1, "Security Engineer", "direct_hire", ["AWS IAM", "threat modelling", "incident response"], ["SOC 2"],
     "Remote", "remote", (145000, 170000)),
    (2, "Cloud Migration Consultant (contract)", "contract", ["AWS migration", "networking", "Terraform"], ["Azure"],
     "Chicago, IL", "onsite", 125),
]
FIRST = ["Jordan", "Casey", "Riley", "Morgan", "Avery", "Quinn", "Taylor", "Reese", "Skyler", "Drew",
         "Rowan", "Emerson", "Hayden", "Parker", "Sage", "Blake", "Dakota", "Finley", "Harper", "Kendall"]
LAST = ["Rivera", "Morgan", "Chen", "Patel", "Okafor", "Novak", "Silva", "Kim", "Haddad", "Larsen",
        "Brooks", "Nguyen", "Ibrahim", "Kowalski", "Santos", "Reyes", "Fischer", "Tanaka", "Moreau", "Adeyemi"]
EXPERIENCE = {
    0: ["Built Terraform modules for 30 AWS accounts.", "Ran Kubernetes (EKS) clusters with Argo CD.",
        "Wrote Python tooling for account setup."],
    1: ["Built Spark pipelines on AWS EMR.", "Scheduled 200 Airflow DAGs.", "Tuned SQL warehouses."],
    2: ["Ran on-call for a 40-service Linux fleet.", "Built Prometheus alerting and runbooks."],
    3: ["Wrote AWS IAM guardrails across 12 accounts.", "Led incident response tabletop exercises."],
    4: ["Moved 60 workloads from a data centre to AWS.", "Designed VPC networking with Terraform."],
}
INQUIRIES = [
    ("Morgan Blake", "morgan.blake@harbor.example.com", "We need a contract SRE for six months, starting next month."),
    ("Sam Ortiz", "sam.ortiz@cedar.example.com", "Looking for two data engineers. What does a direct-hire search cost?"),
    ("Robin Hale", "robin.hale@example.net", "I'm a cloud architect open to new roles. Can I send my résumé?"),
]


class Seeder:
    def __init__(self, owner: str):
        from fastapi.testclient import TestClient

        from recruitops.api import app
        from recruitops.auth import Principal, current_principal

        def as_header(request: Request) -> Principal:  # the seed acts as named people, in any sign-in mode
            email = request.headers.get("X-Demo-As", DEMO_ADMIN).lower()
            p = Principal(email, email == DEMO_ADMIN, "demo-seed")
            request.state.principal = p
            return p

        app.dependency_overrides[current_principal] = as_header
        self.app, self.c, self.owner, self.tenant = app, TestClient(app), owner.lower(), ""
        self.counts: dict[str, int] = {}

    def close(self) -> None:
        from recruitops.auth import current_principal

        self.app.dependency_overrides.pop(current_principal, None)

    def __call__(self, method: str, path: str, who: str | None = None, token: str | None = None, **kw) -> Any:
        headers = kw.pop("headers", {})
        if who:
            headers["X-Demo-As"] = who
        if token:
            headers["X-Portal-Token"] = token
        r = self.c.request(method, path, headers=headers, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r

    def drain(self, rounds: int = 20) -> None:
        """Run the demo agency's due jobs, and only those."""
        from sqlalchemy import select

        from recruitops.db import session_scope
        from recruitops.models import Job, JobStatus, utcnow
        from recruitops.worker import run_until_idle

        for _ in range(rounds):
            with session_scope() as s:
                for j in s.scalars(select(Job).where(Job.tenant_id == self.tenant,
                                                     Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                    j.next_run_at = utcnow()
            if run_until_idle(self.tenant) == 0:
                return

    def approve(self, limit: int | None = None) -> int:
        n = 0
        for a in self("GET", f"/tenants/{self.tenant}/approvals", LEAD):
            if limit is not None and n >= limit:
                break
            self("POST", f"/tenants/{self.tenant}/approvals/{a['id']}/decision", LEAD, json={"approve": True})
            n += 1
        self.drain()
        return n

    def token(self, kind: str, subject_id: str) -> str:
        from recruitops.auth import issue_portal_link
        from recruitops.db import session_scope

        with session_scope() as s:
            return issue_portal_link(s, self.tenant, kind, subject_id).split("#t=")[1]


def _resume(first: str, last: str, email: str, role: int, years: int) -> bytes:
    from recruitops.resumes import text_pdf

    lines = [f"{first} {last}", f"{email} | (555) 010-{1000 + years * 37 % 9000:04d}", "",
             f"Engineer, Example Systems ({2025 - years} - present)"]
    lines += [f"- {x}" for x in EXPERIENCE[role][: 1 + years % len(EXPERIENCE[role])]]
    lines += ["", "Invented for the demo agency: not a real person."]
    return text_pdf("\n".join(lines))


def seed(name: str, slug: str, owner: str) -> dict:
    """Create the demo agency. Refuses if the slug is taken."""
    from sqlalchemy import select

    from recruitops import audit
    from recruitops.db import init_db, session_scope
    from recruitops.models import Tenant

    init_db()
    with session_scope() as s:
        if s.scalar(select(Tenant).where(Tenant.slug == slug)):
            raise ValueError(f"an agency with slug {slug!r} already exists; pick another or remove it first")

    api = Seeder(owner)
    try:
        T = api("POST", "/tenants", DEMO_ADMIN, json={"name": name, "slug": slug, "plan": "scale", "owner_email": api.owner})["id"]
        api.tenant = T
        with session_scope() as s:  # mark it before any person or message exists
            t = s.get(Tenant, T)
            assert t is not None
            t.settings = {**(t.settings or {}), "demo": True}
            t.sandbox = True
            t.subscription_status = "active"
            audit.record(s, T, "admin:seed-demo", "tenant.demo_seeded", "tenant", T)
        api("PUT", f"/tenants/{T}/members", api.owner, json={"email": RECRUITER, "role": "recruiter"})
        api("PUT", f"/tenants/{T}/members", api.owner, json={"email": LEAD, "role": "lead", "compliance_officer": True})

        # Clients, contacts, one signed direct-hire agreement.
        employers, contacts = [], []
        for company, person, email, title in CLIENTS:
            E = api("POST", f"/tenants/{T}/employers", RECRUITER, json={"name": company, "status": "active"})["id"]
            contacts.append(api("POST", f"/tenants/{T}/employers/{E}/contacts", RECRUITER,
                                json={"name": person, "email": email, "title": title})["id"])
            employers.append(E)
        prop = api("POST", f"/tenants/{T}/employers/{employers[0]}/agreement", LEAD,
                   json={"fee_percent": "20", "guarantee_days": 90, "payment_terms_days": 30, "agreement_ref": "DEMO-MSA-1"})
        api("POST", f"/tenants/{T}/approvals/{prop['approval_id']}/decision", api.owner, json={"approve": True})
        api.drain()

        # Roles: criteria drafted by the qualification agent, then approved by the recruiter.
        reqs = []
        for client, title, kind, must, teach, where, mode, pay in ROLES:
            body: dict[str, Any] = {"employer_id": employers[client], "title": title, "engagement_type": kind,
                                    "business_outcome": f"Help {CLIENTS[client][0]} deliver its next platform milestone.",
                                    "essential_skills": must, "teachable_skills": teach, "location": where,
                                    "work_mode": mode, "interview_steps": ["recruiter call", "technical", "panel"]}
            if isinstance(pay, tuple):
                body["salary_min"], body["salary_max"] = pay
            else:
                body["bill_rate"] = pay
            reqs.append(api("POST", f"/tenants/{T}/role-requests", RECRUITER, json=body)["requisition_id"])
        api.drain()
        for R in reqs:
            api("POST", f"/tenants/{T}/requisitions/{R}/approve-criteria", RECRUITER, json={"assessment_ids": []})
        api.drain()

        # Twenty invented candidates apply through the public job pages, four per role.
        apps: list[list[str]] = [[] for _ in reqs]
        for n in range(20):
            role = n % len(reqs)
            first, last = FIRST[n], LAST[n]
            email = f"{first.lower()}.{last.lower()}@example.com"
            r = api("POST", f"/public/{slug}/jobs/{reqs[role]}/apply",
                    data={"first_name": first, "last_name": last, "email": email, "consent_processing": "true"},
                    files={"resume": (f"{first}-{last}.pdf", io.BytesIO(_resume(first, last, email, role, 3 + n % 9)),
                                      "application/pdf")})
            apps[role].append(r["application_id"])
        api.drain()

        # Inbox: client and candidate inquiries from the agency's public forms.
        for i, (person, email, message) in enumerate(INQUIRIES):
            api("POST", f"/api/v1/agencies/{slug}/inquiries", headers={"Idempotency-Key": f"demo-inquiry-{i}"},
                json={"full_name": person, "email": email, "phone": f"555 010 {2000 + i}", "message": message})
        api.drain()

        # Screening for the first two candidates of each role: the evidence agent reads each résumé against the
        # approved criteria.
        for role_apps in apps:
            for app in role_apps[:2]:
                api("POST", f"/tenants/{T}/applications/{app}/move", RECRUITER, json={"stage": "screening"})
        api.drain()
        api.approve()

        # A brief for the strongest-looking platform candidate, shared with the client through a grant.
        from sqlalchemy import select as _select

        from recruitops.models import Application

        lead_app = apps[0][0]
        api("POST", f"/tenants/{T}/applications/{lead_app}/briefs", RECRUITER)
        api.drain()
        brief = api("GET", f"/tenants/{T}/applications/{lead_app}/briefs", RECRUITER)[-1]
        api("POST", f"/tenants/{T}/requisitions/{reqs[0]}/grants", LEAD, json={"contact_id": contacts[0], "days": 30})

        # A running contract: supplier, engagement on the SRE role, one approved timesheet, invoice and bill.
        from recruitops.resumes import text_pdf

        with session_scope() as s:
            contractor = s.scalar(_select(Application.candidate_id).where(Application.id == apps[2][0]))
        api("POST", f"/tenants/{T}/cash-balances", api.owner, json={"as_of": date.today().isoformat(), "operating": "60000"})
        sup = api("POST", f"/tenants/{T}/suppliers", LEAD,
                  data={"company": "Demo Contractor LLC", "contact_name": f"{FIRST[2]} {LAST[2]}",
                        "contact_email": "billing@contractor.example.com",
                        "insurance_expires_on": (date.today() + timedelta(days=365)).isoformat()},
                  files={"w9": ("w9.pdf", io.BytesIO(text_pdf("Form W-9 (invented, demo only)")), "application/pdf"),
                         "insurance": ("coi.pdf", io.BytesIO(text_pdf("Insurance certificate (invented, demo only)")),
                                       "application/pdf")})
        last_monday = date.today() - timedelta(days=date.today().weekday() + 7)
        eng = api("POST", f"/tenants/{T}/engagements", LEAD,
                  json={"employer_id": employers[1], "candidate_id": contractor, "supplier_id": sup["id"],
                        "requisition_id": reqs[2], "bill_rate": "115", "pay_rate": "85",
                        "start_date": last_monday.isoformat(), "approver_contact_id": contacts[1]})
        api("POST", f"/tenants/{T}/engagements/{eng['id']}/start", api.owner, json={})
        ts = api("POST", f"/tenants/{T}/engagements/{eng['id']}/timesheets", RECRUITER,
                 json={"week_start": last_monday.isoformat(), "hours": "40"})
        api("POST", f"/portal/api/employer/timesheets/{ts['id']}/decision", token=api.token("employer_contact", contacts[1]),
            json={"approve": True})
        api.drain()

        pending = len(api("GET", f"/tenants/{T}/approvals", LEAD))
        return {"tenant_id": T, "slug": slug, "owner": api.owner, "staff": [RECRUITER, LEAD], "clients": len(employers),
                "roles": len(reqs), "candidates": sum(len(a) for a in apps), "inquiries": len(INQUIRIES),
                "brief": brief["id"], "engagement": eng["id"], "approvals_waiting": pending}
    finally:
        api.close()
