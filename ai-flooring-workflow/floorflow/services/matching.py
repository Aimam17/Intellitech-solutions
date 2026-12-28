"""Contractor matching (overview section 02B): suggest contractors for a homeowner's project and route requests the
homeowner authorizes.

* Suggestions share nothing: the homeowner sees company names, verification and the flooring they install.
* Only the homeowner shares a project, with the scopes they choose (design, photos, plans, contact, address), with
  at most ``MAX_COMPANIES`` contractors per request. Each share creates a lead in that contractor's CRM.
* No ranking by ratings or paid placement: verified contractors first, then alphabetical. Marketplace lead fees are
  recorded only when the platform has enabled them and the contractor has accepted the disclosed fee.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from floorflow.auth import SCOPES
from floorflow.models import Lead, Project, ProjectShare, Tenant, utcnow

MAX_COMPANIES = 3


class MatchingError(ValueError):
    pass


def serves(company: Tenant, zip_code: str | None) -> bool:
    area = company.service_area or {}
    z = (zip_code or "").strip()[:5]
    if not z:
        return False
    return z in (area.get("zips") or []) or z[:3] in (area.get("zip3") or [])


def suggest(session: Session, project: Project, limit: int = 10) -> list[dict]:
    wanted = set((project.preferences or {}).get("categories") or [])
    out = []
    for c in session.scalars(select(Tenant).where(Tenant.kind == "contractor", Tenant.subscription_status == "active")):
        if "marketplace" not in (c.modules or []) or not serves(c, project.zip):
            continue
        if wanted and not wanted & set(c.flooring_types or []):
            continue
        out.append({"company_id": c.id, "name": (c.branding or {}).get("display_name", c.name), "verified": c.verified_at is not None,
                    "flooring_types": c.flooring_types or [], "website": (c.branding or {}).get("website")})
    out.sort(key=lambda x: (not x["verified"], x["name"].lower()))
    return out[:limit]


def authorize(session: Session, project: Project, company_ids: list[str], scopes: list[str], homeowner_id: str,
              platform_settings: dict | None = None) -> list[Lead]:
    """The homeowner's decision: share the project with these contractors."""
    scopes = sorted(set(scopes) | {"design"})
    if set(scopes) - SCOPES:
        raise MatchingError(f"scopes must be among {sorted(SCOPES)}")
    if not 1 <= len(set(company_ids)) <= MAX_COMPANIES:
        raise MatchingError(f"choose 1 to {MAX_COMPANIES} contractors")
    allowed = {s["company_id"] for s in suggest(session, project, limit=1000)}
    leads = []
    for cid in dict.fromkeys(company_ids):
        if cid not in allowed:
            raise MatchingError("that contractor does not serve this project")
        share = session.scalar(select(ProjectShare).where(ProjectShare.project_id == project.id, ProjectShare.company_id == cid))
        if share is None:
            share = ProjectShare(tenant_id=project.tenant_id, project_id=project.id, company_id=cid, scopes=scopes, granted_by=homeowner_id)
            session.add(share)
        else:
            share.scopes, share.revoked_at, share.granted_at = scopes, None, utcnow()
        lead = session.scalar(select(Lead).where(Lead.tenant_id == cid, Lead.project_id == project.id))
        if lead is None:
            company = session.get(Tenant, cid)
            fee = None
            fees_on = (platform_settings or {}).get("marketplace_fees_enabled", False)
            agreed = (company.settings or {}).get("lead_fee_accepted")
            if fees_on and agreed:
                fee = Decimal(str(agreed))
            lead = Lead(tenant_id=cid, project_id=project.id, source="marketplace", fee=fee)
            session.add(lead)
        elif lead.status == "declined":
            lead.status = "new"
        leads.append(lead)
    session.flush()
    return leads


def revoke(session: Session, project: Project, company_id: str) -> bool:
    share = session.scalar(select(ProjectShare).where(ProjectShare.project_id == project.id, ProjectShare.company_id == company_id,
                                                      ProjectShare.revoked_at.is_(None)))
    if share is None:
        return False
    share.revoked_at = utcnow()
    return True
