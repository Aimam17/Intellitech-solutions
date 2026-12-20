"""Rendering: EPUB 3, digital PDF, print-ready interior and cover, narrated video and promo clips.

Every renderer takes a ``BookSpec`` built from the database and returns bytes plus a validation result, so the
book producer can store files and record whether they passed (pipeline.py refuses to move on otherwise).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

FONT_CANDIDATES = [
    os.environ.get("EBOOKFLOW_FONT_PATH", ""),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]
BOLD_CANDIDATES = [
    os.environ.get("EBOOKFLOW_FONT_BOLD_PATH", ""),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


@lru_cache
def font_path(bold: bool = False) -> str:
    """An embeddable TrueType font. Print files must embed every font (KDP rejects unembedded fonts)."""
    for p in BOLD_CANDIDATES if bold else FONT_CANDIDATES:
        if p and Path(p).is_file():
            return p
    raise RuntimeError("no TrueType font found: install fonts-dejavu-core or set EBOOKFLOW_FONT_PATH")


@dataclass
class PageSpec:
    number: int
    text: str
    alt_text: str
    image_png: bytes
    motion: str = "zoom_in"


@dataclass
class BookSpec:
    story_id: str
    title: str
    subtitle: str
    imprint: str
    byline: str
    age_band: str
    language: str
    synopsis: str
    copyright_line: str
    ai_statement: str  # shown on the copyright page
    cover_png: bytes
    pages: list[PageSpec]
    isbn: str | None = None
    modified: str = "2026-01-01T00:00:00Z"


@dataclass
class Rendered:
    data: bytes
    mime_type: str
    ext: str
    validation: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)
