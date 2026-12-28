"""Commercial model (overview section 08): modules of one platform, proposed prices (not validated).

| Module                  | Indicative price      | Unlocks                                                         |
|-------------------------|-----------------------|-----------------------------------------------------------------|
| AI Floor Visualizer     | free / premium        | homeowners: free within limits; companies: premium (own textures, branded previews, 3D) |
| AI Floor Measure        | $99+/month            | plan tracing, scan import, site verification                    |
| AI Floor Estimate       | $149+/month           | rate cards, estimates, proposals                                |
| AI Flooring CRM         | $299+/month           | leads pipeline, scheduling, orders, invoices, job costing, command center |
| AI Flooring Marketplace | qualified lead fees   | receive homeowner requests (fees only once enabled and disclosed) |
| White-label Visualizer  | $499+/month           | embeddable visualizer for a retailer's or manufacturer's site    |

Contractor subscriptions come first; marketplace fees are introduced only after contractor supply and homeowner
demand exist (the platform setting ``marketplace_fees_enabled`` is off by default).
"""

from __future__ import annotations

from fastapi import HTTPException

MODULES = {
    "visualizer_premium": {"label": "AI Floor Visualizer (premium)", "price": "premium", "monthly_usd": None},
    "measure": {"label": "AI Floor Measure", "price": "$99+/month", "monthly_usd": 99},
    "estimate": {"label": "AI Floor Estimate", "price": "$149+/month", "monthly_usd": 149},
    "crm": {"label": "AI Flooring CRM", "price": "$299+/month", "monthly_usd": 299},
    "marketplace": {"label": "AI Flooring Marketplace", "price": "qualified lead fees", "monthly_usd": None},
    "white_label": {"label": "White-label Visualizer", "price": "$499+/month", "monthly_usd": 499},
}
HOMEOWNER_LIMITS = {"projects": 5, "renders_per_month": 40, "captures_per_project": 30}
WIDGET_LIMITS = {"renders_per_hour_per_visitor": 12}


def has(tenant, module: str) -> bool:
    return module in (tenant.modules or [])


def require(tenant, module: str) -> None:
    if tenant.kind == "consumer":
        return
    if tenant.subscription_status not in ("active", "trialing"):
        raise HTTPException(402, f"the subscription is {tenant.subscription_status}")
    if not has(tenant, module):
        raise HTTPException(402, f"this needs the {MODULES[module]['label']} module")


def catalog() -> dict:
    return {"modules": MODULES, "homeowner": HOMEOWNER_LIMITS,
            "note": "Proposed prices, not negotiated or validated. Offered as modules of one platform."}
