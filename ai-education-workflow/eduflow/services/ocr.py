"""Handwriting and printed-text recognition for answer boxes and free-form pages.

Providers: AWS Textract (DetectDocumentText handles handwriting; per-line confidence), Claude's vision model
(multimodal; also reads free-form pages without an answer sheet), PaddleOCR (optional extra, runs locally), and a
stand-in for development. Only the crop of one answer box is sent, never the whole sheet with the student's name,
except for free-form pages, which are read only when the organization uses the multimodal provider.

Every reading carries a confidence. Below ``ocr_min_confidence`` the answer goes to the teacher's review queue
with the crop beside it, so a misread never silently becomes a grade.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class Reading:
    text: str
    confidence: float
    handwriting: bool = True


class OCR(ABC):
    name = "base"
    reads_freeform = False

    @abstractmethod
    def read_box(self, png: bytes, hint: dict) -> Reading: ...

    def read_freeform(self, png: bytes, questions: list[dict]) -> dict[int, Reading]:
        raise NotImplementedError(f"{self.name} cannot read free-form pages; use an answer sheet or the multimodal provider")


class FakeOCR(OCR):
    """Development and tests: answers are scripted per question number (``FakeOCR.script``); otherwise a box with
    ink reads as unclear and an empty box as blank."""

    name = "fake"
    reads_freeform = True
    script: dict[int, tuple[str, float]] = {}

    def read_box(self, png, hint):
        n = hint.get("number")
        if n in FakeOCR.script:
            text, conf = FakeOCR.script[n]
            return Reading(text, conf)
        return Reading("", 0.99) if not hint.get("has_ink") else Reading("?", 0.3)

    def read_freeform(self, png, questions):
        return {q["number"]: Reading(*FakeOCR.script.get(q["number"], ("", 0.3))) for q in questions}


class TextractOCR(OCR):
    name = "textract"

    def __init__(self, region: str, client=None):
        if client is None:
            import boto3

            client = boto3.client("textract", region_name=region)
        self.client = client

    def read_box(self, png, hint):
        r = self.client.detect_document_text(Document={"Bytes": png})
        lines = [b for b in r.get("Blocks", []) if b.get("BlockType") == "LINE"]
        if not lines:
            return Reading("", 0.95 if not hint.get("has_ink") else 0.3)
        text = " ".join(b.get("Text", "") for b in lines).strip()
        conf = min(float(b.get("Confidence", 0)) for b in lines) / 100
        handwriting = any(b.get("TextType") == "HANDWRITING" for b in lines)
        return Reading(text, conf, handwriting)


class ClaudeVisionOCR(OCR):
    """Multimodal reading with Claude: answer boxes, and free-form pages mapped to question numbers."""

    name = "claude"
    reads_freeform = True

    def __init__(self, llm):
        self.llm = llm

    def read_box(self, png, hint):
        kind = hint.get("kind", "short")
        r = self.llm.read_image(png, (
            f"This image is one answer box from a student's {kind} answer. Transcribe exactly what is written (math "
            "as plain text, e.g. 3/4 or 2x+1; do not correct mistakes). Return {\"text\", \"confidence\": 0-1, "
            "\"legible\": true|false}."))
        conf = float(r.get("confidence", 0.5) or 0.5) if r.get("legible", True) else 0.2
        return Reading(str(r.get("text", "")).strip()[:2000], max(0.0, min(1.0, conf)))

    def read_freeform(self, png, questions):
        r = self.llm.read_image(png, (
            "This is a page of a student's work. For each question number listed, transcribe the student's final "
            "answer exactly (do not solve or correct anything). Questions: "
            + json.dumps([{"number": q["number"], "prompt": q["prompt"][:200]} for q in questions])
            + ' Return {"answers": [{"number", "text", "confidence": 0-1}]} with an empty text for unanswered ones.'))
        out = {}
        for a in r.get("answers", []):
            try:
                n = int(a.get("number"))
            except (TypeError, ValueError):
                continue
            out[n] = Reading(str(a.get("text", "")).strip()[:2000], max(0.0, min(1.0, float(a.get("confidence", 0.5) or 0.5))))
        return out


class PaddleOCRProvider(OCR):  # pragma: no cover - optional heavy dependency
    name = "paddle"

    def __init__(self):
        from paddleocr import PaddleOCR

        self.engine = PaddleOCR(use_angle_cls=True, lang="en", show_log=False)

    def read_box(self, png, hint):
        import cv2
        import numpy as np

        img = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
        result = self.engine.ocr(img, cls=True) or []
        lines = [line for page in result if page for line in page]
        if not lines:
            return Reading("", 0.9 if not hint.get("has_ink") else 0.3)
        text = " ".join(line[1][0] for line in lines)
        return Reading(re.sub(r"\s+", " ", text).strip(), min(float(line[1][1]) for line in lines))
