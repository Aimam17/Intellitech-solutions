"""Operator commands. Run inside the API container (or with the same environment):

    eduflow-admin check-config
    eduflow-admin seed-standards
    eduflow-admin create-org --name "Lakeside Middle School" --slug lakeside --kind school --plan school_mid --owner principal@lakeside.example
    eduflow-admin set-member --org lakeside --email teacher@lakeside.example --role teacher
    eduflow-admin login-cards --org lakeside --classroom <id>
    eduflow-admin launch-check --org lakeside
"""

from __future__ import annotations

import argparse
import json
import sys

from sqlalchemy import select

from eduflow import audit, checks
from eduflow.auth import ROLES, issue_portal_link, revoke_links
from eduflow.config import get_settings
from eduflow.db import session_scope
from eduflow.models import Classroom, Enrollment, Membership, Student, Tenant

ACTOR = "operator:cli"
PLANS = ["free", "teacher_pro", "premium", "tutoring_center", "school_small", "school_mid", "school_large", "district"]


def _tenant(s, slug: str) -> Tenant:
    t = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if t is None:
        raise SystemExit(f"no organization with slug {slug!r}")
    return t


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="eduflow-admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-config")
    sub.add_parser("seed-standards")
    c = sub.add_parser("create-org")
    c.add_argument("--name", required=True)
    c.add_argument("--slug", required=True)
    c.add_argument("--kind", default="individual", choices=["individual", "tutoring_center", "school", "district"])
    c.add_argument("--plan", default="free", choices=PLANS)
    c.add_argument("--owner", required=True)
    c.add_argument("--parent", help="district slug, for a school")
    m = sub.add_parser("set-member")
    m.add_argument("--org", required=True)
    m.add_argument("--email", required=True)
    m.add_argument("--role", required=True, choices=ROLES)
    lc = sub.add_parser("login-cards", help="new access links for a classroom's students (old ones are revoked)")
    lc.add_argument("--org", required=True)
    lc.add_argument("--classroom", required=True)
    g = sub.add_parser("launch-check")
    g.add_argument("--org", required=True)
    args = ap.parse_args(argv)
    settings = get_settings()

    if args.cmd == "check-config":
        found = checks.problems(settings)
        print("\n".join(found) if found else "configuration OK")
        return 1 if found else 0
    with session_scope() as s:
        if args.cmd == "seed-standards":
            from eduflow.services.curriculum import seed_standards

            print(f"{seed_standards(s)} standards added")
        elif args.cmd == "create-org":
            if s.scalar(select(Tenant).where(Tenant.slug == args.slug)):
                raise SystemExit("slug taken")
            parent = _tenant(s, args.parent) if args.parent else None
            t = Tenant(name=args.name, slug=args.slug, kind=args.kind, plan=args.plan, parent_id=parent.id if parent else None,
                       branding={"display_name": args.name})
            s.add(t)
            s.flush()
            s.add(Membership(tenant_id=t.id, email=args.owner.lower(), role="district_admin" if args.kind == "district" else "owner",
                             created_by=ACTOR))
            audit.record(s, t.id, ACTOR, "tenant.created", "tenant", t.id)
            print(t.id)
        elif args.cmd == "set-member":
            t = _tenant(s, args.org)
            mem = s.scalar(select(Membership).where(Membership.tenant_id == t.id, Membership.email == args.email.lower()))
            if mem is None:
                mem = Membership(tenant_id=t.id, email=args.email.lower(), created_by=ACTOR)
                s.add(mem)
            mem.role = args.role
            audit.record(s, t.id, ACTOR, "member.updated", "membership", None, role=args.role)
            print(f"{args.email} is {args.role}")
        elif args.cmd == "login-cards":
            t = _tenant(s, args.org)
            room = s.get(Classroom, args.classroom)
            if room is None or room.tenant_id != t.id:
                raise SystemExit("classroom not found")
            for st in s.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                                .where(Enrollment.classroom_id == room.id, Student.deleted_at.is_(None))):
                revoke_links(s, "student", st.id)
                print(f"{st.display_name}\t{issue_portal_link(s, t.id, 'student', st.id)}")
        elif args.cmd == "launch-check":
            from eduflow.services import pilot

            out = pilot.launch_gates(s, _tenant(s, args.org), settings)
            print(json.dumps(out, indent=2, default=str))
            return 0 if out["ready"] else 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
