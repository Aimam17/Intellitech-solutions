"""Product catalog (overview section 06): manufacturer, SKU, finish, color, authorized textures, real plank or tile
dimensions, roughness and normal maps, coverage per carton, installation requirements, prices and availability.

Prices are revisions: an import never edits a price in place, it adds a revision, and a proposal keeps the revision
it was priced with. Imported price changes larger than the company's threshold wait for a manager's approval.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from floorflow.models import Product, ProductRevision
from floorflow.services.estimating import CATEGORIES

REQUIRED = ("sku", "manufacturer", "name", "category", "color", "coverage_sqft", "material_cost_sqft")
PLANK_CATEGORIES = {"lvp", "laminate", "engineered_hardwood", "solid_hardwood"}
TILE_CATEGORIES = {"porcelain_tile", "ceramic_tile", "natural_stone"}


@dataclass
class ImportReport:
    created: int = 0
    updated: int = 0
    price_changes: list[dict] = field(default_factory=list)  # applied
    held: list[dict] = field(default_factory=list)  # waiting for approval
    errors: list[dict] = field(default_factory=list)


def _dec(v) -> Decimal:
    try:
        d = Decimal(str(v).strip().replace("$", "").replace(",", ""))
    except (InvalidOperation, AttributeError) as e:
        raise ValueError(f"not a number: {v!r}") from e
    if d < 0 or d > 1000:
        raise ValueError(f"price per sq ft out of range: {v}")
    return d


def _float(v, lo: float, hi: float, what: str) -> float | None:
    if v in (None, ""):
        return None
    f = float(v)
    if not lo <= f <= hi:
        raise ValueError(f"{what} out of range: {v}")
    return f


def validate_row(row: dict) -> dict:
    missing = [k for k in REQUIRED if not str(row.get(k, "")).strip()]
    if missing:
        raise ValueError(f"missing {', '.join(missing)}")
    cat = row["category"].strip().lower()
    if cat not in CATEGORIES:
        raise ValueError(f"unknown category {cat!r}")
    out = {"sku": row["sku"].strip()[:80], "manufacturer": row["manufacturer"].strip()[:120], "name": row["name"].strip()[:200],
           "category": cat, "color": row["color"].strip()[:80], "color_hex": (row.get("color_hex") or "#a07850").strip()[:7],
           "finish": (row.get("finish") or "").strip()[:80] or None,
           "length_in": _float(row.get("length_in"), 1, 240, "length"), "width_in": _float(row.get("width_in"), 1, 96, "width"),
           "thickness_mm": _float(row.get("thickness_mm"), 1, 50, "thickness"),
           "coverage_sqft": _float(row["coverage_sqft"], 1, 2000, "coverage per carton"),
           "unit": (row.get("unit") or "carton").strip()[:20],
           "waste_default": _float(row.get("waste"), 0, 0.5, "waste"),
           "install_methods": [m.strip() for m in (row.get("install_methods") or "").split("|") if m.strip()],
           "material_cost_sqft": _dec(row["material_cost_sqft"]),
           "supplier": (row.get("supplier") or "").strip()[:120] or None,
           "availability": (row.get("availability") or "in_stock").strip(),
           "lead_time_days": int(row["lead_time_days"]) if str(row.get("lead_time_days") or "").strip() else None}
    if cat in PLANK_CATEGORIES | TILE_CATEGORIES and not (out["length_in"] and out["width_in"]):
        raise ValueError("planks and tiles need length_in and width_in (texture scale and cut layout)")
    if out["availability"] not in ("in_stock", "backorder", "discontinued"):
        raise ValueError("availability must be in_stock, backorder or discontinued")
    return out


def current_revision(session: Session, product_id: str) -> ProductRevision | None:
    return session.scalar(select(ProductRevision).where(ProductRevision.product_id == product_id)
                          .order_by(ProductRevision.created_at.desc(), ProductRevision.id.desc()).limit(1))


def import_csv(session: Session, tenant_id: str, data: bytes, actor: str, *, approval_threshold: float = 0.10) -> ImportReport:
    """Create or update products. A price change above ``approval_threshold`` (share) is held for approval."""
    rep = ImportReport()
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig", "replace")))
    for line, row in enumerate(reader, start=2):
        try:
            v = validate_row({k.strip().lower(): (val or "") for k, val in row.items() if k})
        except (ValueError, TypeError) as e:
            rep.errors.append({"line": line, "error": str(e)[:200]})
            continue
        p = session.scalar(select(Product).where(Product.tenant_id == tenant_id, Product.sku == v["sku"]))
        fields = {k: v[k] for k in ("manufacturer", "name", "category", "color", "color_hex", "finish", "length_in", "width_in",
                                    "thickness_mm", "coverage_sqft", "unit", "waste_default", "install_methods")}
        if p is None:
            p = Product(tenant_id=tenant_id, sku=v["sku"], **fields)
            session.add(p)
            session.flush()
            session.add(ProductRevision(tenant_id=tenant_id, product_id=p.id, material_cost_sqft=v["material_cost_sqft"],
                                        supplier=v["supplier"], availability=v["availability"],
                                        lead_time_days=v["lead_time_days"], created_by=actor))
            rep.created += 1
            continue
        for k, val in fields.items():
            setattr(p, k, val)
        rep.updated += 1
        cur = current_revision(session, p.id)
        old = cur.material_cost_sqft if cur else None
        change = {"product_id": p.id, "sku": p.sku, "from": str(old) if old is not None else None, "to": str(v["material_cost_sqft"]),
                  "supplier": v["supplier"], "availability": v["availability"], "lead_time_days": v["lead_time_days"]}
        if cur is not None and cur.material_cost_sqft == v["material_cost_sqft"] and cur.availability == v["availability"]:
            continue
        if old and abs(v["material_cost_sqft"] - old) / old > Decimal(str(approval_threshold)):
            rep.held.append(change)
            continue
        apply_revision(session, tenant_id, change, actor)
        rep.price_changes.append(change)
    return rep


def apply_revision(session: Session, tenant_id: str, change: dict, actor: str) -> ProductRevision:
    r = ProductRevision(tenant_id=tenant_id, product_id=change["product_id"], material_cost_sqft=Decimal(change["to"]),
                        supplier=change.get("supplier"), availability=change.get("availability") or "in_stock",
                        lead_time_days=change.get("lead_time_days"), created_by=actor)
    session.add(r)
    session.flush()
    return r


def check(session: Session, tenant_id: str) -> list[dict]:
    """Catalog problems the materials agent reports: unauthorized textures, missing dimensions, discontinued
    products still active, no price."""
    issues = []
    for p in session.scalars(select(Product).where(Product.tenant_id == tenant_id, Product.active.is_(True))):
        cur = current_revision(session, p.id)
        if cur is None:
            issues.append({"sku": p.sku, "issue": "no price"})
        elif cur.availability == "discontinued":
            issues.append({"sku": p.sku, "issue": "discontinued but still offered"})
        if p.textures and not p.texture_authorized:
            issues.append({"sku": p.sku, "issue": "texture uploaded without recorded authorization; visualizer uses a neutral stand-in"})
        if p.category in PLANK_CATEGORIES | TILE_CATEGORIES and not (p.length_in and p.width_in):
            issues.append({"sku": p.sku, "issue": "missing plank or tile dimensions"})
    return issues


def sample_csv() -> bytes:
    """An illustrative catalog (fictional manufacturers; prices are the overview's examples)."""
    from importlib.resources import files

    return files("floorflow.data").joinpath("sample_catalog.csv").read_bytes()
