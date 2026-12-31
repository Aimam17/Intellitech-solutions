"""ATS sync agent (Scale): reconcile submissions with the employer's applicant tracking system.

It reads where the employer's system has each submitted candidate. It never changes a candidate's stage itself: a
difference (the employer rejected, hired or closed someone our pipeline still shows as active) becomes a task for
a person. An outage retries later and loses nothing.
"""

from __future__ import annotations

from sqlalchemy import select

from recruitops import providers
from recruitops import queue as q
from recruitops.agents.base import AgentContext, handles
from recruitops.integrations.ats import ATSError
from recruitops.models import Application, Employer, Submission, Task


@handles("ats.reconcile", "ats")
def reconcile(ctx: AgentContext) -> dict:
    rows = ctx.session.scalars(select(Submission).where(Submission.tenant_id == ctx.tenant_id, Submission.sent_at.is_not(None),
                                                        Submission.channel.notin_(["portal"])))
    checked, conflicts = 0, 0
    for sub in rows:
        emp = ctx.session.get(Employer, sub.employer_id)
        app = ctx.session.get(Application, sub.application_id)
        if emp is None or app is None or not sub.external_ids:
            continue
        try:
            theirs = providers.ats_for(emp, ctx.settings).status(sub.external_ids)
        except ATSError as e:
            raise q.Reschedule(900, f"{emp.ats or 'ATS'} unavailable: {e}") from e
        if theirs is None:
            continue
        checked += 1
        sub.external_ids = {**sub.external_ids, "ats_state": theirs.get("state"), "ats_stage": theirs.get("stage")}
        ours = {"placed": "hired", "rejected": "rejected", "withdrawn": "withdrawn"}.get(app.stage, "active")
        state = theirs.get("state")
        differs = (ours == "active") if state == "closed" else (state != ours)
        if differs:
            title = f"ATS shows {theirs.get('state')} ({theirs.get('stage') or 'no stage'}); our pipeline shows {app.stage}"
            if ctx.session.scalar(select(Task.id).where(Task.tenant_id == ctx.tenant_id, Task.kind == "ats_conflict",
                                                        Task.application_id == app.id, Task.title == title)) is None:
                ctx.session.add(Task(tenant_id=ctx.tenant_id, kind="ats_conflict", title=title, application_id=app.id,
                                     candidate_id=app.candidate_id, detail={"submission_id": sub.id, "channel": sub.channel}))
                conflicts += 1
    ctx.audit("ats.reconciled", None, None, checked=checked, conflicts=conflicts)
    return {"checked": checked, "conflicts": conflicts}
