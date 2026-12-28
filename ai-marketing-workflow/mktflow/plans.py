"""Optional SaaS commercialization (proposal section 11). Suggested prices, not validated.

| Tier             | Suggested monthly price |
|------------------|-------------------------|
| Starter          | $299                    |
| Pro              | $999                    |
| Agency           | $2,499                  |
| Managed workforce| $4,999+                 |

The platform starts as an internal tool for the portfolio's own businesses (plan ``internal``); tiers apply only if
it is commercialized after repeatable results. Ads and data usage may be billed separately.
"""

from __future__ import annotations

TIERS = {
    "internal": {"label": "Internal (portfolio business)", "monthly_usd": None, "businesses": None},
    "starter": {"label": "Starter", "monthly_usd": 299, "businesses": 1},
    "pro": {"label": "Pro", "monthly_usd": 999, "businesses": 1},
    "agency": {"label": "Agency", "monthly_usd": 2499, "businesses": 10},
    "managed": {"label": "Managed workforce", "monthly_usd": 4999, "businesses": None},
}


def catalog() -> dict:
    return {"tiers": TIERS, "note": "Suggested prices, not validated. Ads and data usage may be separate."}
