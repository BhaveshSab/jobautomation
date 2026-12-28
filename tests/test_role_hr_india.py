"""Offline tests for Request E: role-aware intro, India/AI daily sourcing, /referal, /dashboard, /hr cold email."""
from __future__ import annotations

import json
import threading
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

import jobautomation.bot as bot_mod
import jobautomation.draft_rules as dr
import jobautomation.linkedin_outreach as lo
import jobautomation.pipeline as pl
from jobautomation.models import Lead

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
AMAZON_URL = "https://atoz.amazon/en-us/jobs/job/10627794?source=KrishanKumarLinkedin"


# ---------------------------------------------------------------------------
# 1) role-aware intro / role probabilities / closers
# ---------------------------------------------------------------------------

def test_role_kind_is_not_hardcoded_to_backend():
    assert dr.classify_role_kind("AI Intern", "Build LLM agents with LangChain and pgvector.", "") == "ai"
    assert dr.classify_role_kind("Frontend Developer Intern", "React, Next.js, TypeScript, Tailwind.", "") == "frontend"
    assert dr.classify_role_kind("Full Stack Intern", "MERN stack, React and Node.js.", "") == "fullstack"
    assert dr.classify_role_kind("Backend Intern", "NestJS, PostgreSQL, Redis, REST APIs.", "") == "backend"
    assert dr.classify_role_kind("Data Analyst Intern", "SQL dashboards, pandas, Power BI.", "") == "data"
    assert dr.classify_role_kind("Android Intern", "Kotlin, Jetpack Compose.", "") == "mobile"
    assert dr.classify_role_kind("DevOps Intern", "Docker, Kubernetes, Terraform, AWS.", "") == "devops"
    # no signal at all -> neutral software engineering (never a fixed backend claim)
    assert dr.classify_role_kind("", "", "") == "software"


def test_ai_company_with_generic_software_title_picks_ai_intro():
    site = "Acme builds an AI platform and AI agents for recruiting teams."
    kind = dr.classify_role_kind("Software Engineer Intern", "Work on our core product.", site)
    assert kind == "ai"
    assert dr.intro_line(kind) == (
        "I'm a 3rd-year EE student at PEC Chandigarh looking for a remote AI internship.")
    # an explicit non-AI title at the same company is respected
    assert dr.classify_role_kind("Frontend Developer Intern", "React and CSS.", site) == "frontend"


def test_intro_line_variants_and_validation():
    assert dr.intro_line("ai").endswith("remote AI internship.")
    assert dr.intro_line("frontend").endswith("remote frontend internship.")
    assert dr.intro_line("fullstack").endswith("remote full-stack internship.")
    assert dr.intro_line("backend").endswith("remote backend internship.")
    assert dr.intro_line("nonsense").endswith("remote software engineering internship.")
    for kind in dr.ROLE_PHRASES:
        assert dr.has_valid_intro(f"Hi team,\n\n{dr.intro_line(kind)} I build things.\n")
    assert not dr.has_valid_intro("Hi team,\n\nI would love to intern at your company.\n")
    assert not dr.has_valid_intro("I'm a 3rd-year EE student at PEC Chandigarh looking for a remote internship.")


def test_role_probabilities_normalised_and_rank_expected_kind():
    probs = dr.role_probabilities("AI Intern", "LLM agents, RAG, PyTorch, machine learning", "AI startup")
    assert abs(sum(probs.values()) - 1.0) < 0.01
    assert max(probs, key=probs.get) == "ai"
    assert probs["ai"] > probs["backend"]
    fe = dr.role_probabilities("Frontend Intern", "React, TypeScript, Tailwind CSS", "")
    assert max(fe, key=fe.get) == "frontend"


def test_postprocess_body_swaps_legacy_backend_intro_for_role_intro():
    lead = Lead(company="Acme AI", domain="acme.ai", role="AI Intern",
                raw_text="AI Intern: build LLM agents with LangChain and pgvector.",
                contact_name="Priya Nair", contact_role="Recruiter")
    body = ("Hi Priya,\n\nI'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship. "
            "I built a RAG pipeline with LangChain and pgvector for document Q&A.\n\n"
            "Thanks,\nBhavesh Sabnani")
    out, info = dr.postprocess_body(body, lead=lead, attach_resume=True,
                                    role_title="AI Intern", role_kind="ai")
    assert info["role_kind"] == "ai"
    assert info["intro_line"] == dr.intro_line("ai")
    assert dr.intro_line("ai") in out
    assert "backend internship" not in out
    assert dr.has_valid_intro(out)
    assert "AI/ML" in info["closer"] or "AI" in info["closer"]


def test_closers_follow_role_kind_and_recipient_kind():
    assert "AI/ML" in dr.pick_closer("founder", 0, role="AI Intern", role_kind="ai")[1]
    assert "frontend" in dr.pick_closer("founder", 0, role="Frontend Intern", role_kind="frontend")[1]
    exec_closer = dr.pick_closer("exec", 0, role="Full Stack Intern", role_kind="fullstack")[1]
    assert "full-stack" in exec_closer
    noneng = dr.pick_closer("non_engineering", 0, role="HR Manager", role_kind="ai")[1]
    assert "AI/ML" in noneng


# ---------------------------------------------------------------------------
# 2) daily India + AI startup guarantee
# ---------------------------------------------------------------------------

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


def _indian(i: int, score: int, *, ai: bool = False, **kw) -> Lead:
    raw = ("Remote AI intern role: build LLM agents and RAG pipelines, Bengaluru, India." if ai
           else "Remote backend internship, NestJS PostgreSQL, Bengaluru, India.")
    base = dict(company=("IndAI" if ai else "IndCo") + str(i), domain=f"ind{i}.in", source="gullyhire",
                score=score, score_lane="hiring", intern=True, remote=True, work_mode="remote",
                raw_text=raw, pub_date=(NOW - timedelta(days=1)).isoformat(),
                stack_hits=["python"] if ai else ["nestjs", "postgresql"])
    base.update(kw)
    return Lead(**base)


def test_candidate_priority_puts_indian_ai_then_indian_first():
    ai_ind = _indian(0, 50, ai=True)
    ind = _indian(1, 90)
    foreign = _funded(0, 99)
    for ff in (True, False):
        ordered = sorted([foreign, ind, ai_ind], key=lambda l: pl.candidate_priority(l, funding_first=ff), reverse=True)
        assert ordered[0] is ai_ind and ordered[1] is ind and ordered[2] is foreign


def test_daily_selection_reserves_three_indian_companies_including_ai_startup(settings):
    leads = ([_hiring(i, 80 + i) for i in range(8)] + [_funded(i, 75 + i) for i in range(8)]
             + [_indian(0, 60, ai=True), _indian(1, 58), _indian(2, 57), _indian(3, 56)])
    ordered, stats = pl.plan_daily_selection(leads, settings, funding_first=True)
    assert len(ordered) == 10
    assert stats["india_companies"] == 3 and stats["india_ai_companies"] == 1
    assert stats["india_quota"] == 3 and stats["india_ai_quota"] == 1
    # the reserved Indian picks come first so they are drafted before the daily cap is hit
    assert [pl.is_indian_startup(l) for l in ordered[:3]] == [True, True, True]
    assert pl.is_ai_startup(ordered[0]) and ordered[0].company == "IndAI0"
    assert stats["summary"].endswith("india=3 (ai=1)")
    # remaining 7 slots still follow the hiring/funded split
    rest = ordered[3:]
    assert sum(1 for l in rest if pl.lead_slot_lane(l) == "hiring") == 6
    assert sum(1 for l in rest if pl.lead_slot_lane(l) == "funded") == 1


def test_daily_selection_india_slots_use_whatever_indian_startups_exist(settings):
    leads = ([_hiring(i, 80 + i) for i in range(8)] + [_funded(i, 75 + i) for i in range(8)]
             + [_indian(0, 60, ai=True)])
    ordered, stats = pl.plan_daily_selection(leads, settings, funding_first=False)
    assert len(ordered) == 10
    assert stats["india_companies"] == 1 and stats["india_ai_companies"] == 1
    assert ordered[0].company == "IndAI0"
    rest = ordered[1:]
    assert sum(1 for l in rest if pl.lead_slot_lane(l) == "hiring") == 6
    assert sum(1 for l in rest if pl.lead_slot_lane(l) == "funded") == 3


def test_daily_selection_small_capacity_is_filled_by_indian_first(settings):
    settings.daily_draft_cap = 6          # 3 companies x 2 contacts
    settings.max_contacts_per_company = 2
    leads = ([_hiring(i, 90 + i) for i in range(5)] + [_funded(i, 85 + i) for i in range(5)]
             + [_indian(0, 70, ai=True), _indian(1, 68), _indian(2, 67)])
    ordered, stats = pl.plan_daily_selection(leads, settings)
    assert len(ordered) == 3
    assert stats["max_companies"] == 3 and stats["india_companies"] == 3
    assert all(pl.is_indian_startup(l) for l in ordered)
    assert pl.is_ai_startup(ordered[0])


def test_daily_selection_without_indian_leads_keeps_six_four_split(settings):
    leads = [_hiring(i, 60 + i) for i in range(10)] + [_funded(i, 55 + i) for i in range(10)]
    ordered, stats = pl.plan_daily_selection(leads, settings)
    assert stats["india_companies"] == 0 and stats["india_ai_companies"] == 0
    assert stats["hiring_companies"] == 6 and stats["funded_companies"] == 4
    assert len(ordered) == 10


# ---------------------------------------------------------------------------
# 3) /hr -> recruiter profile parsing + cold EMAIL pipeline
# ---------------------------------------------------------------------------

PASTED_PROFILE = """Priya Nair
Talent Acquisition at Acme AI
Bengaluru, Karnataka, India
Acme AI builds AI agents for recruiting teams.
500 connections · 2,000 followers
"""


def test_extract_linkedin_profile_url_and_parse_profile_details():
    assert lo.extract_linkedin_profile_url("check https://www.linkedin.com/in/priya-nair-123/ thanks") == \
        "https://www.linkedin.com/in/priya-nair-123/"
    assert lo.extract_linkedin_profile_url("no link here") == ""
    prof = lo.parse_profile_details({"text": PASTED_PROFILE})
    assert prof["name"] == "Priya Nair"
    assert prof["headline"] == "Talent Acquisition at Acme AI"
    assert prof["company"] == "Acme AI"


@pytest.fixture()
def hr_env(monkeypatch):
    """Isolated /hr environment: no network, fake finder waterfall, fake LLM."""
    import jobautomation.company_search as cs
    import jobautomation.enrich as enr
    import jobautomation.gemini as gmod
    import jobautomation.pipeline as plmod
    import jobautomation.review as review

    monkeypatch.setattr(cs, "resolve_company_domain", lambda company, **kw: "acme.ai")
    monkeypatch.setattr(enr, "fetch_site_text_detailed",
                        lambda domain, s, **kw: ("Acme AI builds AI agents for recruiting teams.", {
                            "ok": True, "transient": False, "homepage_ok": True, "pages_fetched": 1,
                            "emails": ["priya@acme.ai"]}))

    class FakeEnricher:
        def __init__(self, *a, **k):
            pass

        def enrich(self, lead):
            lead.contact_email = "priya@acme.ai"
            lead.verify_status = "valid"
            lead.email_provider = "test"

    monkeypatch.setattr(enr, "Enricher", FakeEnricher)

    class FakeGemini:
        available = True

        def __init__(self, *a, **k):
            pass

    monkeypatch.setattr(gmod, "GeminiClient", FakeGemini)

    drafted = {}
    gmail_calls = []

    def fake_draft(lead, settings, db, gem, profile):
        drafted["lead"] = lead
        lead.subject = "Quick question about AI intern roles at Acme AI"
        lead.body = ("Hi Priya,\n\nI'm a 3rd-year EE student at PEC Chandigarh looking for a remote AI internship. "
                     "I built a RAG pipeline with LangChain and pgvector.\n\nThanks,\nBhavesh Sabnani")
        return lead

    monkeypatch.setattr(plmod, "_draft_with_retry", fake_draft)

    def fake_gmail(lid, settings, db, gemini=None):
        gmail_calls.append(lid)
        return True, "Gmail draft created"

    monkeypatch.setattr(review, "ensure_gmail_draft", fake_gmail)
    return {"drafted": drafted, "gmail": gmail_calls}


def test_hr_outreach_dry_run_picks_role_and_email(hr_env, settings, db):
    res = lo.hr_outreach(PASTED_PROFILE, db=db, settings=settings, dry_run=True, open_browser=False)
    assert res["status"] == "ok"
    assert res["name"] == "Priya Nair" and res["company"] == "Acme AI"
    assert res["email"] == "priya@acme.ai"
    assert res["domain"] == "acme.ai"
    assert res["role_kind"] == "ai"
    assert "AI" in res["role"]
    assert res["body"] == "" and hr_env["gmail"] == []     # dry run never drafts / saves


def test_hr_outreach_writes_cold_email_and_saves_gmail_draft(hr_env, settings, db):
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    res = lo.hr_outreach(PASTED_PROFILE, db=db, settings=settings, open_browser=False)
    assert res["status"] == "ok", res.get("lines")
    assert res["subject"] == "Quick question about AI intern roles at Acme AI"
    assert dr.has_valid_intro(res["body"]) and dr.intro_line("ai") in res["body"]
    assert res["gmail_draft"] is True and len(hr_env["gmail"]) == 1
    lead = hr_env["drafted"]["lead"]
    assert lead.source == "hr" and lead.lane == "cold"
    assert lead.contact_email == "priya@acme.ai"
    assert "Priya Nair" in lead.raw_text and "Talent Acquisition at Acme AI" in lead.raw_text
    assert "AI agents" in lead.raw_text                    # company site excerpt used for personalization
    assert res["lead_id"] and hr_env["gmail"] == [res["lead_id"]]
    row = db.conn.execute("SELECT company, status, source FROM leads WHERE id=?", (res["lead_id"],)).fetchone()
    assert row["company"] == "Acme AI" and row["status"] == "drafted" and row["source"] == "hr"


def test_hr_outreach_without_profile_text_reports_no_profile(settings, db):
    res = lo.hr_outreach("   ", db=db, settings=settings, dry_run=True, open_browser=False)
    assert res["status"] in ("no_profile", "error")


# ---------------------------------------------------------------------------
# 4) bot commands: /referal, /dashboard, /hr
# ---------------------------------------------------------------------------

class FakeBot:
    def __init__(self):
        self.chat_id = "999"
        self.sent = []

    def available(self):
        return True

    def api(self, method, **params):
        self.sent.append(params.get("text", ""))
        return {"message_id": len(self.sent)}


def test_bot_referal_sends_count_requests_without_dm(settings, db, monkeypatch):
    calls = []

    def fake_run(url, **kw):
        calls.append((url, kw.get("connect"), kw.get("dm"), kw.get("apply")))
        return {"company": "Amazon", "role": "SDE I Intern", "status": "ok", "apply": kw.get("apply"),
                "connect_sent": kw.get("connect"), "connect_attempted": kw.get("connect"),
                "dm_drafted": 0, "dm_attempted": 0, "lines": ["🤝 sent"]}

    monkeypatch.setattr(lo, "run_outreach", fake_run)
    b = FakeBot()
    out = bot_mod.handle_text_message(f"/referal 10 {AMAZON_URL}", settings, db, b)
    assert out == "referal"
    assert calls == [(AMAZON_URL, 10, 0, True)]
    assert any("APPLY" in m for m in b.sent)
    assert not any("DMs saved" in m for m in b.sent)


def test_bot_referral_alias_and_usage(settings, db, monkeypatch):
    calls = []
    monkeypatch.setattr(lo, "run_outreach",
                        lambda url, **kw: (calls.append((url, kw.get("connect"), kw.get("dm"), kw.get("apply"))) or
                                           {"company": "Amazon", "status": "ok", "apply": True, "lines": ["ok"],
                                            "connect_sent": 0, "dm_drafted": 0}))
    b = FakeBot()
    assert bot_mod.handle_text_message("/referral 5 https://atoz.amazon/en-us/jobs/job/10627794", settings, db, b) == "referal"
    assert calls == [("https://atoz.amazon/en-us/jobs/job/10627794", 5, 0, True)]
    b2 = FakeBot()
    assert bot_mod.handle_text_message("/referal", settings, db, b2) == "referal"
    assert "Usage: /referal <count> <career-page-link>" in b2.sent[-1]


def test_bot_dashboard_opens_url(settings, db):
    opened = []
    b = FakeBot()
    out = bot_mod.handle_text_message("/dashboard", settings, db, b, open_url_fn=opened.append)
    assert out == "dashboard"
    assert opened == ["http://127.0.0.1:8765/dm-review"]
    assert "http://127.0.0.1:8765/dm-review" in b.sent[-1]


def test_bot_hr_usage_and_routing(settings, db, monkeypatch):
    b = FakeBot()
    assert bot_mod.handle_text_message("/hr", settings, db, b) == "hr"
    assert "Usage: /hr" in b.sent[-1]

    seen = {}

    def fake_hr(target, **kw):
        seen["target"] = target
        seen["kw"] = kw
        return {"status": "ok", "name": "Priya Nair", "headline": "Talent Acquisition at Acme AI",
                "company": "Acme AI", "domain": "acme.ai", "email": "priya@acme.ai",
                "email_status": "valid", "role": "AI intern", "role_kind": "ai",
                "subject": "Quick question about AI intern roles at Acme AI",
                "body": "Hi Priya,\n\nI'm a 3rd-year EE student at PEC Chandigarh looking for a remote AI internship.",
                "dm": "", "lead_id": 7, "gmail_draft": True, "lines": []}

    monkeypatch.setattr(lo, "hr_outreach", fake_hr)
    b2 = FakeBot()
    out = bot_mod.handle_text_message("/hr https://www.linkedin.com/in/priya-nair-123/", settings, db, b2)
    assert out == "hr"
    assert seen["target"] == "https://www.linkedin.com/in/priya-nair-123/"
    joined = "\n".join(b2.sent)
    assert "Priya Nair" in joined and "Acme AI" in joined and "priya@acme.ai" in joined
    assert "Quick question about AI intern roles at Acme AI" in joined
    assert "Gmail" in joined


# ---------------------------------------------------------------------------
# 5) dashboard cards use the company name as the card title
# ---------------------------------------------------------------------------

def test_dashboard_html_titles_cards_with_company_name():
    from jobautomation import dm_review
    page = dm_review._PAGE
    assert "function cardHead(d, badgeCls, badgeText)" in page
    assert "el('span', 'title', d.company || '(unknown company)')" in page
    assert ".title {" in page and ".sub {" in page
    # all three card renderers build on cardHead (company title + person name/headline row)
    assert page.count("cardHead(d,") >= 4


def test_dashboard_api_exposes_company_for_ready_cards(tmp_path):
    from jobautomation import dm_review
    from tests.test_linkedin_outreach import _seed_drafts

    db_path = str(tmp_path / "dash.db")
    _seed_drafts(db_path, 3)
    srv = dm_review.make_server(db_path, port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/dms", timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
        assert data["count"] == 3
        assert all(d.get("company") == "Amazon" for d in data["items"])
    finally:
        srv.shutdown()
        srv.server_close()
