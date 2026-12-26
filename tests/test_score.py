"""Balanced two-lane scoring tests (funding lane vs hiring lane, symmetric buckets)."""
import json
from datetime import datetime, timedelta, timezone

from jobautomation.models import Lead
from jobautomation.score import score_breakdown, score_lead

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _ago(days: int) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def test_active_remote_intern_recent_clears_threshold():
    lead = Lead(source="himalayas", pub_date=_ago(3), intern=True, remote=True, work_mode="remote",
                stack_hits=["nestjs", "postgresql", "redis"], pay_status="paid")
    assert score_lead(lead, now=NOW) == 70          # 30 hiring + 10 intern + 5 remote + 25 stack
    assert lead.score_lane == "hiring"
    b = json.loads(lead.score_breakdown)
    assert b["hiring_pts"] == 30 and b["intent_pts"] == 15 and b["stack_pts"] == 25 and b["total"] == 70
    assert b["funding_pts"] == 0 and b["dual_bonus"] == 0


def test_undated_yc_remote_intern_clears_threshold():
    lead = Lead(source="yc", intern=True, remote=True, work_mode="remote",
                stack_hits=["python", "react", "postgresql"])
    assert score_lead(lead, now=NOW) == 55          # 15 undated + 10 intern + 5 remote + 25 stack
    assert lead.score_lane == "hiring"
    b = json.loads(lead.score_breakdown)
    assert b["hiring_pts"] == 15 and b["intent_pts"] == 15


def test_active_non_intern_non_remote_role_stays_below_threshold():
    lead = Lead(source="himalayas", pub_date=_ago(25), intern=False, remote=False, work_mode="unclear",
                stack_hits=["python"])
    assert score_lead(lead, now=NOW) == 30          # 15 (<=30d) + 15 stack, no intern/remote intent
    assert score_lead(lead, now=NOW) < 50


def test_funding_only_seed_recent_strong_stack_passes_weak_stack_fails():
    strong = Lead(source="rss:tc", funded=True, funding_days_ago=10, funding_stage="seed",
                  stack_hits=["nestjs", "postgresql", "redis"])
    assert score_lead(strong, now=NOW) == 60        # 25 recency + 10 seed + 25 stack
    assert strong.score_lane == "funded"
    weak = Lead(source="rss:tc", funded=True, funding_days_ago=10, funding_stage="seed")
    assert score_lead(weak, now=NOW) == 35          # 25 + 10, no open role, no stack
    assert score_lead(weak, now=NOW) < 50


def test_dual_signal_ranks_above_single_signal_and_caps_at_100():
    dual = Lead(source="himalayas", funded=True, funding_days_ago=5, funding_stage="seed",
                pub_date=_ago(3), intern=True, remote=True, work_mode="remote",
                stack_hits=["nestjs", "postgresql", "redis"])
    hiring_only = Lead(source="himalayas", pub_date=_ago(3), intern=True, remote=True,
                       work_mode="remote", stack_hits=["nestjs", "postgresql", "redis"])
    funded_only = Lead(source="rss:tc", funded=True, funding_days_ago=10, funding_stage="seed",
                       stack_hits=["nestjs", "postgresql", "redis"])
    d, h, f = score_lead(dual, now=NOW), score_lead(hiring_only, now=NOW), score_lead(funded_only, now=NOW)
    assert d == 85                                   # max(35, 30) + 15 intent + 10 dual + 25 stack
    assert dual.score_lane == "dual"
    assert 0 <= f < h < d <= 100
    b = json.loads(dual.score_breakdown)
    assert b["funding_pts"] == 35 and b["hiring_pts"] == 30 and b["dual_bonus"] == 10


def test_score_clamped_to_100():
    lead = Lead(source="himalayas", funded=True, funding_days_ago=2, funding_stage="pre_seed",
                pub_date=_ago(1), intern=True, remote=True, work_mode="remote",
                stack_hits=["a", "b", "c", "d"])
    assert score_lead(lead, now=NOW) <= 100


def test_onsite_and_geo_exclusion_penalties_still_apply():
    lead = Lead(source="himalayas", pub_date=_ago(3), intern=True, work_mode="onsite",
                remote_india_eligible=False, stack_hits=["a", "b", "c"])
    # 30 hiring + 10 intern - 15 onsite - 25 geo + 25 stack = 25
    assert score_lead(lead, now=NOW) == 25


def test_zero_for_onsite_non_hiring_lead():
    lead = Lead(raw_text="onsite fashion retail store manager", work_mode="onsite")
    assert score_lead(lead, now=NOW) == 0


def test_fresh_funding_counts_more_than_stale_and_yc_batch_is_tier0():
    fresh = Lead(source="rss:tc", funded=True, funding_days_ago=7, funding_stage="seed")
    stale = Lead(source="rss:tc", funded=True, funding_days_ago=120, funding_stage="seed")
    assert score_lead(fresh, now=NOW) == 35         # 25 + 10
    assert score_lead(stale, now=NOW) == 10         # stage only, no recency
    assert fresh.funding_tier == 3 and stale.funding_tier == 0

    yc_old = Lead(source="yc", funded=True, pub_date="2026-12-20T00:00:00+00:00")
    assert score_lead(yc_old, now=NOW) == 30        # undated YC listing, never funding points
    assert yc_old.funding_tier == 0
    assert score_breakdown(yc_old, now=NOW)["funding_pts"] == 0


def test_breakdown_persisted_on_lead():
    lead = Lead(source="himalayas", pub_date=_ago(10), intern=True, remote=True, work_mode="remote",
                stack_hits=["python", "django"])
    score_lead(lead, now=NOW)
    b = json.loads(lead.score_breakdown)
    assert set(b) >= {"lane", "funding_pts", "hiring_pts", "intent_pts", "dual_bonus",
                      "stack_pts", "penalty_pts", "total"}
    assert b["total"] == lead.score and b["lane"] == lead.score_lane
    assert lead.score_lane == "hiring" and lead.score == 25 + 15 + 20  # hiring + intent + 2 stack hits (10+5*2)
