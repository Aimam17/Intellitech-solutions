"""Operator commands. Run inside the API container (or with the same environment):

    recruitops-admin check-config
    recruitops-admin create-agency --name "Summit Technical Talent" --slug summit --owner owner@summit.example --plan internal
    recruitops-admin set-member --agency summit --email recruiter@summit.example --role recruiter
    recruitops-admin portal-link --agency summit --candidate-email person@example.com
    recruitops-admin revoke-portal-links --agency summit --candidate-email person@example.com
    recruitops-admin launch-check --agency summit
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import select, update

from recruitops import audit, checks
from recruitops.auth import ROLES, issue_portal_link
from recruitops.config import get_settings
from recruitops.db import session_scope
from recruitops.models import Candidate, EmployerContact, Membership, PortalToken, Tenant

ACTOR = "operator:cli"


def _tenant(s, slug: str) -> Tenant:
    t = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if t is None:
        raise SystemExit(f"no agency with slug {slug!r}")
    return t


def _subject(s, t: Tenant, args) -> tuple[str, str]:
    if args.candidate_email:
        c = s.scalar(select(Candidate).where(Candidate.tenant_id == t.id, Candidate.email == args.candidate_email.lower()))
        if c is None:
            raise SystemExit("candidate not found")
        return "candidate", c.id
    if args.contact_email:
        c = s.scalar(select(EmployerContact).where(EmployerContact.tenant_id == t.id,
                                                   EmployerContact.email == args.contact_email.lower()))
        if c is None:
            raise SystemExit("employer contact not found")
        return "employer_contact", c.id
    raise SystemExit("give --candidate-email or --contact-email")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="recruitops-admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-config")
    a = sub.add_parser("create-agency")
    a.add_argument("--name", required=True)
    a.add_argument("--slug", required=True)
    a.add_argument("--owner", required=True)
    a.add_argument("--plan", default="internal", choices=["internal", "starter", "professional", "enterprise", "managed"])
    m = sub.add_parser("set-member")
    m.add_argument("--agency", required=True)
    m.add_argument("--email", required=True)
    m.add_argument("--role", required=True, choices=ROLES)
    m.add_argument("--compliance-officer", action="store_true")
    lc = sub.add_parser("launch-check", help="the roadmap's launch gates for an agency")
    lc.add_argument("--agency", required=True)
    for name in ("portal-link", "revoke-portal-links"):
        p = sub.add_parser(name)
        p.add_argument("--agency", required=True)
        p.add_argument("--candidate-email")
        p.add_argument("--contact-email")
    args = ap.parse_args(argv)

    if args.cmd == "check-config":
        problems = checks.problems(get_settings())
        for p in problems:
            print(f"- {p}")
        print("configuration OK" if not problems else f"{len(problems)} problem(s)")
        return 1 if problems else 0

    with session_scope() as s:
        if args.cmd == "create-agency":
            if s.scalar(select(Tenant).where(Tenant.slug == args.slug)):
                raise SystemExit("slug taken")
            t = Tenant(name=args.name, slug=args.slug, plan=args.plan, branding={"display_name": args.name},
                       subscription_status="active" if args.plan in ("internal", "managed") else "trialing")
            s.add(t)
            s.flush()
            s.add(Membership(tenant_id=t.id, email=args.owner.lower(), role="owner", compliance_officer=True, created_by=ACTOR))
            audit.record(s, t.id, ACTOR, "tenant.created", "tenant", t.id)
            print(t.id)
        elif args.cmd == "set-member":
            t = _tenant(s, args.agency)
            email = args.email.lower()
            row = s.scalar(select(Membership).where(Membership.tenant_id == t.id, Membership.email == email))
            if row is None:
                row = Membership(tenant_id=t.id, email=email, role=args.role, created_by=ACTOR)
                s.add(row)
            row.role, row.compliance_officer = args.role, args.compliance_officer
            s.flush()
            audit.record(s, t.id, ACTOR, "membership.set", "membership", row.id, member=email, role=args.role)
            print(f"{email}: {args.role}")
        elif args.cmd == "launch-check":
            from recruitops import launch

            report = launch.readiness(s, _tenant(s, args.agency))
            for g in report["gates"]:
                print(f"{'PASS' if g['ok'] else 'FAIL'}  {g['gate']:24} {g['detail']}")
            print(("ready" if report["ready"] else "not ready") + ". " + report["note"])
            return 0 if report["ready"] else 1
        elif args.cmd == "portal-link":
            t = _tenant(s, args.agency)
            kind, sid = _subject(s, t, args)
            audit.record(s, t.id, ACTOR, "portal_link.issued", kind, sid)
            print(issue_portal_link(s, t.id, kind, sid))
        elif args.cmd == "revoke-portal-links":
            t = _tenant(s, args.agency)
            kind, sid = _subject(s, t, args)
            n = s.execute(update(PortalToken).where(PortalToken.tenant_id == t.id, PortalToken.subject_type == kind,
                                                    PortalToken.subject_id == sid).values(revoked=True)).rowcount
            audit.record(s, t.id, ACTOR, "portal_link.revoked", kind, sid, count=n)
            print(f"revoked {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
