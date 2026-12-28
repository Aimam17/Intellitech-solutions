"""Sales proposals as PDF (sales and CRM agent). Prices come only from the business's configured offers; the
proposal is sent only after a manager approves it."""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def render(*, business: dict, number: str, prospect: dict, offer: dict, price: Decimal, interval: str, terms: dict,
           checkout_url: str | None) -> bytes:
    buf = io.BytesIO()
    accent = colors.HexColor(business.get("primary_color") or "#1f2937")
    ss = getSampleStyleSheet()
    body = ParagraphStyle("b", parent=ss["BodyText"], fontSize=10.5, leading=14)
    h1 = ParagraphStyle("h1", parent=ss["Heading1"], textColor=accent, fontSize=20)
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], textColor=accent, fontSize=13)
    doc = SimpleDocTemplate(buf, pagesize=LETTER, leftMargin=0.8 * inch, rightMargin=0.8 * inch, topMargin=0.7 * inch,
                            bottomMargin=0.7 * inch, title=f"Proposal {number}")
    story = [Paragraph(escape(business.get("name", "")), h1),
             Paragraph(f"Proposal {escape(number)} &middot; {date.today():%B %d, %Y}", body), Spacer(1, 10),
             Paragraph(f"Prepared for {escape(prospect.get('company') or prospect.get('name') or 'you')}", body), Spacer(1, 12),
             Paragraph(escape(offer.get("name", "")), h2), Paragraph(escape(offer.get("description", "")), body)]
    if offer.get("includes"):
        story += [Spacer(1, 6), Paragraph("Includes", h2)] + [Paragraph("&bull; " + escape(x), body) for x in offer["includes"]]
    per = {"month": "per month", "year": "per year", "once": "one time"}.get(interval, interval)
    t = Table([["Item", "Price"], [offer.get("name", ""), f"${price:,.2f} {per}"]], colWidths=[4.4 * inch, 2.2 * inch])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), accent), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                           ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d1d5db")), ("FONTSIZE", (0, 0), (-1, -1), 10)]))
    story += [Spacer(1, 12), Paragraph("Price", h2), t]
    if terms.get("notes"):
        story += [Spacer(1, 10), Paragraph("Terms", h2), Paragraph(escape(terms["notes"]), body)]
    story += [Spacer(1, 6), Paragraph(f"Valid until {escape(str(terms.get('valid_until', '')))}. Taxes are added where they apply.", body)]
    if checkout_url:
        story += [Spacer(1, 10), Paragraph(f"Accept and pay securely: {escape(checkout_url)}", body)]
    doc.build(story)
    return buf.getvalue()
