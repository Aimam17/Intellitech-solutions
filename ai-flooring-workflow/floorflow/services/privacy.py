"""Homeowner privacy (overview: "Share home images, contact details and property plans only with permission. Keep
project access tenant-scoped and allow retention/deletion controls.")

* Photos are stored without EXIF (services/vision.sanitize), so GPS and device data never leave the upload.
* Sharing is the homeowner's decision per company and scope (services/matching); revoking a share stops access.
* ``export_homeowner`` returns everything held about a homeowner; ``delete_homeowner`` deletes their photos,
  scans, plans and renders, clears contact details and addresses, revokes shares and links, and keeps only what
  contractors need for their own accounting (accepted proposals and job costs keep their amounts, not the person).
* The monitoring agent deletes homeowners inactive for ``homeowner_retention_days`` with no accepted proposal,
  and anonymous white-label visualizer sessions after a day.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from floorflow import audit
from floorflow.auth import revoke_links
from floorflow.models import (
    Capture,
    Communication,
    DesignOption,
    Homeowner,
    Notification,
    Project,
    ProjectShare,
    Proposal,
    utcnow,
)


def _rows(session, model, *where):
    return [{c.name: getattr(r, c.name) for c in model.__table__.columns} for r in session.scalars(select(model).where(*where))]


def export_homeowner(session: Session, h: Homeowner) -> dict:
    pids = [p.id for p in session.scalars(select(Project).where(Project.homeowner_id == h.id))]
    return {"homeowner": {c.name: getattr(h, c.name) for c in Homeowner.__table__.columns},
            "projects": _rows(session, Project, Project.homeowner_id == h.id),
            "captures": _rows(session, Capture, Capture.project_id.in_(pids or [""])),
            "designs": _rows(session, DesignOption, DesignOption.project_id.in_(pids or [""])),
            "shares": _rows(session, ProjectShare, ProjectShare.project_id.in_(pids or [""])),
            "proposals_received": _rows(session, Proposal, Proposal.project_id.in_(pids or [""]))}


def _delete_files(store, keys) -> int:
    n = 0
    for k in {k for k in keys if k}:
        try:
            store.delete(k)
            n += 1
        except Exception:  # noqa: BLE001, S110 - a missing file must not block deletion
            pass
    return n


def scrub_project(session: Session, project: Project, store) -> dict:
    """Delete a project's images and personal details; keep geometry and commercial records."""
    caps = list(session.scalars(select(Capture).where(Capture.project_id == project.id)))
    keys = [c.storage_key for c in caps] + [c.analysis.get("mask_key") for c in caps]
    designs = list(session.scalars(select(DesignOption).where(DesignOption.project_id == project.id)))
    keys += [k for d in designs for k in (d.previews or {}).values()]
    files = _delete_files(store, keys)
    session.execute(delete(Capture).where(Capture.project_id == project.id))
    for d in designs:
        d.previews = {}
    for s in session.scalars(select(ProjectShare).where(ProjectShare.project_id == project.id, ProjectShare.revoked_at.is_(None))):
        s.revoked_at = utcnow()
    session.execute(delete(Communication).where(Communication.project_id == project.id))
    project.address = project.customer_name = project.customer_email = project.customer_phone = None
    project.scope = None
    project.title = "Deleted project"
    project.stage = "deleted"
    return {"files": files, "captures": len(caps)}


def delete_homeowner(session: Session, h: Homeowner, store, actor: str, reason: str) -> dict:
    counts = {"projects": 0, "files": 0, "captures": 0}
    for p in session.scalars(select(Project).where(Project.homeowner_id == h.id)):
        r = scrub_project(session, p, store)
        counts["projects"] += 1
        counts["files"] += r["files"]
        counts["captures"] += r["captures"]
    session.execute(delete(Notification).where(Notification.homeowner_id == h.id))
    revoke_links(session, h.id)
    h.email, h.name, h.phone, h.deleted_at = f"deleted-{h.id}@invalid", None, None, utcnow()
    audit.record(session, h.tenant_id, actor, "homeowner.deleted", "homeowner", h.id, reason=reason, counts=counts)
    return counts


def retention_candidates(session: Session, days: int) -> list[Homeowner]:
    cutoff = utcnow() - timedelta(days=days)
    out = []
    for h in session.scalars(select(Homeowner).where(Homeowner.deleted_at.is_(None), Homeowner.last_active_at < cutoff)):
        pids = [p.id for p in session.scalars(select(Project).where(Project.homeowner_id == h.id))]
        accepted = session.scalar(select(Proposal.id).where(Proposal.project_id.in_(pids or [""]), Proposal.status == "accepted"))
        if not accepted:
            out.append(h)
    return out
