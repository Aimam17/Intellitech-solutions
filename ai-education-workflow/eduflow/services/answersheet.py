"""Printable answer sheets and their reading (OMR + handwriting boxes).

"Supported handwritten work" starts here: each student gets a sheet with four ArUco corner markers, a signed QR
code (assignment, student, page) and one row per question: bubbles for multiple choice and true/false, a box for
written answers. Reading a scan or a phone photo:

1. find the four markers and undo perspective, rotation and scale (homography to the canonical page);
2. decode the QR code: which assignment, which student, which page (signature checked);
3. multiple choice: measure how dark each bubble's interior is (deterministic, no model); one clear mark is the
   answer, none is blank, two or a close call is ambiguous and goes to the teacher;
4. written boxes: crop the box (kept for the teacher's review screen) and send only the crop to the OCR provider.

Coordinates are in PDF points on a US Letter page with the origin at the top left (y down).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
from dataclasses import dataclass, field

import cv2
import numpy as np

PAGE_W, PAGE_H = 612, 792
SCALE = 2  # canonical image: 2 px per point (144 dpi)
MARKER = 36
MARKER_CENTERS = {0: (42, 42), 1: (570, 42), 2: (42, 750), 3: (570, 750)}  # TL, TR, BL, BR
QR_BOX = (452, 66, 84)  # x, y, size
ROW_TOP, ROW_H, ROWS_PER_PAGE = 176, 26, 21
BUBBLE_X0, BUBBLE_DX, BUBBLE_R = 128, 36, 9
BOX_X0, BOX_X1, BOX_H = 120, 540, 22
LETTERS = "ABCDE"
_DICT = cv2.aruco.DICT_4X4_50


@dataclass
class Row:
    question_id: str
    number: int
    kind: str  # mc, tf or box
    choices: list[str]
    y: float  # row centre

    def bubbles(self) -> list[tuple[str, float, float]]:
        return [(c, BUBBLE_X0 + i * BUBBLE_DX, self.y) for i, c in enumerate(self.choices)]

    def box(self) -> tuple[float, float, float, float]:
        return BOX_X0, self.y - BOX_H / 2, BOX_X1, self.y + BOX_H / 2


def layout(questions: list) -> list[list[Row]]:
    """Pages of rows, in question order. ``questions`` have id, number, kind and options."""
    rows = []
    for q in sorted(questions, key=lambda q: q.number):
        if q.kind == "mc":
            rows.append(Row(q.id, q.number, "mc", list(LETTERS[: max(2, min(5, len(q.options) or 4))]), 0))
        elif q.kind == "tf":
            rows.append(Row(q.id, q.number, "tf", ["T", "F"], 0))
        else:
            rows.append(Row(q.id, q.number, "box", [], 0))
    pages = [rows[i:i + ROWS_PER_PAGE] for i in range(0, len(rows), ROWS_PER_PAGE)] or [[]]
    for page in pages:
        for i, r in enumerate(page):
            r.y = ROW_TOP + i * ROW_H + ROW_H / 2
    return pages


# ---------------------------------------------------------------------------------------------- QR payload
def _pack(id_: str) -> str:
    """32-hex ids travel as 22 base64url characters, so the code stays small and its modules large."""
    if len(id_) == 32 and all(c in "0123456789abcdef" for c in id_):
        return base64.urlsafe_b64encode(bytes.fromhex(id_)).decode().rstrip("=")
    raise ValueError("ids on answer sheets must be 32 hex characters")


def _unpack(text: str) -> str:
    return base64.urlsafe_b64decode(text + "==").hex()


def _mac(secret: str, assignment_id: str, student_id: str, page: int) -> str:
    body = f"EF2|{assignment_id}|{student_id}|{page}".encode()
    return base64.urlsafe_b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()[:12]).decode()


def sign(secret: str, assignment_id: str, student_id: str, page: int) -> str:
    """Payload ``E2`` + assignment (22) + student (22) + page (2 digits) + HMAC-SHA256 (16): 64 characters."""
    return f"E2{_pack(assignment_id)}{_pack(student_id)}{page:02d}{_mac(secret, assignment_id, student_id, page)}"


def verify(secret: str, payload: str) -> tuple[str, str, int] | None:
    p = payload or ""
    if len(p) != 64 or not p.startswith("E2") or not p[46:48].isdigit():
        return None
    try:
        a, st = _unpack(p[2:24]), _unpack(p[24:46])
    except ValueError:
        return None
    page = int(p[46:48])
    if not hmac.compare_digest(_mac(secret, a, st, page), p[48:]):
        return None
    return a, st, page


# ---------------------------------------------------------------------------------------------- generation
def _png(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


def _marker_png(marker_id: int) -> bytes:
    img = cv2.aruco.generateImageMarker(cv2.aruco.getPredefinedDictionary(_DICT), marker_id, 240)
    return _png(cv2.copyMakeBorder(img, 0, 0, 0, 0, cv2.BORDER_CONSTANT, value=255))


def _qr_png(text: str) -> bytes:
    qr = cv2.QRCodeEncoder.create().encode(text)
    qr = cv2.resize(qr, (qr.shape[1] * 8, qr.shape[0] * 8), interpolation=cv2.INTER_NEAREST)
    return _png(qr)


def render_sheets(secret: str, assignment, students: list, questions: list, title: str, school: str) -> bytes:
    """A PDF with one sheet (or more, for long tests) per student."""
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(PAGE_W, PAGE_H))
    c.setTitle(title)
    markers = {i: ImageReader(io.BytesIO(_marker_png(i))) for i in MARKER_CENTERS}
    pages = layout(questions)

    def y(top: float) -> float:  # top-left origin -> ReportLab bottom-left
        return PAGE_H - top

    for st in students:
        for pi, rows in enumerate(pages):
            for mid, (cx, cy) in MARKER_CENTERS.items():
                c.drawImage(markers[mid], cx - MARKER / 2, y(cy + MARKER / 2), MARKER, MARKER)
            qx, qy, qs = QR_BOX
            c.drawImage(ImageReader(io.BytesIO(_qr_png(sign(secret, assignment.id, st.id, pi)))), qx, y(qy + qs), qs, qs)
            c.setFont("Helvetica-Bold", 13)
            c.drawString(80, y(80), title[:60])
            c.setFont("Helvetica", 10)
            c.drawString(80, y(98), f"{school[:50]}")
            c.drawString(80, y(118), f"Name: {st.first_name} {st.last_name}"[:70])
            c.drawString(80, y(136), f"Page {pi + 1} of {len(pages)}. Fill one bubble completely; write answers inside the box.")
            for r in rows:
                c.setFont("Helvetica-Bold", 10)
                c.drawRightString(108, y(r.y + 4), f"{r.number}.")
                c.setFont("Helvetica", 7)
                if r.kind == "box":
                    x0, y0, x1, y1 = r.box()
                    c.rect(x0, y(y1), x1 - x0, y1 - y0)
                else:
                    for letter, bx, by in r.bubbles():
                        c.circle(bx, y(by), BUBBLE_R)
                        c.drawCentredString(bx + BUBBLE_R + 7, y(by + 3), letter)
            c.showPage()
    c.save()
    return buf.getvalue()


# ---------------------------------------------------------------------------------------------- reading
def pages_from_upload(ext: str, data: bytes, dpi: int = 200) -> list[np.ndarray]:
    """Grayscale page images from a PDF or a photo."""
    if ext == ".pdf":
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(data)
        try:
            out = []
            for i in range(len(pdf)):
                bitmap = pdf[i].render(scale=dpi / 72, grayscale=True)
                arr = bitmap.to_numpy()
                out.append(arr if arr.ndim == 2 else cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY))
            return out
        finally:
            pdf.close()
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise ValueError("unreadable image")
    return [img]


def preprocess(gray: np.ndarray) -> np.ndarray:
    """Even out lighting from phone photos (OpenCV): normalize contrast with CLAHE and remove speckle noise."""
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    return cv2.medianBlur(clahe.apply(gray), 3)


@dataclass
class Mark:
    question_id: str
    number: int
    kind: str
    value: str | None  # letter (mc/tf) or None for boxes
    confidence: float
    fills: dict[str, float] = field(default_factory=dict)
    reason: str | None = None
    crop: bytes | None = None  # PNG of the box
    has_ink: bool = False


@dataclass
class SheetRead:
    ok: bool
    assignment_id: str | None = None
    student_id: str | None = None
    page: int = 0
    marks: list[Mark] = field(default_factory=list)
    problem: str | None = None
    canonical: np.ndarray | None = None


def align(gray: np.ndarray) -> np.ndarray | None:
    """Find the four corner markers (on the image, then on a binarized copy) and warp to the canonical page."""
    detector = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(_DICT), cv2.aruco.DetectorParameters())
    found: dict[int, np.ndarray] = {}
    for img in (gray, cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]):
        corners, ids, _ = detector.detectMarkers(img)
        if ids is not None:
            for i, c in zip(ids.flatten(), corners, strict=True):
                if int(i) in MARKER_CENTERS:
                    found.setdefault(int(i), c.reshape(4, 2).mean(axis=0))
        if len(found) == 4:
            break
    if len(found) < 4:
        return None
    src = np.float32([found[i] for i in range(4)])
    dst = np.float32([[x * SCALE, y * SCALE] for x, y in (MARKER_CENTERS[i] for i in range(4))])
    h = cv2.getPerspectiveTransform(src, dst)
    return cv2.warpPerspective(gray, h, (PAGE_W * SCALE, PAGE_H * SCALE), flags=cv2.INTER_LINEAR, borderValue=255)


def _decode_qr(page: np.ndarray, original: np.ndarray | None = None) -> str | None:
    """Try the aligned crop, then a binarized and an enlarged crop, then the whole page and the original image."""
    qx, qy, qs = QR_BOX
    pad = 12
    crop = page[int((qy - pad) * SCALE):int((qy + qs + pad) * SCALE), int((qx - pad) * SCALE):int((qx + qs + pad) * SCALE)]
    _, binary = cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    attempts = [crop, binary, cv2.resize(binary, None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST),
                cv2.medianBlur(binary, 3), page]
    if original is not None:
        attempts.append(original)
    attempts.insert(3, cv2.resize(crop, None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC))
    detectors = [cv2.QRCodeDetector()]
    if hasattr(cv2, "QRCodeDetectorAruco"):  # OpenCV 4.8+: a second, independent detector
        detectors.append(cv2.QRCodeDetectorAruco())
    for detector in detectors:
        for img in attempts:
            try:
                text, _, _ = detector.detectAndDecode(img)
            except cv2.error:
                continue
            if text:
                return text
    return None


def _fill(binary: np.ndarray, cx: float, cy: float) -> float:
    r = int((BUBBLE_R - 2.5) * SCALE)
    x, y = int(cx * SCALE), int(cy * SCALE)
    patch = binary[y - r:y + r + 1, x - r:x + r + 1]
    mask = np.zeros_like(patch)
    cv2.circle(mask, (r, r), r, 255, -1)
    inside = mask > 0
    return float((patch[inside] > 0).mean()) if inside.any() else 0.0


def read_sheet(gray: np.ndarray, secret: str, questions_by_page: dict[int, list[Row]] | None = None, *,
               lookup=None, fill_threshold: float = 0.45, margin: float = 0.15) -> SheetRead:
    """Read one page. ``lookup(assignment_id) -> pages of Rows`` supplies the layout once the QR is decoded."""
    page = align(preprocess(gray))
    if page is None:
        return SheetRead(False, problem="corner markers not found (not an answer sheet, or the photo cuts them off)")
    payload = _decode_qr(page, gray)
    ids = verify(secret, payload) if payload else None
    if ids is None:
        return SheetRead(False, problem="sheet code missing, unreadable or not signed by this platform", canonical=page)
    assignment_id, student_id, page_no = ids
    pages = questions_by_page or (lookup(assignment_id) if lookup else None)
    if not pages or page_no >= len(pages):
        return SheetRead(False, assignment_id, student_id, page_no, problem="sheet does not match the assignment's questions")
    _, binary = cv2.threshold(page, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    marks = []
    for row in pages[page_no]:
        if row.kind == "box":
            x0, y0, x1, y1 = row.box()
            inset = 3
            crop = page[int((y0 + inset) * SCALE):int((y1 - inset) * SCALE), int((x0 + inset) * SCALE):int((x1 - inset) * SCALE)]
            ink = float((binary[int((y0 + inset) * SCALE):int((y1 - inset) * SCALE),
                                int((x0 + inset) * SCALE):int((x1 - inset) * SCALE)] > 0).mean())
            marks.append(Mark(row.question_id, row.number, "box", None, 1.0, crop=_png(crop), has_ink=ink > 0.004))
            continue
        fills = {letter: round(_fill(binary, bx, by), 3) for letter, bx, by in row.bubbles()}
        ranked = sorted(fills.items(), key=lambda kv: kv[1], reverse=True)
        (best, top), second = ranked[0], (ranked[1][1] if len(ranked) > 1 else 0.0)
        if top < fill_threshold:
            marks.append(Mark(row.question_id, row.number, row.kind, None, 0.95 if top < fill_threshold / 2 else 0.6, fills,
                              None if top < fill_threshold / 2 else "faint mark"))
        elif second >= fill_threshold:
            marks.append(Mark(row.question_id, row.number, row.kind, None, 0.2, fills, "more than one bubble filled"))
        elif top - second < margin:
            marks.append(Mark(row.question_id, row.number, row.kind, best, 0.5, fills, "two bubbles look similar"))
        else:
            conf = min(0.999, 0.9 + (top - second) / 5)
            value = {"T": "true", "F": "false"}.get(best, best) if row.kind == "tf" else best
            marks.append(Mark(row.question_id, row.number, row.kind, value, round(conf, 3), fills))
    return SheetRead(True, assignment_id, student_id, page_no, marks, canonical=page)


def bubble_pixel(row: Row, letter: str, dpi: int) -> tuple[int, int]:
    """Where a bubble lands on a page rendered at ``dpi`` (tests and the demo fill sheets with this)."""
    i = row.choices.index(letter)
    k = dpi / 72
    return int((BUBBLE_X0 + i * BUBBLE_DX) * k), int(row.y * k)
