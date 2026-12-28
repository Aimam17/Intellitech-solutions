"""Materials, cost estimation, proposal, contractor matching, orchestrator and monitoring agents (sections 02-07)."""

from __future__ import annotations

import hashlib
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from floorflow import queue as q
from floorflow.agents.base import AgentContext, NotAuthorized, handles
from floorflow.agents.space import _ready, _stage
from floorflow.models import (
    Approval,
    ApprovalStatus,
    Capture,
    Communication,
    DesignOption,
    Estimate,
    Homeowner,
    Job,
    JobStatus,
    Lead,
    MeasurementVerification,
    Product,
    Project,
    Proposal,
    RateCard,
    RoomModel,
    utcnow,
)
from floorflow.services import catalog, estimating, privacy, proposals, takeoff, vision


# ---------------------------------------------------------------------------------------------- materials
@handles("catalog.import", "materials")
def catalog_import(ctx: AgentContext) -> dict:
    data = _ready(ctx, ctx.payload["document_key"])
    threshold = float((ctx.tenant.settings or {}).get("price_change_approval", 0.10))
    rep = catalog.import_csv(ctx.session, ctx.tenant_id, data, f"agent:{ctx.agent}", approval_threshold=threshold)
    if rep.held:
        ctx.request_approval("price.change", f"{len(rep.held)} catalog price change(s) above {threshold:.0%}",
                             payload={"changes": rep.held},
                             on_approve={"type": "catalog.apply_prices", "agent": "materials", "payload": {"changes": rep.held}},
                             key=f"prices:{ctx.job.id}")
    ctx.audit("catalog.imported", "catalog", None, created=rep.created, updated=rep.updated, held=len(rep.held), errors=len(rep.errors))
    return {"created": rep.created, "updated": rep.updated, "applied": len(rep.price_changes), "held": len(rep.held),
            "errors": rep.errors[:50]}


@handles("catalog.apply_prices", "materials")
def apply_prices(ctx: AgentContext) -> dict:
    ctx.require_authorization("price.change")
    appr = ctx.session.get(Approval, ctx.payload["approval_id"])
    allowed = {c["product_id"] for c in appr.payload.get("changes", [])}
    n = 0
    for change in ctx.payload.get("changes", []):
        if change["product_id"] in allowed and ctx.owned(Product, change["product_id"]):
            catalog.apply_revision(ctx.session, ctx.tenant_id, change, f"approved:{appr.decided_by}")
            n += 1
    return {"applied": n}


@handles("catalog.check", "materials")
def catalog_check(ctx: AgentContext) -> dict:
    ctx.decide("catalog.check")
    issues = catalog.check(ctx.session, ctx.tenant_id)
    if issues:
        ctx.notify("catalog_issues", "company", f"{len(issues)} catalog item(s) need attention",
                   key=f"catalog:{utcnow():%G-W%V}", detail={"issues": issues[:30]})
    return {"issues": len(issues)}


# ---------------------------------------------------------------------------------------------- cost estimation
def _verification_ok(ctx: AgentContext, model: RoomModel) -> tuple[bool, MeasurementVerification | None]:
    v = ctx.session.scalar(select(MeasurementVerification).where(MeasurementVerification.project_id == model.project_id,
                                                                 MeasurementVerification.tenant_id == ctx.tenant_id,
                                                                 MeasurementVerification.room_model_id == model.id)
                           .order_by(MeasurementVerification.created_at.desc()))
    return (v is not None and v.deviation is not None and abs(v.deviation) <= ctx.settings.measurement_tolerance), v


@handles("estimate.compute", "cost_estimation")
def compute(ctx: AgentContext) -> dict:
    model = ctx.in_project(RoomModel, ctx.payload["room_model_id"])
    option = ctx.in_project(DesignOption, ctx.payload["design_option_id"])
    if model is None or option is None or model.project_id != option.project_id:
        raise q.PermanentError("room model and design must belong to the same project")
    ctx.decide("estimate.compute")
    card = ctx.owned(RateCard, ctx.payload.get("rate_card_id"))
    catalogs = {ctx.tenant_id, option.tenant_id}
    try:
        inp = takeoff.build_inputs(ctx.session, model, option, ctx.payload.get("options") or {}, catalogs)
        rates = takeoff.rates_for(card)
        res = estimating.compute(inp["products"], inp["scope"], rates, ctx.settings.pattern_waste)
    except (takeoff.TakeoffError, estimating.EstimateError, ValueError) as e:
        raise q.PermanentError(str(e)) from e
    if card is None and ctx.tenant.kind != "consumer":
        res.flags.append("Priced with the example rates: set up your rate card before sending a proposal")
    ok, _ = _verification_ok(ctx, model)
    status = estimating.status_for(model.scale_status if not ok else "verified", False, ok, False)
    e = Estimate(tenant_id=ctx.tenant_id, project_id=model.project_id, room_model_id=model.id, design_option_id=option.id,
                 rate_card_id=card.id if card else None, status=status,
                 inputs={"rates": rates, "revisions": inp["revisions"], "options": ctx.payload.get("options") or {},
                         "pattern_waste": ctx.settings.pattern_waste, "rate_card_version": card.version if card else None},
                 line_items=[ln.as_dict() for ln in res.lines], quantities=res.quantities, totals=res.totals,
                 assumptions=list(estimating.DEFAULT_ASSUMPTIONS), exclusions=list(estimating.DEFAULT_EXCLUSIONS),
                 flags=list(dict.fromkeys(inp["flags"] + res.flags)), total=res.total,
                 direct_cost=Decimal(res.totals["direct_subtotal"]), created_by=ctx.payload.get("created_by", f"agent:{ctx.agent}"))
    ctx.session.add(e)
    ctx.session.flush()
    project = ctx.project(model.project_id)
    if project.tenant_id == ctx.tenant_id:
        _stage(project, "estimating")
    ctx.audit("estimate.computed", "estimate", e.id, status=status, total=str(e.total))
    return {"estimate_id": e.id, "status": status, "total": str(e.total), "flags": len(e.flags)}


# ---------------------------------------------------------------------------------------------- proposals
def _number(ctx: AgentContext) -> str:
    n = (ctx.session.scalar(select(func.count(Proposal.id)).where(Proposal.tenant_id == ctx.tenant_id)) or 0) + 1
    return f"P-{utcnow():%Y}-{n:04d}"


@handles("proposal.draft", "proposal")
def draft(ctx: AgentContext) -> dict:
    est = ctx.owned(Estimate, ctx.payload["estimate_id"])
    if est is None:
        raise q.PermanentError("estimate not found")
    ctx.decide("proposal.draft")
    kind = ctx.payload.get("kind", "preliminary")
    if kind == "final" and not (est.status == "final" and est.signed_off_at):
        raise NotAuthorized("quote.final_unverified", "a final proposal needs a verified, reviewed and signed-off estimate")
    project = ctx.project(est.project_id)
    model = ctx.session.get(RoomModel, est.room_model_id)
    option = ctx.session.get(DesignOption, est.design_option_id)
    products = []
    for qline in est.quantities:
        p = ctx.session.get(Product, qline["product_id"])
        from floorflow.models import ProductRevision

        rev = ctx.session.get(ProductRevision, qline["revision_id"])
        products.append({"sku": p.sku, "manufacturer": p.manufacturer, "name": p.name, "color": p.color,
                         "length_in": p.length_in, "width_in": p.width_in, "price_date": f"{rev.created_at:%Y-%m-%d}"})
    facts = {"rooms": [r.get("name") for r in model.rooms if r.get("include", True)],
             "product": ", ".join(f"{p['manufacturer']} {p['name']}" for p in products), "kind": kind}
    try:
        note = ctx.llm.proposal_note(facts)
    except q.Reschedule:
        from floorflow.integrations.llm import default_note

        note = default_note(facts)
    images = []
    for cap_id, key in list((option.previews or {}).items())[:2]:
        cap = ctx.session.get(Capture, cap_id)
        if cap is None:
            continue
        before, after = vision.decode(ctx.store.get(cap.storage_key)), vision.decode(ctx.store.get(key))
        images.append(vision.jpeg(vision.before_after(before, after), 85))
    company = ctx.tenant
    terms = {"milestones": ctx.payload.get("milestones") or proposals.DEFAULT_MILESTONES,
             "warranty": ctx.payload.get("warranty") or (company.settings or {}).get("warranty"),
             "schedule": ctx.payload.get("schedule")}
    proposals.milestone_amounts(est.total, terms["milestones"])  # validates the shares
    prev = ctx.session.scalar(select(Proposal).where(Proposal.tenant_id == ctx.tenant_id, Proposal.project_id == project.id,
                                                     Proposal.status.in_(["draft", "pending_approval", "sent", "viewed"]))
                              .order_by(Proposal.created_at.desc()))
    from floorflow.auth import has_scope

    customer = {"name": project.customer_name if project.tenant_id == ctx.tenant_id else
                (ctx.session.get(Homeowner, project.homeowner_id).name
                 if project.homeowner_id and has_scope(ctx.session, ctx.tenant_id, project, "contact") else None)}
    prop = Proposal(tenant_id=ctx.tenant_id, project_id=project.id, estimate_id=est.id, number=_number(ctx), kind=kind,
                    status="draft", cover_note=note, terms=terms,
                    valid_until=(utcnow() + timedelta(days=ctx.settings.proposal_valid_days)).date(),
                    previous_id=prev.id if prev else None, created_by=ctx.payload.get("created_by", f"agent:{ctx.agent}"))
    ctx.session.add(prop)
    ctx.session.flush()
    pdf = proposals.render_pdf(company={"display_name": (company.branding or {}).get("display_name", company.name),
                                        **(company.branding or {})},
                               proposal={"number": prop.number, "kind": kind, "cover_note": note, "valid_until": prop.valid_until,
                                         "terms": terms},
                               customer=customer, project={"title": project.title},
                               estimate={"line_items": est.line_items, "totals": est.totals, "quantities": est.quantities,
                                         "assumptions": est.assumptions, "exclusions": est.exclusions},
                               rooms=[r for r in model.rooms if r.get("include", True)], products=products, images=images)
    prop.pdf_key = f"{ctx.tenant_id}/proposals/{prop.id}.pdf"
    prop.pdf_sha256 = hashlib.sha256(pdf).hexdigest()
    ctx.store.put(prop.pdf_key, pdf)
    if prev is not None and prev.status in ("draft", "pending_approval"):
        prev.status = "superseded"
    if project.tenant_id == ctx.tenant_id:
        _stage(project, "proposal")
    ctx.audit("proposal.drafted", "proposal", prop.id, kind=kind)
    return {"proposal_id": prop.id, "number": prop.number}


@handles("proposal.send", "proposal")
def send(ctx: AgentContext) -> dict:
    ctx.require_authorization("proposal.send")
    appr = ctx.session.get(Approval, ctx.payload["approval_id"])
    prop = ctx.owned(Proposal, ctx.payload["proposal_id"])
    if prop is None or appr.payload.get("proposal_id") != prop.id:
        raise NotAuthorized("proposal.send", "the approval is for another proposal")
    if prop.status not in ("draft", "pending_approval"):
        return {"already": prop.status}
    est = ctx.session.get(Estimate, prop.estimate_id)
    if prop.kind == "final" and not (est.status == "final" and est.signed_off_at):
        raise NotAuthorized("quote.final_unverified", "the estimate is no longer final")
    project = ctx.project(prop.project_id)
    prop.status, prop.sent_at = "sent", utcnow()
    for old in ctx.session.scalars(select(Proposal).where(Proposal.tenant_id == ctx.tenant_id, Proposal.project_id == project.id,
                                                          Proposal.id != prop.id, Proposal.status.in_(["sent", "viewed"]))):
        old.status = "superseded"
    company = ctx.tenant
    name = (company.branding or {}).get("display_name", company.name)
    subject = f"{'Proposal' if prop.kind == 'final' else 'Preliminary estimate'} {prop.number} from {name}"
    if project.homeowner_id:
        h = ctx.session.get(Homeowner, project.homeowner_id)
        to = h.email if h and not h.deleted_at else None
        link = f"{ctx.settings.public_base_url.rstrip('/')}/home"
        body = f"{name} sent you a {'proposal' if prop.kind == 'final' else 'preliminary estimate'} for {project.title}. " \
               f"Open your project to review it: {link}"
    else:
        from floorflow.auth import issue_proposal_link

        to = project.customer_email
        link = issue_proposal_link(ctx.session, prop)
        body = f"{name} sent you a {'proposal' if prop.kind == 'final' else 'preliminary estimate'} for {project.title}.\n\n" \
               f"Review it here: {link}\n\nThis link is for you only."
    if to:
        ctx.mail.send(to, subject, body, key=f"proposal:{prop.id}")
        ctx.session.add(Communication(tenant_id=ctx.tenant_id, project_id=project.id, direction="out", channel="email",
                                      subject=subject, body=body.split("http")[0].strip(), to_address=None, status="sent",
                                      created_by=f"approved:{appr.decided_by}"))
    lead = ctx.session.scalar(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.project_id == project.id))
    if lead is not None and lead.status in ("new", "contacted", "site_visit"):
        lead.status = "proposal"
    ctx.audit("proposal.sent", "proposal", prop.id, kind=prop.kind, emailed=bool(to))
    return {"sent": prop.id, "emailed": bool(to)}


@handles("proposal.expire", "proposal")
def expire(ctx: AgentContext) -> dict:
    today = utcnow().date()
    n = 0
    for p in ctx.session.scalars(select(Proposal).where(Proposal.tenant_id == ctx.tenant_id, Proposal.status.in_(["sent", "viewed"]),
                                                        Proposal.valid_until < today)):
        p.status = "expired"
        n += 1
    return {"expired": n}


# ---------------------------------------------------------------------------------------------- contractor matching
@handles("lead.notify", "contractor_matching")
def lead_notify(ctx: AgentContext) -> dict:
    lead = ctx.owned(Lead, ctx.payload["lead_id"])
    if lead is None:
        raise q.PermanentError("lead not found")
    project = ctx.session.get(Project, lead.project_id)
    ctx.notify("new_lead", "company", f"New request: {project.title}", key=f"lead:{lead.id}", project_id=project.id,
               detail={"lead_id": lead.id, "zip3": (project.zip or "")[:3], "fee": str(lead.fee) if lead.fee else None})
    if lead.fee:
        ctx.billing.usage_item(ctx.tenant.stripe_customer_id or "", lead.fee, f"Qualified lead {lead.id}", {"lead_id": lead.id},
                               f"lead-fee:{lead.id}")
    return {"notified": lead.id}


@handles("lead.followups", "contractor_matching")
def followups(ctx: AgentContext) -> dict:
    cutoff = utcnow() - timedelta(hours=ctx.settings.lead_response_hours)
    n = 0
    for lead in ctx.session.scalars(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.status == "new",
                                                       Lead.responded_at.is_(None), Lead.created_at < cutoff)):
        if ctx.notify("lead_waiting", "company", "A homeowner request is waiting for your reply", key=f"lead-waiting:{lead.id}",
                      project_id=lead.project_id, detail={"lead_id": lead.id}):
            n += 1
    for p in ctx.session.scalars(select(Proposal).where(Proposal.tenant_id == ctx.tenant_id, Proposal.status.in_(["sent", "viewed"]),
                                                        Proposal.valid_until <= (utcnow() + timedelta(days=3)).date())):
        if ctx.notify("proposal_expiring", "company", f"Proposal {p.number} expires {p.valid_until}", key=f"expiring:{p.id}",
                      project_id=p.project_id):
            n += 1
    return {"reminders": n}


@handles("message.draft", "contractor_matching")
def message_draft(ctx: AgentContext) -> dict:
    project = ctx.project()
    if project is None:
        raise q.PermanentError("project not found")
    purpose = ctx.payload.get("purpose", "follow_up")
    from floorflow.redact import redact_text

    names = [n for n in (project.customer_name,) if n]
    if project.homeowner_id:
        h = ctx.session.get(Homeowner, project.homeowner_id)
        names += [h.name] if h and h.name else []
    customer_text = redact_text(ctx.payload.get("customer_text", ""), names=names)  # no contact details reach the model
    try:
        msg = ctx.llm.customer_message(purpose, {"project": redact_text(project.title, names=names)}, customer_text)
    except q.Reschedule:
        from floorflow.integrations.llm import default_message

        msg = {"subject": "Your flooring project", "body": default_message(purpose, {})}
    c = Communication(tenant_id=ctx.tenant_id, project_id=project.id, direction="out", channel="email", subject=msg["subject"],
                      body=msg["body"], status="draft", created_by=f"agent:{ctx.agent}")
    ctx.session.add(c)
    ctx.session.flush()
    ctx.request_approval("message.customer", f"Send to customer: {msg['subject']}", payload={"communication_id": c.id},
                         on_approve={"type": "message.send", "agent": "contractor_matching", "payload": {"communication_id": c.id}},
                         required_role="estimator", key=f"msg:{c.id}", project_id=project.id)
    return {"communication_id": c.id}


@handles("message.send", "contractor_matching")
def message_send(ctx: AgentContext) -> dict:
    ctx.require_authorization("message.customer")
    appr = ctx.session.get(Approval, ctx.payload["approval_id"])
    c = ctx.owned(Communication, ctx.payload["communication_id"])
    if c is None or appr.payload.get("communication_id") != c.id:
        raise NotAuthorized("message.customer", "the approval is for another message")
    if c.status == "sent":
        return {"already": "sent"}
    project = ctx.project(c.project_id)
    from floorflow.auth import has_scope

    to = project.customer_email if project.tenant_id == ctx.tenant_id else None
    if to is None and project.homeowner_id and has_scope(ctx.session, ctx.tenant_id, project, "contact"):
        to = ctx.session.get(Homeowner, project.homeowner_id).email
    if not to:
        c.status = "failed"
        return {"error": "no contact permission or address"}
    ctx.mail.send(to, c.subject or "Your flooring project", c.body, key=f"comm:{c.id}")
    c.status = "sent"
    lead = ctx.session.scalar(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.project_id == project.id))
    if lead is not None and lead.status == "new":
        lead.status, lead.responded_at = "contacted", utcnow()
    return {"sent": c.id}


# ---------------------------------------------------------------------------------------------- orchestrator
@handles("project.intake", "orchestrator")
def intake(ctx: AgentContext) -> dict:
    project = ctx.project()
    if project is None:
        raise q.PermanentError("project not found")
    n = 0
    for c in ctx.session.scalars(select(Capture).where(Capture.project_id == project.id, Capture.status == "received")):
        ctx.enqueue("capture.analyze", "space_analysis", {"capture_id": c.id}, key=f"analyze:{c.id}", project_id=project.id)
        n += 1
    _stage(project, "measuring" if n else project.stage)
    return {"routed": n}


# ---------------------------------------------------------------------------------------------- monitoring
@handles("monitoring.daily", "monitoring")
def daily(ctx: AgentContext) -> dict:
    ctx.decide("monitoring.daily")
    now = utcnow()
    dead = ctx.session.scalar(select(func.count(Job.id)).where(Job.tenant_id == ctx.tenant_id, Job.status == JobStatus.dead,
                                                               Job.updated_at >= now - timedelta(days=1))) or 0
    stale = list(ctx.session.scalars(select(Approval).where(Approval.tenant_id == ctx.tenant_id, Approval.status == ApprovalStatus.pending,
                                                            Approval.created_at < now - timedelta(hours=ctx.settings.approval_escalation_hours))))
    for a in stale:
        ctx.notify("approval_waiting", "company", f"Waiting since {a.created_at:%b %d}: {a.summary[:120]}", key=f"stale:{a.id}",
                   project_id=a.project_id)
    spend = ctx.month_spend()
    budget = ctx.settings.llm_monthly_budget_usd
    if budget and float(spend) >= 0.8 * budget:
        ctx.notify("budget", "admin", f"AI spend at {float(spend) / budget:.0%} of the monthly budget",
                   key=f"budget:{now:%Y-%m}:{int(float(spend) / budget * 10)}")
    return {"dead_jobs_24h": dead, "stale_approvals": len(stale), "ai_spend": str(spend)}


@handles("privacy.retention_sweep", "monitoring")
def retention(ctx: AgentContext) -> dict:
    ctx.decide("privacy.retention")
    if ctx.tenant.kind != "consumer":
        return {"skipped": "only the consumer tenant holds homeowner accounts"}
    n = 0
    for h in privacy.retention_candidates(ctx.session, ctx.settings.homeowner_retention_days):
        privacy.delete_homeowner(ctx.session, h, ctx.store, f"agent:{ctx.agent}", "inactive beyond retention period")
        n += 1
    return {"deleted": n}


@handles("privacy.widget_sweep", "monitoring")
def widget_sweep(ctx: AgentContext) -> dict:
    """Anonymous visualizer sessions on a retailer's site are deleted after a day unless the visitor asked for a quote."""
    cutoff = utcnow() - timedelta(days=1)
    n = 0
    for p in ctx.session.scalars(select(Project).where(Project.tenant_id == ctx.tenant_id, Project.source == "widget",
                                                       Project.stage == "inquiry", Project.homeowner_id.is_(None),
                                                       Project.created_at < cutoff)):
        privacy.scrub_project(ctx.session, p, ctx.store)
        n += 1
    return {"scrubbed": n}

