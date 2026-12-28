"""Deterministic engines: scoring, claims, economics, outreach rendering, contacts rules, booking, creative."""

from decimal import Decimal

import pytest

from mktflow.services import claims, contacts, creative, economics, scoring


def test_proposal_scoring_example():
    f = {k: {"value": v, "evidence": "x"} for k, v in (("icp_fit", 90), ("intent", 75), ("budget", 80), ("access", 85), ("timing", 70))}
    s = scoring.compute(f)
    assert s.score == 81.5 and s.band == "prioritize" and not s.flags


def test_bands_and_unknowns_are_flagged_not_assumed():
    assert scoring.band(80) == "prioritize" and scoring.band(79.9) == "nurture" and scoring.band(59.9) == "low"
    s = scoring.compute({"icp_fit": {"value": 100, "evidence": "industry"}, "intent": None})
    assert s.score == 30 and s.potential_max == 100 and any("no evidence" in f for f in s.flags)


def test_rules_use_recorded_facts_only():
    profile = {"icp": {"industries": ["flooring"], "min_employees": 5, "max_employees": 500, "regions": ["US"], "min_locations": 2,
                       "intent_signals": ["expansion"], "budget_employees_threshold": 10}}
    acc = {"industry": "flooring", "employees": 24, "locations": 3, "region": "US",
           "signals": [{"type": "expansion", "source": "news"}, {"type": "made_up", "source": "x"}]}
    v = scoring.rules(profile=profile, account=acc, contact={"title": "Owner"}, events=[])
    assert v["icp_fit"]["value"] == 100 and v["intent"]["value"] == 60 and v["access"]["value"] == 85
    assert v["timing"] is None  # nothing said about timing
    assert scoring.rules(profile=profile, account=None, contact=None, events=[])["icp_fit"] is None


def test_person_overrides_rules_only_with_attribution():
    merged = scoring.merge({"timing": None}, {"timing": {"value": 90, "evidence": "said Q1", "by": "user:a@b.test"},
                                              "budget": {"value": 100, "evidence": "?", "by": "rules"}})
    assert merged["timing"]["value"] == 90 and "budget" not in merged


def test_claims_check():
    approved = ["Contractors in our pilot cut quoting time by 40%"]
    ok = claims.check("Contractors in our pilot cut quoting time by 40%. Plans from $499/mo. Book a 20-minute demo.",
                      claims=approved, offer_prices=["$499/mo"])
    assert ok["ok"] and ok["used_claims"] == approved
    bad = claims.check("We are the best visualizer. We grew revenue 3x. Only $399 today!", claims=approved, offer_prices=["$499/mo"])
    issues = " ".join(f["issue"] for f in bad["findings"])
    assert not bad["ok"] and "superlative" in issues and "3x" in issues and "price not in" in issues
    reuse = claims.check("We cut quoting time by 40%.", claims=approved, offer_prices=[])
    assert reuse["ok"] and reuse["findings"][0]["severity"] == "review"
    assert not claims.check("[NEEDS APPROVED CLAIM] about savings.", claims=[], offer_prices=[])["ok"]
    health = claims.check("Track habits that prevent heart disease.", claims=[], offer_prices=[], regulated=True)
    assert not health["ok"] and "health claim" in health["findings"][0]["issue"]


def test_economics_reproduces_the_proposal():
    c = economics.cohort(1000, 0.10, 0.10, 499, 6, 1500, 0.75)
    assert c == {**c, "customers": 10, "mrr": "4990.00", "gross_revenue": "29940.00", "spend_only_cac": "150.00",
                 "contribution_after_spend": "20955.00"}
    assert [r["arr"] for r in economics.arr_table(999, [10, 25, 50, 100, 250])] == \
        ["119880.00", "299700.00", "599400.00", "1198800.00", "2997000.00"]


def test_budget_split_respects_caps():
    out = economics.split_budget(Decimal("1500"), {"google_ads": 600, "linkedin": 400, "email": 200}, ["google_ads", "linkedin", "email"])
    assert out == {"google_ads": "500.00", "linkedin": "400.00", "email": "200.00"}
    assert sum(Decimal(v) for v in out.values()) <= Decimal("1500")


def test_contact_rules():
    with pytest.raises(contacts.ImportRefused):
        contacts.check_source("patient list from the clinic")
    with pytest.raises(contacts.ImportRefused):
        contacts.check_source("students 2026")
    contacts.check_source("webinar sign-ups, Dec 2026")
    assert contacts.domain_of("A@Example.test") == "example.test"


def test_outreach_fill_never_invents():
    from types import SimpleNamespace

    from mktflow.services.outreach import fill

    tpl = "Hi {{first_name}},\n\nTeams like {{company}} lose time. I noticed {{personal_note}}.\n\nThanks"
    with_note = SimpleNamespace(first_name="Dana", evidence=[{"text": "you opened a showroom", "source": "news"}])
    without = SimpleNamespace(first_name=None, evidence=[])
    acc = SimpleNamespace(name="Oak Floors")
    assert "I noticed you opened a showroom." in fill(tpl, with_note, acc)
    out = fill(tpl, without, None)
    assert "noticed" not in out and "Hi there" in out and "your team" in out


def test_creative_card_is_png():
    png = creative.card(headline="Quotes your customers can picture", subline="One workflow", business="AI Flooring", label="Illustrative concept")
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 2000
