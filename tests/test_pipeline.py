"""End-to-end pipeline with ALL network/LLM mocked. Verifies the safety properties the user demanded."""
import pytest

import jobautomation.enrich as enrich_mod
import jobautomation.pipeline as pl
from jobautomation.models import Lead


def _lead(**kw):
    base = dict(company="Acme", domain="acme.ai", source="remotive",
                raw_text="Remote internship, NestJS PostgreSQL backend. Stipend $1500/month. We are hiring.",
                remote=True, stipend_signal=True, intern=True, stack_hits=["nestjs"])
    base.update(kw)
    return Lead(**base)


def _mock_all(monkeypatch):
    monkeypatch.setattr(enrich_mod, "verify_email",
                        lambda email, settings, hunter_verifier=None, prospeo_verifier=None: ("mx_ok", "mx ok (test)"))
    monkeypatch.setattr(pl, "collect_all", lambda settings: [])
    monkeypatch.setattr("jobautomation.profile.load_profile", lambda *a, **k: {
        "resume_facts": "facts", "templates": "templates", "routing_rules": "rules",
        "followup_templates": "fu"})


def _good_gemini(monkeypatch):
    from jobautomation import gemini as gmod
    def fake_draft(self, prompt, **kw):
        return {"fit": "backend", "subject": "Remote Backend Intern | ledger proof",
                "body": ("Hey Ada,\n\nSkipping the fake compliment about your site. I'm Bhavesh, 3rd-year "
                         "B.Tech at PEC Chandigarh, building ledgers where race conditions and drift are not "
                         "acceptable. Looking for a remote backend internship alongside college.\n\n"
                         "VendorBridge: Node.js/Express 5, PostgreSQL/Prisma, append-only double-entry "
                         "ledger with row locks, 692 automated checks. AssetFlow: NestJS + BullMQ, "
                         "451 checks, 12-job CI, 14s row-verified S3 restore.\n\n"
                         "Have a flaky migration backlog? Happy to PR a fix first.\n\nBest,\nBhavesh"),
                "matched_project": "VendorBridge", "resume_track": "backend",
                "one_line_hook": "ledger race conditions", "reason": "fintech"}
    monkeypatch.setattr(gmod.GeminiClient, "draft_email", fake_draft)
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))


def test_unpaid_lead_rejected(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    _good_gemini(monkeypatch)
    leads = [_lead(raw_text="unpaid volunteer internship, equity only, no stipend, remote",
                   stipend_signal=False, unpaid_signal=True)]
    monkeypatch.setattr(pl, "collect_all", lambda settings: leads)
    out = pl.run_daily(settings, db)
    assert out["rejected"] == 1
    assert db.counts_by_status().get("pending_approval", 0) == 0


def test_job_like_without_remote_rejected(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    _good_gemini(monkeypatch)
    leads = [_lead(remote=False, raw_text="Onsite-only internship in Berlin, stipend $1500/month, we are hiring NestJS")]
    monkeypatch.setattr(pl, "collect_all", lambda settings: leads)
    out = pl.run_daily(settings, db)
    assert out["rejected"] == 1


def test_good_lead_drafted_and_queued(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    _good_gemini(monkeypatch)
    leads = [_lead(contact_email="founder@acme.ai", contact_name="Ada Lovelace",
                   contact_first="Ada", contact_last="Lovelace", contact_role="founder")]
    monkeypatch.setattr(pl, "collect_all", lambda settings: leads)
    out = pl.run_daily(settings, db)
    assert out.get("pending_approval") == 1
    row = db.conn.execute("SELECT * FROM leads").fetchone()
    assert row["status"] == "pending_approval"
    assert row["verify_status"] == "mx_ok"
    assert "VendorBridge" in row["body"]
    assert row["subject"].startswith("Remote Backend")


def test_dedupe_blocks_same_domain_twice(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    _good_gemini(monkeypatch)
    lead = _lead(contact_email="founder@acme.ai")
    monkeypatch.setattr(pl, "collect_all", lambda settings: [lead])
    pl.run_daily(settings, db)
    out2 = pl.run_daily(settings, db)
    assert out2.get("duplicate") == 1
    assert db.counts_by_status().get("pending_approval", 0) == 1


def test_daily_cap_respected(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    _good_gemini(monkeypatch)
    settings.daily_draft_cap = 1
    leads = [_lead(domain="a1.ai", company="A1", contact_email="a@a1.ai"),
             _lead(domain="b2.ai", company="B2", contact_email="b@b2.ai")]
    monkeypatch.setattr(pl, "collect_all", lambda settings: leads)
    out = pl.run_daily(settings, db)
    assert out.get("pending_approval") == 1
    assert out.get("daily_cap") == 1


def test_low_score_not_drafted(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    _good_gemini(monkeypatch)
    lead = _lead(raw_text="remote writing jobs, stipend, hiring", stack_hits=[], funded=False,
                 remote=True, stipend_signal=True, intern=True, contact_role="",
                 contact_email="jobs@randomwriter.example")
    # remove stack match (+25) and founder role (+20) and funded (+25) => 30+5=35 < 70
    monkeypatch.setattr(pl, "collect_all", lambda settings: [lead])
    out = pl.run_daily(settings, db)
    assert out.get("low_score") == 1


def test_paste_lane_requires_stipend(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    _good_gemini(monkeypatch)
    lead = _lead(source="linkedin",
                 raw_text="We are hiring a remote intern to build with us. Apply at careers@acme.ai. Remote ok.",
                 stipend_signal=False, unpaid_signal=False)
    ok, reason = pl.policy_violations(lead, settings), None
    assert any("stipend" in r for r in ok)


def test_paste_lane_requires_email(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    lead = _lead(source="wellfound",
                 raw_text="Hiring remote intern! Paid stipend $1200/month. Apply via our site form. We are hiring.",
                 stipend_signal=True)
    reasons = pl.policy_violations(lead, settings)
    assert any("no email" in r for r in reasons)


def test_gemini_skip_fit_marks_failed(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    from jobautomation import gemini as gmod
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))
    monkeypatch.setattr(gmod.GeminiClient, "draft_email",
                        lambda self, prompt, **kw: {"fit": "skip", "subject": "", "body": ""})
    leads = [_lead(contact_email="founder@acme.ai", stack_hits=["nestjs"], funded=True,
                   pub_date="", contact_role="founder")]
    monkeypatch.setattr(pl, "collect_all", lambda settings: leads)
    out = pl.run_daily(settings, db)
    assert out.get("failed") == 1


def test_invalid_email_never_drafted(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    _good_gemini(monkeypatch)
    monkeypatch.setattr(enrich_mod, "verify_email",
                        lambda email, settings, hunter_verifier=None, prospeo_verifier=None: ("invalid", "hunter:invalid"))
    leads = [_lead(contact_email="ghost@acme.ai", stack_hits=["nestjs"], funded=True,
                   contact_role="founder")]
    monkeypatch.setattr(pl, "collect_all", lambda settings: leads)
    out = pl.run_daily(settings, db)
    assert out.get("failed") == 1
    assert db.counts_by_status().get("pending_approval", 0) == 0
