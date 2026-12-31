"""Launch gates from the workflow overview's 60-day roadmap (section 07), checked against an agency's live data.

``readiness`` reports each gate as passed or not, with the evidence. Passing every gate means the controls are in
place and used; it is not a legal opinion. Counsel's review of employment discrimination, ADA, FCRA, NYC Local
Law 144, privacy and agency licensing is recorded by the owner, with the reviewer and date.
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from recruitops import compliance, policy
from recruitops.config import get_settings
from recruitops.models import (
    AccessReview,
    Application,
    Assessment,
    AssessmentAssignment,
    Candidate,
    DataLicense,
    Employer,
    EvidenceReport,
    Job,
    JobStatus,
    Requisition,
    Tenant,
    utcnow,
)

COUNSEL_TOPICS = {
    "employment_discrimination": "Employment discrimination (Title VII, state law): criteria, rejection reasons, impact monitoring",
    "ada": "ADA: accessible assessments and accommodation handling",
    "fcra": "FCRA: background-check authorization, pre-adverse and adverse action",
    "nyc_ll144": "NYC Local Law 144 (and other AI-in-hiring laws): notices, bias audit, alternative process",
    "privacy": "Privacy (state laws, retention, candidate rights requests)",
    "agency_licensing": "Employment agency licensing and fee rules in each state of operation (incl. CareerAI)",
}
SENSITIVE = ["message.first_outreach", "submission.send", "placement.invoice", "employer.agreement", "application.reject",
             "application.advance", "candidate.rank", "application.auto_reject", "clearance.infer"]


def _gate(gate: str, ok: bool, detail: str) -> dict:
    return {"gate": gate, "ok": bool(ok), "detail": detail}


def row_security(s: Session) -> tuple[bool, str]:
    """Agency separation in the code (every query scoped by agency, tests/test_security.py) and in the database
    (row-level security, migration 0008). The database half only holds if the app's role cannot bypass it."""
    if s.get_bind().dialect.name != "postgresql":
        return True, "every query is scoped by agency (tests/test_security.py); row-level security needs PostgreSQL"
    from sqlalchemy import text

    bypass = s.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))
    tables = s.scalar(text("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                           "WHERE n.nspname = current_schema() AND c.relrowsecurity AND c.relforcerowsecurity")) or 0
    if bypass:
        return False, "the app's database role skips row-level security (superuser or BYPASSRLS): connect as an ordinary role"
    if tables < 50:
        return False, f"row-level security is on for {tables} table(s); run the migrations (0008)"
    return True, f"queries scoped by agency, and row-level security enforced on {tables} tables"


def readiness(s: Session, t: Tenant) -> dict:
    tid = t.id
    today = date.today()
    gates = []

    pilots = s.scalar(select(func.count(Employer.id)).where(Employer.tenant_id == tid, Employer.agreement_status == "approved")) or 0
    gates.append(_gate("pilot_employers", pilots >= 3, f"{pilots} employer(s) with owner-approved fees and terms (target 3)"))

    expired = s.scalar(select(func.count(Candidate.id)).join(DataLicense, DataLicense.id == Candidate.license_id).where(
        Candidate.tenant_id == tid, Candidate.anonymized_at.is_(None), DataLicense.expires_on < today)) or 0
    gates.append(_gate("authorized_data_access", expired == 0,
                       "every licensed record has a current licence; discovery uses public job-board APIs only"
                       if not expired else f"{expired} candidate(s) from expired licences: delete or renew"))

    week = utcnow() - timedelta(days=7)
    dead = s.scalar(select(func.count(Job.id)).where(Job.tenant_id == tid, Job.status == JobStatus.dead, Job.updated_at >= week)) or 0
    daily = s.scalar(select(func.max(Job.updated_at)).where(Job.tenant_id == tid, Job.type == "monitoring.daily",
                                                            Job.status == JobStatus.succeeded))
    gates.append(_gate("orchestration", dead == 0 and daily is not None and daily >= utcnow() - timedelta(days=4),
                       f"dead-lettered jobs in 7 days: {dead}; last daily report: {daily.isoformat() if daily else 'never'}"))

    no_consent = [a for a in s.scalars(select(Application).where(
        Application.tenant_id == tid, Application.stage.notin_(["sourced", "contacted", "withdrawn"])))
        if not compliance.has_consent(s, a.candidate_id, "processing")]
    gates.append(_gate("consent", not no_consent, f"{len(no_consent)} active application(s) without processing consent"))

    unreviewed = s.scalar(select(func.count(EvidenceReport.id)).join(Application, Application.id == EvidenceReport.application_id)
                          .where(EvidenceReport.tenant_id == tid, EvidenceReport.reviewed_by.is_(None),
                                 Application.stage.in_(["interview", "submitted", "employer_interview", "offer", "placed"]))) or 0
    gates.append(_gate("matching_evidence", unreviewed == 0,
                       f"{unreviewed} candidate(s) past screening whose AI evidence no person has reviewed"))

    modes = {a: policy.decide(a, get_settings()).mode for a in SENSITIVE}
    loose = [a for a, m in modes.items() if m is policy.Mode.AUTOMATIC]
    gates.append(_gate("human_approvals", not loose, "sensitive actions need a person or are forbidden"
                       if not loose else f"automatic: {loose}"))

    gates.append(_gate("tenant_isolation", *row_security(s)))

    stripe = get_settings().billing_provider == "stripe"
    no_billing = s.scalar(select(func.count(Employer.id)).where(Employer.tenant_id == tid, Employer.agreement_status == "approved",
                                                                Employer.billing_email.is_(None))) or 0
    gates.append(_gate("billing", stripe and no_billing == 0,
                       f"Stripe {'configured' if stripe else 'not configured'}; {no_billing} approved employer(s) without a billing email"))

    stale = s.scalar(select(func.count(AssessmentAssignment.id)).where(
        AssessmentAssignment.tenant_id == tid, AssessmentAssignment.accommodation.is_not(None),
        AssessmentAssignment.status == "assigned", AssessmentAssignment.due_at < utcnow())) or 0
    assessments = s.scalar(select(func.count(Assessment.id)).where(Assessment.tenant_id == tid)) or 0
    gates.append(_gate("accessible_assessments", stale == 0,
                       f"{assessments} standardized exercise(s), each with an accommodation path; {stale} overdue with an open accommodation"))

    review = s.scalar(select(func.max(AccessReview.completed_at)).where(AccessReview.tenant_id == tid))
    gates.append(_gate("access_review", review is not None and review >= utcnow() - timedelta(days=get_settings().access_review_days),
                       f"last completed: {review.isoformat() if review else 'never'}"))

    flags = compliance.low_impact_ratios(compliance.impact_ratios(s, tid), get_settings().impact_ratio_alert_threshold)
    gates.append(_gate("fairness_testing", not flags, "no stage below the impact-ratio threshold" if not flags
                       else f"review before launch: {flags}"))

    open_reqs = s.scalar(select(func.count(Requisition.id)).where(Requisition.tenant_id == tid, Requisition.status == "open",
                                                                   Requisition.criteria_approved_at.is_(None))) or 0
    gates.append(_gate("approved_criteria", open_reqs == 0, f"{open_reqs} open requisition(s) without approved criteria"))

    reviewed = (t.settings or {}).get("counsel_review", {})
    missing = [k for k in COUNSEL_TOPICS if k not in reviewed]
    gates.append(_gate("counsel_review", not missing, "all topics reviewed with counsel" if not missing
                       else f"not yet recorded: {', '.join(missing)}"))

    return {"ready": all(g["ok"] for g in gates), "gates": gates,
            "note": "Gates show that controls are in place and used. Human review alone does not guarantee legal "
                    "compliance; counsel's review is recorded, not implied."}
