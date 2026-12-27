"""Two-lane daily slot allocation (hiring/funded quotas + spillover) and rescore command tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jobautomation.pipeline as pl
from jobautomation.models import Lead

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _hiring(i: int, score: int, **kw) -> Lead:
    base = dict(company=f"Hire{i}", domain=f"hire{i}.ai", source="himalayas", score=score,
                score_lane="hiring", intern=True, remote=True, work_mode="remote",
                pub_date=(NOW - timedelta(days=2)).isoformat(), stack_hits=["nestjs", "postgresql", "redis"])
    base.update(kw)
    return Lead(**base)


def _funded(i: int, score: int, **kw) -> Lead:
    base = dict(company=f"Fund{i}", domain=f"fund{i}.ai", source="rss:tc", score=score,
                score_lane="funded", funded=True, funding_days_ago=5, funding_stage="seed",
                stack_hits=["nestjs", "postgresql", "redis"])
    base.update(kw)
    return Lead(**base)


def _lanes(leads):
    return [pl.lead_slot_lane(l) for l in leads]


def test_ten_funded_and_ten_hiring_picks_6_hiring_4_funded(settings):
    """Daily default: 20 drafts = 10 companies x 2 contacts -> 6 hiring + 4 funded companies."""
    leads = [_funded(i, 60 + i) for i in range(10)] + [_hiring(i, 50 + (i * 2)) for i in range(10)]
    ordered, stats = pl.plan_daily_selection(leads, settings)
    assert len(ordered) == 10
    lanes = _lanes(ordered)
    assert lanes.count("hiring") == 6 and lanes.count("funded") == 4
    assert stats["hiring_companies"] == 6 and stats["funded_companies"] == 4
    assert stats["hiring_drafts"] == 12 and stats["funded_drafts"] == 8
    assert stats["hiring_drafts"] + stats["funded_drafts"] == 20
    assert stats["max_companies"] == 10
    assert stats["spillover"] == 0
    # top-scoring companies within each lane are the ones picked
    assert all(l.company.startswith("Hire") for l in ordered if pl.lead_slot_lane(l) == "hiring")
    assert {l.company for l in ordered} == {
        "Hire9", "Hire8", "Hire7", "Hire6", "Hire5", "Hire4",
        "Fund9", "Fund8", "Fund7", "Fund6",
    }


def test_spillover_when_only_one_hiring_company(settings):
    leads = [_hiring(0, 70)] + [_funded(i, 60 + i) for i in range(10)]
    ordered, stats = pl.plan_daily_selection(leads, settings)
    assert len(ordered) == 10
    assert stats["hiring_companies"] == 1 and stats["funded_companies"] == 9
    assert stats["spillover"] == 5 and stats["spillover_funded"] == 5 and stats["spillover_hiring"] == 0
    assert stats["hiring_drafts"] == 2 and stats["funded_drafts"] == 18


def test_spillover_when_only_one_funded_company(settings):
    leads = [_hiring(i, 50 + i) for i in range(10)] + [_funded(0, 65)]
    ordered, stats = pl.plan_daily_selection(leads, settings)
    assert len(ordered) == 10
    assert stats["hiring_companies"] == 9 and stats["funded_companies"] == 1
    assert stats["spillover"] == 3 and stats["spillover_hiring"] == 3 and stats["spillover_funded"] == 0
    assert stats["hiring_drafts"] == 18 and stats["funded_drafts"] == 2


def test_below_threshold_leads_are_dropped_and_counted(settings):
    leads = ([_hiring(i, 70) for i in range(3)] + [_funded(i, 65) for i in range(2)]
             + [_hiring(10 + i, 35) for i in range(3)] + [_funded(10 + i, 40) for i in range(4)])
    ordered, stats = pl.plan_daily_selection(leads, settings)
    assert len(ordered) == 5
    assert stats["dropped_below_threshold"] == {"hiring": 3, "funded": 4}
    assert stats["summary"].startswith("selected hiring=3 companies (6 drafts), funded=2 companies (4 drafts), spillover=0")


def test_dual_lane_lead_counts_toward_hiring_slot(settings):
    dual = _funded(0, 85, source="himalayas", score_lane="dual", funded=True, funding_days_ago=5)
    leads = [dual] + [_hiring(i, 60) for i in range(1, 5)] + [_funded(i, 62) for i in range(1, 5)]
    ordered, stats = pl.plan_daily_selection(leads, settings)
    assert stats["hiring_companies"] == 5 and stats["funded_companies"] == 4
    assert pl.lead_slot_lane(dual) == "hiring"
    assert ordered[0] is dual   # highest score among hiring picks


def test_dedupes_multiple_leads_from_same_company(settings):
    a = _hiring(0, 55)
    b = _hiring(0, 72)
    leads = [a, b] + [_funded(i, 60) for i in range(4)]
    ordered, stats = pl.plan_daily_selection(leads, settings)
    companies = [l.company for l in ordered]
    assert companies.count("Hire0") == 1
    assert ordered[0] is b   # higher-scoring lead represents the company
    assert stats["hiring_companies"] == 1


def test_plan_uses_actual_score_model(settings):
    """End-to-end: real score_lead output (not hand-set scores) feeds the selector."""
    from jobautomation.score import score_lead
    pub = (NOW - timedelta(days=2)).isoformat()
    hiring = [Lead(company=f"H{i}", domain=f"h{i}.ai", source="himalayas", pub_date=pub, intern=True,
                   remote=True, work_mode="remote", stack_hits=["nestjs", "postgresql", "redis"])
              for i in range(6)]
    funded = [Lead(company=f"F{i}", domain=f"f{i}.ai", source="rss:tc", funded=True, funding_days_ago=5,
                   funding_stage="seed", stack_hits=["nestjs", "postgresql", "redis"]) for i in range(6)]
    for l in hiring + funded:
        score_lead(l, now=NOW)
    ordered, stats = pl.plan_daily_selection(hiring + funded, settings)
    assert stats["hiring_companies"] == 6 and stats["funded_companies"] == 4
    assert len(ordered) == 10


def test_rescore_updates_only_pending_rows(settings, db):
    pub = (NOW - timedelta(days=2)).isoformat()
    rows = {
        "new": Lead(company="NewHire", domain="newhire.ai", source="himalayas", pub_date=pub, intern=True,
                    remote=True, work_mode="remote", stack_hits=["nestjs", "postgresql", "redis"],
                    score=20, status="new"),
        "enriched": Lead(company="EnrFund", domain="enrfund.ai", source="rss:tc", funded=True, funding_days_ago=5,
                         funding_stage="seed", stack_hits=["nestjs", "postgresql", "redis"],
                         score=15, status="enriched"),
        "drafted": Lead(company="DraftedCo", domain="drafted.ai", source="himalayas", pub_date=pub, intern=True,
                        remote=True, work_mode="remote", stack_hits=["nestjs", "postgresql", "redis"],
                        score=20, status="drafted"),
        "sent": Lead(company="SentCo", domain="sent.ai", source="himalayas", pub_date=pub, intern=True,
                     remote=True, work_mode="remote", stack_hits=["nestjs", "postgresql", "redis"],
                     score=20, status="sent"),
        "rejected_score": Lead(company="RejCo", domain="rej.ai", source="himalayas", pub_date=pub, intern=True,
                               remote=True, work_mode="remote", stack_hits=["nestjs", "postgresql", "redis"],
                               score=20, status="rejected_score"),
    }
    ids = {k: db.insert_lead(v) for k, v in rows.items()}

    dry = pl.rescore_pending(settings, db, dry_run=True)
    assert dry["scanned"] == 2 and dry["dry_run"] is True
    assert dry["before_above_threshold"]["below"] == 2
    assert dry["after_above_threshold"]["hiring"] == 1 and dry["after_above_threshold"]["funded"] == 1
    assert db.conn.execute("SELECT score FROM leads WHERE id=?", (ids["new"],)).fetchone()["score"] == 20

    res = pl.rescore_pending(settings, db, dry_run=False)
    assert res["changed"] == 2
    got = {r["company"]: dict(r) for r in db.conn.execute("SELECT company, score, score_lane, status FROM leads")}
    assert got["NewHire"]["score"] == 70 and got["NewHire"]["score_lane"] == "hiring"
    assert got["EnrFund"]["score"] == 60 and got["EnrFund"]["score_lane"] == "funded"
    for untouched in ("DraftedCo", "SentCo", "RejCo"):
        assert got[untouched]["score"] == 20 and not got[untouched]["score_lane"]
