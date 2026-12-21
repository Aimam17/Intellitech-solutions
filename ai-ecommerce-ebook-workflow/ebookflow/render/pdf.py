"""PDF rendering with ReportLab.

* Digital PDF: one square page per story page, illustration with the text beneath it.
* Print interior (KDP / Lulu paperback, full bleed): each page is trim + 0.125" on the outside edge and + 0.25" in
  height; artwork reaches the bleed line; text stays inside the safe area (0.375" outside/top/bottom minimum, more
  at the gutter); every font is embedded; page count is padded to an even number of at least 24.
* Print cover: one continuous spread, bleed + back + spine + front + bleed wide; spine width from the page count;
  nothing on the spine below 80 pages (too narrow to print reliably); lower back cover left clear for the barcode.

``validate_print`` reopens the files and checks sizes, page count, embedded fonts and the effective resolution of
every placed image (300 DPI expected).
"""

from __future__ import annotations

import io

from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from ebookflow.render import BookSpec, Rendered, font_path

INCH = 72.0
SPINE_PER_PAGE_IN = 0.002347  # premium colour paper; confirm with the printer's cover calculator
MIN_PRINT_PAGES = 24
SAFE_IN = 0.375
GUTTER_IN = 0.625


def _fonts() -> tuple[str, str]:
    if "EBF-Regular" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("EBF-Regular", font_path()))
        pdfmetrics.registerFont(TTFont("EBF-Bold", font_path(bold=True)))
    return "EBF-Regular", "EBF-Bold"


def _wrap(c: canvas.Canvas, text: str, font: str, size: float, width: float) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if c.stringWidth(trial, font, size) <= width:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _text_block(c, text, font, size, x, y_top, width, align="center", leading=1.3) -> float:
    y = y_top
    for line in _wrap(c, text, font, size, width):
        y -= size * leading
        if align == "center":
            c.drawCentredString(x + width / 2, y, line)
        else:
            c.drawString(x, y, line)
    return y


def _fit_image(png: bytes, w_px: int, h_px: int) -> tuple[ImageReader, bool, tuple[int, int]]:
    """Cover-crop to the target pixel size. Returns (image, upscaled?, source size)."""
    img = Image.open(io.BytesIO(png)).convert("RGB")
    src = img.size
    scale = max(w_px / img.width, h_px / img.height)
    upscaled = scale > 1.0
    img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    left, top = (img.width - w_px) // 2, (img.height - h_px) // 2
    img = img.crop((left, top, left + w_px, top + h_px))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92, dpi=(300, 300))
    return ImageReader(io.BytesIO(buf.getvalue())), upscaled, src


def render_digital_pdf(spec: BookSpec, trim_in: float = 8.5) -> Rendered:
    regular, bold = _fonts()
    size = trim_in * INCH
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(size, size), pageCompression=1, initialFontName=regular, initialFontSize=12)
    c.setTitle(spec.title)
    c.setAuthor(spec.byline)
    c.setSubject(spec.synopsis[:200])
    img, _, _ = _fit_image(spec.cover_png, 1500, 1500)
    c.drawImage(img, 0, 0, size, size)
    c.showPage()
    for p in spec.pages:
        img, _, _ = _fit_image(p.image_png, 1500, 1125)
        c.drawImage(img, 0, size * 0.25, size, size * 0.75)
        c.setFont(regular, 20)
        _text_block(c, p.text, regular, 20, 0.6 * INCH, size * 0.23, size - 1.2 * INCH)
        c.setFont(regular, 9)
        c.drawCentredString(size / 2, 0.3 * INCH, str(p.number))
        c.showPage()
    c.setFont(regular, 10)
    y = _text_block(c, spec.copyright_line, regular, 10, INCH, size - INCH, size - 2 * INCH, align="left")
    _text_block(c, spec.ai_statement, regular, 10, INCH, y - 10, size - 2 * INCH, align="left")
    c.showPage()
    c.save()
    data = buf.getvalue()
    return Rendered(data, "application/pdf", ".pdf", validate_pdf(data, len(spec.pages) + 2))


def print_page_count(story_pages: int) -> int:
    n = story_pages + 3  # title page, copyright page, end page
    n = max(n, MIN_PRINT_PAGES)
    return n + (n % 2)


def render_print_interior(spec: BookSpec, trim_in: float = 8.5, bleed_in: float = 0.125, dpi: int = 300) -> Rendered:
    regular, bold = _fonts()
    page_w = (trim_in + bleed_in) * INCH  # bleed on the outside edge only
    page_h = (trim_in + 2 * bleed_in) * INCH
    total = print_page_count(len(spec.pages))
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_w, page_h), pageCompression=1, initialFontName=regular, initialFontSize=12)
    c.setTitle(spec.title)
    c.setAuthor(spec.byline)
    upscaled_pages, sources = [], {}
    page_no = 0

    def safe_box(n: int) -> tuple[float, float, float]:
        """x0, width, (inner edge depends on recto/verso: odd pages are right-hand, gutter on the left)."""
        right_hand = n % 2 == 1
        inside, outside = GUTTER_IN * INCH, (SAFE_IN + bleed_in) * INCH
        x0 = inside if right_hand else outside
        return x0, page_w - inside - outside, right_hand

    # 1 title page
    page_no += 1
    c.setFont(bold, 30)
    x0, width, _ = safe_box(page_no)
    _text_block(c, spec.title, bold, 30, x0, page_h * 0.65, width)
    c.setFont(regular, 14)
    _text_block(c, spec.byline, regular, 14, x0, page_h * 0.45, width)
    c.showPage()
    # 2 copyright page
    page_no += 1
    x0, width, _ = safe_box(page_no)
    c.setFont(regular, 9)
    y = _text_block(c, spec.copyright_line, regular, 9, x0, page_h * 0.4, width, align="left")
    y = _text_block(c, spec.ai_statement, regular, 9, x0, y - 6, width, align="left")
    _text_block(c, f"Published by {spec.imprint}." + (f" ISBN {spec.isbn}" if spec.isbn else ""), regular, 9, x0,
                y - 6, width, align="left")
    c.showPage()
    # story pages: full-bleed art, text on a soft panel inside the safe area
    w_px, h_px = round(page_w / INCH * dpi), round(page_h / INCH * dpi)
    for p in spec.pages:
        page_no += 1
        img, up, src = _fit_image(p.image_png, w_px, h_px)
        if up:
            upscaled_pages.append(p.number)
        sources[p.number] = src
        c.drawImage(img, 0, 0, page_w, page_h)
        x0, width, _ = safe_box(page_no)
        c.setFont(regular, 18)
        lines = _wrap(c, p.text, regular, 18, width - 0.4 * INCH)
        panel_h = len(lines) * 18 * 1.3 + 0.3 * INCH
        bottom = (SAFE_IN + bleed_in) * INCH
        c.setFillColorRGB(1, 1, 1, alpha=0.85)
        c.roundRect(x0, bottom, width, panel_h, 8, stroke=0, fill=1)
        c.setFillColorRGB(0.1, 0.1, 0.1)
        _text_block(c, p.text, regular, 18, x0 + 0.2 * INCH, bottom + panel_h - 0.1 * INCH, width - 0.4 * INCH)
        c.showPage()
    # end page, then blank pages to the minimum even count
    page_no += 1
    x0, width, _ = safe_box(page_no)
    c.setFont(bold, 24)
    _text_block(c, "The End", bold, 24, x0, page_h * 0.55, width)
    c.showPage()
    while page_no < total:
        page_no += 1
        c.setFont(regular, 8)
        c.drawString(0, 0, " ")  # keep the font resource consistent on blank pages
        c.showPage()
    c.save()
    data = buf.getvalue()
    validation = validate_print(data, page_w, page_h, total, upscaled_pages)
    return Rendered(data, "application/pdf", ".pdf", validation,
                    {"page_count": total, "trim_in": trim_in, "bleed_in": bleed_in, "upscaled_pages": upscaled_pages,
                     "source_sizes": {str(k): list(v) for k, v in sources.items()}})


def spine_width_in(page_count: int) -> float:
    return round(page_count * SPINE_PER_PAGE_IN, 4)


def render_print_cover(spec: BookSpec, page_count: int, trim_in: float = 8.5, bleed_in: float = 0.125,
                       dpi: int = 300, back_color: tuple[float, float, float] = (0.95, 0.93, 0.88)) -> Rendered:
    regular, bold = _fonts()
    spine = spine_width_in(page_count)
    width_in = bleed_in + trim_in + spine + trim_in + bleed_in
    height_in = trim_in + 2 * bleed_in
    W, H = width_in * INCH, height_in * INCH
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W, H), pageCompression=1, initialFontName=regular, initialFontSize=12)
    c.setTitle(f"{spec.title} — cover")
    # back cover background and blurb in the upper half (lower part left clear for the barcode)
    c.setFillColorRGB(*back_color)
    c.rect(0, 0, (bleed_in + trim_in) * INCH, H, stroke=0, fill=1)
    c.setFillColorRGB(0.15, 0.15, 0.15)
    c.setFont(regular, 13)
    _text_block(c, spec.synopsis, regular, 13, (bleed_in + 0.6) * INCH, H - (bleed_in + 0.9) * INCH,
                (trim_in - 1.2) * INCH)
    c.setFont(regular, 10)
    c.drawString((bleed_in + 0.6) * INCH, (bleed_in + 2.2) * INCH, f"Ages {spec.age_band}  ·  {spec.imprint}")
    # spine
    spine_x = (bleed_in + trim_in) * INCH
    c.setFillColorRGB(*back_color)
    c.rect(spine_x, 0, spine * INCH, H, stroke=0, fill=1)
    if page_count >= 80 and spine >= 0.2:
        c.saveState()
        c.translate(spine_x + spine * INCH / 2 + 4, H / 2)
        c.rotate(-90)
        c.setFillColorRGB(0.15, 0.15, 0.15)
        c.setFont(bold, 10)
        c.drawCentredString(0, 0, spec.title)
        c.restoreState()
    # front cover: full-bleed art
    front_x = spine_x + spine * INCH
    front_w_in = trim_in + bleed_in
    img, up, src = _fit_image(spec.cover_png, round(front_w_in * dpi), round(height_in * dpi))
    c.drawImage(img, front_x, 0, front_w_in * INCH, H)
    c.setFillColorRGB(1, 1, 1)
    c.setFont(bold, 34)
    _text_block(c, spec.title, bold, 34, front_x + 0.6 * INCH, H - (bleed_in + 0.8) * INCH, (trim_in - 1.2) * INCH)
    c.showPage()
    c.save()
    data = buf.getvalue()
    validation = validate_print(data, W, H, 1, [0] if up else [], image_width_in=front_w_in)
    return Rendered(data, "application/pdf", ".pdf", validation,
                    {"width_in": round(width_in, 4), "height_in": height_in, "spine_in": spine, "page_count": page_count,
                     "front_source_px": list(src)})


def validate_pdf(data: bytes, expected_pages: int) -> dict:
    from pypdf import PdfReader

    errors = []
    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) != expected_pages:
        errors.append(f"{len(reader.pages)} pages, expected {expected_pages}")
    errors += _unembedded_fonts(reader)
    return {"ok": not errors, "errors": errors, "warnings": [], "tool": "pypdf"}


def _unembedded_fonts(reader) -> list[str]:
    problems = set()
    for page in reader.pages:
        fonts = (page.get("/Resources") or {}).get("/Font") or {}
        for ref in fonts.values():
            font = ref.get_object()
            desc = font.get("/FontDescriptor")
            if font.get("/Subtype") == "/Type0":
                desc = font["/DescendantFonts"][0].get_object().get("/FontDescriptor")
            desc = desc.get_object() if desc is not None else None
            if desc is None or not any(k in desc for k in ("/FontFile", "/FontFile2", "/FontFile3")):
                problems.add(f"font {font.get('/BaseFont')} is not embedded")
    return sorted(problems)


def validate_print(data: bytes, page_w: float, page_h: float, expected_pages: int, upscaled: list[int],
                   image_width_in: float | None = None) -> dict:
    from pypdf import PdfReader

    errors, warnings = [], []
    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) != expected_pages:
        errors.append(f"{len(reader.pages)} pages, expected {expected_pages}")
    if expected_pages > 1 and len(reader.pages) % 2:
        errors.append("print interiors need an even page count")
    for i, page in enumerate(reader.pages, start=1):
        w, h = float(page.mediabox.width), float(page.mediabox.height)
        if abs(w - page_w) > 0.5 or abs(h - page_h) > 0.5:
            errors.append(f"page {i} is {w / INCH:.3f}x{h / INCH:.3f} in, expected {page_w / INCH:.3f}x{page_h / INCH:.3f}")
            break
        for img in page.images:
            pw = img.image.width if hasattr(img, "image") and img.image else None
            placed_in = image_width_in or page_w / INCH
            if pw and pw / placed_in < 299:
                errors.append(f"page {i}: image is {pw / placed_in:.0f} DPI (needs 300)")
    errors += _unembedded_fonts(reader)
    if upscaled:
        warnings.append(f"artwork upscaled to 300 DPI on pages {upscaled[:20]}: order a printed proof before release")
    return {"ok": not errors, "errors": errors, "warnings": warnings, "tool": "pypdf"}
