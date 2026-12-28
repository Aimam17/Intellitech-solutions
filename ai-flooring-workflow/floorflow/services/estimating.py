"""The estimating engine (overview section 04-05): a deterministic rules engine over the contractor's rate card.

* Material cartons = round up [area x (1 + waste) / coverage per carton]; material is priced on what is bought.
* Labor is based on installation area, not on material waste.
* Removal, preparation and underlayment are per installed square foot; baseboards and trim per linear foot;
  transitions and stairs per unit; moving, delivery and disposal fixed or hourly.
* Overhead and markup are percentages of direct cost; discounts above the company's limit need the owner; tax is
  configured per company (materials and, where it applies, labor).
* Every input is recorded with the estimate (rate snapshot, product revisions), so the same inputs always give
  the same result and a later price change never alters a sent proposal.

Money is Decimal, rounded to cents (half up) per line. The illustrative rates in DEFAULT_RATES are the overview's
examples only: a contractor's own rates replace them before any estimate leaves preliminary status.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")

CATEGORIES = {
    "lvp": "Luxury vinyl plank", "laminate": "Laminate", "engineered_hardwood": "Engineered hardwood",
    "solid_hardwood": "Solid hardwood", "porcelain_tile": "Porcelain tile", "ceramic_tile": "Ceramic tile",
    "natural_stone": "Natural stone", "carpet": "Carpet", "epoxy": "Epoxy / polished concrete",
}

# The overview's illustrative rates (section 04). Carpet, ceramic tile and epoxy have no example rates: an
# estimate that needs them is flagged until the contractor configures them.
DEFAULT_RATES = {
    "categories": {
        "lvp": {"labor_sqft": "2.50", "waste": 0.10, "underlayment": True},
        "laminate": {"labor_sqft": "2.50", "waste": 0.10, "underlayment": True},
        "engineered_hardwood": {"labor_sqft": "4.00", "waste": 0.10, "underlayment": True},
        "solid_hardwood": {"labor_sqft": "5.00", "waste": 0.10, "underlayment": True},
        "porcelain_tile": {"labor_sqft": "7.00", "waste": 0.15, "underlayment": False},
        "natural_stone": {"labor_sqft": "10.00", "waste": 0.15, "underlayment": False},
    },
    "removal_sqft": {"default": "1.00"},
    "prep_sqft": "0.75",
    "underlayment_sqft": "0.50",
    "baseboard_lf": "3.00",
    "transition_each": None,
    "stair_each": None,
    "pattern_labor_factor": {"straight": 1.0},
    "overhead_pct": "0",
    "markup_pct": "0.20",
    "tax": {"materials_rate": "0", "labor_rate": "0"},
    "minimum_job": "0",
    "discount_limit_pct": "0.10",
}

EXAMPLE_PRODUCTS = {  # the overview's illustrative material prices and pack sizes
    "lvp": ("3.50", 20), "laminate": ("2.75", 20), "engineered_hardwood": ("6.50", 20),
    "solid_hardwood": ("8.50", 20), "porcelain_tile": ("5.00", 16), "natural_stone": ("12.00", 10),
}

CONFIDENCE_RANGE = {"conceptual": Decimal("0.30"), "preliminary": Decimal("0.15"), "reviewed": Decimal("0.05"),
                    "final": Decimal("0")}


class EstimateError(ValueError):
    pass


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


def D(x) -> Decimal:
    return Decimal(str(x))


@dataclass
class ProductInput:
    """One product in the estimate with the area it covers (from the room model and the design option)."""

    product_id: str
    revision_id: str
    sku: str
    name: str
    category: str
    material_cost_sqft: Decimal
    coverage_sqft: float
    unit: str = "carton"
    area_sqft: float = 0.0
    pattern: str = "straight"
    install_method: str | None = None
    waste_override: float | None = None  # contractor's choice, e.g. from the cut-layout suggestion


@dataclass
class Scope:
    """Scope from the room model plus contractor options."""

    installed_sqft: float
    baseboard_lf: float = 0.0
    transitions: int = 0
    stairs: int = 0
    removal: dict[str, float] = field(default_factory=dict)  # existing floor type -> sq ft to remove
    prep: bool = True
    underlayment: bool = True
    baseboard: bool = True
    accessories_allowance: Decimal = Decimal(0)
    fixed_costs: dict[str, dict] = field(default_factory=dict)  # moving/delivery/disposal: {"amount"} or {"hours", "rate"}
    discount_pct: Decimal = Decimal(0)
    discount_amount: Decimal = Decimal(0)


@dataclass
class Line:
    code: str
    label: str
    quantity: float
    unit: str
    rate: Decimal | None
    amount: Decimal
    taxable: str = "none"  # materials, labor, none
    basis: str = ""

    def as_dict(self) -> dict:
        return {"code": self.code, "label": self.label, "quantity": round(self.quantity, 2), "unit": self.unit,
                "rate": str(self.rate) if self.rate is not None else None, "amount": str(self.amount),
                "taxable": self.taxable, "basis": self.basis}


@dataclass
class Result:
    lines: list[Line]
    quantities: list[dict]
    totals: dict
    flags: list[str]

    @property
    def total(self) -> Decimal:
        return D(self.totals["total"])


def cartons(area_sqft: float, waste: float, coverage_sqft: float) -> int:
    """round up [area x (1 + waste) / coverage per carton]"""
    if coverage_sqft <= 0:
        raise EstimateError("coverage per carton must be positive")
    if area_sqft <= 0:
        return 0
    return math.ceil(round(area_sqft * (1 + waste) / coverage_sqft, 9))


def merged_rates(rates: dict | None) -> dict:
    """Contractor rates over the defaults (category entries merge field by field)."""
    out = {**DEFAULT_RATES, **(rates or {})}
    cats = {k: dict(v) for k, v in DEFAULT_RATES["categories"].items()}
    for k, v in ((rates or {}).get("categories") or {}).items():
        cats[k] = {**cats.get(k, {}), **v}
    out["categories"] = cats
    return out


def compute(products: list[ProductInput], scope: Scope, rates: dict | None, pattern_waste: dict[str, float] | None = None) -> Result:
    r = merged_rates(rates)
    flags: list[str] = []
    unpriced: list[str] = []  # counted work with no configured price: flagged, never guessed; blocks a final estimate
    lines: list[Line] = []
    quantities: list[dict] = []
    pattern_waste = pattern_waste or {}
    installed = sum(p.area_sqft for p in products)
    if installed <= 0:
        raise EstimateError("nothing to floor: assign products to rooms first")

    for p in products:
        if p.area_sqft <= 0:
            continue
        cat = r["categories"].get(p.category)
        if not cat or cat.get("labor_sqft") in (None, ""):
            unpriced.append(f"No labor rate for {CATEGORIES.get(p.category, p.category)}: configure it in the rate card")
            cat = cat or {}
        base_waste = p.waste_override if p.waste_override is not None else float(cat.get("waste", 0.10))
        extra = float(pattern_waste.get(p.pattern, 0.0))
        waste = base_waste + extra
        n = cartons(p.area_sqft, waste, p.coverage_sqft)
        bought = n * p.coverage_sqft
        material = money(D(bought) * p.material_cost_sqft)
        lines.append(Line(f"material:{p.sku}", f"Flooring material: {p.name} ({p.sku})", bought, "sq ft",
                          p.material_cost_sqft, material, "materials",
                          f"{p.area_sqft:,.0f} sq ft x (1 + {waste:.0%} waste) = {n} {p.unit}s x {p.coverage_sqft:g} sq ft"))
        quantities.append({"product_id": p.product_id, "revision_id": p.revision_id, "sku": p.sku, "area_sqft": round(p.area_sqft, 2),
                           "waste": round(waste, 4), "pattern": p.pattern, "units": n, "unit": p.unit,
                           "purchased_sqft": round(bought, 2)})
        if cat.get("labor_sqft") not in (None, ""):
            factor = D(r.get("pattern_labor_factor", {}).get(p.pattern, 1.0))
            method = (cat.get("install_methods") or {}).get(p.install_method or "", None)
            rate = D(method if method is not None else cat["labor_sqft"]) * factor
            lines.append(Line(f"labor:{p.sku}", f"Installation labor: {CATEGORIES.get(p.category, p.category)}"
                              + (f" ({p.pattern})" if p.pattern != "straight" else ""), p.area_sqft, "sq ft", rate,
                              money(D(p.area_sqft) * rate), "labor", "installation area (not material waste)"))

    removal_rates = r.get("removal_sqft") or {}
    for existing, sqft in sorted(scope.removal.items()):
        if sqft <= 0:
            continue
        rate = removal_rates.get(existing, removal_rates.get("default"))
        if rate is None:
            unpriced.append(f"No removal rate for existing {existing}")
            continue
        lines.append(Line(f"removal:{existing}", f"Removal of existing {existing.replace('_', ' ')}", sqft, "sq ft", D(rate),
                          money(D(sqft) * D(rate)), "labor", "contractor-confirmed removal"))
    if scope.prep and r.get("prep_sqft") is not None:
        rate = D(r["prep_sqft"])
        lines.append(Line("prep", "Subfloor preparation allowance", installed, "sq ft", rate, money(D(installed) * rate),
                          "labor", "allowance; depends on site conditions"))
    if scope.underlayment and r.get("underlayment_sqft") is not None:
        area_u = sum(p.area_sqft for p in products if r["categories"].get(p.category, {}).get("underlayment", False))
        if area_u > 0:
            rate = D(r["underlayment_sqft"])
            lines.append(Line("underlayment", "Underlayment allowance", area_u, "sq ft", rate, money(D(area_u) * rate),
                              "materials", "floating and nailed floors"))
    if scope.baseboard and scope.baseboard_lf > 0:
        if r.get("baseboard_lf") is None:
            unpriced.append("No baseboard rate configured")
        else:
            rate = D(r["baseboard_lf"])
            lines.append(Line("baseboard", "Baseboards and trim", scope.baseboard_lf, "linear ft", rate,
                              money(D(scope.baseboard_lf) * rate), "materials", "room perimeters less doorways"))
    for code, count, label in (("transition", scope.transitions, "Transition strips"), ("stair", scope.stairs, "Stairs")):
        if count <= 0:
            continue
        rate = r.get(f"{code}_each")
        if rate is None:
            unpriced.append(f"{label}: {count} counted, no unit price configured")
            continue
        lines.append(Line(code, label, count, "each", D(rate), money(D(count) * D(rate)), "materials"))
    if scope.accessories_allowance > 0:
        lines.append(Line("accessories", "Trim and accessories", 1, "allowance", None, money(scope.accessories_allowance),
                          "materials"))
    for code in ("moving", "delivery", "disposal", "mobilization"):
        spec = scope.fixed_costs.get(code)
        if not spec:
            continue
        if "hours" in spec:
            amt = money(D(spec["hours"]) * D(spec["rate"]))
            lines.append(Line(code, code.capitalize(), float(spec["hours"]), "hours", D(spec["rate"]), amt, "labor"))
        else:
            lines.append(Line(code, code.capitalize(), 1, "fixed", None, money(spec["amount"]), "labor"))

    direct = sum((ln.amount for ln in lines), Decimal(0))
    overhead = money(direct * D(r.get("overhead_pct") or 0))
    markup = money(direct * D(r.get("markup_pct") or 0))
    subtotal = direct + overhead + markup
    minimum = D(r.get("minimum_job") or 0)
    min_adj = money(minimum - subtotal) if subtotal < minimum else Decimal(0)
    subtotal += min_adj
    discount = money(subtotal * scope.discount_pct) + money(scope.discount_amount)
    if discount > subtotal:
        raise EstimateError("the discount is larger than the estimate")
    discount_share = discount / subtotal if subtotal else Decimal(0)
    limit = D(r.get("discount_limit_pct") or 0)
    pre_tax = subtotal - discount
    # Tax applies to the taxable share of the discounted price, by category.
    tax_cfg = r.get("tax") or {}
    factor = (pre_tax / (direct + min_adj)) if direct + min_adj else Decimal(0)  # markup and discount spread over lines
    tax = Decimal(0)
    for kind, rate_key in (("materials", "materials_rate"), ("labor", "labor_rate")):
        rate = D(tax_cfg.get(rate_key) or 0)
        if rate:
            base = sum((ln.amount for ln in lines if ln.taxable == kind), Decimal(0)) * factor
            tax += money(base * rate)
    total = pre_tax + tax
    totals = {"direct_subtotal": str(money(direct)), "overhead": str(overhead), "markup": str(markup),
              "minimum_adjustment": str(min_adj), "discount": str(discount), "pre_tax": str(money(pre_tax)),
              "tax": str(money(tax)), "total": str(money(total)), "installed_sqft": round(installed, 2),
              "per_sqft_pre_tax": str(money(pre_tax / D(installed))),
              "discount_share": float(round(discount_share, 4)), "discount_needs_owner": bool(discount_share > limit),
              "unpriced": unpriced}
    flags = unpriced + flags
    return Result(lines, quantities, totals, flags)


def budget_range(total: Decimal, status: str) -> dict:
    """What a homeowner sees for a non-final estimate: a range, wider when less is verified."""
    spread = CONFIDENCE_RANGE.get(status, Decimal("0.30"))
    return {"low": str(money(total * (1 - spread))), "high": str(money(total * (1 + spread))), "status": status}


def status_for(scale_status: str, reviewed: bool, verified_within_tolerance: bool, signed_off: bool) -> str:
    """Overview section 05: conceptual (photo, approximate area), preliminary (customer measurements or automated
    scan), reviewed (contractor reviewed geometry and pricing), final (contractor confirmed scope, dimensions and
    terms)."""
    if scale_status in ("unscaled", "approximate"):
        return "conceptual"
    if signed_off and reviewed and verified_within_tolerance:
        return "final"
    if reviewed:
        return "reviewed"
    return "preliminary"


DEFAULT_ASSUMPTIONS = [
    "Areas come from the room model shown in this proposal; final quantities follow site verification.",
    "Material is priced on full cartons, including the stated waste allowance.",
    "Labor is priced on the installation area.",
    "Subfloor preparation and underlayment are allowances; actual work depends on site conditions.",
]
DEFAULT_EXCLUSIONS = [
    "Hidden subfloor damage, moisture remediation and leveling beyond the allowance (require site review).",
    "Moving heavy appliances, furniture or fixtures unless listed.",
    "Asbestos or hazardous-material testing and abatement.",
    "Taxes, permits and delivery unless listed.",
]
