"""End-to-end pipeline tests — ALL network/LLM mocked. Verifies safety & credit-first order."""
import jobautomation.enrich as enrich_mod
import jobautomation.pipeline as pl
from jobautomation.models import Lead


def _lead(**kw):
    base = dict(company="Acme", domain="acme.ai", source="remotive",
                raw_text="Remote software engineering internship. Work from home worldwide, NestJS PostgreSQL backend. Stipend $1500/month. We are hiring software interns now.",
                work_mode="remote", remote_india_eligible=True,
                remote=True, stipend_signal=True, pay_status="paid",
                intern=True, stack_hits=["nestjs", "postgresql"])
    base.update(kw)
    return Lead(**base)


def _mock_all(monkeypatch, verify_status="valid"):
    monkeypatch.setattr(enrich_mod.Enricher, "_verify_with_meta",
                        lambda self, email: (verify_status, f"test:{verify_status}", "zerobounce"))
    monkeypatch.setattr(pl, "fetch_site_text_detailed",
                        lambda target, settings, **kw: ("Remote NestJS PostgreSQL software startup site.", {
                            "ok": True, "transient": False, "homepage_ok": True, "pages_fetched": 1, "emails": []}))
    monkeypatch.setattr(pl, "run_manual_track", lambda s, d: {"jsearch": 0, "gmail_digest": 0})
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [])
    monkeypatch.setattr(pl, "_draft_for_lead", lambda lead, s, d, g, p, note="": _stamp_draft(lead))
    from jobautomation import gemini as gmod
    monkeypatch.setattr(gmod.GeminiClient, "classify_lead",
                        lambda self, text, **kw: {**self.heuristic_classify(text), "is_genuine": True,
                                                  "work_mode": "remote", "remote_india_eligible": True,
                                                  "pay_status": "paid", "pay_evidence": "$1500/month"})
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))


def _stamp_draft(lead):
    lead.fit = "backend"
    lead.subject = "Remote Backend Intern | ledger proof"
    lead.body = ("Hey Ada,\n\nRemote backend internship with VendorBridge double-entry ledger proof. "
                 "Best,\nBhavesh")
    lead.matched_project = "VendorBridge"
    lead.resume_track = "backend"
    from jobautomation.db import utcnow
    lead.status = "drafted"
    lead.drafted_at = utcnow()
    return lead


def test_unpaid_lead_rejected_before_credits(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    enrich_calls = []
    monkeypatch.setattr(enrich_mod.Enricher, "enrich", lambda self, l: enrich_calls.append(1) or l)
    leads = [_lead(raw_text="unpaid volunteer internship, equity only, no stipend, remote",
                   stipend_signal=False, unpaid_signal=True, pay_status="unpaid")]
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: leads)
    out = pl.run_daily(settings, db)
    assert out.get("rejected_hard") == 1
    assert enrich_calls == []  # zero enrichment credits spent on unpaid


def test_scam_paid_program_rejected_before_credits(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    from jobautomation import gemini as gmod
    # Even when model marks is_genuine/paid, deterministic scam guard + classifier flag must block
    monkeypatch.setattr(gmod.GeminiClient, "classify_lead",
                        lambda self, text, **kw: {
                            "is_genuine": True, "confidence": 90, "work_mode": "remote",
                            "remote_india_eligible": True, "pay_status": "paid",
                            "pay_evidence": "write up to 10k per month",
                            "is_scam_or_paid_program": True, "scam_evidence": "write up to 10k per month",
                            "funding_stage": "unknown", "funding_days_ago": None,
                            "decision_makers": [], "role": "writer", "company": "ScamCo", "reason": "x"})
    enrich_calls = []
    monkeypatch.setattr(enrich_mod.Enricher, "enrich", lambda self, l: enrich_calls.append(1) or l)
    lead = _lead(company="ScamCo", domain="scamco.example",
                 raw_text="Content gig internship remote. Writers can write up to 10k per month from home. Apply now to start earning!")
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [lead])
    out = pl.run_daily(settings, db)
    assert out.get("rejected_hard", 0) >= 1
    assert enrich_calls == []
    assert db.counts_by_status().get("drafted", 0) == 0


def test_job_like_without_remote_rejected(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    leads = [_lead(remote=False, work_mode="onsite", raw_text="Onsite-only internship in Berlin office, stipend $1500/month, NestJS backend software role hiring")]
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: leads)
    out = pl.run_daily(settings, db)
    assert out.get("rejected_hard") == 1


def test_good_lead_drafted_and_queued(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    leads = [_lead(contact_email="founder@acme.ai", contact_name="Ada Lovelace",
                   contact_first="Ada", contact_last="Lovelace", contact_role="founder")]
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: leads)
    out = pl.run_daily(settings, db)
    assert out.get("drafted") == 1
    row = db.conn.execute("SELECT * FROM leads").fetchone()
    assert row["status"] == "drafted"
    assert row["verify_status"] == "valid"
    assert row["email_verifier"] == "zerobounce"
    assert "VendorBridge" in row["body"]


def test_dedupe_blocks_same_domain_twice(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    lead = _lead(contact_email="founder@acme.ai", contact_role="founder")
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [lead])
    pl.run_daily(settings, db)
    out2 = pl.run_daily(settings, db)
    assert out2.get("duplicate") == 1
    assert db.counts_by_status().get("drafted", 0) == 1


def test_daily_cap_respected(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    settings.daily_draft_cap = 1
    leads = [_lead(domain="a1.ai", company="A1", contact_email="a@a1.ai", contact_role="founder"),
             _lead(domain="b2.ai", company="B2", contact_email="b@b2.ai", contact_role="founder")]
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: leads)
    out = pl.run_daily(settings, db)
    assert out.get("drafted") == 1
    assert out.get("daily_cap") == 1


def test_low_score_dropped_after_site_fetch(settings, db, monkeypatch):
    settings.score_threshold = 70  # pin scenario threshold explicitly (default is now 50)
    _mock_all(monkeypatch)
    site_fetches = []
    monkeypatch.setattr(pl, "fetch_site_text_detailed",
                        lambda target, settings, **kw: (site_fetches.append(target) or ("site", {"ok": True, "transient": False, "emails": []})))
    lead = _lead(raw_text="remote writing role with competitive pay", stack_hits=[], pay_status="unknown",
                 stipend_signal=False, work_mode="unclear", remote=True)
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [lead])
    out = pl.run_daily(settings, db)
    assert site_fetches != []  # site fetched BEFORE score drop
    assert out.get("rejected_score", 0) == 1
    assert out.get("drafted", 0) == 0


def test_paste_lane_requires_stipend_when_enabled(settings):
    settings.paste_require_stipend = True
    lead = _lead(source="linkedin",
                 raw_text="We are hiring a software intern to build with us. Apply at careers@acme.ai. Remote ok.",
                 stipend_signal=False, pay_status="unknown")
    reasons = pl.policy_violations(lead, settings)
    assert any("stipend" in r for r in reasons)
    settings.paste_require_stipend = False
    assert not any("stipend" in r for r in pl.policy_violations(lead, settings))


def test_paste_lane_email_flag(settings):
    settings.paste_require_email = True
    lead = _lead(source="wellfound",
                 raw_text="Hiring remote software intern! Paid stipend $1200/month. Apply via our site form.",
                 candidate_emails=[], contact_email="")
    assert any("no email" in r for r in pl.policy_violations(lead, settings))
    settings.paste_require_email = False
    assert not any("no email" in r for r in pl.policy_violations(lead, settings))


def test_gemini_skip_fit_preserves_enrichment(settings, db, monkeypatch):
    real_dfl = pl._draft_for_lead  # capture real validator wrapper before mock_all replaces it
    _mock_all(monkeypatch, verify_status="valid")
    from jobautomation import gemini as gmod
    monkeypatch.setattr(gmod.GeminiClient, "draft_email",
                        lambda self, prompt, **kw: {"fit": "skip", "subject": "", "body": ""})
    monkeypatch.setattr(pl, "_draft_for_lead", real_dfl)
    lead = _lead(contact_email="founder@acme.ai", contact_role="founder",
                 decision_makers=[{"name": "Founder Person", "role": "founder"}])
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [lead])
    out = pl.run_daily(settings, db)
    assert out.get("draft_failed_kept_enriched", 0) == 1
    assert db.counts_by_status().get("enriched", 0) == 1


def test_invalid_email_never_drafted(settings, db, monkeypatch):
    _mock_all(monkeypatch, verify_status="invalid")
    lead = _lead(contact_email="ghost@acme.ai", contact_role="founder")
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [lead])
    out = pl.run_daily(settings, db)
    assert out.get("drafted", 0) == 0
    assert out.get("rejected_hard", 0) == 1


def test_work_from_home_and_timezone_let_ai_categorize_first(settings, db, monkeypatch):
    """Posts mentioning WFH + EST/PST timezone windows must reach Gemini (never dropped by Stage 3 pre-filter)."""
    _mock_all(monkeypatch)
    seen_texts = []

    # Source metadata misleadingly labels the lead onsite/work_mode unclear before AI runs
    wfh_lead = _lead(
        raw_text=("Software Summer 2027 Intern — work from home / WFH, flexible overlap EST ± 2 hrs. "
                  "Paid stipend $2000/month. Build NestJS and PostgreSQL systems. Apply: hiring@acme.ai"),
        role="Summer 2027 Software Engineer Intern",
        work_mode="unclear", remote=False, remote_india_eligible=False,
        pay_status="unknown", stipend_signal=False, stack_hits=["nestjs", "postgresql"],
    )
    monkeypatch.setattr(pl, "collect_all", lambda s, d=None: [wfh_lead])
    monkeypatch.setattr(pl, "age_violation", lambda *a, **k: "")

    from jobautomation import gemini as gmod

    def fake_classify(self, text, **kw):
        seen_texts.append(text)
        return {
            "is_genuine": True, "confidence": 90, "work_mode": "remote", "remote_india_eligible": True,
            "pay_status": "paid", "pay_evidence": "Paid stipend $2000/month", "is_scam_or_paid_program": False,
            "funding_stage": "none", "funding_days_ago": None, "decision_makers": [], "role": "Software Engineer Intern",
            "company": "Acme", "reason": "work from home explicitly stated",
        }

    monkeypatch.setattr(gmod.GeminiClient, "classify_lead", fake_classify)
    out = pl.run_daily(settings, db)
    assert seen_texts, "Gemini classify_lead was never called — lead was dropped before AI categorization"
    assert "work from home" in seen_texts[0]
    assert out.get("rejected_hard", 0) == 0, f"unexpected hard rejections: {out}"


def test_pre_ai_violations_ignores_remote_geo_and_unknown_pay(settings):
    l = _lead(work_mode="onsite", remote=False, remote_india_eligible=False, pay_status="unknown",
              raw_text="Work from home role, EST +/- 2 hrs overlap. Location: Austin TX")
    assert pl.pre_ai_violations(l, settings) == []
    # Explicit unpaid & scam still blocked pre-AI to save tokens and protect user
    assert pl.pre_ai_violations(_lead(raw_text="Unpaid internship, work from home"), settings)
    assert pl.pre_ai_violations(_lead(raw_text="Earn up to 10k per month from your phone"), settings)


def test_timezone_never_sets_india_geo_false_and_gemini_not_overridden():
    from jobautomation.textutil import india_geo_local, is_summer_intern_text
    from jobautomation.gemini import GeminiClient

    assert india_geo_local("Remote (Worldwide), work from home, EST ± 2 hrs overlap") is not False
    assert india_geo_local("Work from home, PST overlap required, CET ± 1 hours") is not False
    assert is_summer_intern_text("Summer 2027 Software Engineer Intern")
    assert is_summer_intern_text("Summer Internship — Backend")
    assert not is_summer_intern_text("Backend Engineer Intern")

    gc = GeminiClient.__new__(GeminiClient)
    out = gc._sanitize_classification({
        "work_mode": "remote", "remote_india_eligible": True, "pay_status": "paid",
        "pay_evidence": "$2000/month", "is_genuine": True, "confidence": 90,
    }, "On-site only if you want office access; otherwise work from home, EST ± 2 hrs overlap. Paid $2000/month.")
    assert out["work_mode"] == "remote", f"local regex overrode AI work_mode: {out['work_mode']}"
    assert out["remote_india_eligible"] is True


def test_summer_intern_age_window(settings):
    from datetime import datetime, timedelta, timezone
    pub = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    summer = _lead(role="Summer 2027 Software Engineer Intern", pub_date=pub,
                   raw_text="Summer 2027 Software Engineer Intern — remote")
    regular = _lead(role="Backend Engineer Intern", pub_date=pub, raw_text="Backend Engineer Intern")
    assert pl.age_violation(summer, settings) == ""
    assert pl.age_violation(regular, settings) != ""
