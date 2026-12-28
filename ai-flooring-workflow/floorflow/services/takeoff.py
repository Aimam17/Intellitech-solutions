"""Takeoff: turn a room model and a design option into the estimating engine's inputs.

Shared geometry drives estimating: each room's floor area (less exclusions) goes to the product chosen for the
room, each zone's area to the zone's product; removal follows each room's existing floor; baseboards, transitions
and stairs come from the same rooms. Product prices are the current revisions at estimate time and are recorded
with the estimate, so the estimate can always be reproduced.
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from sqlalchemy.orm import Session

from floorflow.models import DesignOption, Product, RateCard, RoomModel
from floorflow.services import catalog, estimating, geometry


class TakeoffError(ValueError):
    pass


def build_inputs(session: Session, model: RoomModel, option: DesignOption, options: dict, products_tenant: set[str]) -> dict:
    """Returns {"products": [ProductInput], "scope": Scope, "rooms": metrics, "flags": [...], "revisions": {...}}.
    ``products_tenant``: tenants whose catalog may be used (the pricing company's own, and the platform's for
    homeowner budget estimates)."""
    metrics = geometry.model_metrics(model.rooms)
    by_room = {m["id"]: m for m in metrics["rooms"]}
    flags = list(metrics["flags"]) + list(model.flags or [])
    sel_room: dict[str, dict] = {}
    sel_zone: dict[tuple[str, str], dict] = {}
    for s in option.selections or []:
        if s.get("zone_id"):
            sel_zone[(str(s["room_id"]), str(s["zone_id"]))] = s
        else:
            sel_room[str(s.get("room_id"))] = s
    areas: dict[tuple[str, str, float | None], float] = defaultdict(float)
    products: dict[str, Product] = {}

    def product_for(sel: dict) -> Product:
        p = session.get(Product, sel.get("product_id"))
        if p is None or p.tenant_id not in products_tenant or not p.active:
            raise TakeoffError(f"product {sel.get('product_id')} is not in the catalog")
        products[p.id] = p
        return p

    removal: dict[str, float] = defaultdict(float)
    baseboard_lf = transitions = stairs = 0.0
    for rid, m in by_room.items():
        room_sel = sel_room.get(rid)
        assigned = False
        for zid, zarea in m["zones"].items():
            zs = sel_zone.get((rid, zid)) or room_sel
            if zs:
                p = product_for(zs)
                areas[(p.id, zs.get("pattern", "straight"), zs.get("waste_override"))] += zarea
                assigned = True
            else:
                flags.append(f"{m['name']}: no product chosen for zone {zid}")
        if m["remainder_sqft"] > 0:
            if room_sel:
                p = product_for(room_sel)
                areas[(p.id, room_sel.get("pattern", "straight"), room_sel.get("waste_override"))] += m["remainder_sqft"]
                assigned = True
            else:
                flags.append(f"{m['name']}: no product chosen; not included")
        if not assigned:
            continue
        room = next(r for r in model.rooms if str(r.get("id")) == rid)
        existing = room.get("existing_floor") or "unknown"
        if options.get("removal", True) and existing not in ("none", "concrete", "subfloor"):
            removal["default" if existing == "unknown" else existing] += m["net_sqft"]
        baseboard_lf += m["baseboard_lf"]
        transitions += m["transitions"]
        stairs += m["stairs"]
    if not areas:
        raise TakeoffError("no rooms have a product: choose flooring in the design first")

    inputs, revisions = [], {}
    for (pid, pattern, waste_override), area in sorted(areas.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        p = products[pid]
        rev = catalog.current_revision(session, p.id)
        if rev is None:
            raise TakeoffError(f"{p.sku} has no price")
        if rev.availability == "discontinued":
            flags.append(f"{p.sku} is discontinued")
        elif rev.availability == "backorder":
            flags.append(f"{p.sku} is on backorder ({rev.lead_time_days or '?'} days)")
        revisions[p.id] = rev.id
        inputs.append(estimating.ProductInput(p.id, rev.id, p.sku, p.name, p.category, Decimal(rev.material_cost_sqft),
                                              p.coverage_sqft, p.unit, area, pattern, options.get("install_method"),
                                              waste_override if waste_override is not None else p.waste_default))
    if options.get("baseboard_lf") is not None:
        baseboard_lf = float(options["baseboard_lf"])
    fixed = {k: v for k, v in (options.get("fixed_costs") or {}).items() if k in ("moving", "delivery", "disposal", "mobilization")}
    scope = estimating.Scope(
        installed_sqft=sum(i.area_sqft for i in inputs), baseboard_lf=baseboard_lf, transitions=int(transitions),
        stairs=int(stairs), removal=dict(removal), prep=options.get("prep", True), underlayment=options.get("underlayment", True),
        baseboard=options.get("baseboard", True), accessories_allowance=Decimal(str(options.get("accessories_allowance", 0))),
        fixed_costs=fixed, discount_pct=Decimal(str(options.get("discount_pct", 0))),
        discount_amount=Decimal(str(options.get("discount_amount", 0))))
    if removal.get("default"):
        flags.append("Existing floor not confirmed in some rooms: removal priced at the default rate")
    return {"products": inputs, "scope": scope, "rooms": metrics, "flags": flags, "revisions": revisions}


def rates_for(card: RateCard | None) -> dict:
    return estimating.merged_rates(card.rates if card else None)
