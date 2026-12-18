"""Control API and approval dashboard."""

from __future__ import annotations

import json
import tempfile
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from clipflow import bots  # noqa: F401  (registers job handlers)
from clipflow.bots import analytics as analytics_bot
from clipflow.bots import campaign as campaign_bot
from clipflow.bots import production, publishing
from clipflow.engines import rendering
from clipflow.gpu_api import router as gpu_router
from clipflow.integrations import twitch
from clipflow.integrations.storage import sha256_file, storage_for
from clipflow.shared import audit, budget, policies
from clipflow.shared import licensing as rights
from clipflow.shared.config import get_settings
from clipflow.shared.database import get_session, init_db
from clipflow.shared.models import (
    Account,
    Brand,
    Campaign,
    ClipCandidate,
    ContentRight,
    Creator,
    JobExecution,
    Payout,
    PerformanceMetric,
    Publication,
    RenderedClip,
    ReviewTask,
    SignalSnapshot,
    SourceFeed,
    SourceVideo,
    StrategyVersion,
    Submission,
    SystemFlag,
    WebhookMessage,
    utcnow,
)
from clipflow.shared.queue import configure_celery, dispatch
from clipflow.shared.schemas import (
    AccountIn,
    AccountPatch,
    BrandIn,
    CampaignIn,
    CampaignPatch,
    CostIn,
    CreatorIn,
    DisputeIn,
    KillSwitch,
    ManualConfirm,
    MetricIn,
    PayoutIn,
    ReviewIn,
    RightIn,
    SubmissionPatch,
)
from clipflow.shared.security import require_api_key
from clipflow.shared.states import InvalidTransition, transition


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    configure_celery()
    yield


app = FastAPI(title="clipflow control API", version="0.1.0", lifespan=lifespan)
api = APIRouter(dependencies=[Depends(require_api_key)])


def get(s: Session, model, id_: str, what: str):
    obj = s.get(model, id_)
    if obj is None:
        raise HTTPException(404, f"{what} not found")
    return obj


def row(obj, *fields) -> dict:
    out = {}
    for f in fields:
        v = getattr(obj, f)
        out[f] = str(v) if isinstance(v, Decimal) else v.isoformat() if isinstance(v, (date, datetime)) else v
    return out


# ------------------------------------------------------------------ brands, accounts, creators, rights


@api.post("/brands", status_code=201)
def create_brand(b: BrandIn, s: Session = Depends(get_session)):
    brand = Brand(**b.model_dump())
    s.add(brand)
    s.flush()
    audit.record(s, "user:api", "brand.created", "brand", brand.id, slug=brand.slug, active=brand.active)
    return row(brand, "id", "name", "slug", "tags", "active", "monetized")


@api.patch("/brands/{brand_id}")
def update_brand(brand_id: str, active: bool | None = None, monetized: bool | None = None, s: Session = Depends(get_session)):
    b = get(s, Brand, brand_id, "brand")
    if active is not None:
        b.active = active
    if monetized is not None:
        b.monetized = monetized
    audit.record(s, "user:api", "brand.updated", "brand", b.id, active=b.active, monetized=b.monetized)
    return row(b, "id", "slug", "active", "monetized")


@api.get("/brands")
def list_brands(s: Session = Depends(get_session)):
    return [row(b, "id", "name", "slug", "tags", "active", "monetized") for b in s.scalars(select(Brand))]


@api.post("/accounts", status_code=201)
def create_account(a: AccountIn, s: Session = Depends(get_session)):
    get(s, Brand, a.brand_id, "brand")
    rules = policies.platform(a.platform)
    if a.publish_mode not in rules.get("allowed_publish_modes", ["manual"]):
        raise HTTPException(400, f"{a.platform} allows publish modes {rules.get('allowed_publish_modes')} under current policy")
    data = a.model_dump()
    data["format_rules"] = {"max_seconds": rules.get("default_max_seconds", 60), **(a.format_rules or {})}
    acct = Account(**data)
    s.add(acct)
    s.flush()
    audit.record(s, "user:api", "account.created", "account", acct.id, platform=acct.platform, mode=acct.publish_mode)
    return row(acct, "id", "brand_id", "platform", "handle", "publish_mode", "authorized", "kill_switch", "daily_limit")


@api.patch("/accounts/{account_id}")
def update_account(account_id: str, p: AccountPatch, s: Session = Depends(get_session)):
    acct = get(s, Account, account_id, "account")
    changes = p.model_dump(exclude_none=True, exclude={"by"})
    if "publish_mode" in changes and changes["publish_mode"] not in policies.platform(acct.platform).get("allowed_publish_modes", []):
        raise HTTPException(400, f"{acct.platform} does not allow publish mode {changes['publish_mode']} under current policy")
    for k, v in changes.items():
        setattr(acct, k, v)
    audit.record(s, f"user:{p.by}", "account.updated", "account", acct.id, **changes)
    return row(acct, "id", "platform", "handle", "publish_mode", "authorized", "kill_switch", "daily_limit")


@api.get("/accounts")
def list_accounts(s: Session = Depends(get_session)):
    return [row(a, "id", "brand_id", "platform", "handle", "publish_mode", "authorized", "kill_switch", "daily_limit")
            for a in s.scalars(select(Account))]


@api.post("/creators", status_code=201)
def create_creator(c: CreatorIn, s: Session = Depends(get_session)):
    cr = Creator(**c.model_dump())
    s.add(cr)
    s.flush()
    return row(cr, "id", "name", "status", "tags")


@api.get("/creators")
def list_creators(s: Session = Depends(get_session)):
    return [row(c, "id", "name", "status", "tags", "twitch_user_id") for c in s.scalars(select(Creator))]


@api.post("/rights", status_code=201)
def create_right(r: RightIn, s: Session = Depends(get_session)):
    creator = get(s, Creator, r.creator_id, "creator")
    right = ContentRight(**r.model_dump(exclude={"recorded_by"}))
    s.add(right)
    creator.status = "licensed"
    s.flush()
    audit.record(s, f"user:{r.recorded_by}", "rights.recorded", "right", right.id, creator_id=creator.id,
                 platforms=r.platforms, commercial=r.commercial_use, campaign=r.campaign_use, evidence=r.evidence_ref)
    return row(right, "id", "creator_id", "platforms", "commercial_use", "campaign_use", "starts_on", "expires_on", "status")


@api.post("/rights/{right_id}/dispute")
def dispute(right_id: str, d: DisputeIn, s: Session = Depends(get_session)):
    """Pause everything that uses this footage and queue published items for takedown review."""
    right = get(s, ContentRight, right_id, "right")
    right.status = "disputed"
    blocked = cancelled = review = 0
    for cand in s.scalars(select(ClipCandidate).where(ClipCandidate.right_id == right.id,
                                                      ClipCandidate.state.not_in(["blocked"]))):
        clips = [c.id for c in s.scalars(select(RenderedClip).where(RenderedClip.candidate_id == cand.id))]
        for pub in s.scalars(select(Publication).where(Publication.clip_id.in_(clips))) if clips else []:
            if pub.state in ("approved", "scheduled", "submitting", "manual_pending"):
                pub.state = "cancelled"
                cancelled += 1
            elif pub.state in ("published", "verified", "monitoring"):
                s.add(ReviewTask(kind="takedown_review", title=f"Rights dispute: review {pub.url}", ref_type="publication",
                                 ref_id=pub.id, detail={"claim": d.claim}))
                review += 1
        try:
            transition(s, cand, "blocked", f"user:{d.by}", f"rights dispute: {d.claim}")
            blocked += 1
        except InvalidTransition:
            pass
    audit.record(s, f"user:{d.by}", "rights.disputed", "right", right.id, claim=d.claim, blocked=blocked,
                 cancelled=cancelled, takedown_reviews=review)
    return {"blocked_candidates": blocked, "cancelled_publications": cancelled, "takedown_reviews": review}


# ------------------------------------------------------------------ ingestion
@api.post("/sources", status_code=202)
async def upload_source(creator_id: str = Form(...), right_id: str = Form(...), title: str = Form(""),
                        tags: str = Form("[]"), transcript: str | None = Form(None), chat_signal: str | None = Form(None),
                        file: UploadFile = File(...), s: Session = Depends(get_session)):
    """Authorized media only: creator upload, licensed VOD or a recording from an authorized feed."""
    settings = get_settings()
    creator = get(s, Creator, creator_id, "creator")
    right = get(s, ContentRight, right_id, "right")
    if right.creator_id != creator.id:
        raise HTTPException(400, "rights record belongs to another creator")
    gate = rights.check(right, ai_editing=True)
    if not gate.allowed:
        audit.record(s, "user:api", "ingest.refused", "right", right.id, reasons=gate.reasons)
        raise HTTPException(403, {"refused": gate.reasons})
    suffix = Path(file.filename or "src.mp4").suffix.lower()
    if suffix not in {".mp4", ".mov", ".mkv", ".webm"}:
        raise HTTPException(400, "unsupported media type")
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        while chunk := await file.read(1 << 20):
            tmp.write(chunk)
        tmp_path = tmp.name
    try:
        meta = rendering.probe(tmp_path, settings.ffprobe_bin)  # decoding untrusted media: run workers sandboxed
    except Exception as e:
        Path(tmp_path).unlink(missing_ok=True)
        raise HTTPException(400, f"not a readable video: {e}") from e
    digest = sha256_file(tmp_path)
    if s.scalar(select(SourceVideo).where(SourceVideo.sha256 == digest)):
        Path(tmp_path).unlink(missing_ok=True)
        raise HTTPException(409, "this footage was already ingested")
    key = f"raw/{creator.id}/{digest[:16]}{suffix}"
    storage_for(settings).put_file(key, tmp_path)
    Path(tmp_path).unlink(missing_ok=True)
    sv = SourceVideo(creator_id=creator.id, right_id=right.id, title=title, storage_key=key, sha256=digest,
                     duration_s=meta.duration, tags=json.loads(tags), transcript=json.loads(transcript) if transcript else None,
                     chat_signal=json.loads(chat_signal) if chat_signal else None,
                     expires_at=utcnow() + timedelta(days=settings.retain_raw_days))
    s.add(sv)
    s.flush()
    j = dispatch(s, "discovery.analyze_source", {"source_video_id": sv.id}, key=f"analyze:{sv.id}")
    audit.record(s, "user:api", "source.ingested", "source_video", sv.id, right_id=right.id, duration=meta.duration)
    return {"source_video_id": sv.id, "job_id": j.id, "duration_s": meta.duration}


# ------------------------------------------------------------------ candidates and review
@api.get("/candidates")
def list_candidates(state: str | None = None, s: Session = Depends(get_session)):
    stmt = select(ClipCandidate).order_by(ClipCandidate.created_at.desc())
    if state:
        stmt = stmt.where(ClipCandidate.state == state)
    return [row(c, "id", "creator_id", "brand_id", "campaign_id", "state", "score", "priority", "lane", "missing_features",
                "score_breakdown", "expected_contribution", "assessment", "blocked_reason", "created_at")
            for c in s.scalars(stmt.limit(500))]


@api.post("/candidates/{cand_id}/release")
def release(cand_id: str, by: str, s: Session = Depends(get_session)):
    """A person releases a deferred candidate (e.g. after editorial review of sensitive content)."""
    c = get(s, ClipCandidate, cand_id, "candidate")
    try:
        transition(s, c, "queued", f"user:{by}", "released by editor")
    except InvalidTransition as e:
        raise HTTPException(409, str(e)) from e
    if not c.brand_id:
        from clipflow.bots.master import pick_brand
        from clipflow.shared.models import Event

        b = pick_brand(s, s.get(Event, c.event_id).tags + (s.get(Creator, c.creator_id).tags or []))
        if b is None:
            raise HTTPException(409, "no active brand covers this content")
        c.brand_id = b.id
    dispatch(s, "production.render", {"candidate_id": c.id}, key=f"render:{c.id}:released")
    return {"state": c.state}


@api.get("/clips")
def list_clips(status: str = "awaiting_review", s: Session = Depends(get_session)):
    out = []
    for c in s.scalars(select(RenderedClip).where(RenderedClip.status == status).order_by(RenderedClip.created_at)):
        cand = s.get(ClipCandidate, c.candidate_id)
        d = row(c, "id", "candidate_id", "version", "template", "title", "description", "duration_s", "qc", "disclosure",
                "hashtags", "source_intervals")
        d.update(score=cand.score, priority=cand.priority, creator=s.get(Creator, cand.creator_id).name,
                 brand=s.get(Brand, cand.brand_id).slug if cand.brand_id else None, assessment=cand.assessment,
                 campaign_id=cand.campaign_id)
        out.append(d)
    return out


@api.get("/clips/{clip_id}/video")
def clip_video(clip_id: str, s: Session = Depends(get_session)):
    c = get(s, RenderedClip, clip_id, "clip")
    return FileResponse(storage_for(get_settings()).local_path(c.storage_key), media_type="video/mp4")


@api.post("/clips/{clip_id}/review")
def review_clip(clip_id: str, r: ReviewIn, s: Session = Depends(get_session)):
    c = get(s, RenderedClip, clip_id, "clip")
    try:
        production.review(s, c, reviewer=r.reviewer, approve=r.approve, checks=r.checks, notes=r.notes,
                          review_seconds=r.review_seconds)
    except (ValueError, InvalidTransition) as e:
        raise HTTPException(409, str(e)) from e
    return {"clip_id": c.id, "status": c.status}


# ------------------------------------------------------------------ publications and metrics
@api.get("/publications")
def list_publications(state: str | None = None, s: Session = Depends(get_session)):
    stmt = select(Publication).order_by(Publication.created_at.desc())
    if state:
        stmt = stmt.where(Publication.state == state)
    return [row(p, "id", "clip_id", "account_id", "campaign_id", "state", "platform_id", "url", "scheduled_for", "attempts",
                "last_error", "published_at") for p in s.scalars(stmt.limit(500))]


@api.post("/publications/{pub_id}/manual-confirm")
def manual_confirm(pub_id: str, m: ManualConfirm, s: Session = Depends(get_session)):
    p = get(s, Publication, pub_id, "publication")
    try:
        publishing.confirm_manual(s, p, m.url, m.platform_id, m.by)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    return {"state": p.state}


@api.post("/publications/{pub_id}/metrics", status_code=201)
def add_metric(pub_id: str, m: MetricIn, s: Session = Depends(get_session)):
    get(s, Publication, pub_id, "publication")
    try:
        with s.begin_nested():
            s.add(PerformanceMetric(publication_id=pub_id, source="manual", **m.model_dump()))
    except IntegrityError as e:
        raise HTTPException(409, "metric for this age already recorded") from e
    return {"ok": True}


@api.post("/publications/{pub_id}/takedown")
def takedown(pub_id: str, by: str, reason: str, s: Session = Depends(get_session)):
    p = get(s, Publication, pub_id, "publication")
    p.state = "taken_down"
    audit.record(s, f"user:{by}", "publication.taken_down", "publication", p.id, reason=reason)
    return {"state": p.state}


# ------------------------------------------------------------------ campaigns


@api.post("/campaigns", status_code=201)
def create_campaign(c: CampaignIn, s: Session = Depends(get_session)):
    camp = Campaign(**c.model_dump(), budget_remaining=c.budget_total)
    s.add(camp)
    s.flush()
    return row(camp, "id", "name", "status")


@api.patch("/campaigns/{camp_id}")
def update_campaign(camp_id: str, p: CampaignPatch, s: Session = Depends(get_session)):
    c = get(s, Campaign, camp_id, "campaign")
    if p.status == "enrolled" and not (p.terms_checked_on or c.terms_checked_on):
        raise HTTPException(400, "record terms_checked_on before enrolling (terms are rechecked before launch)")
    for k, v in p.model_dump(exclude_none=True, exclude={"by"}).items():
        setattr(c, k, v)
    audit.record(s, f"user:{p.by}", "campaign.updated", "campaign", c.id, status=c.status)
    return row(c, "id", "name", "status", "terms_checked_on")


@api.get("/campaigns")
def list_campaigns(s: Session = Depends(get_session)):
    return [row(c, "id", "name", "marketplace", "status", "rate_per_1k", "fee_pct", "per_post_cap", "budget_remaining")
            for c in s.scalars(select(Campaign))]


@api.patch("/submissions/{sub_id}")
def update_submission(sub_id: str, p: SubmissionPatch, s: Session = Depends(get_session)):
    sub = get(s, Submission, sub_id, "submission")
    sub.status = p.status
    if p.status == "submitted":
        sub.submitted_at = utcnow()
    if p.verified_views is not None:
        sub.verified_views = p.verified_views
    if p.rejection_reason:
        sub.rejection_reason = p.rejection_reason
    audit.record(s, f"user:{p.by}", "submission.updated", "submission", sub.id, status=p.status, views=p.verified_views)
    return row(sub, "id", "status", "verified_views", "rejection_reason")


@api.post("/campaigns/{camp_id}/payouts", status_code=201)
def add_payout(camp_id: str, p: PayoutIn, s: Session = Depends(get_session)):
    get(s, Campaign, camp_id, "campaign")
    s.add(Payout(campaign_id=camp_id, **p.model_dump()))
    return {"ok": True}


@api.post("/campaigns/{camp_id}/reconcile")
def reconcile(camp_id: str, s: Session = Depends(get_session)):
    return campaign_bot.reconcile_campaign(s, get(s, Campaign, camp_id, "campaign"))


# ------------------------------------------------------------------ operations
@api.get("/tasks")
def tasks(status: str = "open", s: Session = Depends(get_session)):
    return [row(t, "id", "kind", "title", "ref_type", "ref_id", "status", "detail", "created_at")
            for t in s.scalars(select(ReviewTask).where(ReviewTask.status == status).order_by(ReviewTask.created_at))]


@api.patch("/tasks/{task_id}")
def close_task(task_id: str, status: str, by: str, s: Session = Depends(get_session)):
    t = get(s, ReviewTask, task_id, "task")
    t.status = status
    audit.record(s, f"user:{by}", "task.updated", "task", t.id, status=status)
    return {"id": t.id, "status": t.status}


@api.post("/kill-switch")
def kill_switch(k: KillSwitch, s: Session = Depends(get_session)):
    f = s.get(SystemFlag, "kill_switch") or SystemFlag(name="kill_switch")
    f.enabled, f.reason, f.set_by = k.enabled, k.reason, k.by
    s.add(f)
    audit.record(s, f"user:{k.by}", "kill_switch." + ("on" if k.enabled else "off"), reason=k.reason)
    return {"kill_switch": f.enabled}


@api.get("/budget")
def get_budget(s: Session = Depends(get_session)):
    return budget.status(s)


@api.post("/costs", status_code=201)
def add_cost(c: CostIn, s: Session = Depends(get_session)):
    budget.record_cost(s, c.category, c.amount, note=c.note)
    s.flush()
    return budget.enforce(s)


@api.get("/reports/daily")
def report(days: int = 1, s: Session = Depends(get_session)):
    return analytics_bot.build_report(s, days)


@api.get("/strategy")
def strategy(s: Session = Depends(get_session)):
    return [row(v, "id", "allocations", "explore_share", "status", "major_change", "rationale", "approved_by", "created_at")
            for v in s.scalars(select(StrategyVersion).order_by(StrategyVersion.id.desc()).limit(20))]


@api.post("/strategy/{sv_id}/approve")
def approve_strategy(sv_id: int, by: str, s: Session = Depends(get_session)):
    sv = s.get(StrategyVersion, sv_id)
    if sv is None or sv.status != "proposed":
        raise HTTPException(409, "no proposed strategy with that id")
    for cur in s.scalars(select(StrategyVersion).where(StrategyVersion.status == "active")):
        cur.status = "superseded"
    sv.status, sv.approved_by = "active", by
    audit.record(s, f"user:{by}", "strategy.approved", "strategy", str(sv.id), allocations=sv.allocations)
    return {"id": sv.id, "status": sv.status}


@api.get("/jobs")
def jobs(status: str | None = None, s: Session = Depends(get_session)):
    stmt = select(JobExecution).order_by(JobExecution.created_at.desc())
    if status:
        stmt = stmt.where(JobExecution.status == status)
    return [row(j, "id", "type", "bot", "status", "attempts", "last_error", "result", "created_at") for j in s.scalars(stmt.limit(300))]


@api.post("/jobs/{job_id}/replay")
def replay(job_id: str, by: str, s: Session = Depends(get_session)):
    j = get(s, JobExecution, job_id, "job")
    if j.status != "dead":
        raise HTTPException(409, "only dead-letter jobs can be replayed")
    j.status, j.attempts, j.next_run_at = "pending", 0, utcnow()
    s.info.setdefault("clipflow_to_send", []).append((j.id, 0))
    audit.record(s, f"user:{by}", "job.replayed", "job", j.id)
    return {"status": j.status}


@api.get("/audit")
def audit_log(limit: int = 200, s: Session = Depends(get_session)):
    from clipflow.shared.models import AuditLog

    return [row(a, "id", "actor", "action", "ref_type", "ref_id", "detail", "at")
            for a in s.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(min(limit, 2000)))]


# ------------------------------------------------------------------ Twitch EventSub (signature-authenticated)
@app.post("/webhooks/twitch")
async def twitch_eventsub(request: Request, s: Session = Depends(get_session)):
    secret = get_settings().twitch_eventsub_secret
    if not secret:
        raise HTTPException(503, "EventSub secret not configured")
    body = await request.body()
    try:
        twitch.verify_eventsub(secret, dict(request.headers), body)
    except twitch.InvalidSignature as e:
        raise HTTPException(403, str(e)) from e
    msg_id = request.headers["twitch-eventsub-message-id"]
    if s.get(WebhookMessage, msg_id):
        return PlainTextResponse("duplicate", status_code=200)
    s.add(WebhookMessage(id=msg_id, source="twitch"))
    data = json.loads(body)
    mtype = request.headers.get("twitch-eventsub-message-type")
    if mtype == "webhook_callback_verification":
        return PlainTextResponse(data["challenge"])
    if mtype == "revocation":
        s.add(ReviewTask(kind="eventsub_revoked", title=f"Twitch subscription revoked: {data['subscription']['type']}",
                         detail={"status": data["subscription"].get("status")}))
        return PlainTextResponse("ok")
    sub_type = data["subscription"]["type"]
    ev = data.get("event", {})
    creator = s.scalar(select(Creator).where(Creator.twitch_user_id == ev.get("broadcaster_user_id")))
    if creator is None:
        return PlainTextResponse("ignored")
    if sub_type in ("stream.online", "stream.offline"):
        for f in s.scalars(select(SourceFeed).where(SourceFeed.creator_id == creator.id, SourceFeed.kind == "twitch")):
            f.live = sub_type == "stream.online"
    elif sub_type == "channel.chat.message":
        # Count only; message text is not stored.
        minute = utcnow().replace(second=0, microsecond=0)
        snap = s.scalar(select(SignalSnapshot).where(SignalSnapshot.creator_id == creator.id,
                                                     SignalSnapshot.source == "twitch_chat", SignalSnapshot.at == minute))
        if snap:
            snap.value += 1
        else:
            s.add(SignalSnapshot(creator_id=creator.id, source="twitch_chat", at=minute, value=1))
    return PlainTextResponse("ok")


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/ready")
def ready():
    """Readiness: database reachable and migrated, broker reachable (celery mode), storage writable."""
    import tempfile as _tf

    from sqlalchemy import text

    from clipflow.shared.database import get_engine

    checks, ok = {}, True
    settings = get_settings()
    try:
        with get_engine().connect() as conn:
            conn.execute(text("select 1"))
            if not settings.auto_create_schema:
                from alembic.config import Config
                from alembic.migration import MigrationContext
                from alembic.script import ScriptDirectory

                cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
                cfg.set_main_option("script_location", str(Path(__file__).resolve().parent / "migrations"))
                head = ScriptDirectory.from_config(cfg).get_current_head()
                current = MigrationContext.configure(conn).get_current_revision()
                checks["migrations"] = "ok" if current == head else f"at {current}, head is {head}"
                ok &= current == head
        checks["database"] = "ok"
    except Exception as e:  # noqa: BLE001
        checks["database"], ok = f"error: {type(e).__name__}", False
    if settings.queue_mode == "celery":
        try:
            import redis

            redis.Redis.from_url(settings.broker_url, socket_timeout=2).ping()
            checks["broker"] = "ok"
        except Exception as e:  # noqa: BLE001
            checks["broker"], ok = f"error: {type(e).__name__}", False
    try:
        with _tf.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("ready")
        st = storage_for(settings)
        st.put_file("work/_ready_probe.txt", fh.name)
        st.delete("work/_ready_probe.txt")
        Path(fh.name).unlink(missing_ok=True)
        checks["storage"] = "ok"
    except Exception as e:  # noqa: BLE001
        checks["storage"], ok = f"error: {type(e).__name__}", False
    from fastapi.responses import JSONResponse

    return JSONResponse({"ready": ok, "checks": checks}, status_code=200 if ok else 503)


@app.get("/metrics", include_in_schema=False)
def metrics():
    """Prometheus scrape target. Internal network only (not routed by Caddy)."""
    from fastapi.responses import Response

    from clipflow import metrics as m

    return Response(m.render(), media_type="text/plain; version=0.0.4")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard():
    return (Path(__file__).parent / "dashboard" / "index.html").read_text()


app.include_router(api, prefix="/api")
app.include_router(gpu_router)
