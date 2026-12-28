import io
import os
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from eduflow import providers
from eduflow.config import get_settings
from eduflow.db import init_db, session_scope
from eduflow.models import Job, JobStatus, utcnow
from eduflow.worker import run_until_idle

# CI also runs the suite against PostgreSQL with pgvector: set EDUFLOW_TEST_DATABASE_URL.
PG_URL = os.environ.get("EDUFLOW_TEST_DATABASE_URL")
ADMIN, OWNER, TEACHER, TEACHER2, DISTRICT = ("ops@platform.test", "principal@school.test", "rivera@school.test",
                                             "chen@school.test", "admin@district.test")
DPI = 150


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    db_url = PG_URL or f"sqlite:///{tmp_path}/test.db"
    for k, v in {"DATABASE_URL": db_url, "DOCUMENT_STORE_PATH": str(tmp_path / "docs"), "LLM_PROVIDER": "fake",
                 "MAIL_PROVIDER": "fake", "OCR_PROVIDER": "fake", "LMS_PROVIDER": "fake", "CODE_RUNNER": "local",
                 "JOB_BACKOFF_BASE_SECONDS": "0", "FAKE_STATE_DIR": str(tmp_path / "fake"), "PLATFORM_ADMINS": ADMIN,
                 "AUTH_MODE": "dev", "ENVIRONMENT": "development", "RATE_LIMIT_PER_MINUTE": "100000",
                 "MANAGEMENT_TOKEN": "test-management-token-0123456789abcdef"}.items():
        monkeypatch.setenv(f"EDUFLOW_{k}", v)
    get_settings.cache_clear()
    providers.reset_fakes()
    if PG_URL:
        from eduflow.db import Base, get_engine

        engine = get_engine(PG_URL)
        with engine.begin() as c:
            c.exec_driver_sql("DROP SCHEMA public CASCADE; CREATE SCHEMA public; CREATE EXTENSION IF NOT EXISTS vector")
        Base.metadata.create_all(engine)
    else:
        init_db(db_url)
    yield
    get_settings.cache_clear()


def drain(rounds: int = 40) -> None:
    """Run the queue to completion, making rescheduled jobs due immediately."""
    for _ in range(rounds):
        with session_scope() as s:
            for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                j.next_run_at = utcnow()
        if run_until_idle() == 0:
            return


def dead_jobs() -> list:
    with session_scope() as s:
        return [(j.type, j.last_error) for j in s.scalars(select(Job).where(Job.status == JobStatus.dead))]


class Api:
    def __init__(self, app=None):
        from eduflow.api import app as staff

        self.c = TestClient(app or staff)

    def __call__(self, method, path, who=None, token=None, expect=None, **kw):
        headers = kw.pop("headers", {})
        if who:
            headers["X-User-Email"] = who
        if token:
            headers["X-Portal-Token"] = token
        r = self.c.request(method, path, headers=headers, **kw)
        if expect is not None:
            assert r.status_code == expect, (r.status_code, r.text)
        elif r.status_code >= 400:
            raise AssertionError(f"{method} {path} -> {r.status_code}: {r.text}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r


@pytest.fixture
def api():
    return Api()


STUDENTS = [("Ava", "Lopez"), ("Ben", "Okafor"), ("Cara", "Nguyen"), ("Dev", "Patel"), ("Eli", "Moreau"), ("Fay", "Kim"),
            ("Gus", "Silva"), ("Hana", "Ito"), ("Ian", "Reed"), ("Jo", "Baker"), ("Kai", "Haddad"), ("Lia", "Rossi")]

QUESTIONS = [
    {"kind": "mc", "prompt": "Which is equal to 3/4?", "options": ["0.75", "0.34", "1.25", "0.43"], "answer_key": {"answer": "A"},
     "topics": ["fractions"], "standard_codes": ["5.NF.A.1"], "explanation": "3 divided by 4 is 0.75."},
    {"kind": "tf", "prompt": "A square is a rectangle.", "answer_key": {"answer": "true"}, "topics": ["geometry"]},
    {"kind": "mc", "prompt": "Solve 2x + 3 = 11", "options": ["x = 3", "x = 4", "x = 7", "x = 5"], "answer_key": {"answer": "B"},
     "topics": ["algebra"], "standard_codes": ["8.EE.C.7"]},
    {"kind": "math", "prompt": "Solve for x: 3x - 5 = 10", "answer_key": {"answer": "5", "partial": {"sign_error": 0.5}},
     "points": 2, "topics": ["algebra"], "standard_codes": ["8.EE.C.7"], "explanation": "Add 5, then divide by 3."},
    {"kind": "short", "prompt": "Explain why 1/2 + 1/3 is not 2/5.", "points": 2, "topics": ["fractions"],
     "answer_key": {"rubric": [{"id": "denominators", "description": "Explains denominators must be common before adding", "points": 1},
                               {"id": "result", "description": "Finds the correct result five sixths", "points": 1}]}},
]


@pytest.fixture
def school(api):
    """A school with a data-processing agreement and COPPA authorization, a teacher, a class of 12 and an assignment."""
    T = api("POST", "/tenants", ADMIN, json={"name": "Lakeside Middle School", "slug": "lakeside", "kind": "school",
                                             "plan": "school_mid", "owner_email": OWNER,
                                             "contract": {"students": 900, "pages": 20000, "monthly_usd": 1500}})["id"]
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": TEACHER, "role": "teacher"})
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": TEACHER2, "role": "teacher"})
    for kind in ("dpa", "coppa_school_authorization"):
        api("POST", f"/tenants/{T}/agreements", OWNER, json={"kind": kind, "counterparty": "Lakeside Middle School",
                                                             "signed_by": "Principal Grant", "signed_on": "2026-08-01"})
    C = api("POST", f"/tenants/{T}/classrooms", TEACHER, json={"name": "Math 8 - Period 2", "grade_level": 8})["id"]
    ids = []
    for first, last in STUDENTS:
        ids.append(api("POST", f"/tenants/{T}/classrooms/{C}/students", TEACHER,
                       json={"first_name": first, "last_name": last, "external_id": f"S-{first}"})["id"])
    api("POST", f"/tenants/{T}/students/{ids[0]}/guardians", TEACHER,
        json={"name": "Maria Lopez", "email": "maria.lopez@example.com", "locale": "es"})
    A = api("POST", f"/tenants/{T}/classrooms/{C}/assignments", TEACHER,
            json={"title": "Unit 3 Quiz", "kind": "quiz", "baseline_minutes": 4, "questions": QUESTIONS})["id"]
    api("POST", f"/tenants/{T}/assignments/{A}/publish", TEACHER)
    return {"tenant": T, "classroom": C, "students": ids, "assignment": A}


def questions_of(api, school, assignment=None, who=TEACHER):
    a = api("GET", f"/tenants/{school['tenant']}/assignments/{assignment or school['assignment']}", who)
    return [SimpleNamespace(**q) for q in a["questions"]]


def filled_sheets(api, school, answers: list[dict], assignment=None, who=TEACHER) -> bytes:
    """Print the class's answer sheets, then mark them like students would: ``answers[i]`` maps question number to a
    bubble letter (mc/tf) or ``"ink"`` (writes in the box). Returns a scanned-looking multi-page PDF."""
    import pypdfium2 as pdfium

    from eduflow.services import answersheet

    aid = assignment or school["assignment"]
    pdf = api("GET", f"/tenants/{school['tenant']}/assignments/{aid}/answer-sheets", who).content
    rows = {r.number: r for page in answersheet.layout(questions_of(api, school, aid, who)) for r in page}
    doc = pdfium.PdfDocument(pdf)
    images = []
    for i in range(len(doc)):
        img = doc[i].render(scale=DPI / 72, grayscale=True).to_numpy()
        img = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        for number, value in (answers[i] if i < len(answers) else {}).items():
            row = rows[number]
            if value == "ink":
                x0, y0, x1, y1 = row.box()
                k = DPI / 72
                cv2.putText(img, "x = 5", (int((x0 + 8) * k), int((y1 - 6) * k)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, 0, 2)
            else:
                cx, cy = answersheet.bubble_pixel(row, value, DPI)
                cv2.circle(img, (cx, cy), int(answersheet.BUBBLE_R * DPI / 72) - 2, 0, -1)
        noise = np.random.default_rng(i).normal(0, 6, img.shape)
        images.append(Image.fromarray(np.clip(img.astype(float) + noise, 0, 255).astype(np.uint8)))
    doc.close()
    buf = io.BytesIO()
    images[0].save(buf, format="PDF", save_all=True, append_images=images[1:], resolution=DPI)
    return buf.getvalue()


def portal_token(tenant, kind, subject_id):
    from eduflow.auth import issue_portal_link

    with session_scope() as s:
        return issue_portal_link(s, tenant, kind, subject_id).split("#t=")[1]


def upload(api, school, pdf: bytes, who=TEACHER, assignment=None):
    out = api("POST", f"/tenants/{school['tenant']}/assignments/{assignment or school['assignment']}/uploads", who,
              files={"file": ("scan.pdf", io.BytesIO(pdf), "application/pdf")})
    drain()
    return out
