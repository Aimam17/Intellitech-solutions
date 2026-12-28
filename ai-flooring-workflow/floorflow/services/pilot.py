"""Launch gates (overview section 09), measured from the company's own records.

| Gate                                       | Measured as                                                         |
|--------------------------------------------|---------------------------------------------------------------------|
| Area vs contractor-verified measurements   | model area vs verified area per verification (mean absolute deviation, share within tolerance) |
| Quantities and quotes vs actual jobs       | purchased material vs installed (job costs with sq ft); quoted price vs recorded job cost |
| Authorized product assets                  | active products whose textures lack recorded authorization          |
| Photo visualizer quality                   | ratings of previews (1-5)                                           |
| Edits and sign-off before final proposals  | final proposals without a reviewed, signed-off estimate (enforced; reported) |
| Reviews                                    | privacy/security and legal reviews recorded                         |

Small pilots give noisy numbers, so every figure carries its sample size. Start with a small set of flooring
companies and a limited catalog.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from floorflow.models import Estimate, Feedback, JobCost, MeasurementVerification, Product, Proposal

GATES = {"area_mad": 0.05, "area_within_share": 0.9, "area_min_n": 10, "quantity_mad": 0.08, "quote_mad": 0.10,
         "jobs_min_n": 5, "visualizer_rating": 4.0, "visualizer_min_n": 20}


def metrics(session: Session, tenant_id: str, tolerance: float = 0.05) -> dict:
    devs = [abs(v.deviation) for v in session.scalars(select(MeasurementVerification).where(MeasurementVerification.tenant_id == tenant_id))
            if v.deviation is not None]
    area = {"n": len(devs), "mean_abs_deviation": round(sum(devs) / len(devs), 4) if devs else None,
            "within_tolerance": round(sum(1 for d in devs if d <= tolerance) / len(devs), 4) if devs else None}
    qty, quote = [], []
    accepted = list(session.scalars(select(Proposal).where(Proposal.tenant_id == tenant_id, Proposal.status == "accepted")))
    for p in accepted:
        e = session.get(Estimate, p.estimate_id)
        installed = session.scalar(select(func.sum(JobCost.quantity_sqft)).where(JobCost.tenant_id == tenant_id,
                                                                                JobCost.project_id == p.project_id,
                                                                                JobCost.category == "material"))
        purchased = sum(q.get("purchased_sqft", 0) for q in e.quantities or [])
        if installed and purchased:
            qty.append(abs(purchased - installed) / installed)
        cost = session.scalar(select(func.sum(JobCost.amount)).where(JobCost.tenant_id == tenant_id, JobCost.project_id == p.project_id))
        if cost:
            # quote accuracy: the estimate's direct cost vs what the job actually cost
            direct = Decimal((e.totals or {}).get("direct_subtotal", "0"))
            if direct:
                quote.append(float(abs(direct - Decimal(str(cost))) / Decimal(str(cost))))
    ratings = session.execute(select(func.avg(Feedback.score), func.count(Feedback.id)).where(
        Feedback.tenant_id == tenant_id, Feedback.subject == "visualizer")).one()
    unauthorized = [p.sku for p in session.scalars(select(Product).where(Product.tenant_id == tenant_id, Product.active.is_(True)))
                    if p.textures and not p.texture_authorized]
    finals = list(session.scalars(select(Proposal).where(Proposal.tenant_id == tenant_id, Proposal.kind == "final",
                                                         Proposal.sent_at.is_not(None))))
    unsigned = [p.number for p in finals if not (session.get(Estimate, p.estimate_id).signed_off_at)]
    return {"area": area,
            "quantities": {"n": len(qty), "mean_abs_deviation": round(sum(qty) / len(qty), 4) if qty else None},
            "quotes": {"n": len(quote), "mean_abs_deviation": round(sum(quote) / len(quote), 4) if quote else None},
            "visualizer": {"n": ratings[1], "average": round(float(ratings[0]), 2) if ratings[0] is not None else None},
            "unauthorized_textures": unauthorized, "final_without_signoff": unsigned}


def launch_gates(session: Session, tenant, tolerance: float = 0.05) -> dict:
    m = metrics(session, tenant.id, tolerance)
    review = (tenant.settings or {}).get("launch_review", {})

    def le(v, limit):
        return v is not None and v <= limit

    gates = [
        {"gate": "area_vs_verified", "ok": m["area"]["n"] >= GATES["area_min_n"] and le(m["area"]["mean_abs_deviation"], GATES["area_mad"])
         and (m["area"]["within_tolerance"] or 0) >= GATES["area_within_share"], "detail": m["area"]},
        {"gate": "quantities_vs_actual", "ok": m["quantities"]["n"] >= GATES["jobs_min_n"] and le(m["quantities"]["mean_abs_deviation"], GATES["quantity_mad"]),
         "detail": m["quantities"]},
        {"gate": "quotes_vs_actual", "ok": m["quotes"]["n"] >= GATES["jobs_min_n"] and le(m["quotes"]["mean_abs_deviation"], GATES["quote_mad"]),
         "detail": m["quotes"]},
        {"gate": "authorized_product_assets", "ok": not m["unauthorized_textures"], "detail": m["unauthorized_textures"]},
        {"gate": "visualizer_quality", "ok": (m["visualizer"]["n"] or 0) >= GATES["visualizer_min_n"]
         and (m["visualizer"]["average"] or 0) >= GATES["visualizer_rating"], "detail": m["visualizer"]},
        {"gate": "signoff_before_final", "ok": not m["final_without_signoff"], "detail": m["final_without_signoff"]},
        {"gate": "privacy_security_review", "ok": bool(review.get("privacy_security")), "detail": review.get("privacy_security")},
        {"gate": "legal_review", "ok": bool(review.get("legal")), "detail": review.get("legal")},
    ]
    return {"ready": all(g["ok"] for g in gates), "gates": gates, "thresholds": GATES,
            "note": "Pilot with a small set of flooring companies and a limited catalog first. Thresholds are starting points."}
