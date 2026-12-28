"""Original creative: branded image cards rendered from templates (proposal: original or licensed creative; keep
ownership and version records; label visual concepts where needed).

Assets made here are original (template + the business's colors + approved copy) and record their provenance.
Licensed or owned uploads record their licence and expiry; an expired licence blocks publishing. Video production
(Runway, Remotion, FFmpeg) is outside the MVP: the content agent writes scripts and a person produces the video.
"""

from __future__ import annotations

import io
import textwrap

from PIL import Image, ImageDraw, ImageFont

FORMATS = {"landscape": (1200, 628), "square": (1080, 1080), "portrait": (1080, 1350)}


def _hex(c: str, default=(31, 41, 55)) -> tuple[int, int, int]:
    c = (c or "").lstrip("#")
    try:
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4)) if len(c) == 6 else default
    except ValueError:
        return default


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def card(*, headline: str, subline: str = "", business: str, primary: str = "#1f2937", accent: str = "#14b8a6",
         fmt: str = "landscape", label: str | None = None) -> bytes:
    w, h = FORMATS.get(fmt, FORMATS["landscape"])
    bg, ac = _hex(primary), _hex(accent, (20, 184, 166))
    img = Image.new("RGB", (w, h), bg)
    d = ImageDraw.Draw(img)
    d.rectangle([0, h - 18, w, h], fill=ac)
    big = _font(int(h * 0.085))
    small = _font(int(h * 0.04))
    heads = textwrap.wrap(headline, width=max(12, int((w - 160) / (h * 0.085 * 0.56))))[:4]
    subs = textwrap.wrap(subline, width=max(20, int(w / (h * 0.04 * 0.55))))[:3] if subline else []
    block = len(heads) * int(h * 0.105) + (10 + len(subs) * int(h * 0.055) if subs else 0)
    y = max(70, (h - block) // 2 - int(h * 0.04))  # vertically centred text block with an accent bar beside it
    d.rectangle([60, y, 72, y + block], fill=ac)
    for line in heads:
        d.text((100, y), line, fill=(255, 255, 255), font=big)
        y += int(h * 0.105)
    if subs:
        y += 10
        for line in subs:
            d.text((100, y), line, fill=(220, 225, 230), font=small)
            y += int(h * 0.055)
    d.text((100, h - 90), business, fill=ac, font=small)
    if label:
        tw = d.textlength(label, font=small)
        d.rounded_rectangle([w - tw - 80, 30, w - 40, 30 + int(h * 0.06)], radius=8, fill=(255, 255, 255))
        d.text((w - tw - 60, 34), label, fill=bg, font=small)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
