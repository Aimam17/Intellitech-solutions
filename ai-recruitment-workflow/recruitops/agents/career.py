"""Daily candidate-plan housekeeping: trial reminders on day 23 and 28, and the end of each trial."""

from __future__ import annotations

from recruitops.agents.base import AgentContext, handles
from recruitops.models import CareerSubscription


@handles("careerai.trial_sweep", "communication")
def trial_sweep(ctx: AgentContext) -> dict:
    from recruitops.career import PRICE_USD, career_enabled, sweep

    if not career_enabled(ctx.session, ctx.tenant_id):
        return {"skipped": "candidate plan off"}
    actions = sweep(ctx.session, ctx.tenant_id)
    for a in actions:
        sub = ctx.session.get(CareerSubscription, a["subscription"])
        if sub is None:
            continue
        if "remind" in a:
            days_left = max(1, (sub.trial_ends_at - ctx.job.created_at).days + 1) if sub.trial_ends_at else 0
            template = "career_trial_reminder"
            values: dict[str, object] = {"days_left": days_left, "price": PRICE_USD,
                                         "after": "your plan starts" if sub.stripe_subscription_id
                                         else "your account moves to the free plan"}
            key = f"career-remind:{sub.id}:{a['remind']}"
        else:
            template = "career_trial_ended"
            values = {"outcome": "Your plan has started." if sub.status == "active"
                      else "Your account is on the free plan; nothing was charged."}
            key = f"career-ended:{sub.id}"
        ctx.enqueue("communication.template", "communication",
                    {"candidate_id": sub.candidate_id, "template": template, "with_portal_link": True,
                     "values": values, "key": key}, key=key)
    return {"actions": len(actions)}
