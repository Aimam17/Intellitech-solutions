"""Operator commands. Run inside a task or container with the service environment:

    ebookflow-admin check-config
    ebookflow-admin create-studio --name "Moonbeam Books" --slug moonbeam --owner founder@moonbeam.example
    ebookflow-admin set-member --studio moonbeam --email editor@moonbeam.example --role editor
    ebookflow-admin revoke-downloads --studio moonbeam --order "#1001"
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import select

from ebookflow import audit, checks, content
from ebookflow.auth import ROLES
from ebookflow.config import get_settings
from ebookflow.db import session_scope
from ebookflow.models import DownloadGrant, Franchise, Membership, Order, OrderLine, Tenant

ACTOR = "operator:cli"


def _tenant(s, slug: str) -> Tenant:
    t = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if t is None:
        raise SystemExit(f"no studio with slug {slug!r}")
    return t


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ebookflow-admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-config")
    c = sub.add_parser("create-studio")
    c.add_argument("--name", required=True)
    c.add_argument("--slug", required=True)
    c.add_argument("--owner", required=True)
    c.add_argument("--imprint", default="")
    c.add_argument("--no-franchises", action="store_true")
    m = sub.add_parser("set-member")
    m.add_argument("--studio", required=True)
    m.add_argument("--email", required=True)
    m.add_argument("--role", required=True, choices=ROLES)
    r = sub.add_parser("revoke-downloads")
    r.add_argument("--studio", required=True)
    r.add_argument("--order", required=True, help="Shopify order name, e.g. #1001")
    args = ap.parse_args(argv)

    if args.cmd == "check-config":
        problems = checks.problems(get_settings())
        for p in problems:
            print(f"- {p}")
        print("configuration OK" if not problems else f"{len(problems)} problem(s)")
        return 1 if problems else 0

    with session_scope() as s:
        if args.cmd == "create-studio":
            if s.scalar(select(Tenant).where(Tenant.slug == args.slug)):
                raise SystemExit("slug taken")
            t = Tenant(name=args.name, slug=args.slug, imprint=args.imprint or args.name)
            s.add(t)
            s.flush()
            s.add(Membership(tenant_id=t.id, email=args.owner.lower(), role="owner", created_by=ACTOR))
            if not args.no_franchises:
                for f in content.franchises_seed():
                    s.add(Franchise(tenant_id=t.id, name=f["name"], theme=f["theme"], description=f["description"],
                                    style_guide=f["style_guide"]))
            audit.record(s, t.id, ACTOR, "tenant.created", "tenant", t.id)
            print(t.id)
        elif args.cmd == "set-member":
            t = _tenant(s, args.studio)
            email = args.email.lower()
            row = s.scalar(select(Membership).where(Membership.tenant_id == t.id, Membership.email == email))
            if row is None:
                row = Membership(tenant_id=t.id, email=email, role=args.role, created_by=ACTOR)
                s.add(row)
            row.role = args.role
            s.flush()
            audit.record(s, t.id, ACTOR, "membership.set", "membership", row.id, member=email, role=args.role)
            print(f"{email}: {args.role}")
        elif args.cmd == "revoke-downloads":
            t = _tenant(s, args.studio)
            order = s.scalar(select(Order).where(Order.tenant_id == t.id, Order.name == args.order))
            if order is None:
                raise SystemExit("order not found")
            n = 0
            for g in s.scalars(select(DownloadGrant).join(OrderLine, OrderLine.id == DownloadGrant.order_line_id)
                               .where(OrderLine.order_id == order.id)):
                g.revoked = True
                n += 1
            audit.record(s, t.id, ACTOR, "downloads.revoked", "order", order.id, count=n)
            print(f"revoked {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
