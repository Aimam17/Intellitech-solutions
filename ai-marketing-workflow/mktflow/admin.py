"""Operator commands. Run inside the API container (or with the same environment):

    mktflow-admin check-config
    mktflow-admin list-configs
    mktflow-admin create-business --config flooring --owner owner@example.com
    mktflow-admin set-member --business flooring --email marketer@example.com --role marketer [--compliance-reviewer]
    mktflow-admin pause --business flooring --reason "deliverability check"
    mktflow-admin cohort --prospects 1000 --qualified 0.1 --close 0.1 --price 499 --months 6 --spend 1500 --margin 0.75
"""

from __future__ import annotations

import argparse
import json
import sys

from sqlalchemy import select

from mktflow import audit, checks
from mktflow.auth import ROLES
from mktflow.config import get_settings
from mktflow.db import session_scope
from mktflow.models import Membership, Tenant
from mktflow.services import business, economics

ACTOR = "operator:cli"


def _tenant(s, slug: str) -> Tenant:
    t = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if t is None:
        raise SystemExit(f"no business with slug {slug!r}")
    return t


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mktflow-admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-config")
    sub.add_parser("list-configs")
    c = sub.add_parser("create-business")
    c.add_argument("--config", required=True, help="a file name in business-configs/ (without .json)")
    c.add_argument("--owner", required=True)
    m = sub.add_parser("set-member")
    m.add_argument("--business", required=True)
    m.add_argument("--email", required=True)
    m.add_argument("--role", required=True, choices=ROLES)
    m.add_argument("--compliance-reviewer", action="store_true")
    pz = sub.add_parser("pause")
    pz.add_argument("--business", required=True)
    pz.add_argument("--reason", required=True)
    co = sub.add_parser("cohort")
    for a, d in (("prospects", 1000), ("qualified", 0.1), ("close", 0.1), ("price", 499.0), ("months", 6), ("spend", 1500.0), ("margin", 0.75)):
        co.add_argument(f"--{a}", type=type(d), default=d)
    args = ap.parse_args(argv)
    settings = get_settings()

    if args.cmd == "check-config":
        found = checks.problems(settings)
        print("\n".join(found) if found else "configuration OK")
        return 1 if found else 0
    if args.cmd == "list-configs":
        for p in sorted(business.config_dir().glob("*.json")):
            cfg = json.loads(p.read_text())
            print(f"{p.stem:12} {cfg['name']:28} {cfg['mode']:5} launch order {cfg.get('launch_order')}")
        return 0
    if args.cmd == "cohort":
        print(json.dumps(economics.cohort(args.prospects, args.qualified, args.close, args.price, args.months, args.spend, args.margin), indent=2))
        return 0
    with session_scope() as s:
        if args.cmd == "create-business":
            cfg = business.load_config(args.config)
            if s.scalar(select(Tenant).where(Tenant.slug == cfg["slug"])):
                raise SystemExit("already exists")
            errs = business.validate(cfg["profile"], cfg["budgets"], cfg["sender"], cfg["compliance"])
            if errs:
                raise SystemExit("; ".join(errs))
            t = Tenant(name=cfg["name"], slug=cfg["slug"], mode=cfg["mode"], profile=cfg["profile"], compliance=cfg["compliance"],
                       sender=cfg["sender"], budgets=cfg["budgets"], booking=cfg.get("booking", {}),
                       settings={"launch_order": cfg.get("launch_order")})
            s.add(t)
            s.flush()
            s.add(Membership(tenant_id=t.id, email=args.owner.lower(), role="owner", created_by=ACTOR))
            audit.record(s, t.id, ACTOR, "business.created", "tenant", t.id, config=args.config)
            print(t.id)
        elif args.cmd == "set-member":
            t = _tenant(s, args.business)
            mem = s.scalar(select(Membership).where(Membership.tenant_id == t.id, Membership.email == args.email.lower()))
            if mem is None:
                mem = Membership(tenant_id=t.id, email=args.email.lower(), created_by=ACTOR)
                s.add(mem)
            mem.role, mem.compliance_reviewer = args.role, args.compliance_reviewer
            audit.record(s, t.id, ACTOR, "member.updated", "membership", None, role=args.role)
            print(f"{args.email} is {args.role}{' (compliance reviewer)' if args.compliance_reviewer else ''}")
        elif args.cmd == "pause":
            t = _tenant(s, args.business)
            t.paused, t.paused_reason = True, args.reason
            audit.record(s, t.id, ACTOR, "business.paused", "tenant", t.id, reason=args.reason)
            print(f"{t.name} paused")
    return 0


if __name__ == "__main__":
    sys.exit(main())
