"""``intellitech-admin``: first-time setup from the host shell (runs as the app, inside the network).

    intellitech-admin create-tenant "Rivera & Co. CPAs" rivera-cpas --owner dana@riveracpas.com
    intellitech-admin set-member <tenant_id> sam@riveracpas.com staff
    intellitech-admin list-members <tenant_id>

Everything after the first owner is better done in the dashboard/API, where it is attributed to the
signed-in owner. These commands are audited as ``admin:cli``.
"""

from __future__ import annotations

import argparse
import getpass

from sqlalchemy import select

from intellitech import audit
from intellitech.auth import ROLES
from intellitech.db import session_scope
from intellitech.models import Membership, Tenant


def _actor() -> str:
    return f"admin:cli:{getpass.getuser()}"


def set_member(s, tenant_id: str, email: str, role: str) -> Membership:
    if role not in ROLES:
        raise SystemExit(f"role must be one of {ROLES}")
    email = email.strip().lower()
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == email))
    if m is None:
        m = Membership(tenant_id=tenant_id, email=email, role=role, created_by=_actor())
        s.add(m)
    else:
        m.role = role
    s.flush()
    audit.record(s, tenant_id, _actor(), "membership.set", "membership", m.id, member=email, role=role)
    return m


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="intellitech-admin")
    sub = p.add_subparsers(dest="cmd", required=True)
    ct = sub.add_parser("create-tenant")
    ct.add_argument("name")
    ct.add_argument("slug")
    ct.add_argument("--owner", required=True, help="email of the firm owner (signs in via SSO)")
    sm = sub.add_parser("set-member")
    sm.add_argument("tenant_id")
    sm.add_argument("email")
    sm.add_argument("role", choices=ROLES)
    lm = sub.add_parser("list-members")
    lm.add_argument("tenant_id")
    a = p.parse_args(argv)

    with session_scope() as s:
        if a.cmd == "create-tenant":
            if s.scalar(select(Tenant).where(Tenant.slug == a.slug)):
                raise SystemExit("slug taken")
            t = Tenant(name=a.name, slug=a.slug)
            s.add(t)
            s.flush()
            audit.record(s, t.id, _actor(), "tenant.created", "tenant", t.id)
            set_member(s, t.id, a.owner, "owner")
            print(t.id)
        elif a.cmd == "set-member":
            if s.get(Tenant, a.tenant_id) is None:
                raise SystemExit("tenant not found")
            m = set_member(s, a.tenant_id, a.email, a.role)
            print(f"{m.email} -> {m.role}")
        else:
            for m in s.scalars(select(Membership).where(Membership.tenant_id == a.tenant_id).order_by(Membership.email)):
                print(f"{m.role:<11} {m.email}")


if __name__ == "__main__":
    main()
