"""Management API: a separate application for the platform operator (section 03 "management API for agent
controls", the proposal's pause switch for agents). It runs as its own service behind its own load-balancer rule
and needs two things on every request: a platform administrator's sign-in and the ``X-Management-Token`` header
(from Secrets Manager). Business staff have no access to it.

* agent status, pause/resume and per-agent monthly AI caps (with a reason, audited)
* dead-letter jobs: inspect and replay
* incidents: record, update, notify affected companies and customers (incident response runbook in security/)
* live command center over a WebSocket
"""

from __future__ import annotations

import asyncio
import hmac
from contextlib import asynccontextmanager
from decimal import Decimal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mktflow import audit, checks, web, workforce
from mktflow import queue as q
from mktflow.api import APPS
from mktflow.auth import Principal, current_principal, principal_from_request
from mktflow.config import get_settings
from mktflow.db import get_session, init_db, session_scope
from mktflow.models import AgentControl, Approval, ApprovalStatus, AuditEvent, Incident, Job, JobStatus, LlmUsage, Tenant, utcnow


def _token_ok(value: str | None) -> bool:
    token = get_settings().management_token
    return bool(token) and value is not None and hmac.compare_digest(value, token)


def operator(request: Request, p: Principal = Depends(current_principal)) -> Principal:
    if not p.platform_admin or not _token_ok(request.headers.get("X-Management-Token")):
        raise HTTPException(403, "management access requires a platform administrator and the management token")
    return p


@asynccontextmanager
async def lifespan(_: FastAPI):
    from mktflow.logs import setup_logging

    setup_logging()
    settings = get_settings()
    checks.enforce(settings)
    if settings.is_production:
        checks.require_migrated()
    else:
        init_db()
    yield


app = FastAPI(title="MktFlow management", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
web.install(app)
api = APIRouter(prefix="/manage", dependencies=[Depends(operator)])


@app.get("/health", include_in_schema=False)
def health() -> dict:
    return {"ok": True}


@app.get("/manage", response_class=HTMLResponse, include_in_schema=False)
def page() -> str:
    return (APPS / "manage" / "index.html").read_text()


def agent_status(s: Session, tenant_id: str) -> list[dict]:
    since = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    counts: dict[str, dict[str, int]] = {a: {} for a in workforce.AGENTS}
    for agent, status, n in s.execute(select(Job.bot, Job.status, func.count()).where(Job.tenant_id == tenant_id)
                                      .group_by(Job.bot, Job.status)):
        counts.setdefault(agent, {})[getattr(status, "value", status)] = n
    spend = dict(s.execute(select(LlmUsage.bot, func.sum(LlmUsage.cost_usd)).where(
        LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= since).group_by(LlmUsage.bot)).all())
    last = dict(s.execute(select(Job.bot, func.max(Job.updated_at)).where(
        Job.tenant_id == tenant_id, Job.status == JobStatus.succeeded).group_by(Job.bot)).all())
    controls = {c.agent: c for c in s.scalars(select(AgentControl).where(AgentControl.tenant_id == tenant_id))}
    out = []
    for name, a in workforce.AGENTS.items():
        c = controls.get(name)
        n = counts.get(name, {})
        state = "paused" if c and c.paused else "attention" if n.get("dead") else \
            "working" if n.get("running") else "queued" if n.get("pending") or n.get("failed") else "idle"
        out.append({"agent": name, "title": a.title, "responsibilities": a.responsibilities, "depends_on": list(a.depends_on),
                    "state": state, "paused": bool(c and c.paused), "pause_reason": c.reason if c and c.paused else None,
                    "monthly_budget_usd": str(c.monthly_budget_usd) if c and c.monthly_budget_usd is not None else None,
                    "spend_this_month_usd": str(Decimal(str(spend.get(name, 0))).quantize(Decimal("0.01"))),
                    "jobs": n, "last_success_at": last.get(name)})
    return out


def snapshot(s: Session, tenant_id: str) -> dict:
    """Agent states, queue counts and recent actions: ids and action names only, no customer data."""
    events = s.scalars(select(AuditEvent).where(AuditEvent.tenant_id == tenant_id).order_by(AuditEvent.id.desc()).limit(25))
    return {"at": utcnow().isoformat(), "agents": agent_status(s, tenant_id),
            "edges": [{"from": d, "to": a.name} for a in workforce.AGENTS.values() for d in a.depends_on],
            "pending_approvals": s.scalar(select(func.count(Approval.id)).where(
                Approval.tenant_id == tenant_id, Approval.status == ApprovalStatus.pending)) or 0,
            "activity": [{"at": e.created_at.isoformat(), "actor": e.actor.split(":", 1)[0], "action": e.action,
                          "entity": e.entity_type} for e in events]}


@api.get("/tenants")
def tenants(s: Session = Depends(get_session)) -> list[dict]:
    return [{"id": t.id, "name": t.name, "kind": t.kind, "plan": t.plan, "status": t.subscription_status}
            for t in s.scalars(select(Tenant).order_by(Tenant.name))]


@api.get("/tenants/{tenant_id}/command-center")
def command_center(tenant_id: str, s: Session = Depends(get_session)) -> dict:
    return snapshot(s, tenant_id)


class ControlIn(BaseModel):
    paused: bool | None = None
    monthly_budget_usd: Decimal | None = Field(default=None, ge=0, le=100000)
    clear_budget: bool = False
    reason: str | None = Field(default=None, max_length=300)


@api.put("/tenants/{tenant_id}/agents/{agent}")
def control(tenant_id: str, agent: str, body: ControlIn, p: Principal = Depends(operator), s: Session = Depends(get_session)) -> dict:
    if agent not in workforce.AGENTS:
        raise HTTPException(404, "unknown agent")
    if s.get(Tenant, tenant_id) is None:
        raise HTTPException(404, "organization not found")
    if body.paused and not (body.reason and body.reason.strip()):
        raise HTTPException(422, "say why the agent is paused")
    c = s.scalar(select(AgentControl).where(AgentControl.tenant_id == tenant_id, AgentControl.agent == agent))
    if c is None:
        c = AgentControl(tenant_id=tenant_id, agent=agent, updated_by=p.email)
        s.add(c)
    if body.paused is not None:
        c.paused, c.reason = body.paused, (body.reason if body.paused else None)
    if body.clear_budget:
        c.monthly_budget_usd = None
    elif body.monthly_budget_usd is not None:
        c.monthly_budget_usd = body.monthly_budget_usd
    c.updated_by = p.email
    s.flush()
    audit.record(s, tenant_id, p.actor, "agent.control", "agent", agent, paused=c.paused, reason=c.reason,
                 monthly_budget_usd=str(c.monthly_budget_usd) if c.monthly_budget_usd is not None else None)
    return {"agent": agent, "paused": c.paused, "monthly_budget_usd": c.monthly_budget_usd}


@api.get("/tenants/{tenant_id}/dead-jobs")
def dead_jobs(tenant_id: str, s: Session = Depends(get_session)) -> list[dict]:
    return [{"id": j.id, "type": j.type, "agent": j.bot, "attempts": j.attempts, "error": (j.last_error or "")[:300],
             "updated_at": j.updated_at} for j in s.scalars(select(Job).where(Job.tenant_id == tenant_id, Job.status == JobStatus.dead)
                                                             .order_by(Job.updated_at.desc()).limit(200))]


@api.post("/jobs/{job_id}/replay")
def replay(job_id: str, p: Principal = Depends(operator), s: Session = Depends(get_session)) -> dict:
    j = s.get(Job, job_id)
    if j is None or j.status != JobStatus.dead:
        raise HTTPException(404, "no dead job with that id")
    q.requeue_dead(s, j, p.email)
    return {"id": j.id, "status": j.status.value}


class IncidentIn(BaseModel):
    tenant_id: str | None = None
    severity: str = Field(pattern="^(low|medium|high|critical)$")
    title: str = Field(min_length=3, max_length=300)
    detail: str = Field(min_length=3, max_length=10000)
    people_affected: int | None = Field(default=None, ge=0)


@api.post("/incidents", status_code=201)
def open_incident(body: IncidentIn, p: Principal = Depends(operator), s: Session = Depends(get_session)) -> dict:
    i = Incident(reported_by=p.email, **body.model_dump())
    s.add(i)
    s.flush()
    if body.tenant_id:
        audit.record(s, body.tenant_id, p.actor, "incident.opened", "incident", i.id, severity=body.severity)
    return {"id": i.id}


class IncidentPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(open|contained|resolved)$")
    notified: bool = False
    detail: str | None = Field(default=None, max_length=10000)


@api.patch("/incidents/{incident_id}")
def update_incident(incident_id: str, body: IncidentPatch, p: Principal = Depends(operator), s: Session = Depends(get_session)) -> dict:
    i = s.get(Incident, incident_id)
    if i is None:
        raise HTTPException(404, "incident not found")
    if body.status:
        i.status = body.status
        if body.status == "resolved":
            i.resolved_at = utcnow()
    if body.notified and i.notified_at is None:
        i.notified_at = utcnow()
    if body.detail:
        i.detail = f"{i.detail}\n\n[{utcnow():%Y-%m-%d %H:%M} {p.email}] {body.detail}"
    if i.tenant_id:
        audit.record(s, i.tenant_id, p.actor, "incident.updated", "incident", i.id, status=i.status)
    return {"id": i.id, "status": i.status, "notified_at": i.notified_at}


@api.get("/incidents")
def incidents(s: Session = Depends(get_session)) -> list[dict]:
    return [{c.name: getattr(i, c.name) for c in Incident.__table__.columns}
            for i in s.scalars(select(Incident).order_by(Incident.created_at.desc()).limit(200))]


@app.websocket("/manage/ws/{tenant_id}")
async def command_center_ws(websocket: WebSocket, tenant_id: str) -> None:
    """Live command center: refreshed every few seconds, or at once when the client sends any message."""
    try:
        p = principal_from_request(websocket, get_settings())  # type: ignore[arg-type]  # headers only
    except HTTPException:
        await websocket.close(code=4403)
        return
    # Browsers cannot set headers on a WebSocket, so the page offers the token as a subprotocol ("mt.<token>"):
    # it never appears in a URL or an access log.
    offered = [x.strip() for x in websocket.headers.get("sec-websocket-protocol", "").split(",") if x.strip()]
    proto = next((x for x in offered if x.startswith("mt.")), None)
    token = websocket.headers.get("X-Management-Token") or (proto[3:] if proto else None)
    if not p.platform_admin or not _token_ok(token):
        await websocket.close(code=4403)
        return
    await websocket.accept(subprotocol=proto)
    try:
        while True:
            with session_scope() as s:
                snap = snapshot(s, tenant_id)
            await websocket.send_json(jsonable_encoder(snap))
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=3)
            except TimeoutError:
                pass
    except (WebSocketDisconnect, RuntimeError):
        return


app.include_router(api)
