"""Consent, AI-use notices, bias monitoring, candidate rights and retention.

Laws this supports (docs/compliance.md has the details and what remains a legal review):
- NYC Local Law 144 (AEDT): bias audit within a year before use, published summary, notice at least 10 business
  days before use with the job qualifications assessed, and an alternative process or accommodation on request.
- Colorado SB 26-189 (effective 1 Jan 2027): notice before an automated tool materially influences a consequential
  decision; plain-language explanation within 30 days of an adverse outcome; correction of inaccurate data; human
  review where commercially reasonable; records kept 3 years.
- Illinois HB 3773 (Human Rights Act, from 1 Jan 2026): notice of AI use in employment decisions; no discriminatory
  effect; no ZIP codes as a proxy for protected classes.
- California Civil Rights Council ADS regulations (from 1 Oct 2025): anti-discrimination testing is relevant to
  defences; automated-decision records kept 4 years.
- FCRA, when a verification provider is a consumer reporting agency: standalone disclosure and authorization,
  pre-adverse action notice with the report and summary of rights, waiting period, final notice.
The platform makes no claim that using it satisfies any of these on its own.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from recruitops import audit
from recruitops.models import (
    Application,
    AssessmentAssignment,
    Candidate,
    CandidateEmbedding,
    CareerSubscription,
    Consent,
    DemographicResponse,
    Document,
    EvidenceReport,
    Interview,
    Message,
    StageEvent,
    Suppression,
    Verification,
    utcnow,
)

log = logging.getLogger("recruitops.compliance")

CONSENT_TEXTS = {
    "processing": ("2026-12-v1", "I agree that {agency} may store and process my résumé and application details to "
                   "consider me for roles, as described in the privacy notice."),
    "talent_pool": ("2026-12-v1", "Keep my profile so {agency} can tell me about future roles. I can withdraw at any time."),
    "ai_assisted_review": ("2026-12-v1", "I understand software helps recruiters find evidence of the job's requirements "
                           "in my documents. A person reviews everything and makes every decision. I may ask for a "
                           "review without this software instead."),
    "verification": ("2026-12-v1", "I authorize {agency} to verify the certifications, education and employment I listed "
                     "with the issuing bodies or employers."),
    "background_check": ("2026-12-v1", "Standalone FCRA disclosure: a consumer report may be obtained for employment "
                         "purposes. I authorize {agency} to obtain it."),
    "sms_reminders": ("2026-12-v1", "Text me interview reminders from {agency} at the number I entered. Up to one "
                      "message per scheduled interview; message and data rates may apply. Reply STOP to stop or HELP "
                      "for help. Agreeing is not a condition of any application."),
    "submission": ("2026-12-v1", "I approve {agency} presenting my application to {employer} for the role {role}."),
    "proposal_naming": ("2026-12-v1", "I agree to be named in {agency}'s proposal {bid} for the labor category {lcat}."),
}

# Jurisdictions whose rules require an AI-use notice before AI-assisted review, and an explanation after an adverse
# outcome. Kept as data so counsel can adjust without code changes.
NOTICE_JURISDICTIONS = {"NYC", "CO", "IL"}
EXPLANATION_JURISDICTIONS = {"CO"}
NOTICE_VERSION = "2026-12-v1"


def consent_text(purpose: str, **fmt) -> tuple[str, str]:
    base = purpose.split(":", 1)[0]
    version, text = CONSENT_TEXTS[base]
    return version, text.format(**{k: v for k, v in fmt.items()}) if fmt else text


def has_consent(session: Session, candidate_id: str, purpose: str) -> bool:
    latest = session.scalar(select(Consent).where(Consent.candidate_id == candidate_id, Consent.purpose == purpose)
                            .order_by(Consent.captured_at.desc(), Consent.id.desc()).limit(1))
    return bool(latest and latest.granted and latest.revoked_at is None)


def record_consent(session: Session, candidate: Candidate, purpose: str, granted: bool, via: str, by: str | None,
                   **fmt) -> Consent:
    version, _ = consent_text(purpose, **fmt) if purpose.split(":", 1)[0] in CONSENT_TEXTS else ("custom", "")
    c = Consent(tenant_id=candidate.tenant_id, candidate_id=candidate.id, purpose=purpose, granted=granted,
                text_version=version, captured_via=via, captured_by=by)
    session.add(c)
    if not granted:
        for prev in session.scalars(select(Consent).where(Consent.candidate_id == candidate.id, Consent.purpose == purpose,
                                                          Consent.revoked_at.is_(None), Consent.granted.is_(True))):
            prev.revoked_at = utcnow()
    session.flush()
    audit.record(session, candidate.tenant_id, by or f"candidate:{candidate.id}",
                 "consent.granted" if granted else "consent.withdrawn", "candidate", candidate.id, purpose=purpose,
                 version=version, via=via)
    return c


def business_days_after(start: date, n: int) -> date:
    d, added = start, 0
    while added < n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            added += 1
    return d


def notice_required(jurisdictions: list[str]) -> bool:
    return bool(set(jurisdictions) & NOTICE_JURISDICTIONS)


def explanation_required(jurisdictions: list[str]) -> bool:
    return bool(set(jurisdictions) & EXPLANATION_JURISDICTIONS)


def ai_notice_text(agency: str, role: str, criteria: list[dict], jurisdictions: list[str], portal_link: str,
                   wait_days: int) -> str:
    quals = "\n".join(f"  - {c['text']}" for c in criteria)
    lines = [
        f"{agency} uses software to help recruiters review applications for the role {role}.",
        "",
        "What it does: it looks for evidence in your résumé and documents of the job's requirements, and quotes the "
        "passages it finds. It does not score or rank you, and it does not make decisions. A recruiter reviews "
        "everything and decides every step.",
        "",
        "The job qualifications and characteristics it looks for:",
        quals or "  - (the role's published requirements)",
        "",
        "Your options:",
        "  - Ask for your application to be reviewed by a person without this software (alternative process),",
        "    or for a reasonable accommodation. Use the link below or reply to this email.",
        "  - Ask what data we hold about you and our retention policy, and correct anything inaccurate.",
    ]
    if "NYC" in jurisdictions:
        lines += ["", f"(New York City Local Law 144: this notice is given at least {wait_days} business days before "
                  "the tool is used for your application. Our latest bias audit summary is published on our website.)"]
    if "CO" in jurisdictions:
        lines += ["", "(Colorado: if a decision about you is adverse, you may ask for an explanation of the tool's role, "
                  "a correction of inaccurate personal data it used, and a human review.)"]
    lines += ["", f"Manage your application: {portal_link}"]
    return "\n".join(lines)


def adverse_explanation_text(agency: str, role: str, reason_text: str, portal_link: str) -> str:
    return "\n".join([
        f"Thank you for your interest in the {role} role. {agency} will not be moving your application forward.",
        "",
        f"The main reason: {reason_text}.",
        "",
        "How software was involved: a tool searched your documents for evidence of the role's published "
        "requirements and showed the passages it found to a recruiter. The tool did not score or rank you; a "
        "person reviewed your application and made this decision.",
        "",
        "Your rights:",
        "  - Request more information about the tool and the personal data it used.",
        "  - Correct any personal data that was inaccurate.",
        "  - Ask for a person to review and reconsider the decision.",
        "",
        f"Use your candidate page to make any of these requests: {portal_link}",
    ])


# ------------------------------------------------------------------------------------------ bias monitoring
def impact_ratios(session: Session, tenant_id: str, *, from_stage: str = "screening",
                  to_stages: tuple[str, ...] = ("assessment", "interview", "submitted"), since=None,
                  min_share: float = 0.02) -> dict:
    """Selection rates and impact ratios by sex, race/ethnicity and their intersection, in the format NYC's
    LL144 bias-audit rules use: selection rate = selected / considered; impact ratio = category rate / highest
    category rate. Categories under ``min_share`` of the data are reported but excluded from the ratio.
    Only voluntary self-identification is used; nothing is inferred."""
    events = session.execute(select(StageEvent.application_id, StageEvent.from_stage, StageEvent.to_stage)
                             .where(StageEvent.tenant_id == tenant_id,
                                    *([StageEvent.created_at >= since] if since else []))).all()
    considered, selected = set(), set()
    for app_id, frm, to in events:
        if to == from_stage:
            considered.add(app_id)
        if frm == from_stage and to in to_stages:
            selected.add(app_id)
    considered |= selected
    if not considered:
        return {"considered": 0, "categories": {}}
    rows = session.execute(select(Application.id, DemographicResponse.sex, DemographicResponse.race_ethnicity)
                           .join(DemographicResponse, DemographicResponse.candidate_id == Application.candidate_id, isouter=True)
                           .where(Application.id.in_(considered))).all()
    out: dict[str, dict] = {}
    for dimension, key in (("sex", lambda r: r.sex), ("race_ethnicity", lambda r: r.race_ethnicity),
                           ("intersectional", lambda r: f"{r.sex} / {r.race_ethnicity}" if r.sex and r.race_ethnicity else None)):
        counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        unknown = 0
        for r in rows:
            k = key(r)
            if not k or k == "decline" or "decline" in str(k):
                unknown += 1
                continue
            counts[k][0] += 1
            counts[k][1] += 1 if r.id in selected else 0
        total = sum(c[0] for c in counts.values()) or 1
        rates = {k: (s / n if n else 0.0) for k, (n, s) in counts.items()}
        eligible = {k: v for k, v in rates.items() if counts[k][0] / total >= min_share}
        best = max(eligible.values(), default=0.0)
        out[dimension] = {
            "unknown_or_declined": unknown,
            "groups": {k: {"considered": n, "selected": s, "selection_rate": round(rates[k], 4),
                           "impact_ratio": (round(rates[k] / best, 4) if best and k in eligible else None),
                           "excluded_small_sample": k not in eligible}
                       for k, (n, s) in sorted(counts.items())},
        }
    return {"considered": len(considered), "selected": len(selected), "from_stage": from_stage,
            "to_stages": list(to_stages), "categories": out}


def low_impact_ratios(report: dict, threshold: float) -> list[str]:
    flags = []
    for dim, data in report.get("categories", {}).items():
        for group, g in data["groups"].items():
            if g["impact_ratio"] is not None and g["impact_ratio"] < threshold and g["considered"] >= 5:
                flags.append(f"{dim}: {group} impact ratio {g['impact_ratio']:.2f}")
    return flags


# ------------------------------------------------------------------------------------------ candidate rights
def export_candidate(session: Session, candidate: Candidate) -> dict:
    """Everything held about a candidate, for an access request."""
    cid = candidate.id

    def rows(model, *where):
        return [{c.name: getattr(r, c.name) for c in model.__table__.columns}
                for r in session.scalars(select(model).where(*where))]

    apps = rows(Application, Application.candidate_id == cid)
    app_ids = [a["id"] for a in apps]
    return {
        "candidate": {c.name: getattr(candidate, c.name) for c in Candidate.__table__.columns},
        "consents": rows(Consent, Consent.candidate_id == cid),
        "applications": apps,
        "evidence_reports": rows(EvidenceReport, EvidenceReport.application_id.in_(app_ids)) if app_ids else [],
        "assessments": rows(AssessmentAssignment, AssessmentAssignment.application_id.in_(app_ids)) if app_ids else [],
        "interviews": rows(Interview, Interview.application_id.in_(app_ids)) if app_ids else [],
        "verifications": rows(Verification, Verification.candidate_id == cid),
        "messages": rows(Message, Message.candidate_id == cid),
        "documents": [{k: d[k] for k in ("id", "kind", "filename", "created_at")} for d in rows(Document, Document.candidate_id == cid)],
        "demographics_on_file": session.scalar(select(DemographicResponse.id).where(DemographicResponse.candidate_id == cid)) is not None,
        "preferences": candidate.preferences or {},
        "careerai": rows(CareerSubscription, CareerSubscription.candidate_id == cid),
    }


def anonymize_candidate(session: Session, candidate: Candidate, store, actor: str, reason: str) -> None:
    """Deletion: remove identity, documents, message bodies, evidence quotes and demographics. Keeps the
    anonymous pipeline history (stage events, notice records) needed for legally required record-keeping."""
    cid = candidate.id
    for d in session.scalars(select(Document).where(Document.candidate_id == cid)):
        for key in (d.storage_key, d.text_key):
            if key:
                try:
                    store.delete(key)
                except Exception:  # noqa: BLE001 - a missing file must not block deletion
                    log.warning("could not delete stored file for candidate %s; continuing", cid)
        session.delete(d)
    for m in session.scalars(select(Message).where(Message.candidate_id == cid)):
        m.body, m.subject, m.to_address = "[deleted]", "[deleted]", "[deleted]"
    app_ids = list(session.scalars(select(Application.id).where(Application.candidate_id == cid)))
    if app_ids:
        for r in session.scalars(select(EvidenceReport).where(EvidenceReport.application_id.in_(app_ids))):
            r.items = [{**i, "quotes": []} for i in r.items]
            r.interview_topics, r.reviewer_notes = [], None
        for a in session.scalars(select(AssessmentAssignment).where(AssessmentAssignment.application_id.in_(app_ids))):
            a.submission_text, a.ai_summary = None, []
        for i in session.scalars(select(Interview).where(Interview.application_id.in_(app_ids))):
            i.notes, i.summary = [], None
        for a in session.scalars(select(Application).where(Application.id.in_(app_ids))):
            a.rejection_note, a.accommodation_request = None, None
    for v in session.scalars(select(Verification).where(Verification.candidate_id == cid)):
        v.claim, v.result, v.discrepancies = {}, {}, []
    demo = session.scalar(select(DemographicResponse).where(DemographicResponse.candidate_id == cid))
    if demo:
        session.delete(demo)
    for sub in session.scalars(select(CareerSubscription).where(CareerSubscription.candidate_id == cid)):
        sub.feedback = []
    session.execute(CandidateEmbedding.__table__.delete().where(CandidateEmbedding.candidate_id == cid))
    candidate.preferences = {}
    if not session.scalar(select(Suppression).where(Suppression.tenant_id == candidate.tenant_id,
                                                    Suppression.email == candidate.email)):
        # Keep a one-way marker so a deleted person is not re-imported and contacted again.
        import hashlib

        session.add(Suppression(tenant_id=candidate.tenant_id, email=f"sha256:{hashlib.sha256(candidate.email.encode()).hexdigest()}",
                                reason="deleted_on_request"))
    candidate.first_name, candidate.last_name = "Deleted", "Candidate"
    candidate.email = f"deleted+{cid}@invalid"
    candidate.phone = candidate.city = candidate.region = candidate.headline = None
    candidate.skills_text = ""
    candidate.work_authorization_stated = candidate.clearance_stated = None
    candidate.do_not_contact = True
    candidate.anonymized_at = utcnow()
    audit.record(session, candidate.tenant_id, actor, "candidate.anonymized", "candidate", cid, reason=reason)
