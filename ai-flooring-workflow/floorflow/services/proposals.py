"""Branded proposal PDFs (overview section 05): before-and-after visuals, the floor plan, selected SKUs, itemized
cost, assumptions, exclusions, schedule, payment milestones and the contractor's warranty.

Every number in the PDF comes from the stored estimate (pinned product revisions and rate snapshot). The cover
note is the only drafted text, and it carries no numbers (integrations/llm.py). A preliminary proposal says so on
every page: no final quote until the contractor verifies measurements and site conditions.
"""

from __future__ import annotations

import io
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from floorflow.services import geometry

DEFAULT_MILESTONES = [{"name": "Deposit on acceptance", "share": "0.30"}, {"name": "Materials delivered", "share": "0.40"},
                      {"name": "Completion", "share": "0.30"}]


def milestone_amounts(total: Decimal, milestones: list[dict]) -> list[dict]:
    """Split the total by milestone shares; the last milestone takes the rounding remainder."""
    shares = [Decimal(str(m["share"])) for m in milestones]
    if not milestones or abs(sum(shares) - 1) > Decimal("0.0001"):
        raise ValueError("payment milestone shares must add up to 100%")
    out, running = [], Decimal(0)
    for i, m in enumerate(milestones):
        amt = (total * shares[i]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if i < len(milestones) - 1 else total - running
        running += amt
        out.append({"name": m["name"], "share": str(shares[i]), "amount": str(amt)})
    return out


def _plan_drawing(rooms: list[dict], width_pt: float, max_h: float):
    from reportlab.graphics.shapes import Drawing, Polygon, String
    from reportlab.lib import colors

    pts = [p for r in rooms for p in geometry._pts(r["polygon"])]
    minx, miny = min(p[0] for p in pts), min(p[1] for p in pts)
    spanx, spany = max(p[0] for p in pts) - minx, max(p[1] for p in pts) - miny
    s = min((width_pt - 20) / max(spanx, 1), (max_h - 20) / max(spany, 1))
    d = Drawing(width_pt, spany * s + 20)

    def flat(poly):
        return [v for x, y in geometry._pts(poly) for v in (10 + (x - minx) * s, 10 + (y - miny) * s)]

    metrics = {m["id"]: m for m in geometry.model_metrics(rooms)["rooms"]}
    for r in rooms:
        d.add(Polygon(flat(r["polygon"]), fillColor=colors.HexColor("#f3ede4"), strokeColor=colors.black, strokeWidth=1.2))
        for ex in r.get("exclusions") or []:
            d.add(Polygon(flat(ex["polygon"]), fillColor=colors.HexColor("#cccccc"), strokeColor=colors.grey, strokeWidth=0.6))
        p = geometry._pts(r["polygon"])
        cx, cy = sum(x for x, _ in p) / len(p), sum(y for _, y in p) / len(p)
        m = metrics.get(str(r.get("id")))
        d.add(String(10 + (cx - minx) * s, 10 + (cy - miny) * s + 3, str(r.get("name", ""))[:24], fontSize=7, textAnchor="middle"))
        if m:
            d.add(String(10 + (cx - minx) * s, 10 + (cy - miny) * s - 6, f"{m['net_sqft']:,.0f} sq ft", fontSize=6.5,
                         textAnchor="middle", fillColor=colors.HexColor("#444444")))
    return d


def render_pdf(*, company: dict, proposal: dict, customer: dict, project: dict, estimate: dict, rooms: list[dict],
               products: list[dict], images: list[bytes]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table

    accent = colors.HexColor(company.get("primary_color") or "#2f4a3a")
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], textColor=accent, fontSize=17, spaceAfter=4)
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], textColor=accent, fontSize=11.5, spaceBefore=10, spaceAfter=4)
    body = ParagraphStyle("b", parent=styles["BodyText"], fontSize=9.2, leading=12)
    small = ParagraphStyle("s", parent=body, fontSize=7.6, leading=9.5, textColor=colors.HexColor("#555555"))
    preliminary = proposal["kind"] != "final"
    banner = ("PRELIMINARY ESTIMATE: not a final quote. Pricing is confirmed after site verification."
              if preliminary else "FINAL PROPOSAL: measurements and site conditions verified by the contractor.")

    def esc(t) -> str:
        return str(t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def on_page(c, doc):
        c.saveState()
        c.setFillColor(accent)
        c.rect(0, LETTER[1] - 0.35 * inch, LETTER[0], 0.35 * inch, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(0.6 * inch, LETTER[1] - 0.23 * inch, (company.get("display_name") or "")[:60])
        c.setFont("Helvetica", 8)
        c.drawRightString(LETTER[0] - 0.6 * inch, LETTER[1] - 0.23 * inch, f"Proposal {proposal['number']}")
        c.setFillColor(colors.HexColor("#666666"))
        c.setFont("Helvetica", 7)
        c.drawString(0.6 * inch, 0.4 * inch, banner)
        c.drawRightString(LETTER[0] - 0.6 * inch, 0.4 * inch, f"Page {doc.page}")
        c.restoreState()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=LETTER, leftMargin=0.6 * inch, rightMargin=0.6 * inch, topMargin=0.6 * inch,
                            bottomMargin=0.6 * inch, title=f"Proposal {proposal['number']}", author=company.get("display_name", ""))
    width = LETTER[0] - 1.2 * inch
    story = [Paragraph(esc(project["title"]), h1)]
    who = [f"Prepared for {esc(customer.get('name') or 'the homeowner')}", f"Date {date.today():%B %d, %Y}"]
    if proposal.get("valid_until"):
        who.append(f"Valid until {proposal['valid_until']:%B %d, %Y}")
    contact = " · ".join(x for x in (company.get("phone"), company.get("website"), company.get("license")) if x)
    story += [Paragraph(" · ".join(who), body), Paragraph(esc(contact), small), Spacer(1, 6),
              Table([[Paragraph(f"<b>{esc(banner)}</b>", body)]], colWidths=[width],
                    style=[("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#fff6e0" if preliminary else "#e8f3ea")),
                           ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#d9c79a" if preliminary else "#9cc7a3")),
                           ("LEFTPADDING", (0, 0), (-1, -1), 6)])]
    if proposal.get("cover_note"):
        story += [Spacer(1, 6), Paragraph(esc(proposal["cover_note"]), body)]
    for img in images[:2]:
        from reportlab.lib.utils import ImageReader

        ir = ImageReader(io.BytesIO(img))
        iw, ih = ir.getSize()
        story += [Spacer(1, 6), Image(io.BytesIO(img), width=width, height=width * ih / iw)]
    if images:
        story.append(Paragraph("Before and after: illustrative visualization. Confirm color and finish with physical samples.", small))
    story += [Paragraph("Floor plan", h2), _plan_drawing(rooms, width, 3.2 * inch)]
    metrics = geometry.model_metrics(rooms)
    room_rows = [["Room", "Floor area", "Baseboard"]] + [[esc(m["name"]), f"{m['net_sqft']:,.0f} sq ft", f"{m['baseboard_lf']:,.0f} lf"]
                                                         for m in metrics["rooms"]]
    story.append(Table(room_rows, colWidths=[width * 0.5, width * 0.25, width * 0.25], style=_table_style(accent)))
    story.append(Paragraph("Selected flooring", h2))
    prow = [["SKU", "Product", "Size", "Quantity", "Price date"]]
    qty = {q["sku"]: q for q in estimate["quantities"]}
    for p in products:
        q = qty.get(p["sku"], {})
        size = f"{p['length_in']:g} x {p['width_in']:g} in" if p.get("length_in") and p.get("width_in") else ""
        prow.append([esc(p["sku"]), Paragraph(f"{esc(p['manufacturer'])} {esc(p['name'])}<br/>{esc(p['color'])}", body), size,
                     Paragraph(f"{q.get('units', '')} {_plural(q.get('unit', ''), q.get('units', 0))}<br/>"
                               f"{q.get('purchased_sqft', 0):,.0f} sq ft, {q.get('waste', 0):.0%} waste", body),
                     p.get("price_date", "")])
    story.append(Table(prow, colWidths=[width * 0.13, width * 0.35, width * 0.13, width * 0.25, width * 0.14], style=_table_style(accent)))
    story.append(Paragraph("Itemized price", h2))
    rows = [["Item", "Quantity", "Rate", "Amount"]]
    for ln in estimate["line_items"]:
        q = f"{ln['quantity']:,.2f}".rstrip("0").rstrip(".") + f" {ln['unit']}" if ln["unit"] not in ("fixed", "allowance") else ln["unit"]
        rate = f"${Decimal(ln['rate']):,.2f}" if ln.get("rate") else ""
        rows.append([Paragraph(esc(ln["label"]), body), q, rate, f"${Decimal(ln['amount']):,.2f}"])
    t = estimate["totals"]
    for label, key in (("Direct subtotal", "direct_subtotal"), ("Overhead", "overhead"), ("Contractor markup", "markup"),
                       ("Minimum job adjustment", "minimum_adjustment"), ("Discount", "discount"), ("Tax", "tax")):
        if Decimal(t.get(key, "0")) != 0 or key == "direct_subtotal":
            sign = "-" if key == "discount" else ""
            rows.append([label, "", "", f"{sign}${Decimal(t[key]):,.2f}"])
    rows.append(["Total", f"{t['installed_sqft']:,.0f} sq ft", f"${Decimal(t['per_sqft_pre_tax']):,.2f}/sq ft pre-tax",
                 f"${Decimal(t['total']):,.2f}"])
    st = _table_style(accent) + [("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                                 ("LINEABOVE", (0, -1), (-1, -1), 1, accent)]
    story.append(Table(rows, colWidths=[width * 0.46, width * 0.18, width * 0.18, width * 0.18], style=st))
    terms = proposal.get("terms") or {}
    for title, items in (("Assumptions", estimate.get("assumptions") or []), ("Exclusions", estimate.get("exclusions") or [])):
        story.append(Paragraph(title, h2))
        story += [Paragraph(f"• {esc(x)}", body) for x in items]
    if terms.get("schedule"):
        story += [Paragraph("Schedule", h2), Paragraph(esc(terms["schedule"]), body)]
    story.append(Paragraph("Payment milestones", h2))
    ms = milestone_amounts(Decimal(t["total"]), terms.get("milestones") or DEFAULT_MILESTONES)
    story.append(Table([["Milestone", "Share", "Amount"]] + [[m["name"], f"{Decimal(m['share']):.0%}", f"${Decimal(m['amount']):,.2f}"]
                                                            for m in ms],
                       colWidths=[width * 0.6, width * 0.15, width * 0.25], style=_table_style(accent)))
    story += [Paragraph("Warranty", h2), Paragraph(esc(terms.get("warranty") or "As stated by the contractor."), body),
              Paragraph("Acceptance", h2),
              Paragraph("Accept or decline this proposal in your FloorFlow project. Acceptance records your name and the "
                        "time, and refers to this exact document." if not preliminary else
                        "This preliminary estimate cannot be accepted. The contractor will verify measurements and site "
                        "conditions and send a final proposal.", body)]
    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    return buf.getvalue()


def _table_style(accent) -> list:
    from reportlab.lib import colors

    return [("BACKGROUND", (0, 0), (-1, 0), accent), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 8.5),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#cccccc")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f7f7f5")])]


def _plural(unit: str, n) -> str:
    if not unit or n == 1:
        return unit
    return unit + ("es" if unit.endswith(("x", "s", "ch")) else "s")
