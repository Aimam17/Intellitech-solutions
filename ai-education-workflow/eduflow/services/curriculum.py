"""Curriculum knowledge base (section 06).

Only licensed or teacher-approved content is ingested: lesson plans, standards, question banks, rubrics and prior
assessments. Each document records its licence and who approved it. Text is split into passages, tagged with topics
and standard codes, embedded (pgvector) and retrieved only within the same organization, and only from documents
shared organization-wide or with the requesting classroom. Answer keys drafted from retrieved passages are verified
with SymPy before a teacher sees them (services/assessments.py).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from sqlalchemy import or_, select, type_coerce
from sqlalchemy.orm import Session

from eduflow.models import EMBEDDING_DIM, CurriculumChunk, CurriculumDocument, Standard

TOPIC_WORDS = {
    "fractions": ["fraction", "numerator", "denominator", "mixed number"],
    "decimals": ["decimal", "tenths", "hundredths", "place value"],
    "algebra": ["equation", "variable", "expression", "solve for", "simultaneous"],
    "linear equations": ["linear equation", "slope", "both sides", "one variable"],
    "geometry": ["area", "perimeter", "triangle", "angle", "pythagorean", "polygon", "volume"],
    "statistics": ["mean", "median", "scatter plot", "data set", "distribution"],
    "probability": ["probability", "chance", "outcome", "sample space"],
    "functions": ["function", "input", "output", "graph of"],
    "ratios": ["ratio", "proportion", "rate", "percent"],
}
FRAMEWORKS = {"common_core": "Common Core State Standards", "fl_best": "Florida B.E.S.T.", "other": "Organization's own"}


def seed_standards(session: Session) -> int:
    data = json.loads((Path(__file__).parent.parent / "data" / "standards.json").read_text())
    n = 0
    for st in data["standards"]:
        exists = session.scalar(select(Standard.id).where(Standard.framework == st["framework"], Standard.code == st["code"],
                                                          Standard.tenant_id.is_(None)))
        if not exists:
            session.add(Standard(tenant_id=None, **st))
            n += 1
    return n


def topics_in(text: str) -> list[str]:
    low = text.lower()
    return sorted(t for t, words in TOPIC_WORDS.items() if any(w in low for w in words))


def chunk(text: str, size: int = 900) -> list[str]:
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    out, cur = [], ""
    for p in paras:
        if len(cur) + len(p) > size and cur:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{p}".strip()
        while len(cur) > size * 1.5:
            out.append(cur[:size])
            cur = cur[size:]
    if cur:
        out.append(cur)
    return out


def ingest(session: Session, doc: CurriculumDocument, text: str, embeddings) -> int:
    codes = {s.code for s in session.scalars(select(Standard).where(or_(Standard.tenant_id.is_(None),
                                                                        Standard.tenant_id == doc.tenant_id)))}
    pieces = chunk(text)
    vectors = embeddings.embed(pieces, "document") if embeddings and pieces else [None] * len(pieces)
    found_codes = set()
    for i, (piece, vec) in enumerate(zip(pieces, vectors, strict=True)):
        piece_codes = sorted(c for c in codes if c in piece)
        found_codes |= set(piece_codes)
        session.add(CurriculumChunk(tenant_id=doc.tenant_id, document_id=doc.id, ordinal=i, text=piece,
                                    standard_codes=piece_codes, topics=topics_in(piece),
                                    model=getattr(embeddings, "model", None) if vec is not None else None, embedding=vec))
    doc.standard_codes = sorted(set(doc.standard_codes or []) | found_codes)
    doc.status = "ready"
    return len(pieces)


def retrieve(session: Session, tenant_id: str, classroom_id: str | None, topics: list[str], subject: str,
             embeddings, k: int = 6) -> list[CurriculumChunk]:
    """Approved passages for these topics, from documents this classroom may use."""
    allowed_docs = select(CurriculumDocument.id).where(
        CurriculumDocument.tenant_id == tenant_id, CurriculumDocument.status == "ready", CurriculumDocument.subject == subject,
        or_(CurriculumDocument.classroom_id.is_(None), CurriculumDocument.classroom_id == classroom_id))
    base = select(CurriculumChunk).where(CurriculumChunk.tenant_id == tenant_id, CurriculumChunk.document_id.in_(allowed_docs))
    picked: dict[str, CurriculumChunk] = {}
    if embeddings is not None and topics:
        query = embeddings.embed([" ".join(topics)], "query")[0]
        if session.get_bind().dialect.name == "postgresql":
            from pgvector.sqlalchemy import Vector

            col = type_coerce(CurriculumChunk.embedding, Vector(EMBEDDING_DIM))
            for c in session.scalars(base.where(CurriculumChunk.embedding.is_not(None)).order_by(col.cosine_distance(query)).limit(k)):
                picked[c.id] = c
        else:
            from eduflow.integrations.embeddings import cosine

            rows = [c for c in session.scalars(base) if c.embedding is not None]
            for c in sorted(rows, key=lambda c: cosine(c.embedding, query), reverse=True)[:k]:
                picked[c.id] = c
    for c in session.scalars(base):  # keyword fallback / complement
        if len(picked) >= k:
            break
        if set(c.topics or []) & set(topics):
            picked.setdefault(c.id, c)
    return list(picked.values())[:k]
