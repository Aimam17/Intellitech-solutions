"""HTTP API for teachers and school staff (teacher portal, section 01A and 03).

Every route is scoped to an organization and checks the caller's role. Teachers see only the classrooms they
teach (FERPA: legitimate educational interest); school administrators see their school; district administrators
see suppressed aggregates. Grades are proposals until the teacher approves them, and nothing reaches a student,
parent or LMS until the teacher releases it.
"""

from __future__ import annotations

import csv
import io
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from eduflow import audit, checks, plans, providers, web
from eduflow.apiutil import SCHOOL_ADMIN, TEACHER, enqueue, human_approval, owned, row_dict, tenant
from eduflow.auth import (
    ROLES,
    Principal,
    current_principal,
    issue_portal_link,
    platform_admin,
    rank,
    require_classroom,
    role_in,
    visible_classroom_ids,
)
from eduflow.config import get_settings
from eduflow.db import get_session, init_db
from eduflow.models import (
    Assignment,
    Classroom,
    ClassroomTeacher,
    Consent,
    CurriculumDocument,
    DataAgreement,
    Enrollment,
    GradeOverride,
    Guardian,
    Membership,
    Question,
    Rubric,
    Standard,
    Student,
    StudentAnswer,
    Submission,
    Tenant,
    utcnow,
)
from eduflow.services import analytics, answersheet, privacy
from eduflow.storage import IntakeRejected, ScannerUnavailable, safe_name, validate_upload

APPS = Path(get_settings().apps_dir) if get_settings().apps_dir else Path(__file__).resolve().parents[1] / "apps"
EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


@asynccontextmanager
async def lifespan(_: FastAPI):
    from eduflow import telemetry
    from eduflow.logs import setup_logging

    setup_logging()
    settings = get_settings()
    checks.enforce(settings)
    telemetry.setup_tracing(settings)
    if settings.is_production:
        checks.require_migrated()
    else:
        init_db()
        from eduflow.db import session_scope
        from eduflow.services.curriculum import seed_standards

        with session_scope() as s:
            seed_standards(s)
    yield


_settings = get_settings()
app = FastAPI(title="EduFlow", version="0.1.0", lifespan=lifespan,
              docs_url=None if _settings.is_production else "/docs", redoc_url=None,
              openapi_url=None if _settings.is_production else "/openapi.json")
web.install(app)
router = APIRouter(prefix="/tenants/{tenant_id}", dependencies=[Depends(current_principal)])


def classroom(s: Session, p: Principal, tenant_id: str, classroom_id: str) -> Classroom:
    return require_classroom(s, p, classroom_id, tenant_id)


def assignment_for(s: Session, p: Principal, tenant_id: str, assignment_id: str) -> Assignment:
    a = owned(s.get(Assignment, assignment_id), tenant_id, "assignment")
    classroom(s, p, tenant_id, a.classroom_id)
    return a


def student_for(s: Session, p: Principal, tenant_id: str, student_id: str) -> Student:
    """A student the caller may see: enrolled in one of the caller's classrooms (or any, for school admins)."""
    st = owned(s.get(Student, student_id), tenant_id, "student")
    if st.deleted_at is not None:
        raise HTTPException(404, "student not found")
    rooms = set(visible_classroom_ids(s, tenant_id, p))
    enrolled = set(s.scalars(select(Enrollment.classroom_id).where(Enrollment.student_id == st.id)))
    if not rooms & enrolled and rank(role_in(s, tenant_id, p) or "teacher") < rank("school_admin"):
        raise HTTPException(404, "student not found")
    return st


async def read_upload(file: UploadFile) -> tuple[str, bytes]:
    data = await file.read()
    try:
        ext = validate_upload(file.filename or "upload", file.content_type or "", data)
    except IntakeRejected as e:
        raise HTTPException(422, str(e)) from e
    except ScannerUnavailable as e:
        raise HTTPException(503, "the malware scanner is unavailable; try again shortly") from e
    return ext, data


# ============================================================================================ public
@app.get("/health", include_in_schema=False)
def health() -> dict:
    return {"ok": True}


@app.get("/ready", include_in_schema=False)
def ready() -> dict:
    problems = checks.readiness(get_settings())
    if problems:
        raise HTTPException(503, {"ready": False, "problems": problems})
    return {"ready": True}


def _page(name: str) -> str:
    return (APPS / name / "index.html").read_text()


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def teacher_app() -> str:
    return _page("teacher")


@app.get("/student", response_class=HTMLResponse, include_in_schema=False)
def student_app() -> str:
    return _page("student")


@app.get("/parent", response_class=HTMLResponse, include_in_schema=False)
def parent_app() -> str:
    return _page("parent")


@app.get("/me")
def me(p: Principal = Depends(current_principal), s: Session = Depends(get_session)) -> dict:
    rows = s.scalars(select(Membership).where(Membership.email == p.email))
    out = []
    for m in rows:
        t = s.get(Tenant, m.tenant_id)
        out.append({"tenant_id": m.tenant_id, "name": t.name, "kind": t.kind, "plan": t.plan, "role": m.role,
                    "branding": t.branding})
    return {"email": p.email, "platform_admin": p.platform_admin, "auth": p.via, "memberships": out}


# ============================================================================================ organizations
class TenantIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str = Field(pattern=r"^[a-z0-9-]{3,80}$")
    kind: str = Field(default="individual", pattern="^(individual|tutoring_center|school|district)$")
    plan: str = Field(default="free", pattern="^(free|teacher_pro|premium|tutoring_center|school_small|school_mid|school_large|district)$")
    parent_id: str | None = None
    owner_email: str = Field(pattern=EMAIL)
    contract_ends_on: date | None = None
    contract: dict = Field(default_factory=dict)  # institutional: students, pages, monthly_usd or annual_usd
    branding: dict = Field(default_factory=dict)  # white label: display_name, primary_color, logo_url


@app.post("/tenants", status_code=201)
def create_tenant(body: TenantIn, p: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> dict:
    if s.scalar(select(Tenant).where(Tenant.slug == body.slug)):
        raise HTTPException(409, "slug taken")
    if body.parent_id:
        parent = s.get(Tenant, body.parent_id)
        if parent is None or parent.kind != "district" or body.kind != "school":
            raise HTTPException(422, "only a school can belong to a district")
    if (body.kind == "individual") != (body.plan in plans.TEACHER_PLANS):
        raise HTTPException(422, "teacher plans are for individual teachers; schools and districts use contracts")
    t = Tenant(name=body.name, slug=body.slug, kind=body.kind, plan=body.plan, parent_id=body.parent_id,
               contract_ends_on=body.contract_ends_on, branding={"display_name": body.name, **body.branding},
               settings={"contract": body.contract} if body.contract else {})
    s.add(t)
    s.flush()
    role = "district_admin" if body.kind == "district" else "owner"
    s.add(Membership(tenant_id=t.id, email=body.owner_email.lower(), role=role, created_by=p.email))
    audit.record(s, t.id, p.actor, "tenant.created", "tenant", t.id, kind=body.kind, plan=body.plan)
    return {"id": t.id, "slug": t.slug}


@router.get("")
def get_tenant(tenant_id: str, _: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    d = row_dict(t, "stripe_customer_id", "stripe_subscription_id")
    d["plan_limits"] = plans.plan(t)
    return d


class MemberIn(BaseModel):
    email: str = Field(pattern=EMAIL, max_length=320)
    name: str | None = Field(default=None, max_length=200)
    role: str = Field(pattern="^(" + "|".join(ROLES) + ")$")


@router.get("/members")
def list_members(tenant_id: str, _: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(m) for m in s.scalars(select(Membership).where(Membership.tenant_id == tenant_id).order_by(Membership.email))]


@router.put("/members")
def put_member(tenant_id: str, body: MemberIn, p: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    mine = role_in(s, tenant_id, p)
    if rank(body.role) > rank(mine):
        raise HTTPException(403, "you cannot grant a role above your own")
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == body.email.lower()))
    if m is None:
        m = Membership(tenant_id=tenant_id, email=body.email.lower(), created_by=p.email)
        s.add(m)
    m.role, m.name = body.role, body.name
    s.flush()
    audit.record(s, tenant_id, p.actor, "member.updated", "membership", m.id, role=body.role)
    return row_dict(m)


@router.delete("/members/{email}")
def remove_member(tenant_id: str, email: str, p: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == email.lower()))
    if m is None:
        raise HTTPException(404, "member not found")
    if m.role == "owner" and s.scalar(select(func.count(Membership.id)).where(Membership.tenant_id == tenant_id,
                                                                              Membership.role == "owner")) == 1:
        raise HTTPException(409, "the organization needs at least one owner")
    s.delete(m)
    for ct in s.scalars(select(ClassroomTeacher).where(ClassroomTeacher.tenant_id == tenant_id, ClassroomTeacher.email == email.lower())):
        s.delete(ct)
    audit.record(s, tenant_id, p.actor, "member.removed", "membership", m.id)
    return {"removed": email}


# ============================================================================================ agreements & consent
class AgreementIn(BaseModel):
    kind: str = Field(pattern="^(dpa|coppa_school_authorization|district_contract)$")
    counterparty: str = Field(min_length=2, max_length=200)
    signed_by: str = Field(min_length=2, max_length=200)
    signed_on: date
    expires_on: date | None = None
    reference: str | None = Field(default=None, max_length=120)


@router.post("/agreements", status_code=201)
def add_agreement(tenant_id: str, body: AgreementIn, p: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    d = DataAgreement(tenant_id=tenant_id, recorded_by=p.email, **body.model_dump())
    s.add(d)
    s.flush()
    audit.record(s, tenant_id, p.actor, "agreement.recorded", "data_agreement", d.id, kind=body.kind)
    return row_dict(d)


@router.get("/agreements")
def list_agreements(tenant_id: str, _: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(d) for d in s.scalars(select(DataAgreement).where(DataAgreement.tenant_id == tenant_id))]


class ConsentIn(BaseModel):
    kind: str = Field(pattern="^(school_authorization|parental_consent|ai_tutoring|lms_sync)$")
    granted: bool
    given_by: str = Field(min_length=2, max_length=320)
    method: str = Field(pattern="^(school_agreement|signed_form|parent_portal|verbal_recorded)$")
    note: str | None = Field(default=None, max_length=1000)


@router.post("/students/{student_id}/consents", status_code=201)
def record_consent(tenant_id: str, student_id: str, body: ConsentIn, p: Principal = Depends(SCHOOL_ADMIN),
                   s: Session = Depends(get_session)) -> dict:
    st = student_for(s, p, tenant_id, student_id)
    c = Consent(tenant_id=tenant_id, student_id=st.id, **body.model_dump())
    s.add(c)
    s.flush()
    audit.record(s, tenant_id, p.actor, "consent.recorded", "student", st.id, kind=body.kind, granted=body.granted)
    return row_dict(c)


# ============================================================================================ classrooms
class ClassroomIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    subject: str = Field(default="math", pattern="^(math|english|science|social_studies|computer_science|other)$")
    grade_level: int = Field(ge=1, le=12)
    term: str | None = Field(default=None, max_length=40)
    framework: str = Field(default="common_core", pattern="^(common_core|fl_best|other)$")
    teacher_email: str | None = Field(default=None, pattern=EMAIL)


@router.post("/classrooms", status_code=201)
def create_classroom(tenant_id: str, body: ClassroomIn, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    data = body.model_dump(exclude={"teacher_email"})
    c = Classroom(tenant_id=tenant_id, created_by=p.email, **data)
    s.add(c)
    s.flush()
    email = (body.teacher_email or p.email).lower()
    if email != p.email and rank(role_in(s, tenant_id, p)) < rank("school_admin"):
        raise HTTPException(403, "only school administrators assign classes to other teachers")
    s.add(ClassroomTeacher(tenant_id=tenant_id, classroom_id=c.id, email=email))
    audit.record(s, tenant_id, p.actor, "classroom.created", "classroom", c.id)
    return row_dict(c)


@router.get("/classrooms")
def list_classrooms(tenant_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    ids = visible_classroom_ids(s, tenant_id, p)
    out = []
    for c in s.scalars(select(Classroom).where(Classroom.id.in_(ids or [""])).order_by(Classroom.name)):
        n = s.scalar(select(func.count(Enrollment.id)).where(Enrollment.classroom_id == c.id)) or 0
        out.append({**row_dict(c), "students": n})
    return out


@router.post("/classrooms/{classroom_id}/teachers")
def add_teacher(tenant_id: str, classroom_id: str, email: str = Query(pattern=EMAIL), p: Principal = Depends(SCHOOL_ADMIN),
                s: Session = Depends(get_session)) -> dict:
    c = classroom(s, p, tenant_id, classroom_id)
    if not s.scalar(select(ClassroomTeacher.id).where(ClassroomTeacher.classroom_id == c.id, ClassroomTeacher.email == email.lower())):
        s.add(ClassroomTeacher(tenant_id=tenant_id, classroom_id=c.id, email=email.lower()))
    return {"classroom_id": c.id, "teacher": email.lower()}


# ============================================================================================ students & guardians
class StudentIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=120)
    last_name: str = Field(min_length=1, max_length=120)
    external_id: str | None = Field(default=None, max_length=80)
    grade_level: int | None = Field(default=None, ge=1, le=12)
    under_13: bool = True
    locale: str = Field(default="en", pattern="^(en|es)$")
    accommodations: dict = Field(default_factory=dict)
    target_grade: float | None = Field(default=None, ge=0, le=100)


def _add_student(s: Session, tenant_id: str, room: Classroom, body: StudentIn) -> Student:
    st = None
    if body.external_id:
        st = s.scalar(select(Student).where(Student.tenant_id == tenant_id, Student.external_id == body.external_id,
                                            Student.deleted_at.is_(None)))
    if st is None:
        st = Student(tenant_id=tenant_id, **body.model_dump())
        st.grade_level = st.grade_level or room.grade_level
        s.add(st)
        s.flush()
    if not s.scalar(select(Enrollment.id).where(Enrollment.classroom_id == room.id, Enrollment.student_id == st.id)):
        s.add(Enrollment(tenant_id=tenant_id, classroom_id=room.id, student_id=st.id))
    return st


@router.post("/classrooms/{classroom_id}/students", status_code=201)
def add_student(tenant_id: str, classroom_id: str, body: StudentIn, p: Principal = Depends(TEACHER),
                s: Session = Depends(get_session)) -> dict:
    room = classroom(s, p, tenant_id, classroom_id)
    plans.check_students(s, tenant(s, tenant_id))
    st = _add_student(s, tenant_id, room, body)
    audit.record(s, tenant_id, p.actor, "student.added", "student", st.id, classroom_id=room.id)
    return {"id": st.id, "name": st.display_name}


@router.post("/classrooms/{classroom_id}/roster", status_code=201)
async def import_roster(tenant_id: str, classroom_id: str, file: UploadFile = File(...), p: Principal = Depends(TEACHER),
                        s: Session = Depends(get_session)) -> dict:
    """CSV with first_name, last_name and optional external_id, grade_level, under_13, locale, guardian_name,
    guardian_email."""
    room = classroom(s, p, tenant_id, classroom_id)
    ext, data = await read_upload(file)
    if ext not in (".csv", ".txt"):
        raise HTTPException(422, "upload a CSV file")
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig", "replace"))))
    if not rows or not {"first_name", "last_name"} <= set(rows[0]):
        raise HTTPException(422, "the CSV needs first_name and last_name columns")
    plans.check_students(s, tenant(s, tenant_id), adding=len(rows))
    added, problems = 0, []
    for i, r in enumerate(rows, start=2):
        try:
            body = StudentIn(first_name=r["first_name"].strip(), last_name=r["last_name"].strip(),
                             external_id=(r.get("external_id") or "").strip() or None,
                             grade_level=int(r["grade_level"]) if (r.get("grade_level") or "").strip() else None,
                             under_13=(r.get("under_13") or "true").strip().lower() not in ("false", "no", "0"),
                             locale=(r.get("locale") or "en").strip() or "en")
        except (ValueError, KeyError) as e:
            problems.append({"line": i, "error": str(e)[:200]})
            continue
        st = _add_student(s, tenant_id, room, body)
        if (r.get("guardian_email") or "").strip():
            s.add(Guardian(tenant_id=tenant_id, student_id=st.id, name=(r.get("guardian_name") or "Parent").strip()[:200],
                           email=r["guardian_email"].strip().lower(), locale=body.locale))
        added += 1
    audit.record(s, tenant_id, p.actor, "roster.imported", "classroom", room.id, added=added, problems=len(problems))
    return {"added": added, "problems": problems}


@router.get("/classrooms/{classroom_id}/students")
def list_students(tenant_id: str, classroom_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    room = classroom(s, p, tenant_id, classroom_id)
    rows = s.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                     .where(Enrollment.classroom_id == room.id, Student.deleted_at.is_(None)).order_by(Student.last_name))
    return [{**row_dict(st, "deleted_at"), "name": st.display_name,
             "guardians": s.scalar(select(func.count(Guardian.id)).where(Guardian.student_id == st.id)) or 0} for st in rows]


class StudentPatch(BaseModel):
    accommodations: dict | None = None
    target_grade: float | None = Field(default=None, ge=0, le=100)
    under_13: bool | None = None
    locale: str | None = Field(default=None, pattern="^(en|es)$")


@router.patch("/students/{student_id}")
def patch_student(tenant_id: str, student_id: str, body: StudentPatch, p: Principal = Depends(TEACHER),
                  s: Session = Depends(get_session)) -> dict:
    st = student_for(s, p, tenant_id, student_id)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(st, k, v)
    audit.record(s, tenant_id, p.actor, "student.updated", "student", st.id, fields=sorted(body.model_dump(exclude_none=True)))
    return row_dict(st, "deleted_at")


class GuardianIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(pattern=EMAIL, max_length=320)
    relationship: str = Field(default="parent", max_length=40)
    locale: str = Field(default="en", pattern="^(en|es)$")
    receives_reports: bool = True


@router.post("/students/{student_id}/guardians", status_code=201)
def add_guardian(tenant_id: str, student_id: str, body: GuardianIn, p: Principal = Depends(TEACHER),
                 s: Session = Depends(get_session)) -> dict:
    st = student_for(s, p, tenant_id, student_id)
    g = Guardian(tenant_id=tenant_id, student_id=st.id, **{**body.model_dump(), "email": body.email.lower()})
    s.add(g)
    s.flush()
    audit.record(s, tenant_id, p.actor, "guardian.added", "student", st.id)
    return row_dict(g)


@router.post("/classrooms/{classroom_id}/login-cards")
def login_cards(tenant_id: str, classroom_id: str, guardians: bool = False, p: Principal = Depends(TEACHER),
                s: Session = Depends(get_session)) -> list[dict]:
    """New access links for every student (printed login cards) and optionally their parents. Old links are
    revoked so a lost card stops working."""
    from eduflow.auth import revoke_links

    room = classroom(s, p, tenant_id, classroom_id)
    out = []
    for st in s.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                        .where(Enrollment.classroom_id == room.id, Student.deleted_at.is_(None)).order_by(Student.last_name)):
        revoke_links(s, "student", st.id)
        card = {"student_id": st.id, "name": st.display_name, "link": issue_portal_link(s, tenant_id, "student", st.id)}
        if guardians:
            card["guardians"] = []
            for g in s.scalars(select(Guardian).where(Guardian.student_id == st.id)):
                revoke_links(s, "guardian", g.id)
                card["guardians"].append({"guardian_id": g.id, "email": g.email,
                                          "link": issue_portal_link(s, tenant_id, "guardian", g.id)})
        out.append(card)
    audit.record(s, tenant_id, p.actor, "login_cards.issued", "classroom", room.id, students=len(out), guardians=guardians)
    return out


@router.get("/students/{student_id}/export")
def export_student(tenant_id: str, student_id: str, p: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    st = student_for(s, p, tenant_id, student_id)
    audit.record(s, tenant_id, p.actor, "student.exported", "student", st.id)
    return privacy.export_student(s, st)


@router.delete("/students/{student_id}")
def delete_student(tenant_id: str, student_id: str, reason: str = Query(min_length=3, max_length=300),
                   p: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    st = student_for(s, p, tenant_id, student_id)
    return privacy.delete_student(s, st, providers.store_for(get_settings()), p.actor, reason)


# ============================================================================================ curriculum
@router.get("/standards")
def standards(tenant_id: str, framework: str | None = None, grade: int | None = None, _: Principal = Depends(TEACHER),
              s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Standard).where((Standard.tenant_id.is_(None)) | (Standard.tenant_id == tenant_id))
    if framework:
        stmt = stmt.where(Standard.framework == framework)
    if grade:
        stmt = stmt.where(Standard.grade_level == grade)
    return [row_dict(x) for x in s.scalars(stmt.order_by(Standard.code))]


@router.post("/curriculum", status_code=202)
async def upload_curriculum(tenant_id: str, title: str = Form(..., min_length=2, max_length=300),
                            kind: str = Form(..., pattern="^(lesson_plan|standards|question_bank|rubric|prior_assessment|pacing_guide)$"),
                            subject: str = Form("math"), grade_level: int | None = Form(None),
                            license: str = Form(..., min_length=3, max_length=200), classroom_id: str | None = Form(None),
                            file: UploadFile = File(...), p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    """Only licensed or teacher-approved material: the uploader records the licence (or "teacher-approved")."""
    if classroom_id:
        classroom(s, p, tenant_id, classroom_id)
    elif rank(role_in(s, tenant_id, p)) < rank("school_admin") and tenant(s, tenant_id).kind != "individual":
        raise HTTPException(403, "organization-wide curriculum is added by school administrators")
    ext, data = await read_upload(file)
    doc = CurriculumDocument(tenant_id=tenant_id, classroom_id=classroom_id, title=title, kind=kind, subject=subject,
                             grade_level=grade_level, license=license, approved_by=p.email)
    s.add(doc)
    s.flush()
    doc.storage_key = providers.store_for(get_settings()).put(f"{tenant_id}/curriculum/{doc.id}/{safe_name(file.filename or 'doc')}", data)
    enqueue(s, tenant_id, "curriculum.ingest", "document_processing", key=f"curriculum:{doc.id}", document_id=doc.id, ext=ext)
    audit.record(s, tenant_id, p.actor, "curriculum.uploaded", "curriculum_document", doc.id, license=license)
    return {"id": doc.id, "status": doc.status}


@router.get("/curriculum")
def list_curriculum(tenant_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    rooms = visible_classroom_ids(s, tenant_id, p)
    rows = s.scalars(select(CurriculumDocument).where(CurriculumDocument.tenant_id == tenant_id,
                                                      (CurriculumDocument.classroom_id.is_(None)) | (CurriculumDocument.classroom_id.in_(rooms or [""]))))
    return [row_dict(d) for d in rows]


class RubricIn(BaseModel):
    title: str = Field(min_length=2, max_length=300)
    criteria: list[dict] = Field(min_length=1, max_length=12)


@router.post("/rubrics", status_code=201)
def create_rubric(tenant_id: str, body: RubricIn, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    for c in body.criteria:
        if not c.get("id") or not c.get("description") or float(c.get("points", 0)) <= 0:
            raise HTTPException(422, "each criterion needs id, description and points")
    r = Rubric(tenant_id=tenant_id, title=body.title, criteria=body.criteria, approved_by=p.email)
    s.add(r)
    s.flush()
    return row_dict(r)


@router.get("/rubrics")
def list_rubrics(tenant_id: str, _: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(r) for r in s.scalars(select(Rubric).where(Rubric.tenant_id == tenant_id))]


# ============================================================================================ assignments
class QuestionIn(BaseModel):
    kind: str = Field(pattern="^(mc|tf|fill|math|short|essay|diagram|code)$")
    prompt: str = Field(min_length=1, max_length=4000)
    options: list[str] = Field(default_factory=list, max_length=5)
    points: float = Field(default=1, gt=0, le=100)
    answer_key: dict = Field(default_factory=dict)
    rubric_id: str | None = None
    tests: list[dict] = Field(default_factory=list, max_length=30)
    topics: list[str] = Field(default_factory=list, max_length=5)
    standard_codes: list[str] = Field(default_factory=list, max_length=5)
    explanation: str | None = Field(default=None, max_length=4000)


class AssignmentIn(BaseModel):
    title: str = Field(min_length=2, max_length=300)
    kind: str = Field(default="homework", pattern="^(test|quiz|homework|practice)$")
    graded: bool = True
    mode: str = Field(default="paper", pattern="^(paper|digital)$")
    opens_at: datetime | None = None
    due_at: datetime | None = None
    assigned_student_ids: list[str] = Field(default_factory=list)
    baseline_minutes: float | None = Field(default=None, gt=0, le=120)
    questions: list[QuestionIn] = Field(min_length=1, max_length=100)


def _check_question(q_: QuestionIn) -> None:
    k = q_.answer_key
    if q_.kind == "mc" and (len(q_.options) < 2 or str(k.get("answer", "")).upper() not in "ABCDE"[: len(q_.options)]):
        raise HTTPException(422, "multiple choice needs options and a key letter")
    if q_.kind == "tf" and str(k.get("answer", "")).lower() not in ("true", "false"):
        raise HTTPException(422, "true/false needs a true or false key")
    if q_.kind in ("fill", "math") and not str(k.get("answer", "")).strip():
        raise HTTPException(422, f"{q_.kind} questions need an answer key")
    if q_.kind == "code" and not all("call" in t and "expected" in t for t in q_.tests):
        raise HTTPException(422, "code questions need tests with call and expected")


@router.post("/classrooms/{classroom_id}/assignments", status_code=201)
def create_assignment(tenant_id: str, classroom_id: str, body: AssignmentIn, p: Principal = Depends(TEACHER),
                      s: Session = Depends(get_session)) -> dict:
    room = classroom(s, p, tenant_id, classroom_id)
    t = tenant(s, tenant_id)
    if t.plan == "free":
        month = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        n = s.scalar(select(func.count(Assignment.id)).where(Assignment.tenant_id == tenant_id, Assignment.created_at >= month,
                                                             Assignment.graded.is_(True), Assignment.source == "teacher")) or 0
        plans.check_monthly(s, t, "graded_per_month", n)
    for q_ in body.questions:
        _check_question(q_)
        if q_.rubric_id:
            owned(s.get(Rubric, q_.rubric_id), tenant_id, "rubric")
    enrolled = set(s.scalars(select(Enrollment.student_id).where(Enrollment.classroom_id == room.id)))
    if set(body.assigned_student_ids) - enrolled:
        raise HTTPException(422, "assigned students must be enrolled in the classroom")
    a = Assignment(tenant_id=tenant_id, classroom_id=room.id, created_by=p.email,
                   **body.model_dump(exclude={"questions"}), total_points=sum(q_.points for q_ in body.questions))
    s.add(a)
    s.flush()
    for i, q_ in enumerate(body.questions, start=1):
        s.add(Question(tenant_id=tenant_id, assignment_id=a.id, number=i, **q_.model_dump()))
    audit.record(s, tenant_id, p.actor, "assignment.created", "assignment", a.id, questions=len(body.questions))
    return {"id": a.id, "total_points": a.total_points}


@router.get("/classrooms/{classroom_id}/assignments")
def list_assignments(tenant_id: str, classroom_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    room = classroom(s, p, tenant_id, classroom_id)
    out = []
    for a in s.scalars(select(Assignment).where(Assignment.classroom_id == room.id).order_by(Assignment.created_at.desc())):
        counts = dict(s.execute(select(Submission.status, func.count()).where(Submission.assignment_id == a.id)
                                .group_by(Submission.status)).all())
        out.append({**row_dict(a), "submissions": counts})
    return out


@router.get("/assignments/{assignment_id}")
def get_assignment(tenant_id: str, assignment_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    a = assignment_for(s, p, tenant_id, assignment_id)
    qs = s.scalars(select(Question).where(Question.assignment_id == a.id).order_by(Question.number))
    return {**row_dict(a), "questions": [row_dict(x) for x in qs]}


@router.post("/assignments/{assignment_id}/publish")
def publish(tenant_id: str, assignment_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    a = assignment_for(s, p, tenant_id, assignment_id)
    a.status = "published"
    a.opens_at = a.opens_at or utcnow()
    audit.record(s, tenant_id, p.actor, "assignment.published", "assignment", a.id)
    return {"id": a.id, "status": a.status}


@router.post("/assignments/{assignment_id}/close")
def close(tenant_id: str, assignment_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    a = assignment_for(s, p, tenant_id, assignment_id)
    a.status = "closed"
    return {"id": a.id, "status": a.status}


@router.get("/assignments/{assignment_id}/answer-sheets")
def answer_sheets(tenant_id: str, assignment_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> Response:
    """Printable answer sheets: one per student, with corner markers and a signed code (no grading on the sheet)."""
    a = assignment_for(s, p, tenant_id, assignment_id)
    room = s.get(Classroom, a.classroom_id)
    students = list(s.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                              .where(Enrollment.classroom_id == room.id, Student.deleted_at.is_(None)).order_by(Student.last_name)))
    if a.assigned_student_ids:
        students = [x for x in students if x.id in a.assigned_student_ids]
    if not students:
        raise HTTPException(409, "no students to print sheets for")
    qs = list(s.scalars(select(Question).where(Question.assignment_id == a.id).order_by(Question.number)))
    t = tenant(s, tenant_id)
    pdf = answersheet.render_sheets(get_settings().portal_secret, a, students, qs, a.title, t.branding.get("display_name", t.name))
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="answer-sheets-{a.id}.pdf"'})


# ============================================================================================ uploads & review
@router.post("/assignments/{assignment_id}/uploads", status_code=202)
async def upload_work(tenant_id: str, assignment_id: str, file: UploadFile = File(...), student_id: str | None = Form(None),
                      p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    """A scanned stack of answer sheets (PDF), or a photo/scan of one student's work (pass student_id)."""
    a = assignment_for(s, p, tenant_id, assignment_id)
    if student_id:
        student_for(s, p, tenant_id, student_id)
    ext, data = await read_upload(file)
    if ext not in (".pdf", ".png", ".jpg", ".jpeg"):
        raise HTTPException(422, "upload a PDF scan or a photo")
    batch = uuid.uuid4().hex
    key = providers.store_for(get_settings()).put(f"{tenant_id}/uploads/{batch}{ext}", data)
    enqueue(s, tenant_id, "submission.process", "document_processing", key=f"upload:{batch}", document_key=key, ext=ext,
            assignment_id=a.id, student_id=student_id, batch_id=batch, source="scan" if ext == ".pdf" else "photo")
    audit.record(s, tenant_id, p.actor, "work.uploaded", "assignment", a.id, batch=batch)
    return {"batch_id": batch, "status": "processing"}


def _answer_view(s: Session, a: StudentAnswer, q_: Question) -> dict:
    return {"answer_id": a.id, "question": q_.number, "kind": q_.kind, "prompt": q_.prompt, "points": q_.points,
            "response": a.response, "extracted_response": a.extracted_response,
            "extraction_confidence": a.extraction_confidence, "has_crop": bool(a.crop_key), "method": a.method,
            "proposed_points": a.proposed_points, "confidence": a.confidence, "rationale": a.rationale,
            "evidence": a.evidence, "error_tags": a.error_tags, "feedback_proposed": a.feedback_proposed,
            "needs_review": a.needs_review, "review_reasons": a.review_reasons, "approved_points": a.approved_points,
            "feedback_approved": a.feedback_approved, "overridden": a.overridden}


@router.get("/classrooms/{classroom_id}/review")
def review_queue(tenant_id: str, classroom_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    """Answers routed to the teacher, oldest first, grouped by submission."""
    room = classroom(s, p, tenant_id, classroom_id)
    rows = s.execute(select(StudentAnswer, Question, Submission, Assignment)
                     .join(Question, Question.id == StudentAnswer.question_id)
                     .join(Submission, Submission.id == StudentAnswer.submission_id)
                     .join(Assignment, Assignment.id == Submission.assignment_id)
                     .where(Assignment.classroom_id == room.id, StudentAnswer.needs_review.is_(True),
                            StudentAnswer.approved_points.is_(None))
                     .order_by(Submission.created_at, Question.number).limit(500)).all()
    names = {st.id: st.display_name for st in s.scalars(select(Student).where(Student.id.in_({r[2].student_id for r in rows if r[2].student_id} or {""})))}
    return [{**_answer_view(s, a, q_), "submission_id": sub.id, "assignment": asg.title,
             "student": names.get(sub.student_id, "unmatched")} for a, q_, sub, asg in rows]


@router.get("/submissions/{submission_id}")
def get_submission(tenant_id: str, submission_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    sub = owned(s.get(Submission, submission_id), tenant_id, "submission")
    a = assignment_for(s, p, tenant_id, sub.assignment_id)
    rows = s.execute(select(StudentAnswer, Question).join(Question, Question.id == StudentAnswer.question_id)
                     .where(StudentAnswer.submission_id == sub.id).order_by(Question.number)).all()
    st = s.get(Student, sub.student_id) if sub.student_id else None
    return {**row_dict(sub, "document_key", "page_keys"), "assignment": a.title, "total_points": a.total_points,
            "student": st.display_name if st else None, "pages": len(sub.page_keys or []),
            "answers": [_answer_view(s, x, q_) for x, q_ in rows]}


@router.get("/answers/{answer_id}/crop")
def answer_crop(tenant_id: str, answer_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> Response:
    a = owned(s.get(StudentAnswer, answer_id), tenant_id, "answer")
    sub = s.get(Submission, a.submission_id)
    assignment_for(s, p, tenant_id, sub.assignment_id)
    if not a.crop_key:
        raise HTTPException(404, "no image for this answer")
    return Response(providers.store_for(get_settings()).get(a.crop_key), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@router.get("/submissions/{submission_id}/pages/{n}")
def submission_page(tenant_id: str, submission_id: str, n: int, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> Response:
    sub = owned(s.get(Submission, submission_id), tenant_id, "submission")
    assignment_for(s, p, tenant_id, sub.assignment_id)
    keys = sorted(sub.page_keys or [])
    if not 0 <= n < len(keys):
        raise HTTPException(404, "page not found")
    return Response(providers.store_for(get_settings()).get(keys[n]), media_type="image/png", headers={"Cache-Control": "no-store"})


class DecisionIn(BaseModel):
    points: float = Field(ge=0)
    feedback: str | None = Field(default=None, max_length=2000)
    corrected_response: str | None = Field(default=None, max_length=4000)  # the teacher's reading of the handwriting
    reason: str | None = Field(default=None, max_length=500)  # required when changing the proposal


@router.post("/answers/{answer_id}/decision")
def decide_answer(tenant_id: str, answer_id: str, body: DecisionIn, p: Principal = Depends(TEACHER),
                  s: Session = Depends(get_session)) -> dict:
    """The teacher's grade for one answer (grade.approve / grade.override are human-only)."""
    a = owned(s.get(StudentAnswer, answer_id), tenant_id, "answer")
    sub = s.get(Submission, a.submission_id)
    assignment_for(s, p, tenant_id, sub.assignment_id)
    if sub.status == "released":
        raise HTTPException(409, "already released; use a regrade (reopen) first")
    q_ = s.get(Question, a.question_id)
    if body.points > q_.points + 1e-9:
        raise HTTPException(422, f"at most {q_.points} points")
    changed = a.proposed_points is None or abs(body.points - a.proposed_points) > 1e-9
    previous = a.approved_points if a.approved_points is not None else a.proposed_points
    if changed and not (body.reason and body.reason.strip()) and a.proposed_points is not None:
        raise HTTPException(422, "give a short reason when you change the proposed grade")
    if body.corrected_response is not None:
        a.response = body.corrected_response
    if changed or (a.approved_points is not None and abs(a.approved_points - body.points) > 1e-9):
        s.add(GradeOverride(tenant_id=tenant_id, answer_id=a.id, from_points=previous, to_points=body.points,
                            reason=(body.reason or "teacher grade").strip(), by=p.email))
    a.approved_points, a.overridden, a.approved_by = body.points, changed, p.email
    a.feedback_approved = body.feedback if body.feedback is not None else a.feedback_proposed
    a.needs_review = False
    audit.record(s, tenant_id, p.actor, "grade.overridden" if changed else "grade.confirmed", "answer", a.id)
    return _answer_view(s, a, q_)


class ApproveIn(BaseModel):
    review_seconds: float = Field(default=0, ge=0, le=36000)  # teacher time spent reviewing (pilot metric)


@router.post("/submissions/{submission_id}/approve")
def approve_submission(tenant_id: str, submission_id: str, body: ApproveIn, p: Principal = Depends(TEACHER),
                       s: Session = Depends(get_session)) -> dict:
    """Approve the paper: answers not yet decided keep their proposed points. Refused while any answer still needs
    review, so an uncertain proposal can never be approved by accident."""
    sub = owned(s.get(Submission, submission_id), tenant_id, "submission")
    a = assignment_for(s, p, tenant_id, sub.assignment_id)
    if not sub.student_id:
        raise HTTPException(409, "match the student first")
    if sub.status not in ("proposed", "in_review", "approved"):
        raise HTTPException(409, f"the submission is {sub.status}")
    answers = list(s.scalars(select(StudentAnswer).where(StudentAnswer.submission_id == sub.id)))
    waiting = [x for x in answers if x.needs_review and x.approved_points is None]
    if waiting:
        raise HTTPException(409, f"{len(waiting)} answer(s) still need your review")
    for x in answers:
        if x.approved_points is None:
            x.approved_points, x.approved_by = x.proposed_points or 0.0, p.email
            x.feedback_approved = x.feedback_proposed
    sub.approved_score = round(sum(x.approved_points for x in answers), 2)
    sub.approved_by, sub.approved_at, sub.status = p.email, utcnow(), "approved"
    sub.review_seconds = (sub.review_seconds or 0) + body.review_seconds
    enqueue(s, tenant_id, "analytics.update", "analytics", key=f"analytics:{sub.id}:{sub.approved_at.isoformat()}",
            student_id=sub.student_id, submission_id=sub.id)
    audit.record(s, tenant_id, p.actor, "grade.approved", "submission", sub.id, score=sub.approved_score, out_of=a.total_points)
    return {"id": sub.id, "approved_score": sub.approved_score, "out_of": a.total_points}


@router.post("/assignments/{assignment_id}/approve-ready")
def approve_ready(tenant_id: str, assignment_id: str, body: ApproveIn, p: Principal = Depends(TEACHER),
                  s: Session = Depends(get_session)) -> dict:
    """Approve every matched paper of the assignment that has nothing left to review. ``review_seconds`` is the
    teacher's total time for the batch, shared across the papers approved."""
    a = assignment_for(s, p, tenant_id, assignment_id)
    subs = list(s.scalars(select(Submission).where(Submission.assignment_id == a.id, Submission.student_id.is_not(None),
                                                   Submission.status.in_(["proposed", "in_review"]))))
    ready = [x for x in subs if not s.scalar(select(StudentAnswer.id).where(
        StudentAnswer.submission_id == x.id, StudentAnswer.needs_review.is_(True), StudentAnswer.approved_points.is_(None)))]
    share = body.review_seconds / len(ready) if ready else 0
    for x in ready:
        approve_submission(tenant_id, x.id, ApproveIn(review_seconds=share), p, s)
    return {"approved": len(ready), "waiting": len(subs) - len(ready)}


@router.post("/submissions/{submission_id}/reopen")
def reopen(tenant_id: str, submission_id: str, reason: str = Query(min_length=3, max_length=300), p: Principal = Depends(TEACHER),
           s: Session = Depends(get_session)) -> dict:
    sub = owned(s.get(Submission, submission_id), tenant_id, "submission")
    assignment_for(s, p, tenant_id, sub.assignment_id)
    if sub.status not in ("approved", "released"):
        raise HTTPException(409, "only approved or released work can be reopened")
    sub.status = "in_review"
    audit.record(s, tenant_id, p.actor, "grade.reopened", "submission", sub.id, reason=reason)
    return {"id": sub.id, "status": sub.status}


@router.post("/submissions/{submission_id}/match")
def match(tenant_id: str, submission_id: str, student_id: str = Query(...), p: Principal = Depends(TEACHER),
          s: Session = Depends(get_session)) -> dict:
    """The teacher names the student for a page the platform could not match (student.match is human-only)."""
    sub = owned(s.get(Submission, submission_id), tenant_id, "submission")
    a = assignment_for(s, p, tenant_id, sub.assignment_id)
    st = student_for(s, p, tenant_id, student_id)
    if not s.scalar(select(Enrollment.id).where(Enrollment.classroom_id == a.classroom_id, Enrollment.student_id == st.id)):
        raise HTTPException(422, "the student is not in this class")
    sub.student_id, sub.match_method, sub.status = st.id, "teacher", "processing"
    enqueue(s, tenant_id, "submission.process", "document_processing", key=f"rematch:{sub.id}",
            document_key=sorted(sub.page_keys)[0], ext=".png", assignment_id=a.id, student_id=st.id,
            batch_id=sub.batch_id or sub.id, source="scan")
    audit.record(s, tenant_id, p.actor, "student.matched", "submission", sub.id)
    return {"id": sub.id, "student_id": st.id}


class ReleaseIn(BaseModel):
    submission_ids: list[str] | None = None  # default: every approved paper of the assignment
    lms_passback: bool = False


@router.post("/assignments/{assignment_id}/release", status_code=202)
def release(tenant_id: str, assignment_id: str, body: ReleaseIn, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    a = assignment_for(s, p, tenant_id, assignment_id)
    approved = list(s.scalars(select(Submission.id).where(Submission.assignment_id == a.id, Submission.status == "approved")))
    ids = [x for x in (body.submission_ids or approved) if x in approved]
    if not ids:
        raise HTTPException(409, "no approved papers to release")
    if body.lms_passback:
        plans.require(tenant(s, tenant_id), "lms")
    appr = human_approval(s, tenant_id, "grade.release", f"Release {len(ids)} grade(s) for {a.title}", p,
                          {"submission_ids": ids, "lms_passback": body.lms_passback}, classroom_id=a.classroom_id)
    enqueue(s, tenant_id, "grades.release", "orchestrator", key=f"release:{appr.id}", submission_ids=ids,
            approval_id=appr.id, lms_passback=body.lms_passback)
    return {"releasing": len(ids), "approval_id": appr.id}


@router.get("/classrooms/{classroom_id}/gradebook")
def gradebook(tenant_id: str, classroom_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    room = classroom(s, p, tenant_id, classroom_id)
    assignments = list(s.scalars(select(Assignment).where(Assignment.classroom_id == room.id, Assignment.graded.is_(True))
                                 .order_by(Assignment.created_at)))
    subs = {(x.student_id, x.assignment_id): x for x in s.scalars(select(Submission).where(
        Submission.assignment_id.in_([a.id for a in assignments] or [""]), Submission.student_id.is_not(None)))}
    rows = []
    for st in s.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                        .where(Enrollment.classroom_id == room.id, Student.deleted_at.is_(None)).order_by(Student.last_name)):
        cells = {}
        for a in assignments:
            x = subs.get((st.id, a.id))
            cells[a.id] = None if x is None else {"status": x.status, "score": x.approved_score, "proposed": x.proposed_score,
                                                  "late": x.late}
        rows.append({"student_id": st.id, "name": st.display_name, "grade": analytics.current_grade(s, st.id, room.id), "cells": cells})
    return {"assignments": [{"id": a.id, "title": a.title, "total_points": a.total_points, "kind": a.kind} for a in assignments],
            "rows": rows}


@router.get("/assignments/{assignment_id}/unmatched")
def unmatched(tenant_id: str, assignment_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    a = assignment_for(s, p, tenant_id, assignment_id)
    return [{"submission_id": x.id, "pages": len(x.page_keys or []), "problem": (x.extraction or {}).get("problem"),
             "status": x.status} for x in s.scalars(select(Submission).where(Submission.assignment_id == a.id,
                                                                            Submission.status.in_(["needs_match", "unreadable", "held"])))]


# ---------------------------------------------------------------------------------------------- wiring
from eduflow import api_insights, portal  # noqa: E402  (routers that use this module's helpers)

app.include_router(router)
app.include_router(api_insights.router, dependencies=[Depends(current_principal)])
app.include_router(api_insights.platform)
app.include_router(api_insights.public)
app.include_router(portal.router)
