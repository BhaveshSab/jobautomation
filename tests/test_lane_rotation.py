"""Offline tests: daily lane rotation, early hiring-lead domain resolution, and relaxed YC score gates."""
from datetime import datetime

import jobautomation.pipeline as pl
from jobautomation.db import IST
from jobautomation.models import Lead


def _lead(**kw):
    base = dict(company="Acme", domain="acme.ai", source="himalayas",
                raw_text="Remote backend internship, NestJS PostgreSQL, worldwide. Stipend $1500/month.",
                work_mode="remote", remote_india_eligible=True, remote=True, stipend_signal=True,
                pay_status="paid", intern=True, stack_hits=["nestjs", "postgresql"])
    base.update(kw)
    return Lead(**base)


def test_lane_rotation_day_odd_even_and_disabled(settings):
    odd = datetime(2026, 12, 25, 12, 0, tzinfo=IST)
    even = datetime(2026, 12, 26, 12, 0, tzinfo=IST)
    assert pl.lane_rotation_day(settings, now=odd) == (25, True)
    assert pl.lane_rotation_day(settings, now=even) == (26, False)
    settings.lane_rotation = False
    assert pl.lane_rotation_day(settings, now=even) == (26, True)  # disabled -> funding-first True


def test_candidate_priority_flips_between_odd_and_even_days():
    yc = _lead(source="yc", domain="ycco.ai", funded=True)
    funding = _lead(source="rss:TechCrunch", domain="fundedco.ai", funded=True,
                    funding_summary="FundedCo raises $5M seed")
    hiring = _lead(source="himalayas", domain="hiredco.ai")
    odd = sorted([yc, hiring, funding], key=lambda l: pl.candidate_priority(l, funding_first=True), reverse=True)
    even = sorted([yc, hiring, funding], key=lambda l: pl.candidate_priority(l, funding_first=False), reverse=True)
    assert odd == [funding, hiring, yc]
    assert even == [yc, hiring, funding]


def test_enrichment_order_even_day_prefers_yc_and_hiring(settings):
    settings.funded_daily_reserved_slots = 3
    yc = _lead(company="YcCo", source="yc", domain="ycco.ai", funded=True, score=20)
    funding = _lead(company="FundedCo", source="rss:TechCrunch", domain="fundedco.ai",
                    funded=True, funding_tier=3, score=65)
    hiring = _lead(company="HireCo", source="himalayas", domain="hireco.ai", score=55)
    even = pl.enrichment_order([funding, hiring, yc], settings, funding_first=False)
    assert [l.company for l in even] == ["YcCo", "HireCo", "FundedCo"]
    odd = pl.enrichment_order([funding, hiring, yc], settings, funding_first=True)
    assert odd[0].company == "FundedCo"


def test_yc_score_gates_are_relaxed_but_global_gates_unchanged(settings):
    yc = _lead(source="yc")
    rss = _lead(source="rss:Entrackr")
    assert pl._pre_score_floor(yc, settings) == 15
    assert pl._pre_score_floor(rss, settings) == 35
    assert pl._final_score_threshold(yc, settings) == 30
    assert pl._final_score_threshold(rss, settings) == 50


def test_run_daily_resolves_hiring_lead_domain_before_scoring(settings, db, monkeypatch):
    from tests.test_daily_contacts_telegram import _mock_all
    _mock_all(monkeypatch)
    settings.lane_rotation = False
    seen = []

    def fake_resolve(company, *, context="", article_url="", gemini=None, **kw):
        seen.append((company, article_url))
        return "acme.ai"

    monkeypatch.setattr(pl, "resolve_company_domain", fake_resolve)
    monkeypatch.setattr(pl, "fetch_site_text_detailed",
                        lambda target, s, **kw: ("Remote NestJS PostgreSQL software startup site.", {
                            "ok": True, "transient": False, "homepage_ok": True, "pages_fetched": 1, "emails": []}))
    lead = _lead(company="Acme", domain="", source="himalayas",
                 source_url="https://himalayas.app/companies/acme/jobs/backend-intern",
                 pub_date=datetime.now(__import__("datetime").timezone.utc).isoformat(),
                 contact_email="founder@acme.ai", contact_name="Ada Lovelace",
                 contact_first="Ada", contact_role="founder")
    monkeypatch.setattr(pl, "collect_all", lambda s, db=None: [lead])
    out = pl.run_daily(settings, db)
    assert seen and seen[0][0] == "Acme"
    assert out["domains_resolved_early"] == 1
    rows = db.conn.execute("SELECT company, domain, status FROM leads ORDER BY id").fetchall()
    assert rows[0]["domain"] == "acme.ai" and rows[0]["status"] in ("drafted", "gmail_draft")


def test_run_daily_allows_genuine_yc_score_32_past_pre_floor(settings, db, monkeypatch):
    from tests.test_daily_contacts_telegram import _mock_all
    _mock_all(monkeypatch)
    settings.lane_rotation = False
    settings.max_candidates_per_run = 1
    yc = _lead(company="YcCo", source="yc", domain="ycco.ai", funded=True,
               work_mode="unclear", remote=False, remote_india_eligible=None,
               stipend_signal=False, pay_status="unknown", stack_hits=["python"],
               contact_email="founder@ycco.ai", contact_name="Ada Lovelace",
               contact_first="Ada", contact_role="founder")
    # Score 32 is below the global pre-enrichment floor (35) and final threshold (50),
    # but above the relaxed YC gates (15 / 30) -> genuine YC lead is enriched and drafted.
    monkeypatch.setattr(pl, "score_lead", lambda lead, s=None, now=None: 32)
    monkeypatch.setattr(pl, "collect_all", lambda s, db=None: [yc])
    out = pl.run_daily(settings, db)
    rows = db.conn.execute("SELECT company, status, score FROM leads ORDER BY id").fetchall()
    assert [(r["company"], r["status"], r["score"]) for r in rows] == [("YcCo", "drafted", 32)]
    assert out["drafted"] == 1


def test_process_lead_applies_relaxed_yc_floor(settings, db, monkeypatch):
    """Single-lead path (add-url/add-text/Telegram paste) must use the same YC floor as run_daily."""
    from tests.test_daily_contacts_telegram import _mock_all
    import jobautomation.gemini as gmod
    from jobautomation.enrich import Enricher
    _mock_all(monkeypatch)
    settings.max_candidates_per_run = 1
    yc = _lead(company="YcCo", source="yc", domain="ycco.ai", funded=True,
               work_mode="unclear", remote=False, remote_india_eligible=None,
               stipend_signal=False, pay_status="unknown", stack_hits=["python"],
               contact_email="founder@ycco.ai", contact_name="Ada Lovelace",
               contact_first="Ada", contact_role="founder")
    monkeypatch.setattr(pl, "score_lead", lambda lead, s=None, now=None: 32)
    gemini = gmod.GeminiClient(settings)
    enricher = Enricher(settings, db, gemini=gemini)
    status = pl.process_lead(yc, settings, db, gemini, enricher, {}, skip_cap=True)
    assert status == "drafted", yc.last_error
    row = db.conn.execute("SELECT status, score FROM leads ORDER BY id DESC").fetchone()
    assert row["status"] == "drafted" and row["score"] == 32


def test_process_lead_applies_relaxed_yc_floor(settings, db, monkeypatch):
    """Single-lead path (add-url/add-text/Telegram paste) must use the same YC floor as run_daily."""
    from tests.test_daily_contacts_telegram import _mock_all
    import jobautomation.gemini as gmod
    from jobautomation.enrich import Enricher
    _mock_all(monkeypatch)
    settings.max_candidates_per_run = 1
    yc = _lead(company="YcCo", source="yc", domain="ycco.ai", funded=True,
               work_mode="unclear", remote=False, remote_india_eligible=None,
               stipend_signal=False, pay_status="unknown", stack_hits=["python"],
               contact_email="founder@ycco.ai", contact_name="Ada Lovelace",
               contact_first="Ada", contact_role="founder")
    monkeypatch.setattr(pl, "score_lead", lambda lead, s=None, now=None: 32)
    gemini = gmod.GeminiClient(settings)
    enricher = Enricher(settings, db, gemini=gemini)
    status = pl.process_lead(yc, settings, db, gemini, enricher, {}, skip_cap=True)
    assert status == "drafted", yc.last_error
    row = db.conn.execute("SELECT status, score FROM leads ORDER BY id DESC").fetchone()
    assert row["status"] == "drafted" and row["score"] == 32
