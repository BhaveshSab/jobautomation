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
from jobautomation.profile import load_profile
from jobautomation.prompts import build_draft_prompt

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
    both = dr.intro_line("backend", "both")
    assert both == ("I'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship "
                    "(depends upon the company), or an onsite role for Summer 2027.")
    summer = dr.intro_line("ai", "summer_only")
    assert summer == "I'm a 3rd-year EE student at PEC Chandigarh looking for an AI internship for Summer 2027."
    for kind, mode in (("backend", "remote_only"), ("backend", "both"), ("ai", "summer_only")):
        assert dr.has_valid_intro(f"Hi team,\n\n{dr.intro_line(kind, mode)} I build things.\n")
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
    assert "AI/ML" not in info["closer"] and "prompt-injection" in info["closer"]


def test_closers_follow_role_kind_and_recipient_kind():
    assert "AI/ML" not in dr.pick_closer("founder", 0, role="AI Intern", role_kind="ai")[1]
    assert "frontend" in dr.pick_closer("founder", 0, role="Frontend Intern", role_kind="frontend")[1]
    exec_closer = dr.pick_closer("exec", 0, role="Full Stack Intern", role_kind="fullstack")[1]
    assert "full-stack" in exec_closer
    noneng = dr.pick_closer("non_engineering", 0, role="HR Manager", role_kind="ai")[1]
    assert "AI/ML" not in noneng and "prompt-injection" in noneng


def test_noneng_closers_keep_intern_in_role_title_and_recruiter_label():
    raw_headline = "HR Executive HIRING Finance/ BDM/ PROJECT COORDINATOR/ FULL STACK / MARKETING INTERNS"
    # the raw long headline used to match "marketing" in team_label -> "Since you're in marketing"
    assert dr.team_label(raw_headline) == "marketing"
    assert dr.team_label("recruiter") == "recruiting"
    for key, text in dr.closer_options("non_engineering", role="recruiter", role_kind="fullstack"):
        assert "intern" in text.lower(), (key, text)
        assert "full-stack" in text and "marketing" not in text.lower()


def test_noneng_closers_keep_intern_in_role_title_and_recruiter_label():
    raw_headline = "HR Executive HIRING Finance/ BDM/ PROJECT COORDINATOR/ FULL STACK / MARKETING INTERNS"
    # the raw long headline used to match "marketing" in team_label -> "Since you're in marketing"
    assert dr.team_label(raw_headline) == "marketing"
    assert dr.team_label("recruiter") == "recruiting"
    for key, text in dr.closer_options("non_engineering", role="recruiter", role_kind="fullstack"):
        assert "intern" in text.lower(), (key, text)
        assert "full-stack" in text and "marketing" not in text.lower()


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

    def fake_draft(lead, settings, db, gem, profile, note=""):
        drafted["lead"] = lead
        drafted["note"] = note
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


def test_hr_outreach_uses_recruiter_contact_role_for_long_hr_headline(hr_env, settings, db):
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    text = (
        "Kanika Sharma\n"
        "HR Executive HIRING Finance/ BDM/ PROJECT COORDINATOR/ FULL STACK / MARKETING INTERNS at Helios Tech Labs\n"
        "Chandigarh, India\n"
    )
    res = lo.hr_outreach(text, db=db, settings=settings, open_browser=False, role_hint="Full Stack Intern")
    assert res["status"] == "ok", res.get("lines")
    assert res["company"] == "Helios Tech Labs"
    assert res["role_kind"] == "fullstack"
    lead = hr_env["drafted"]["lead"]
    assert lead.contact_role == "recruiter"
    assert dr.team_label(lead.contact_role) == "recruiting"


def test_hr_outreach_uses_recruiter_contact_role_for_long_hr_headline(hr_env, settings, db):
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    text = (
        "Kanika Sharma\n"
        "HR Executive HIRING Finance/ BDM/ PROJECT COORDINATOR/ FULL STACK / MARKETING INTERNS at Helios Tech Labs\n"
        "Chandigarh, India\n"
    )
    res = lo.hr_outreach(text, db=db, settings=settings, open_browser=False, role_hint="Full Stack Intern")
    assert res["status"] == "ok", res.get("lines")
    assert res["company"] == "Helios Tech Labs"
    assert res["role_kind"] == "fullstack"
    lead = hr_env["drafted"]["lead"]
    assert lead.contact_role == "recruiter"
    assert dr.team_label(lead.contact_role) == "recruiting"


def test_hr_outreach_headline_drives_role_kind_and_never_skips_services_company(hr_env, settings, db):
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    text = ("Kanika Sharma\n"
            "HR Executive HIRING Finance/ BDM/ PROJECT COORDINATOR/ FULL STACK / MARKETING INTERNS at Helios Tech Labs\n"
            "Chandigarh, India\n")
    res = lo.hr_outreach(text, db=db, settings=settings, open_browser=False)
    assert res["status"] == "ok", res.get("lines")
    # the recruiter headline ("FULL STACK") outranks generic site keywords for the intern role kind
    assert res["role_kind"] == "fullstack", res["role_kind"]
    note = hr_env["drafted"].get("note", "")
    assert "/hr recruiter outreach" in note
    assert "NOT a reason to skip" in note and "consultancy" in note


def test_hr_telegram_reply_is_status_only_and_draft_goes_to_gmail(monkeypatch):
    sent = []

    class FakeBot:
        chat_id = "1"

        def api(self, method, **params):
            sent.append(params.get("text", ""))
            return {"message_id": 1}

    def fake_hr(target, **kw):
        return {"status": "ok", "name": "Kanika Sharma", "headline": "HR Executive", "company": "Helios Tech Labs",
                "domain": "heliostechlabs.com", "email": "sarah@heliostechlabs.com", "email_status": "valid",
                "email_provider": "post_inline", "role": "full-stack intern", "role_kind": "fullstack",
                "subject": "Full-stack intern: Node, Postgres, and Stripe webhooks",
                "body": "Hi Kanika,\n\nSECRET BODY TEXT that must stay in Gmail only.",
                "lead_id": 301, "gmail_draft": True, "lines": []}

    monkeypatch.setattr(lo, "hr_outreach", fake_hr)
    out = bot_mod._handle_hr("https://www.linkedin.com/in/kanika-sharma-667b07260",
                             settings=None, db=None, bot=FakeBot())
    assert out == "hr"
    joined = "\n".join(sent)
    assert "Gmail" in joined and "Drafts" in joined
    assert "SECRET BODY TEXT" not in joined          # body never goes to Telegram
    assert "Full-stack intern: Node" not in joined   # subject never goes to Telegram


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
    # /hr email content lives in Gmail Drafts, not in the Telegram reply
    assert "Quick question about AI intern roles at Acme AI" not in joined
    assert "3rd-year EE student" not in joined
    assert "Gmail" in joined and "Drafts" in joined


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


# ---------------------------------------------------------------------------
# 6) dashboard referral DM follows the career page provided to /referal
# ---------------------------------------------------------------------------

def test_html_excerpt_reads_jsonld_and_plain_html():
    html = ('<html><head><script type="application/ld+json">'
            '{"@type":"JobPosting","description":"<p>Build AI agents and RAG pipelines.</p><ul><li>Python</li></ul>"}'
            '</script></head><body>Apply now</body></html>')
    ex = lo._html_excerpt(html)
    assert "Build AI agents and RAG pipelines." in ex and "Python" in ex
    plain = ("<html><body><nav>Home About</nav><main><h1>Backend Intern</h1>"
             "<p>Responsibilities: build APIs with NestJS and PostgreSQL. Requirements: final year student.</p>"
             "</main></body></html>")
    ex2 = lo._html_excerpt(plain)
    assert "Responsibilities: build APIs" in ex2 and "<" not in ex2


def test_job_context_is_cached_per_career_page(db, monkeypatch):
    calls = []

    def fake_resolve(url, company_hint="", role_hint=""):
        calls.append(url)
        return {"company": "Amazon", "role": "SDE I Intern", "title": "SDE I Intern | AtoZ Amazon",
                "job_url": url, "excerpt": "Build distributed systems and mentor interns."}

    monkeypatch.setattr(lo, "resolve_job_target", fake_resolve)
    url = AMAZON_URL
    ctx = lo.job_context_for(db, url)
    assert ctx["role"] == "SDE I Intern" and "distributed systems" in ctx["excerpt"]
    assert calls == [url]
    ctx2 = lo.job_context_for(db, url)                      # cached — no second fetch
    assert ctx2["role"] == "SDE I Intern" and calls == [url]
    block = lo.job_dm_context(ctx)
    assert "SDE I Intern" in block and "referral for this exact role" in block and url in block


def test_draft_dm_text_asks_referral_for_the_career_page_role():
    txt = lo.draft_dm_text("Mayank Agarwal", "Amazon", "SDE I Intern")
    assert "saw the SDE I Intern role at Amazon" in txt
    assert "referring me for the SDE I Intern role" in txt
    assert len(txt.split()) <= 110


def test_draft_dm_ai_prompt_uses_career_page_role_and_asks_referral(settings, monkeypatch):
    import jobautomation.gemini as gmod

    captured = {}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def generate_json(self, prompt, **kw):
            captured["prompt"] = prompt
            return {"dm": ("Hi Mayank, " + dr.intro_line("ai") + " I saw the SDE I Intern role at Amazon on the "
                           "career page and would love a referral for it. I built VendorBridge with 692 automated "
                           "checks. Portfolio: https://bhaveshsabnani.tech")}

    monkeypatch.setattr(gmod, "GeminiClient", FakeClient)
    ctx = lo.job_dm_context({"company": "Amazon", "role": "SDE I Intern", "job_url": AMAZON_URL,
                             "excerpt": "Build distributed systems for the University Talent team."})
    out = lo.draft_dm_ai(settings, name="Mayank Agarwal", company="Amazon", role="SDE I Intern",
                         extra_context=ctx, purpose="referral")
    p = captured["prompt"]
    assert "SDE I Intern" in p and "career page" in p.lower() and "referral" in p.lower()
    assert AMAZON_URL in p and "Build distributed systems" in p
    assert out.startswith("Hi Mayank")


def test_dashboard_draft_uses_career_page_role_and_context(tmp_path, monkeypatch):
    from jobautomation import dm_review
    from jobautomation.db import Database

    p = str(tmp_path / "dash.db")
    d = Database(p)
    lo._ensure_table(d)
    lo._save_rows(d, [{"job_url": AMAZON_URL, "company": "Amazon", "role": "",
                       "profile_url": "https://www.linkedin.com/in/mayank/", "name": "Mayank Agarwal",
                       "headline": "Software Engineer at Amazon", "degree": "2nd", "tier": 1,
                       "action": "connect", "status": "accepted"}])
    lo.save_job_context(d, {"job_url": AMAZON_URL, "company": "Amazon", "role": "SDE I Intern",
                            "title": "SDE I Intern | AToZ Amazon",
                            "excerpt": "Design and build distributed systems for Amazon University Talent."})
    rid = d.conn.execute("SELECT id FROM linkedin_outreach ORDER BY id DESC LIMIT 1").fetchone()["id"]
    d.close()

    calls = []

    def fake_ai(settings, **kw):
        calls.append(kw)
        return "Hi Mayank, referral DM written from the career page."

    monkeypatch.setattr(lo, "draft_dm_ai", fake_ai)
    res = dm_review.queue_draft(p, rid)
    assert res["ok"] is True and res["status"] == "dm_drafting"
    dm_review._DRAFT_QUEUE.join()
    assert calls, "AI DM writer was not called"
    assert calls[0]["role"] == "SDE I Intern"                 # role taken from the career page
    assert calls[0]["purpose"] == "referral"
    ctx = calls[0]["extra_context"]
    assert "SDE I Intern" in ctx and f"Career page link: {AMAZON_URL}" in ctx
    assert "distributed systems" in ctx
    row = dm_review._with_db(p, lambda db: lo.get_row(db, rid))
    assert row["status"] == "dm_drafted" and row["dm_text"].startswith("Hi Mayank")


def test_requeue_orphaned_dm_drafting_rows(tmp_path, monkeypatch):
    from jobautomation import dm_review
    from jobautomation.db import Database

    p = str(tmp_path / "orphan.db")
    d = Database(p)
    lo._ensure_table(d)
    lo._save_rows(d, [{"job_url": AMAZON_URL, "company": "Amazon", "role": "SDE I Intern",
                       "profile_url": "https://www.linkedin.com/in/x/", "name": "X Y", "headline": "SDE at Amazon",
                       "action": "connect", "status": "dm_drafting", "dm_text": "old backend draft"}])
    rid = d.conn.execute("SELECT id FROM linkedin_outreach ORDER BY id DESC LIMIT 1").fetchone()["id"]
    d.close()
    queued = []
    monkeypatch.setattr(dm_review, "queue_draft", lambda db_path, row_id: (queued.append(int(row_id)) or {"ok": True}))
    assert dm_review.requeue_orphaned_drafts(p) == 1
    assert queued == [rid]


# ---------------------------------------------------------------------------
# 7) daemon auto-reload: always runs the newest code
# ---------------------------------------------------------------------------

def test_code_fingerprint_changes_when_source_or_config_changes(tmp_path):
    import os
    import time as _t

    (tmp_path / "src" / "jobautomation").mkdir(parents=True)
    (tmp_path / "config").mkdir()
    src = tmp_path / "src" / "jobautomation" / "x.py"
    src.write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "config" / "profile.yaml").write_text("k: v\n", encoding="utf-8")
    fp1 = bot_mod._code_fingerprint(tmp_path)
    src.write_text("a = 2\n", encoding="utf-8")
    os.utime(src, ns=(_t.time_ns(), _t.time_ns() + 2_000_000))
    fp2 = bot_mod._code_fingerprint(tmp_path)
    assert fp1 != fp2


def test_supervisor_spawns_child_with_newest_code_without_ide_hooks(monkeypatch, tmp_path):
    import os
    import subprocess as sp
    import sys
    import jobautomation.cli as cli_mod
    import jobautomation.config as cfg

    spawned = []

    class FakePopen:
        def __init__(self, args, **kwargs):
            spawned.append((args, kwargs))

        def poll(self):
            return 0

    class Args:
        once = True
        child = False

    monkeypatch.setattr(sp, "Popen", FakePopen)
    monkeypatch.setattr(cfg, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(cli_mod, "_lock_file_nonblocking", lambda p: object())
    held = iter([True, False, False, False])
    monkeypatch.setattr(cli_mod, "_bot_lock_is_held", lambda: next(held, False))
    monkeypatch.setenv("NODE_OPTIONS", "--require /tmp/dead-shim.js")
    monkeypatch.setenv("CODEBUDDY_SESSION_ID", "dead")
    assert cli_mod._cmd_bot_supervisor(Args()) == 0
    args, kwargs = spawned[0]
    assert args == [sys.executable, "-m", "jobautomation.cli", "bot", "--child", "--once"]
    assert kwargs["cwd"] == str(tmp_path)
    assert "NODE_OPTIONS" not in kwargs["env"] and "CODEBUDDY_SESSION_ID" not in kwargs["env"]


def test_daemon_auto_restarts_when_code_changes(settings, monkeypatch):
    import jobautomation.autofill.telegram_cards as cards_mod
    import jobautomation.dm_review as dmr
    import jobautomation.followups as fu_mod

    class FakeDB:
        path = ""

        def __init__(self):
            self.kv = {}

        def kv_get(self, k, d=""):
            return self.kv.get(k, d)

        def kv_set(self, k, v):
            self.kv[k] = v

        def close(self):
            pass

    class FakeBot:
        available = True

        def get_updates(self, offset=None, timeout=0):
            return []

        def send_text(self, *a, **k):
            pass

        def api(self, *a, **k):
            return {}

    class NoSrv:
        def serve_forever(self):
            return

        def shutdown(self):
            pass

        def server_close(self):
            pass

    fps = iter(["fp-old", "fp-new"])
    monkeypatch.setattr(bot_mod, "_code_fingerprint", lambda root=None: next(fps))
    monkeypatch.setattr(bot_mod, "_auto_reload_enabled", lambda: True)
    monkeypatch.setattr(bot_mod, "maybe_run_scheduled_daily", lambda *a, **k: False)
    monkeypatch.setattr(bot_mod, "send_msg", lambda *a, **k: None)
    monkeypatch.setattr(cards_mod, "maybe_send_apply_cards", lambda *a, **k: None)
    monkeypatch.setattr(fu_mod, "maybe_auto_send_followups", lambda *a, **k: None)
    monkeypatch.setattr(dmr, "make_server", lambda *a, **k: NoSrv())

    out = bot_mod.run_bot(settings, FakeDB(), bot=FakeBot(), poll_timeout=0, max_cycles=5)
    assert out == bot_mod.RELOAD_EXIT_CODE     # supervisor restarts the daemon with the new code


# ---------------------------------------------------------------------------
# 8) one verified email is enough (never discard; backfill companies) + HR email lookup
# ---------------------------------------------------------------------------

def test_is_hr_inbox_and_is_hr_role_helpers():
    assert dr.is_hr_inbox("hr@acme.ai") and dr.is_hr_inbox("careers@acme.ai")
    assert dr.is_hr_inbox("jobs@acme.ai") and dr.is_hr_inbox("talent@acme.ai")
    assert dr.is_hr_inbox("recruiting@acme.ai") and dr.is_hr_inbox("people@acme.ai")
    assert dr.is_hr_inbox("hr.india@acme.ai") and dr.is_hr_inbox("careers2026@acme.ai")
    assert not dr.is_hr_inbox("info@acme.ai") and not dr.is_hr_inbox("hello@acme.ai")
    assert not dr.is_hr_inbox("ada@acme.ai") and not dr.is_hr_inbox("sales@acme.ai")
    assert dr.is_hr_role("HR Manager") and dr.is_hr_role("Technical Recruiter")
    assert dr.is_hr_role("Talent Acquisition Specialist") and dr.is_hr_role("People Ops")
    assert not dr.is_hr_role("CTO") and not dr.is_hr_role("Founder")


def test_people_for_lead_interleaves_hr_contact_after_top_exec(settings, db):
    from jobautomation.enrich import Enricher

    class FakeGem:
        available = True

        def extract_people(self, text):
            return [{"first": "Meera", "last": "Nair", "role": "hr manager"}]

    enr = Enricher(settings, db, gemini=FakeGem())
    lead = Lead(company="Acme", domain="acme.ai", decision_makers=[
        {"name": "Ada Lovelace", "role": "founder"},
        {"name": "Bob Smith", "role": "cto"},
    ], site_text="Meera Nair, HR Manager. Careers at careers@acme.ai")
    people = enr._people_for_lead(lead)
    names = [p["name"] for p in people]
    assert names[:2] == ["Ada Lovelace", "Meera Nair"]   # HR searched right after the top decision-maker
    assert "Bob Smith" in names
    assert len(people) <= 4


def test_people_for_lead_skips_decision_makers_with_known_email(settings, db):
    from jobautomation.enrich import Enricher
    enr = Enricher(settings, db)
    lead = Lead(company="Acme", domain="acme.ai", decision_makers=[
        {"name": "Ada Lovelace", "role": "founder"},
        {"name": "Meera Nair", "role": "hr", "email": "careers@acme.ai", "verify_status": "valid"},
    ])
    assert [p["name"] for p in enr._people_for_lead(lead)] == ["Ada Lovelace"]


def test_enrich_adds_hr_inbox_as_second_contact(settings, db, monkeypatch):
    import jobautomation.enrich as em

    monkeypatch.setattr(em.Enricher, "_verify_with_meta",
                        lambda self, email: ("valid", f"test:{email}", "zerobounce"))
    lead = Lead(company="Acme", domain="acme.ai", company_domain="acme.ai", source="remotive",
                raw_text="Remote software internship. NestJS PostgreSQL.",
                contact_email="ada@acme.ai", verify_status="valid", email_verification_status="valid",
                site_text="About Acme. Reach our people team at careers@acme.ai or info@acme.ai.",
                site_fetched=True,
                decision_makers=[{"name": "Ada Lovelace", "role": "founder"}])
    em.Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "ada@acme.ai" and lead.verify_status == "valid"
    extras = [d for d in lead.decision_makers if d.get("email")]
    assert [d["email"] for d in extras] == ["careers@acme.ai"]
    assert extras[0]["role"] == "hr" and extras[0]["email_provider"] == "site_inline"
    assert extras[0]["verify_status"] == "valid"


def test_enrich_keeps_lead_with_single_email_when_no_second_contact(settings, db, monkeypatch):
    import jobautomation.enrich as em

    monkeypatch.setattr(em.Enricher, "_verify_with_meta",
                        lambda self, email: ("valid", f"test:{email}", "zerobounce"))
    lead = Lead(company="Solo", domain="solo.ai", company_domain="solo.ai", source="remotive",
                raw_text="Remote software internship. NestJS PostgreSQL.",
                contact_email="ada@solo.ai", verify_status="valid", email_verification_status="valid",
                site_text="Solo builds developer tools.", site_fetched=True,
                decision_makers=[{"name": "Ada Lovelace", "role": "founder"}])
    em.Enricher(settings, db).enrich(lead)
    # only ONE email found -> still enriched & sendable (never rejected/discarded for lacking a 2nd)
    assert lead.contact_email == "ada@solo.ai"
    assert lead.verify_status == "valid"
    assert lead.status != "rejected_hard"


def test_accept_finder_hit_allows_hr_mailbox_but_not_info(settings, db):
    from jobautomation.enrich import Enricher
    enr = Enricher(settings, db)
    lead = Lead(company="Acme", domain="acme.ai", contact_email="ada@acme.ai", verify_status="valid",
                email_provider="hunter", email_verifier="hunter_finder")
    tried, found = set(), []
    assert enr._accept_finder_hit(lead, {"email": "info@acme.ai", "verification_status": "valid"},
                                  "hunter", tried, found, lambda *a, **k: None) is False
    assert enr._accept_finder_hit(lead, {"email": "careers@acme.ai", "verification_status": "valid"},
                                  "hunter", tried, found, lambda *a, **k: None) is True
    assert lead.contact_email == "ada@acme.ai"           # primary unchanged
    extras = [d for d in lead.decision_makers if d.get("email") == "careers@acme.ai"]
    assert extras and extras[0]["role"] == "hr" and extras[0]["verify_status"] == "valid"


def test_draft_extra_contacts_drafts_hr_mailbox_but_skips_info(settings, db, monkeypatch):
    from jobautomation.db import utcnow

    def fake_draft(lead, s, d, g, p, note=""):
        lead.subject = "s"
        lead.body = "Hi team,"
        lead.status = "drafted"
        lead.drafted_at = utcnow()
        return lead

    monkeypatch.setattr(pl, "_draft_with_retry", fake_draft)
    lead = Lead(company="Acme", domain="acme.ai", company_domain="acme.ai", source="remotive",
                contact_email="ada@acme.ai", verify_status="valid", contact_role="founder",
                status="drafted", subject="s", body="b",
                decision_makers=[
                    {"email": "info@acme.ai", "role": "generic", "verify_status": "valid"},
                    {"email": "careers@acme.ai", "role": "hr", "verify_status": "valid",
                     "email_provider": "site_inline", "email_verifier": "zerobounce"},
                ])
    lid = db.insert_lead(lead)
    ids = pl._draft_extra_contacts(lead, lid, settings, db, gemini=object(), profile={})
    assert len(ids) == 1
    row = db.get_lead(ids[0])
    assert row["contact_email"] == "careers@acme.ai" and row["contact_role"] == "hr"
    dms = json.loads(db.get_lead(lid)["decision_makers"])
    by_email = {d["email"]: d for d in dms}
    assert by_email["careers@acme.ai"]["drafted"] is True
    assert not by_email["info@acme.ai"].get("lead_id")


def test_run_daily_backfills_another_company_when_only_one_contact_found(settings, db, monkeypatch):
    import jobautomation.enrich as em
    import jobautomation.gemini as gmod
    from jobautomation.db import utcnow

    def stamp(lead):
        lead.fit = "backend"
        lead.subject = "Remote Backend Intern | ledger proof"
        lead.body = f"Hi {lead.contact_first or 'team'},\n\nRemote backend internship with VendorBridge."
        lead.matched_project = "VendorBridge"
        lead.resume_track = "backend"
        lead.status = "drafted"
        lead.drafted_at = utcnow()
        return lead

    monkeypatch.setattr(em.Enricher, "_verify_with_meta",
                        lambda self, email: ("valid", f"test:{email}", "zerobounce"))
    monkeypatch.setattr(pl, "fetch_site_text_detailed",
                        lambda target, settings, **kw: ("Remote NestJS PostgreSQL software startup site.",
                                                        {"ok": True, "transient": False, "homepage_ok": True,
                                                         "pages_fetched": 1, "emails": []}))
    monkeypatch.setattr(pl, "run_manual_track", lambda s, d: {"jsearch": 0, "gmail_digest": 0})
    monkeypatch.setattr(pl, "resolve_company_domain", lambda *a, **kw: "")
    monkeypatch.setattr(pl, "_draft_for_lead", lambda lead, s, d, g, p, note="": stamp(lead))
    monkeypatch.setattr(gmod.GeminiClient, "classify_lead",
                        lambda self, text, **kw: {**self.heuristic_classify(text), "is_genuine": True,
                                                  "work_mode": "remote", "remote_india_eligible": True,
                                                  "pay_status": "paid", "pay_evidence": "$1500/month"})
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))

    def mk(company, domain, email):
        return Lead(company=company, domain=domain, source="remotive",
                    raw_text="Remote software engineering internship. Work from home worldwide, NestJS PostgreSQL backend. "
                             "Stipend $1500/month. We are hiring software interns now.",
                    work_mode="remote", remote_india_eligible=True, remote=True, stipend_signal=True,
                    pay_status="paid", intern=True, stack_hits=["nestjs", "postgresql"],
                    contact_email=email, contact_first="Ada", contact_role="founder", verify_status="valid")

    settings.daily_draft_cap = 2            # 1 planned company (2 contacts assumed) -> needs backfill for 2nd email
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [mk("Acme", "acme.ai", "ada@acme.ai"),
                                                                       mk("Beta", "beta.ai", "ada@beta.ai")])
    out = pl.run_daily(settings, db)
    rows = db.conn.execute("SELECT company, contact_email FROM leads WHERE status='drafted' ORDER BY id").fetchall()
    assert sorted(r["company"] for r in rows) == ["Acme", "Beta"]
    assert out["drafted"] == 2 and out["companies_drafted"] == 2
    assert out["selection"]["backfill_queued"] == 1


# ---------------------------------------------------------------------------
# 9) scheduled daily batch runs in the background so Telegram stays responsive
# ---------------------------------------------------------------------------

def test_scheduled_daily_background_returns_immediately_and_runs_once(settings, db, monkeypatch):
    import time as _t
    settings.auto_draft_time = "00:00"
    db.kv_set("bot:last_daily_run", "")
    done = threading.Event()
    seen = {}

    def fake_batch(s, d):
        seen["path"] = getattr(d, "path", "")
        done.set()

    monkeypatch.setattr(bot_mod, "_scheduled_daily_batch", fake_batch)
    t0 = _t.monotonic()
    assert bot_mod.maybe_run_scheduled_daily(settings, db, background=True) is True
    assert _t.monotonic() - t0 < 1.0          # poll loop is NOT blocked by the batch
    assert done.wait(5)
    assert seen["path"] == ":memory:"
    assert bot_mod.maybe_run_scheduled_daily(settings, db, background=True) is False   # once per day


def test_scheduled_daily_background_opens_own_db_connection(settings, tmp_path, monkeypatch):
    from jobautomation.db import Database
    p = str(tmp_path / "bot.db")
    d = Database(p)
    try:
        d.kv_set("bot:last_daily_run", "")
        settings.auto_draft_time = "00:00"
        seen = {}
        ev = threading.Event()

        def fake_batch(s, bg):
            seen["path"] = getattr(bg, "path", "")
            seen["same"] = bg is d
            ev.set()

        monkeypatch.setattr(bot_mod, "_scheduled_daily_batch", fake_batch)
        assert bot_mod.maybe_run_scheduled_daily(settings, d, background=True) is True
        assert ev.wait(5)
        assert seen["path"] == p and seen["same"] is False
    finally:
        d.close()


def test_parse_profile_details_handles_linkedin_header_layout():
    """Real LinkedIn layout: Name -> pronouns -> · 2nd -> headline -> location -> Contact info -> Company -> N followers."""
    raw = {"name": "", "text": "\n".join([
        "Kanika Sharma", "", "She/Her", "", "· 2nd", "",
        "HR Executive     HIRING  Finance/ BDM/ PROJECT COORDINATOR/ FULL STACK / MARKETING INTERNS",
        "", "Mohali district, India", "", "·", "", "Contact info", "",
        "Helios Tech Labs", "", "6,340 followers", "", "Naman is a mutual connection",
        "Follow", "Message", "More", "About", "",
        "I am a dedicated HR professional with 1 years of experience in Human Resources...",
        "Activity", "6,340 followers", "Posts", "Comments",
        "Kanika Sharma", "3d", "HR Executive     HIRING  Fin", "We're Hiring: Full Stack Developer Intern",
        "This festive season, we're looking for a new addition to the Helios team!",
    ])}
    prof = lo.parse_profile_details(raw)
    assert prof["name"] == "Kanika Sharma"
    assert prof["headline"].startswith("HR Executive HIRING")
    assert prof["headline"] != "She/Her"
    assert prof["company"] == "Helios Tech Labs"


def test_parse_profile_details_company_from_headline_and_pasted_text():
    prof = lo.parse_profile_details({"text": "Priya Nair\nShe/Her\nTalent Acquisition Lead at Acme Labs\nBengaluru, India\nAbout\nHiring interns."})
    assert prof["name"] == "Priya Nair"
    assert prof["headline"] == "Talent Acquisition Lead at Acme Labs"
    assert prof["company"] == "Acme Labs"


def test_parse_profile_details_handles_linkedin_header_layout():
    """Real LinkedIn layout: Name -> pronouns -> · 2nd -> headline -> location -> Contact info -> Company -> N followers."""
    raw = {"name": "", "text": "\n".join([
        "Kanika Sharma", "", "She/Her", "", "· 2nd", "",
        "HR Executive     HIRING  Finance/ BDM/ PROJECT COORDINATOR/ FULL STACK / MARKETING INTERNS",
        "", "Mohali district, India", "", "·", "", "Contact info", "",
        "Helios Tech Labs", "", "6,340 followers", "", "Naman is a mutual connection",
        "Follow", "Message", "More", "About", "",
        "I am a dedicated HR professional with 1 years of experience in Human Resources...",
        "Activity", "6,340 followers", "Posts", "Comments",
        "Kanika Sharma", "3d", "HR Executive     HIRING  Fin", "We're Hiring: Full Stack Developer Intern",
        "This festive season, we're looking for a new addition to the Helios team!",
    ])}
    prof = lo.parse_profile_details(raw)
    assert prof["name"] == "Kanika Sharma"
    assert prof["headline"].startswith("HR Executive HIRING")
    assert prof["headline"] != "She/Her"
    assert prof["company"] == "Helios Tech Labs"


def test_parse_profile_details_company_from_headline_and_pasted_text():
    prof = lo.parse_profile_details({"text": "Priya Nair\nShe/Her\nTalent Acquisition Lead at Acme Labs\nBengaluru, India\nAbout\nHiring interns."})
    assert prof["name"] == "Priya Nair"
    assert prof["headline"] == "Talent Acquisition Lead at Acme Labs"
    assert prof["company"] == "Acme Labs"


# ---------------------------------------------------------------------------
# 5) India remote+summer default + Telegram role/work-type requests
# ---------------------------------------------------------------------------

def test_parse_role_mode_request_from_telegram_examples():
    assert dr.parse_role_mode_request("Backend Intern Remote Only") == ("Backend Intern", "remote_only")
    assert dr.parse_role_mode_request("Backend Intern Remote and Summer Only") == ("Backend Intern", "both")
    assert dr.parse_role_mode_request("AI Intern Summer Only") == ("AI Intern", "summer_only")
    assert dr.parse_role_mode_request("Backend Intern") == ("Backend Intern", "")
    assert dr.parse_role_mode_request("focus on backend") == ("", "")


def test_india_company_defaults_to_remote_summer_and_explicit_mode_wins():
    lead = Lead(company="DesiCo", domain="desico.in", source="gullyhire", lane="cold", role="Backend Intern",
                contact_name="Asha Rao", raw_text="Backend intern, Bengaluru, India.")
    assert dr.is_india_company(lead) and dr.effective_intern_mode(lead) == "both"
    raw = ("Hi Asha,\n\nI'm applying for the Backend Intern role at DesiCo. "
           "I'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship. "
           "In VendorBridge, I built a double-entry ledger with row locks.\n\nThanks,\nBhavesh Sabnani")
    out, info = dr.postprocess_body(raw, lead=lead, attach_resume=True,
                                    role_title="Backend Intern", role_kind="backend")
    expected = ("I'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship "
                "(depends upon the company), or an onsite role for Summer 2027.")
    assert info["intern_mode"] == "both" and info["intro_line"] == expected
    assert expected in out and dr.has_valid_intro(out)
    # explicit Remote Only from Telegram wins over the India default
    lead.intern_mode = "remote_only"
    out2, info2 = dr.postprocess_body(raw, lead=lead, attach_resume=True,
                                      role_title="Backend Intern", role_kind="backend")
    assert info2["intro_line"] == dr.intro_line("backend") and info2["intro_line"] in out2
    # India office named in the post/site text also counts; a non-India company does not
    office = Lead(company="GlobalCo", domain="globalco.com", source="rss:tc", lane="cold", role="Backend Intern",
                  raw_text="We are hiring an intern for our Bengaluru office.")
    assert dr.is_india_company(office) and dr.effective_intern_mode(office) == "both"
    uk = Lead(company="UkCo", domain="ukco.co.uk", source="rss:tc", lane="cold", role="Backend Intern",
              raw_text="Backend intern, London office.")
    assert not dr.is_india_company(uk) and dr.effective_intern_mode(uk) == "remote_only"


def test_india_company_prompt_asks_remote_and_summer():
    lead = Lead(company="DesiCo", domain="desico.in", source="gullyhire", lane="cold", role="Backend Intern",
                contact_name="Asha Rao", raw_text="Backend intern, Bengaluru, India.")
    prompt = build_draft_prompt(lead, load_profile())
    assert dr.intro_line("backend", "both") in prompt
    assert "depends upon the company" in prompt and "onsite role for Summer 2027" in prompt
    assert "Indian or has an India office" in prompt
    assert "remote AND summer" in prompt


def test_linkedin_post_reply_gets_requested_role_and_mode_intro():
    lead = Lead(company="PostCo", domain="postco.com", source="linkedin",
                source_url="https://www.linkedin.com/posts/x", role="Backend Intern",
                requested_role="Backend Intern", intern_mode="both",
                raw_text="Hiring backend intern remote.")
    raw = ("Hi Asha,\n\nSaw your post about the backend intern role. "
           "In VendorBridge, I built a ledger with row locks.\n\nThanks,\nBhavesh Sabnani")
    out, info = dr.postprocess_body(raw, lead=lead, attach_resume=True, is_linkedin=True,
                                    role_title="Backend Intern", role_kind="backend")
    expected = ("I'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship "
                "(depends upon the company), or an onsite role for Summer 2027.")
    assert info["intro_line"] == expected and expected in out
    prompt = build_draft_prompt(lead, load_profile())
    assert 'TARGET ROLE (explicitly requested by Bhavesh in Telegram): "Backend Intern"' in prompt
    assert "remote AND summer" in prompt


def test_bot_hr_link_parses_role_and_mode(monkeypatch):
    sent = []
    seen = {}

    class FakeBot:
        chat_id = "1"

        def api(self, method, **params):
            sent.append(params.get("text", ""))
            return {"message_id": 1}

    def fake_hr(target, **kw):
        seen.update({"target": target, **kw})
        return {"status": "ok", "name": "Asha", "company": "DesiCo", "role": "Backend Intern",
                "role_kind": "backend", "lines": []}

    monkeypatch.setattr(lo, "hr_outreach", fake_hr)
    out = bot_mod._handle_hr("https://www.linkedin.com/in/asha-rao Backend Intern Remote and Summer Only",
                             settings=None, db=None, bot=FakeBot())
    assert out == "hr"
    assert seen["target"] == "https://www.linkedin.com/in/asha-rao"
    assert seen["role_hint"] == "Backend Intern" and seen["intern_mode"] == "both"
    assert any("Backend Intern" in t and "remote and summer" in t for t in sent)


def test_hr_outreach_explicit_role_and_mode_are_locked(hr_env, settings, db):
    res = lo.hr_outreach(PASTED_PROFILE, db=db, settings=settings, open_browser=False,
                         role_hint="Backend Intern", intern_mode="both")
    assert res["status"] == "ok", res.get("lines")
    lead = hr_env["drafted"]["lead"]
    assert lead.role == "Backend Intern" and lead.requested_role == "Backend Intern"
    assert lead.intern_mode == "both"
    assert res["role_kind"] == "backend" and res["intern_mode"] == "both"
