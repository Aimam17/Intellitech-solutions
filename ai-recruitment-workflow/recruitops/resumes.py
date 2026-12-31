"""Résumé rules and the résumé builder.

Résumés are optional everywhere. When one is sent it must be a PDF or a Word (.docx) file of at most 5 MB; the
usual malware scan follows. The builder turns a short structured form into a plain one-page-per-section PDF the
candidate reviews before it is saved, so candidates without a résumé are not shut out.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

RESUME_MAX_BYTES = 5 * 1024 * 1024
RESUME_TYPES = {".pdf", ".docx"}


class ResumeRejected(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def check_resume(filename: str, size: int) -> None:
    """The résumé-specific limits; validate_upload still checks content and scans for malware."""
    if size > RESUME_MAX_BYTES:
        raise ResumeRejected(413, "résumés can be at most 5 MB")
    if Path(filename or "").suffix.lower() not in RESUME_TYPES:
        raise ResumeRejected(422, "résumés must be a PDF or a Word (.docx) file")


# ============================================================================================ builder form
class RoleEntry(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    company: str = Field(min_length=1, max_length=120)
    start: str = Field(min_length=4, max_length=20)  # "2019", "2019-04"
    end: str | None = Field(default=None, max_length=20)  # empty = present
    details: str = Field(min_length=1, max_length=2000)


class EducationEntry(BaseModel):
    school: str = Field(min_length=1, max_length=160)
    credential: str | None = Field(default=None, max_length=160)
    year: str | None = Field(default=None, max_length=10)


class BuilderIn(BaseModel):
    full_name: str = Field(min_length=1, max_length=120)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)
    phone: str | None = Field(default=None, max_length=40)
    location: str | None = Field(default=None, max_length=120)
    summary: str | None = Field(default=None, max_length=1000)
    roles: list[RoleEntry] = Field(min_length=1, max_length=15)
    education: list[EducationEntry] = Field(default_factory=list, max_length=10)
    certifications: list[str] = Field(default_factory=list, max_length=20)
    projects: list[str] = Field(default_factory=list, max_length=20)
    links: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("certifications", "projects", "links")
    @classmethod
    def _short(cls, v):
        return [x.strip()[:300] for x in v if x and x.strip()]


def builder_lines(b: BuilderIn) -> list[tuple[str, int]]:
    """(text, size) lines: 16 for the name, 12 for headings, 10 for body."""
    out: list[tuple[str, int]] = [(b.full_name, 16)]
    contact = " | ".join(x for x in (b.email, b.phone, b.location) if x)
    out.append((contact, 10))
    if b.summary:
        out += [("", 10), ("Summary", 12), *[(ln, 10) for ln in _wrap(b.summary)]]
    out += [("", 10), ("Experience", 12)]
    for r in b.roles:
        out.append((f"{r.title}, {r.company} ({r.start} - {r.end or 'present'})", 10))
        for para in r.details.splitlines():
            out += [(("- " if i == 0 else "  ") + ln, 10) for i, ln in enumerate(_wrap(para.strip().lstrip("-• ")))]
    if b.education:
        out += [("", 10), ("Education", 12)]
        out += [(", ".join(x for x in (e.credential, e.school, e.year) if x), 10) for e in b.education]
    for title, items in (("Certifications", b.certifications), ("Projects", b.projects), ("Links", b.links)):
        if items:
            out += [("", 10), (title, 12), *[(f"- {x}", 10) for x in items]]
    return out


def _wrap(text: str, width: int = 95) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        if len(cur) + len(w) + 1 > width and cur:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    return [*lines, cur] if cur else lines


def _pdf_text(s: str) -> str:
    s = s.encode("latin-1", "replace").decode("latin-1")
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(lines: list[tuple[str, int]], title: str = "Resume") -> bytes:
    """A small, valid PDF with Helvetica text (no images, no scripts). pypdf extracts its text for evidence."""
    pages: list[list[tuple[str, int]]] = []
    cur: list[tuple[str, int]] = []
    y = 742
    for text, size in lines:
        step = size + 4
        if y - step < 50:
            pages.append(cur)
            cur, y = [], 742
        cur.append((text, size))
        y -= step
    pages.append(cur)
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for page in pages:
        ops, y = ["BT"], 750
        for text, size in page:
            y -= size + 4
            ops.append(f"/F1 {size} Tf 1 0 0 1 50 {y} Tm ({_pdf_text(text)}) Tj")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content_no = len(objects)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                       f"/Contents {content_no} 0 R >>".encode())
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    objects.append(f"<< /Title ({_pdf_text(title)}) /Producer (RecruitOps) /CreationDate (D:{date.today():%Y%m%d}) >>".encode())
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info {len(objects)} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def text_pdf(text: str) -> bytes:
    """A PDF of plain text lines (test data and the synthetic agencies in agent-check)."""
    return make_pdf([(ln, 10) for ln in text.splitlines()])
