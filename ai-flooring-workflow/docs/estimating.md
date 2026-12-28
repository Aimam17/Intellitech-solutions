# Estimating

The estimate is a rules engine (`floorflow/services/estimating.py`), not a model. The contractor configures rates per
product category, installation method and market in a versioned rate card; real catalog prices override the
overview's example values. The same room model that draws the takeoff and the 3D view supplies the areas.

## Inputs

| From | What |
|---|---|
| Room model (`services/geometry.py`) | Net floor area per room (gross minus exclusions such as islands or hearths), zones with their own product, perimeter minus door widths for baseboard, doorways with transitions, stair counts, existing floor (for removal) |
| Design option | Product per room or zone, pattern (straight, diagonal, herringbone, chevron, brick), direction, optional waste override |
| Catalog revision | Material cost per sq ft, carton coverage, unit, supplier, availability. Each estimate pins the revision it used |
| Rate card version | Labor and waste per category, removal per existing floor, prep, underlayment, baseboard, transitions, stairs, pattern labor factors, overhead, markup, tax on materials and labor, minimum job, discount limit |
| Options | Removal, prep, underlayment, baseboard on/off, accessories allowance, fixed costs (moving, delivery, disposal as amount or hours × rate), discount |

## Method

* **Cartons** = round up [area × (1 + waste + pattern allowance) / coverage per carton]. Material is priced on the
  purchased area (full cartons).
* **Labor** is on the installed area, not on waste, times any pattern labor factor.
* **Removal, prep, underlayment** are per installed sq ft (underlayment only for categories that use it).
* **Baseboard** is per linear foot; **transitions** and **stairs** are per unit. A count with no configured unit price is
  listed as unpriced: never guessed, and a final estimate is refused until it is priced.
* **Overhead and markup** are percentages of direct cost; then minimum job, discount and tax.
* **Waste suggestion.** `geometry.suggested_waste` lays rows across the room in the chosen direction, reusing offcuts
  that keep joints staggered, and reports the resulting waste. It is a suggestion; the contractor sets the waste.

## The overview's worked examples (tests reproduce them exactly)

1,000 sq ft of LVP, preliminary (`tests/test_engines.py::test_overview_worked_example_1000_sqft_lvp`):

| Line | Calculation | Cost |
|---|---|---|
| Flooring material | 1,100 sq ft → 55 cartons × 20 sq ft at $3.50 | $3,850 |
| Installation labor | 1,000 × $2.50 | $2,500 |
| Removal | 1,000 × $1.00 | $1,000 |
| Subfloor preparation allowance | 1,000 × $0.75 | $750 |
| Underlayment allowance | 1,000 × $0.50 | $500 |
| Baseboards and trim | 120 lf × $3 | $360 |
| Direct subtotal | | $8,960 |
| Contractor markup | 20% of direct cost | $1,792 |
| Pre-tax estimate | $10.75 per installed sq ft | $10,752 |

Engineered European oak, 1,000 sq ft, the overview's example proposal with no markup: materials $7,150, labor $4,000,
removal $1,000, preparation $750, trim and accessories $500, total $13,400.

The overview's example rates (material / labor / waste / pack): LVP $3.50 / $2.50 / 10% / 20; laminate $2.75 / $2.50 /
10% / 20; engineered hardwood $6.50 / $4.00 / 10% / 20; solid hardwood $8.50 / $5.00 / 10% / 20; porcelain tile $5.00 /
$7.00 / 15% / 16; natural stone $12.00 / $10.00 / 15% / 10. They are the defaults until a company saves its own rate
card, and estimates priced with them are flagged. Carpet, ceramic tile and epoxy have no example rates.

## Status and approval

| Status | When | What the homeowner sees |
|---|---|---|
| Conceptual | Photo only, no scale | Budget range ±30% |
| Preliminary | Customer measurements, plan or scan; assumptions stated | ±15% |
| Reviewed | Contractor reviewed geometry and pricing with its own rate card | ±5% |
| Final | Measurements verified on site within tolerance, conditions recorded, every item priced, manager sign-off (owner for large discounts) | The proposal price |

Only a final proposal can be accepted. Final proposals carry the assumptions and exclusions: hidden subfloor damage,
moisture and leveling beyond the allowance need site review; taxes, permits and delivery unless listed.
