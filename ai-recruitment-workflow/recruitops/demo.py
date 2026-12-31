"""End-to-end walkthrough with fake providers: intake → apply → AI notice → evidence → interview → candidate-approved
submission → employer decision → placement → invoice. Every step goes through the real HTTP API and worker.

    RECRUITOPS_DATABASE_URL=sqlite:///demo.db recruitops-demo
"""

from __future__ import annotations

import io
import os
import sys

ADMIN, OWNER, RECRUITER, LEAD = "admin@platform.test", "owner@agency.test", "recruiter@agency.test", "lead@agency.test"

RESUME = """Jordan Rivera
jordan.rivera@example.com | (555) 201-3344 | 12 Elm Street, Denver, CO 80202

Senior Cloud Engineer, Acme Logistics (2019 - present)
- Built and operate Terraform modules for 40 AWS accounts using AWS Organizations and Control Tower.
- Run Kubernetes (Amazon EKS) clusters with Argo CD GitOps and Karpenter autoscaling.
- Wrote GitHub Actions pipelines with OIDC deploy roles and Trivy image scanning.

DevOps Engineer, Northwind Health (2015 - 2019)
- Migrated on-premises services to AWS with Terraform and Ansible.

Certifications: AWS Certified Solutions Architect - Professional; Certified Kubernetes Administrator (CKA)
Education: B.S. Computer Science, University of Colorado, 2015
"""

DESCRIPTION = """Senior Platform Engineer (AWS). You will own our multi-account AWS landing zone.
Required: 5+ years of hands-on AWS engineering. Required: Terraform for infrastructure as code.
Required: Kubernetes in production (EKS preferred). Preferred: GitOps with Argo CD. Preferred: CKA certification.
"""


def step(n: int, text: str) -> None:
    print(f"\n[{n:02d}] {text}")


def main() -> int:
    os.environ.setdefault("RECRUITOPS_DATABASE_URL", "sqlite:///recruitops-demo.db")
    os.environ.setdefault("RECRUITOPS_PLATFORM_ADMINS", ADMIN)
    from fastapi.testclient import TestClient

    from recruitops import providers
    from recruitops.api import app
    from recruitops.auth import issue_portal_link
    from recruitops.db import init_db, session_scope
    from recruitops.models import EmployerContact
    from recruitops.worker import run_until_idle

    init_db()
    providers.reset_fakes()
    c = TestClient(app)

    def call(method: str, path: str, who: str | None = None, token: str | None = None, ok=(200, 201, 202, 204), **kw):
        headers = kw.pop("headers", {})
        if who:
            headers["X-User-Email"] = who
        if token:
            headers["X-Portal-Token"] = token
        r = c.request(method, path, headers=headers, **kw)
        if r.status_code not in ok:
            raise SystemExit(f"{method} {path} → {r.status_code}: {r.text}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text

    def work() -> None:
        run_until_idle()

    def approve_all(who: str, action: str | None = None) -> list[str]:
        done = []
        for a in call("GET", f"/tenants/{T}/approvals", who):
            if action and a["action"] != action:
                continue
            call("POST", f"/tenants/{T}/approvals/{a['id']}/decision", who, json={"approve": True})
            done.append(a["action"])
        work()
        return done

    step(1, "Platform admin creates the agency; the owner adds a recruiter and a lead (compliance officer)")
    T = call("POST", "/tenants", ADMIN, json={"name": "Summit Technical Talent", "slug": "summit-demo", "plan": "scale",
                                             "owner_email": OWNER})["id"]
    call("PUT", f"/tenants/{T}/members", OWNER, json={"email": RECRUITER, "role": "recruiter"})
    call("PUT", f"/tenants/{T}/members", OWNER, json={"email": LEAD, "role": "lead", "compliance_officer": True})

    step(2, "Recruiter adds the employer; a lead records the agreed 15% fee and 90-day guarantee; the owner approves")
    E = call("POST", f"/tenants/{T}/employers", RECRUITER, json={"name": "Orbital Freight", "status": "prospect"})["id"]
    contact = call("POST", f"/tenants/{T}/employers/{E}/contacts", RECRUITER,
                   json={"name": "Priya Shah", "email": "priya@orbital.test", "title": "VP Engineering"})["id"]
    proposal = call("POST", f"/tenants/{T}/employers/{E}/agreement", LEAD,
                    json={"fee_percent": "15", "guarantee_days": 90, "payment_terms_days": 30, "agreement_ref": "MSA-2026-014"})
    call("POST", f"/tenants/{T}/approvals/{proposal['approval_id']}/decision", OWNER, json={"approve": True})
    work()
    terms = next(e for e in call("GET", f"/tenants/{T}/employers", RECRUITER) if e["id"] == E)
    print(f"     agreement {terms['agreement_status']} by {terms['agreement_approved_by']}: {terms['fee_percent']}% fee")

    step(3, "Requisition intake: the intake agent drafts job-related criteria from the description")
    R = call("POST", f"/tenants/{T}/requisitions", RECRUITER,
             json={"employer_id": E, "title": "Senior Platform Engineer (AWS)", "description": DESCRIPTION,
                   "location": "Denver, CO", "work_mode": "hybrid", "salary_min": 165000, "salary_max": 190000,
                   "jurisdictions": ["CO"]})["id"]
    work()
    req = call("GET", f"/tenants/{T}/requisitions/{R}", RECRUITER)
    for crit in req["criteria"]:
        print(f"     {crit['kind']:9} {crit['text']}")

    step(4, "A person approves the criteria; the requisition opens and the job page goes live")
    call("POST", f"/tenants/{T}/requisitions/{R}/approve-criteria", RECRUITER, json={"assessment_ids": []})
    jobs = call("GET", "/public/summit-demo/jobs")
    print(f"     public job page lists: {[j['title'] for j in jobs['jobs']]}")

    step(5, "Candidate applies on the public page with consent and a résumé")
    from recruitops.resumes import text_pdf

    applied = call("POST", f"/public/summit-demo/jobs/{R}/apply",
                   data={"first_name": "Jordan", "last_name": "Rivera", "email": "jordan.rivera@example.com",
                         "city": "Denver", "region": "CO", "consent_processing": "true", "consent_talent_pool": "true"},
                   files={"resume": ("jordan-rivera.pdf", io.BytesIO(text_pdf(RESUME)), "application/pdf")})
    A = applied["application_id"]
    work()
    print(f"     review queue: {approve_all(LEAD)}")

    step(6, "Recruiter moves the application to screening → Colorado AI-use notice, then evidence extraction")
    call("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "screening"})
    work()
    sent = approve_all(LEAD)
    print(f"     approved: {sent}")
    detail = call("GET", f"/tenants/{T}/applications/{A}", RECRUITER)
    ev = detail["evidence"]
    if ev is None:
        raise SystemExit("no evidence report was produced")
    for item in ev["items"]:
        quote = item["quotes"][0] if item["quotes"] else "—"
        print(f"     {item['criterion_id']}: {item['status']:10} {quote[:80]}")
    print(f"     unverifiable quotes dropped: {ev['dropped_unverifiable_quotes']}; no score, no rank")

    step(7, "Recruiter reviews the evidence and moves to interview; scheduling offers calendar slots")
    call("POST", f"/tenants/{T}/applications/{A}/evidence/review", RECRUITER,
         params={"notes": "Read résumé; AWS/Terraform/EKS evidence confirmed on a call."})
    call("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "interview"})
    work()
    approve_all(LEAD)

    with session_scope() as s:
        cand_id = call("GET", f"/tenants/{T}/applications/{A}", RECRUITER)["candidate_id"]
        cand_token = issue_portal_link(s, T, "candidate", cand_id).split("#t=")[1]
    me = call("GET", "/portal/api/candidate/me", token=cand_token)
    itv = next((i for a in me["applications"] for i in a["interviews"] if i["slots"]), None)
    if itv:
        call("POST", f"/portal/api/candidate/interviews/{itv['id']}/book", token=cand_token, json={"slot": itv["slots"][0]})
        work()
        approve_all(LEAD)
        print(f"     candidate booked {itv['slots'][0]}")

    step(8, "Recruiter prepares the submission; the candidate approves it in the portal; a second person sends it")
    call("POST", f"/tenants/{T}/applications/{A}/submission", RECRUITER,
         json={"summary": "Eight years of AWS platform work: Terraform across 40 accounts, EKS with Argo CD, "
                          "GitHub Actions with OIDC. AWS SA Pro and CKA. Available with two weeks' notice."})
    work()
    approve_all(LEAD)
    me = call("GET", "/portal/api/candidate/me", token=cand_token)
    sub = next(a["submission"] for a in me["applications"] if a["submission"])
    call("POST", f"/portal/api/candidate/submissions/{sub['id']}", token=cand_token, json={"approve": True})
    print(f"     approved: {approve_all(LEAD, 'submission.send')}")
    print(f"     stage now: {call('GET', f'/tenants/{T}/applications/{A}', RECRUITER)['stage']}")

    step(9, "Hiring manager reviews in the employer portal and records interview, then offer")
    with session_scope() as s:
        emp_token = issue_portal_link(s, T, "employer_contact", s.get(EmployerContact, contact).id).split("#t=")[1]
    emp = call("GET", "/portal/api/employer/me", token=emp_token)
    sid = emp["submissions"][0]["submission_id"]
    call("POST", f"/portal/api/employer/submissions/{sid}/decision", token=emp_token,
         json={"decision": "interview", "note": "Strong Terraform background; panel next week."})
    call("POST", f"/portal/api/employer/submissions/{sid}/decision", token=emp_token,
         json={"decision": "offer", "note": "Panel approved.", "base_salary": 182000, "start_date": "2027-02-01"})
    work()

    step(10, "The candidate accepts the offer in the portal; the recruiter records the placement; a lead approves the invoice")
    me = call("GET", "/portal/api/candidate/me", token=cand_token)
    offer = next(a["submission"] for a in me["applications"] if a["submission"] and a["submission"]["offer"])
    print(f"     offer: {offer['offer']['base_salary']:,.0f} USD from {offer['offer']['start_date']}")
    call("POST", f"/portal/api/candidate/offers/{offer['id']}", token=cand_token, json={"accept": True})
    pl = call("POST", f"/tenants/{T}/applications/{A}/placement", RECRUITER,
              json={"base_salary": 182000, "start_date": "2027-02-01", "employer_decision_note": "Offer accepted in the portal"})
    print(f"     fee {pl['fee_amount']} USD, guarantee until {pl['guarantee_until']}")
    print(f"     approved: {approve_all(LEAD, 'placement.invoice')}")

    step(11, "Monitoring: daily report, analytics and audit trail")
    call("POST", f"/tenants/{T}/discovery/scan", RECRUITER)
    work()
    stats = call("GET", f"/tenants/{T}/analytics", OWNER)
    print(f"     funnel conversion: {stats['conversion']}")
    print(f"     fees invoiced: {stats['placement_fees_invoiced']}; AI cost this month: {stats['cost_this_month']['ai_total']}")
    cc = call("GET", f"/tenants/{T}/command-center", OWNER)
    print("     command center: " + ", ".join(f"{a['agent']}={a['state']}" for a in cc["agents"]))
    events = call("GET", f"/tenants/{T}/audit", LEAD, params={"limit": 1000})
    print(f"     audit events: {len(events)}; blocked actions: {sum(e['action'] == 'action.blocked' for e in events)}")
    dead = call("GET", f"/tenants/{T}/jobs", LEAD, params={"status": "dead"})
    if dead:
        raise SystemExit(f"dead-letter jobs: {[(j['type'], j['last_error']) for j in dead]}")
    final = call("GET", f"/tenants/{T}/applications/{A}", RECRUITER)["stage"]
    print(f"\nDone. Application stage: {final}.")
    return 0 if final == "placed" else 1


if __name__ == "__main__":
    sys.exit(main())

