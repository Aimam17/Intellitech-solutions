"""The proposal's agent workforce: one master agent and 12 specialized workers (section 03).

Every job in the queue belongs to exactly one agent (``agent_for``), so per-agent controls, budgets, metrics and
the command center share the same names. Each job receives a business id, structured input, its budget and the
business's scoped settings; each output records its run id, status and the object it produced.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Agent:
    name: str
    title: str
    responsibilities: str
    depends_on: tuple[str, ...] = ()


AGENTS: dict[str, Agent] = {a.name: a for a in (
    Agent("master", "Master orchestrator",
          "Plans and dispatches work, enforces approvals and caps, keeps state, audits and recovers failures."),
    Agent("market_research", "Market research", "Trends, competitors, positioning and market signals from approved sources.",
          ("master",)),
    Agent("lead_discovery", "Lead discovery", "Companies and authorized contacts from imports, inbound forms, CRM and contracted data.",
          ("master",)),
    Agent("strategy", "Strategy", "ICP, offer, channels, budget split within caps and the experiment plan.",
          ("market_research",)),
    Agent("content", "Content", "Emails, landing pages, posts, articles and scripts, checked against approved claims.",
          ("strategy",)),
    Agent("creative", "Creative", "Original visual assets with provenance and labels.", ("strategy",)),
    Agent("seo", "SEO", "Keyword research imports, content briefs and search position tracking.", ("strategy",)),
    Agent("social", "Social", "Schedules approved posts and records engagement.", ("content", "creative")),
    Agent("paid_ads", "Paid ads", "Prepares approved campaigns, reconciles spend and pauses at caps.", ("content", "creative")),
    Agent("email_outreach", "Email outreach", "Approved sequences, sending limits, replies and opt-outs.",
          ("content", "lead_discovery")),
    Agent("qualification", "Qualification", "Scores fit, intent, budget, access and timing with evidence.", ("lead_discovery",)),
    Agent("sales_crm", "Sales and CRM", "Demo scheduling, proposals, pipeline, checkout links and onboarding.", ("qualification",)),
    Agent("analytics", "Analytics", "Attribution, CAC, funnel, unit economics and recommended next tests.", ("master",)),
)}

_ROUTES: dict[str, str] = {
    "campaign.": "master",
    "event.": "master",
    "research.": "market_research",
    "leads.": "lead_discovery",
    "strategy.": "strategy",
    "content.": "content",
    "creative.": "creative",
    "seo.": "seo",
    "social.": "social",
    "ads.": "paid_ads",
    "spend.": "paid_ads",
    "outreach.": "email_outreach",
    "reply.": "email_outreach",
    "lead.": "qualification",
    "meeting.": "sales_crm",
    "proposal.": "sales_crm",
    "customer.": "sales_crm",
    "sales.": "sales_crm",
    "message.": "email_outreach",
    "analytics.": "analytics",
    "monitoring.": "analytics",
    "privacy.": "master",
}


def agent_for(job_type: str, fallback: str | None = None) -> str:
    if job_type in _ROUTES:
        return _ROUTES[job_type]
    best = max((p for p in _ROUTES if p.endswith(".") and job_type.startswith(p)), key=len, default=None)
    if best:
        return _ROUTES[best]
    return fallback if fallback in AGENTS else "master"
