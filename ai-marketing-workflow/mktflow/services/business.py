"""Business onboarding configuration (proposal section 01) and the helpers agents use to read it."""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from mktflow.integrations.llm import CHANNELS
from mktflow.models import Claim, Tenant

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ConfigError(ValueError):
    pass


def validate(profile: dict, budgets: dict, sender: dict, compliance: dict) -> list[str]:
    """Problems that block saving. Missing optional fields are allowed (the onboarding checklist shows them)."""
    errs = []
    for o in profile.get("offers") or []:
        if not o.get("key") or not o.get("name"):
            errs.append("each offer needs a key and a name")
        if o.get("price") is not None and Decimal(str(o["price"])) < 0:
            errs.append(f"offer {o.get('key')}: price must be positive")
        if o.get("interval", "month") not in ("month", "year", "once"):
            errs.append(f"offer {o.get('key')}: interval is month, year or once")
    bad = set(profile.get("channels_enabled") or []) - CHANNELS
    if bad:
        errs.append(f"unknown channels: {sorted(bad)}")
    caps = (budgets or {}).get("channels") or {}
    if any(Decimal(str(v)) < 0 for v in caps.values()):
        errs.append("budget caps cannot be negative")
    total = Decimal(str((budgets or {}).get("monthly_total") or 0))
    if caps and sum(Decimal(str(v)) for v in caps.values()) > total:
        errs.append("channel caps add up to more than the monthly total")
    if sender.get("from_email") and not EMAIL.match(sender["from_email"]):
        errs.append("sender from_email is not an email address")
    if compliance.get("regulated") and not compliance.get("requirements"):
        errs.append("regulated businesses must describe their compliance requirements")
    return errs


def checklist(t: Tenant) -> list[dict]:
    p, s = t.profile or {}, t.sender or {}
    items = [("website", bool(p.get("website"))), ("brand voice and colors", bool((p.get("brand") or {}).get("voice"))),
             ("offers with prices", bool(p.get("offers")) and all(o.get("price") is not None for o in p["offers"])),
             ("ideal customer profile", bool((p.get("icp") or {}).get("summary"))), ("pain points", bool(p.get("pain_points"))),
             ("conversion goal", bool(p.get("conversion_goal"))), ("channels", bool(p.get("channels_enabled"))),
             ("budgets", bool((t.budgets or {}).get("monthly_total"))),
             ("verified sender and postal address", all(s.get(k) for k in ("from_name", "from_email", "postal_address"))),
             ("compliance requirements", bool((t.compliance or {}).get("requirements")))]
    return [{"item": k, "done": v} for k, v in items]


def config_dir() -> Path:
    from mktflow.config import get_settings

    d = get_settings().business_configs_dir
    return Path(d) if d else Path(__file__).resolve().parents[2] / "business-configs"


def load_config(name: str) -> dict:
    path = config_dir() / f"{re.sub(r'[^a-z0-9-]', '', name)}.json"
    if not path.exists():
        raise ConfigError(f"no business configuration named {name}")
    return json.loads(path.read_text())


def offer(t: Tenant, key: str | None) -> dict | None:
    return next((o for o in (t.profile or {}).get("offers", []) if o.get("key") == key), None)


def offer_prices(t: Tenant) -> list[str]:
    return [o.get("price_label") or f"${o['price']}" for o in (t.profile or {}).get("offers", []) if o.get("price") is not None]


def approved_claims(session: Session, tenant_id: str) -> list[str]:
    today = date.today()
    return [c.text for c in session.scalars(select(Claim).where(Claim.tenant_id == tenant_id, Claim.status == "approved"))
            if c.expires_on is None or c.expires_on >= today]


def facts_for_model(t: Tenant) -> dict:
    """What the drafting model may know about the business: no credentials, no budgets, no contacts."""
    p = t.profile or {}
    return {"name": t.name, "description": p.get("description"), "website": p.get("website"), "brand": p.get("brand"),
            "offers": [{k: o.get(k) for k in ("name", "price_label", "description", "includes")} for o in p.get("offers", [])],
            "icp": {"summary": (p.get("icp") or {}).get("summary")}, "pain_points": p.get("pain_points"),
            "competitors": p.get("competitors"), "conversion_goal": p.get("conversion_goal"),
            "channels_enabled": p.get("channels_enabled"), "hashtags": p.get("hashtags"),
            "sender_name": (t.sender or {}).get("from_name"), "regulated": bool((t.compliance or {}).get("regulated"))}


def restricted(t: Tenant) -> list[str]:
    return list((t.compliance or {}).get("restricted_audiences") or [])
