from datetime import date, timedelta
from decimal import Decimal

import pytest

from clipflow.engines import dedupe, scoring
from clipflow.engines import highlight_detection as ed
from clipflow.engines.clipping_adapter import Interval, benchmark
from clipflow.integrations.llm import verify_title
from clipflow.shared import licensing as rights
from clipflow.shared.models import ClipCandidate, ContentRight
from clipflow.shared.states import InvalidTransition, transition


def right(**kw):
    base = dict(status="active", evidence_ref="contracts/x.pdf", starts_on=date.today() - timedelta(days=1),
                expires_on=date.today() + timedelta(days=30), platforms=["youtube"], commercial_use=True, campaign_use=False,
                ai_editing_allowed=True, third_party_clearances=[])
    base.update(kw)
    return ContentRight(**base)


def test_rights_gate():
    assert not rights.check(None).allowed
    assert rights.check(right(), platform="youtube", commercial=True).allowed
    assert "license does not cover tiktok" in rights.check(right(), platform="tiktok").reasons
    assert not rights.check(right(expires_on=date.today() - timedelta(days=1))).allowed
    assert not rights.check(right(status="disputed")).allowed
    assert not rights.check(right(), campaign=True).allowed
    assert not rights.check(right(ai_editing_allowed=False), ai_editing=True).allowed
    # No commercial GTA clearance, no monetized GTA clip -- but noncommercial review is not blocked by it
    assert not rights.check(right(), commercial=True, tags=["gta"]).allowed
    assert rights.check(right(), commercial=False, tags=["gta"]).allowed
    assert rights.check(right(third_party_clearances=["rockstar_gta_commercial"]), commercial=True, tags=["gta"]).allowed


def test_score_weights_and_missing_data():
    assert abs(sum(scoring.WEIGHTS.values()) - 1) < 1e-9
    full = {k: 80.0 for k in scoring.WEIGHTS}
    assert scoring.score(full).score == 80.0 and scoring.score(full).priority == "high"
    partial = {**full, "velocity": None, "historical_niche": None}
    s = scoring.score(partial)
    assert s.missing == ["historical_niche", "velocity"] and s.coverage == 0.75 and s.score == 80.0
    assert scoring.score({k: 70.0 for k in scoring.WEIGHTS}).priority == "review"
    assert scoring.score({k: 50.0 for k in scoring.WEIGHTS}).priority == "defer"


def test_expected_contribution_and_payable():
    kw = dict(p_approval=0.6, expected_views=20000, rate_per_1k=Decimal("1.50"), fee_pct=Decimal("10"),
              per_post_cap=Decimal("50"), budget_remaining=Decimal("500"), incremental_cost=Decimal("0.10"))
    assert scoring.expected_contribution(**kw, eligible=True) == Decimal("16.10")  # 0.6*20000*1.35/1000 - 0.10
    assert scoring.expected_contribution(**kw, eligible=False) == Decimal("-0.10")  # unverified: zero revenue
    assert scoring.expected_contribution(**{**kw, "per_post_cap": Decimal("5")}, eligible=True) == Decimal("4.90")
    assert scoring.payable(40000, Decimal("1.50"), Decimal("10"), Decimal("50")) == Decimal("45.00")
    assert scoring.payable(18000, Decimal("1.50"), Decimal("10"), Decimal("50")) == Decimal("24.30")


def test_detection_merges_signals_with_context():
    segs = [{"start": 0, "end": 10, "text": "walking around"}, {"start": 10, "end": 14, "text": "no way [laughter]"},
            {"start": 14, "end": 30, "text": "anyway"}]
    chat = [{"t": t, "messages": 300 if t == 12 else 30} for t in range(0, 30, 2)]
    evs = ed.detect(segments=segs, duration_s=30, chat=chat)
    assert len(evs) == 1
    e = evs[0]
    assert {t.kind for t in e.triggers} >= {"laughter", "reaction", "chat_spike"}
    assert e.context_start_s < e.start_s and e.context_end_s > e.end_s
    assert e.chat_peak_ratio and e.chat_peak_ratio > 5


def test_quiet_stream_produces_nothing():
    segs = [{"start": i, "end": i + 5, "text": "just chatting about the weather"} for i in range(0, 60, 5)]
    assert ed.detect(segments=segs, duration_s=60, chat=[{"t": t, "messages": 30} for t in range(0, 60, 5)]) == []


def test_title_quotes_must_be_verbatim():
    t = "he said no way he actually did it"
    assert verify_title('Creator: "no way he actually did it"', t) == 'Creator: "no way he actually did it"'
    assert verify_title('Creator: "I quit streaming forever"', t) == "Creator"


def test_dedupe():
    assert dedupe.transcript_similarity("no way he actually did it bro", "no way he actually did it bro what") > 0.6
    assert dedupe.phash_distance("ffff0000ffff0000", "ffff0000ffff0001") == 1


def test_benchmark_precision_recall():
    r = benchmark([Interval(10, 30), Interval(100, 120)], [Interval(12, 32), Interval(200, 230)])
    assert r["precision"] == 0.5 and r["recall"] == 0.5


def test_state_machine_rejects_skips():
    c = ClipCandidate(state="discovered")

    class S:
        def add(self, _):
            pass

    with pytest.raises(InvalidTransition):
        transition(S(), c, "human_approved", "test")
    with pytest.raises(InvalidTransition):
        transition(S(), c, "published", "test")
