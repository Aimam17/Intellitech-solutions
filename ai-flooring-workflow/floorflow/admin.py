"""Operator commands. Run inside the API container (or with the same environment):

    floorflow-admin check-config
    floorflow-admin seed-showcase                       # homeowner showcase catalog (illustrative products)
    floorflow-admin create-company --name "Example Floors" --slug example-floors --owner owner@example.com \
        --modules measure,estimate,crm --zips 78701,78702 --types lvp,engineered_hardwood
    floorflow-admin set-member --company example-floors --email estimator@example.com --role estimator
    floorflow-admin verify-company --company example-floors --note "licence and insurance checked"
    floorflow-admin marketplace-fees --enable           # platform switch; companies must also accept lead fees
    floorflow-admin launch-check --company example-floors
"""

from __future__ import annotations

import argparse
import json
import sys

from sqlalchemy import select

from floorflow import audit, checks, plans
from floorflow.apiutil import consumer_tenant
from floorflow.auth import ROLES
from floorflow.config import get_settings
from floorflow.db import session_scope
from floorflow.models import Membership, Tenant, utcnow
from floorflow.services import catalog, estimating

ACTOR = "operator:cli"


def _tenant(s, slug: str) -> Tenant:
    t = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if t is None:
        raise SystemExit(f"no company with slug {slug!r}")
    return t


def _csv(v: str | None) -> list[str]:
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="floorflow-admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-config")
    sub.add_parser("seed-showcase")
    c = sub.add_parser("create-company")
    c.add_argument("--name", required=True)
    c.add_argument("--slug", required=True)
    c.add_argument("--kind", default="contractor", choices=["contractor", "retailer", "designer"])
    c.add_argument("--owner", required=True)
    c.add_argument("--modules", default="", help=f"comma-separated: {', '.join(plans.MODULES)}")
    c.add_argument("--zips", default="")
    c.add_argument("--zip3", default="")
    c.add_argument("--types", default="", help=f"flooring types: {', '.join(estimating.CATEGORIES)}")
    c.add_argument("--sample-catalog", action="store_true", help="load the illustrative sample catalog")
    m = sub.add_parser("set-member")
    m.add_argument("--company", required=True)
    m.add_argument("--email", required=True)
    m.add_argument("--role", required=True, choices=ROLES)
    v = sub.add_parser("verify-company")
    v.add_argument("--company", required=True)
    v.add_argument("--note", required=True)
    f = sub.add_parser("marketplace-fees")
    f.add_argument("--enable", action="store_true")
    f.add_argument("--disable", action="store_true")
    g = sub.add_parser("launch-check")
    g.add_argument("--company", required=True)
    args = ap.parse_args(argv)
    settings = get_settings()

    if args.cmd == "check-config":
        found = checks.problems(settings)
        print("\n".join(found) if found else "configuration OK")
        return 1 if found else 0
    with session_scope() as s:
        if args.cmd == "seed-showcase":
            ct = consumer_tenant(s)
            rep = catalog.import_csv(s, ct.id, catalog.sample_csv(), ACTOR, approval_threshold=10)
            print(f"showcase catalog: {rep.created} created, {rep.updated} updated, {len(rep.errors)} errors")
        elif args.cmd == "create-company":
            if s.scalar(select(Tenant).where(Tenant.slug == args.slug)):
                raise SystemExit("slug taken")
            modules, types = _csv(args.modules), _csv(args.types)
            if set(modules) - set(plans.MODULES):
                raise SystemExit(f"modules must be among {sorted(plans.MODULES)}")
            if set(types) - set(estimating.CATEGORIES):
                raise SystemExit(f"types must be among {sorted(estimating.CATEGORIES)}")
            t = Tenant(name=args.name, slug=args.slug, kind=args.kind, modules=modules, branding={"display_name": args.name},
                       service_area={"zips": _csv(args.zips), "zip3": _csv(args.zip3)}, flooring_types=types,
                       subscription_status="active")
            s.add(t)
            s.flush()
            s.add(Membership(tenant_id=t.id, email=args.owner.lower(), role="owner", created_by=ACTOR))
            audit.record(s, t.id, ACTOR, "tenant.created", "tenant", t.id, kind=args.kind, modules=modules)
            if args.sample_catalog:
                catalog.import_csv(s, t.id, catalog.sample_csv(), ACTOR, approval_threshold=10)
            print(t.id)
        elif args.cmd == "set-member":
            t = _tenant(s, args.company)
            mem = s.scalar(select(Membership).where(Membership.tenant_id == t.id, Membership.email == args.email.lower()))
            if mem is None:
                mem = Membership(tenant_id=t.id, email=args.email.lower(), created_by=ACTOR)
                s.add(mem)
            mem.role = args.role
            audit.record(s, t.id, ACTOR, "member.updated", "membership", None, role=args.role)
            print(f"{args.email} is {args.role}")
        elif args.cmd == "verify-company":
            t = _tenant(s, args.company)
            t.verified_at = utcnow()
            audit.record(s, t.id, ACTOR, "company.verified", "tenant", t.id, note=args.note)
            print(f"{t.name} verified")
        elif args.cmd == "marketplace-fees":
            if args.enable == args.disable:
                raise SystemExit("give --enable or --disable")
            ct = consumer_tenant(s)
            ct.settings = {**(ct.settings or {}), "marketplace_fees_enabled": bool(args.enable)}
            audit.record(s, ct.id, ACTOR, "platform.marketplace_fees", "tenant", ct.id, enabled=bool(args.enable))
            print(f"marketplace lead fees {'enabled' if args.enable else 'disabled'}")
        elif args.cmd == "launch-check":
            from floorflow.services import pilot

            out = pilot.launch_gates(s, _tenant(s, args.company), settings.measurement_tolerance)
            print(json.dumps(out, indent=2, default=str))
            return 0 if out["ready"] else 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
