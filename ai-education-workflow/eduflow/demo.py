"""``eduflow-demo``: the section 03 workflow end to end on this machine, with stand-in AI, OCR, mail and LMS.

Creates a school, a class of 28, a quiz; prints the answer sheets, "scans" them filled in like students would,
runs the agents, approves as the teacher, releases, then generates targeted practice, tutors one student and
releases weekly reports. Output files go to ./data/demo/. Figures printed here come from simulated data: they show
the mechanics, not measured results.
"""

from __future__ import annotations

import io
import os
import random
import sys
from pathlib import Path

OUT = Path("data/demo")


def _fill(pdf: bytes, questions: list, picks: list[dict], dpi: int = 150) -> bytes:
    import cv2
    import numpy as np
    import pypdfium2 as pdfium
    from PIL import Image

    from eduflow.services import answersheet

    rows = {r.number: r for page in answersheet.layout(questions) for r in page}
    doc = pdfium.PdfDocument(pdf)
    images = []
    for i in range(len(doc)):
        img = doc[i].render(scale=dpi / 72, grayscale=True).to_numpy()
        img = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        for number, value in picks[i].items():
            row = rows[number]
            if value == "ink":
                x0, _, _, y1 = row.box()
                k = dpi / 72
                cv2.putText(img, "answer", (int((x0 + 8) * k), int((y1 - 6) * k)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, 0, 2)
            else:
                for letter in value:  # "AB": a double mark
                    cv2.circle(img, answersheet.bubble_pixel(row, letter, dpi), int(answersheet.BUBBLE_R * dpi / 72) - 2, 0, -1)
        noisy = np.clip(img.astype(float) + np.random.default_rng(i).normal(0, 6, img.shape), 0, 255).astype(np.uint8)
        images.append(Image.fromarray(noisy))
    doc.close()
    buf = io.BytesIO()
    images[0].save(buf, format="PDF", save_all=True, append_images=images[1:], resolution=dpi)
    return buf.getvalue()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    db = OUT / "demo.db"
    db.unlink(missing_ok=True)
    os.environ.update({"EDUFLOW_DATABASE_URL": f"sqlite:///{db}", "EDUFLOW_DOCUMENT_STORE_PATH": str(OUT / "documents"),
                       "EDUFLOW_FAKE_STATE_DIR": str(OUT / "fake"), "EDUFLOW_PLATFORM_ADMINS": "ops@example.com",
                       "EDUFLOW_AUTH_MODE": "dev", "EDUFLOW_ENVIRONMENT": "development", "EDUFLOW_JOB_BACKOFF_BASE_SECONDS": "0"})
    from types import SimpleNamespace

    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from eduflow import providers
    from eduflow.api import app
    from eduflow.config import get_settings
    from eduflow.db import session_scope
    from eduflow.models import Job, JobStatus, Submission, utcnow
    from eduflow.services.ocr import FakeOCR
    from eduflow.worker import run_until_idle

    get_settings.cache_clear()
    rnd = random.Random(7)
    teacher, principal = "rivera@lakeside.example", "principal@lakeside.example"

    with TestClient(app) as c:
        import logging

        logging.getLogger().setLevel(logging.WARNING)  # keep the demo's output readable

        def call(method, path, who=teacher, **kw):
            r = c.request(method, path, headers={"X-User-Email": who}, **kw)
            if r.status_code >= 400:
                raise SystemExit(f"{method} {path}: {r.status_code} {r.text}")
            return r.json() if r.headers.get("content-type", "").startswith("application/json") else r

        def drain():
            for _ in range(40):
                with session_scope() as s:
                    for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                        j.next_run_at = utcnow()
                if run_until_idle() == 0:
                    return

        T = call("POST", "/tenants", "ops@example.com", json={"name": "Lakeside Middle School", "slug": "lakeside", "kind": "school",
                                                              "plan": "school_mid", "owner_email": principal,
                                                              "contract": {"students": 900, "monthly_usd": 1500}})["id"]
        call("PUT", f"/tenants/{T}/members", principal, json={"email": teacher, "role": "teacher"})
        for kind in ("dpa", "coppa_school_authorization"):
            call("POST", f"/tenants/{T}/agreements", principal, json={"kind": kind, "counterparty": "Lakeside Middle School",
                                                                      "signed_by": "Principal Grant", "signed_on": "2026-08-01"})
        C = call("POST", f"/tenants/{T}/classrooms", json={"name": "Math 8 - Period 2", "grade_level": 8})["id"]
        roster = "first_name,last_name,guardian_name,guardian_email,locale\n" + "\n".join(
            f"Student{i:02d},Demo,Parent {i},parent{i:02d}@example.com,{'es' if i % 4 == 0 else 'en'}" for i in range(28))
        call("POST", f"/tenants/{T}/classrooms/{C}/roster", files={"file": ("roster.csv", io.BytesIO(roster.encode()), "text/csv")})
        questions = [
            {"kind": "mc", "prompt": "Which is equal to 3/4?", "options": ["0.75", "0.34", "1.25", "0.43"], "answer_key": {"answer": "A"},
             "topics": ["fractions"]},
            {"kind": "tf", "prompt": "A square is a rectangle.", "answer_key": {"answer": "true"}, "topics": ["geometry"]},
            {"kind": "mc", "prompt": "Solve 2x + 3 = 11", "options": ["x = 3", "x = 4", "x = 7", "x = 5"], "answer_key": {"answer": "B"},
             "topics": ["algebra"]},
            {"kind": "mc", "prompt": "Slope of y = -2x + 1?", "options": ["2", "-2", "1", "1/2"], "answer_key": {"answer": "B"},
             "topics": ["algebra"]},
            {"kind": "math", "prompt": "Solve for x: 3x - 5 = 10", "answer_key": {"answer": "5", "partial": {"sign_error": 0.5}},
             "points": 2, "topics": ["algebra"]},
        ]
        A = call("POST", f"/tenants/{T}/classrooms/{C}/assignments", json={"title": "Unit 3 Quiz", "kind": "quiz", "baseline_minutes": 4,
                                                                          "questions": questions})["id"]
        call("POST", f"/tenants/{T}/assignments/{A}/publish")
        sheets = call("GET", f"/tenants/{T}/assignments/{A}/answer-sheets").content
        (OUT / "answer-sheets.pdf").write_bytes(sheets)
        qs = [SimpleNamespace(**q) for q in call("GET", f"/tenants/{T}/assignments/{A}")["questions"]]
        picks = [{1: rnd.choice("AAAB"), 2: rnd.choice("TTF"), 3: rnd.choice("BBBA"), 4: rnd.choice("BBAC"), 5: "ink"} for _ in range(28)]
        picks[3][3] = ""  # one blank answer
        picks[8][1] = picks[17][4] = "AB"  # two double marks: the teacher decides
        FakeOCR.script = {5: ("5", 0.95)}
        scan = _fill(sheets, qs, picks)
        (OUT / "scanned-stack.pdf").write_bytes(scan)
        call("POST", f"/tenants/{T}/assignments/{A}/uploads", files={"file": ("scan.pdf", io.BytesIO(scan), "application/pdf")})
        drain()
        queue = call("GET", f"/tenants/{T}/classrooms/{C}/review")
        print(f"1-6  28 sheets scanned and matched; {28 * 5 - len(queue)} answers proposed with high confidence, "
              f"{len(queue)} routed to the teacher")
        for item in queue:
            call("POST", f"/tenants/{T}/answers/{item['answer_id']}/decision", json={"points": item["proposed_points"] or 0})
        with session_scope() as s:
            ids = [x.id for x in s.scalars(select(Submission).where(Submission.assignment_id == A))]
        for x in ids:
            call("POST", f"/tenants/{T}/submissions/{x}/approve", json={"review_seconds": 50})
        call("POST", f"/tenants/{T}/assignments/{A}/release", json={})
        drain()
        dash = call("GET", f"/tenants/{T}/classrooms/{C}/dashboard")
        print(f"7-9  teacher approved and released; class average {dash['class_average']}%, review queue {dash['review_queue']}")
        print("     topic estimates:", ", ".join(f"{m['topic']} {m['average']:.0%}" for m in dash["mastery"]))
        req = call("POST", f"/tenants/{T}/classrooms/{C}/generate", json={"grade": 8, "topics": ["algebra", "fractions"], "length": 10})
        drain()
        gen = call("GET", f"/tenants/{T}/generations/{req['id']}")
        call("POST", f"/tenants/{T}/generations/{req['id']}/verdicts",
             json=[{"index": i, "verdict": "accepted"} for i, q in enumerate(gen["questions"]) if q["valid"]])
        call("POST", f"/tenants/{T}/generations/{req['id']}/assign")
        drain()
        print(f"10   {sum(q['valid'] for q in gen['questions'])} of {len(gen['questions'])} generated practice questions passed "
              "validation; the teacher accepted and assigned them")
        call("POST", f"/tenants/{T}/reports/generate")
        drain()
        for a in call("GET", f"/tenants/{T}/approvals"):
            call("POST", f"/tenants/{T}/approvals/{a['id']}", json={"approve": True})
        drain()
        mail = providers.mail_for(T, get_settings())
        print(f"11   weekly reports approved; {len(mail.sent)} parent emails sent (fake mail, {OUT}/fake/mail.json)")
        m = call("GET", f"/tenants/{T}/pilot/metrics", principal)
        print(f"     pilot metrics on simulated data: objective agreement {m['objective_accuracy']['value']}, "
              f"time savings {m['time_savings']['value']} (illustrative, not a measured result)")
    print(f"Files: {OUT}/answer-sheets.pdf, {OUT}/scanned-stack.pdf")
    return 0


if __name__ == "__main__":
    sys.exit(main())
