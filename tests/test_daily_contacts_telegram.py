"""Offline tests: 2 contacts/company daily drafting (10 unique emails/day), compact Telegram receipts,
daily emailed-company list with one-line reasons, configurable follow-up days."""
from datetime import datetime, timedelta, timezone

import pytest

import jobautomation.autodraft as ad
import jobautomation.bot as bot_mod
import jobautomation.enrich as em
import jobautomation.gmail as gm
import jobautomation.pipeline as pl
import jobautomation.telegram as tg_mod
from jobautomation import followups as fu
from jobautomation import gemini as gmod
from jobautomation.db import Database, utcnow
from jobautomation.models import Lead


def _lead(**kw):
    base = dict(company="Acme", domain="acme.ai", source="remotive",
                raw_text="Remote software engineering internship. Work from home worldwide, NestJS PostgreSQL backend. "
                         "Stipend $1500/month. We are hiring software interns now.",
                work_mode="remote", remote_india_eligible=True, remote=True, stipend_signal=True,
                pay_status="paid", intern=True, stack_hits=["nestjs", "postgresql"])
    base.update(kw)
    return Lead(**base)


def _stamp_draft(lead):
    lead.fit = "backend"
    lead.subject = "Remote Backend Intern | ledger proof"
    lead.body = (f"Hi {lead.contact_first or 'team'},\n\nRemote backend internship with VendorBridge "
                 f"double-entry ledger proof.\nBest,\nBhavesh")
    lead.matched_project = "VendorBridge"
    lead.resume_track = "backend"
    lead.status = "drafted"
    lead.drafted_at = utcnow()
    return lead


def _mock_all(monkeypatch):
    monkeypatch.setattr(em.Enricher, "_verify_with_meta",
                        lambda self, email: ("valid", f"test:{email}", "zerobounce"))
    monkeypatch.setattr(pl, "fetch_site_text_detailed",
                        lambda target, settings, **kw: ("Remote NestJS PostgreSQL software startup site.", {
                            "ok": True, "transient": False, "homepage_ok": True, "pages_fetched": 1, "emails": []}))
    monkeypatch.setattr(pl, "run_manual_track", lambda s, d: {"jsearch": 0, "gmail_digest": 0})
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [])
    monkeypatch.setattr(pl, "resolve_company_domain", lambda *a, **kw: "")
    monkeypatch.setattr(pl, "_draft_for_lead", lambda lead, s, d, g, p, note="": _stamp_draft(lead))
    monkeypatch.setattr(gmod.GeminiClient, "classify_lead",
                        lambda self, text, **kw: {**self.heuristic_classify(text), "is_genuine": True,
                                                  "work_mode": "remote", "remote_india_eligible": True,
                                                  "pay_status": "paid", "pay_evidence": "$1500/month"})
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))


def _extra_dm(email="bob@acme.ai", **kw):
    dm = {"name": "Bob Smith", "role": "cto", "first": "Bob", "last": "Smith", "email": email,
          "email_provider": "hunter", "email_verifier": "zerobounce", "verify_status": "valid",
          "verified": True, "linkedin_url": ""}
    dm.update(kw)
    return dm


class FakeBot:
    def __init__(self):
        self.chat_id = "999"
        self.sent = []

    def api(self, method, **params):
        self.sent.append((method, params))
        return {"message_id": len(self.sent)}

    def send_text(self, text):
        self.sent.append(("sendMessage", {"text": text}))


# --------------------- 1) Daily cap counter: unique cold emails, LinkedIn lane excluded ---------------------
def test_drafts_made_today_excludes_linkedin_lane_and_counts_unique_emails(settings, db):
    db.insert_lead(Lead(company="A", domain="a.ai", contact_email="a@a.ai", status="gmail_draft",
                        subject="s", drafted_at=utcnow()))
    db.insert_lead(Lead(company="A", domain="a.ai", contact_email="A@a.ai", status="drafted",
                        subject="s", drafted_at=utcnow()))  # same recipient -> counted once
    db.insert_lead(Lead(company="L", domain="lnkd.in", contact_email="x@l.ai", source="linkedin", lane="paste",
                        status="gmail_draft", subject="s", drafted_at=utcnow()))  # LinkedIn post lane -> never counted
    assert db.drafts_made_today() == 1
    rows = db.today_cold_drafted_rows()
    assert [r["company"] for r in rows] == ["A", "A"]  # LinkedIn-post row excluded; grouping dedupes emails
    assert ad.daily_company_list_text(rows).splitlines()[1].endswith("(1 email)")
    assert db.lead_exists_for_email("A@A.AI") and not db.lead_exists_for_email("nobody@x.ai")


# --------------------- 2) 2 contacts per company -> own row/draft/thread ---------------------
def test_run_daily_drafts_second_verified_contact_as_own_email(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    lead = _lead(contact_email="founder@acme.ai", contact_name="Ada Lovelace", contact_first="Ada",
                 contact_last="Lovelace", contact_role="founder")
    lead.decision_makers = [_extra_dm()]
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [lead])
    out = pl.run_daily(settings, db)
    rows = db.conn.execute("SELECT * FROM leads ORDER BY id").fetchall()
    assert [r["contact_email"] for r in rows] == ["founder@acme.ai", "bob@acme.ai"]
    second = rows[1]
    assert second["company"] == "Acme" and second["domain"] == "acme.ai"
    assert second["contact_name"] == "Bob Smith" and second["contact_first"] == "Bob"
    assert second["contact_role"] == "cto" and second["verify_status"] == "valid"
    assert second["subject"] and "Hi Bob," in second["body"]
    assert second["id"] != rows[0]["id"]
    assert out["drafted"] == 2 and out["companies_drafted"] == 1 and out["extra_contacts_drafted"] == 1
    assert db.drafts_made_today() == 2
    import json
    dms = json.loads(db.get_lead(rows[0]["id"])["decision_makers"])
    assert dms[0]["drafted"] is True and dms[0]["lead_id"] == second["id"]


def test_run_daily_daily_cap_counts_each_unique_email_across_companies(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    settings.daily_draft_cap = 3
    leads = []
    for i, dom in enumerate(("a1.ai", "b2.ai", "c3.ai")):
        ld = _lead(company=f"C{i}", domain=dom, contact_email=f"founder@{dom}", contact_name="Ada Lovelace",
                   contact_first="Ada", contact_role="founder")
        ld.decision_makers = [_extra_dm(email=f"cto@{dom}", name="Bob Smith", first="Bob", last="Smith")]
        leads.append(ld)
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: leads)
    out = pl.run_daily(settings, db)
    rows = db.conn.execute("SELECT contact_email FROM leads WHERE subject != '' ORDER BY id").fetchall()
    assert len(rows) == 3  # 2 emails for company 1 + 1 email for company 2, then the cap stops the run
    assert out["drafted"] == 3 and out["companies_drafted"] == 2
    assert out["daily_cap"] >= 1
    assert db.drafts_made_today() == 3


def test_extra_contact_skips_duplicate_email_and_linkedin_post_lane(settings, db):
    settings.send_mode = "draft"
    lead = _lead(contact_email="founder@acme.ai", contact_name="Ada Lovelace", contact_first="Ada")
    lead.decision_makers = [_extra_dm(email="founder@acme.ai")]  # same as primary -> never a 2nd draft
    assert pl._draft_extra_contacts(lead, None, settings, db, gemini=None, profile={}) == []
    # LinkedIn-post lane is never expanded to a 2nd contact
    li = _lead(company="LiCo", domain="lico.ai", source="linkedin", lane="paste",
               contact_email="founder@lico.ai", contact_first="Ada")
    li.decision_makers = [_extra_dm(email="bob@lico.ai")]
    assert pl._draft_extra_contacts(li, None, settings, db, gemini=None, profile={}) == []
    # Email already covered by an existing lead row -> never a duplicate draft
    db.insert_lead(Lead(company="Acme", domain="acme.ai", contact_email="other@acme.ai", status="gmail_draft",
                        subject="s", drafted_at=utcnow()))
    lead2 = _lead(contact_email="founder@acme.ai", contact_name="Ada Lovelace", contact_first="Ada")
    lead2.decision_makers = [_extra_dm(email="other@acme.ai")]
    assert pl._draft_extra_contacts(lead2, None, settings, db, gemini=None, profile={}) == []


# --------------------- 3) Compact Telegram receipts + daily company list ---------------------
def _row(company="Acme", domain="acme.ai", **kw):
    d = dict(company=company, domain=domain, contact_email="ada@acme.ai", contact_name="Ada Lovelace",
             contact_role="founder", source="rss:Entrackr", funded=1, funding_stage="seed",
             funding_summary="Acme raises $5M seed led by X", subject="Subject line", body="SECRET BODY",
             status="gmail_draft", lane="cold", drafted_at=utcnow())
    d.update(kw)
    return Lead(**d)


def test_compact_sent_line_format_has_no_email_body(settings, db):
    lid = db.insert_lead(_row())
    row = db.get_lead(lid)
    line = ad.compact_sent_line(row)
    assert line == "Sent to the - Acme, Ada Lovelace (founder), https://acme.ai"
    assert "SECRET BODY" not in line and "Subject line" not in line
    # No company domain -> falls back to the application/source link, never Gmail
    lid2 = db.insert_lead(_row(company="NoDom", domain="", source_url="https://nodom.example/apply",
                               contact_name="", contact_role=""))
    line2 = ad.compact_sent_line(db.get_lead(lid2))
    assert line2 == "Sent to the - NoDom, team, https://nodom.example/apply"


@pytest.mark.parametrize("kw,expected", [
    (dict(source="rss:Entrackr", funded=1, funding_stage="seed", funding_summary="Acme raises $5M seed led by X"),
     "raised funding: Acme raises $5M seed led by X (Entrackr)"),
    (dict(source="gmail-alert", funded=0, funding_stage="unknown", funding_summary="", role="Backend Intern"),
     "appeared in your Gmail job alert (Backend Intern)"),
    (dict(source="remotive", funded=0, funding_stage="unknown", funding_summary="", role="Backend Intern"),
     "hiring post: Backend Intern on remotive"),
    (dict(source="launch:Product Hunt", funded=0, funding_stage="none", funding_summary=""),
     "product launch on Product Hunt"),
    (dict(source="linkedin", lane="paste", funded=0, funding_stage="unknown", funding_summary=""),
     "you sent this LinkedIn hiring post"),
])
def test_choose_reason_one_line_variants(settings, db, kw, expected):
    lid = db.insert_lead(_row(**kw))
    reason = ad.choose_reason(db.get_lead(lid))
    assert reason == expected and "\n" not in reason


def test_daily_company_list_groups_two_emails_under_one_company(settings, db):
    db.insert_lead(_row(contact_email="ada@acme.ai", contact_name="Ada Lovelace"))
    db.insert_lead(_row(contact_email="bob@acme.ai", contact_name="Bob Smith", contact_role="cto"))
    db.insert_lead(_row(company="Beta", domain="beta.io", contact_email="ceo@beta.io", contact_name="Jane Doe",
                        source="remotive", role="Backend Intern", funded=0, funding_stage="unknown",
                        funding_summary=""))
    txt = ad.daily_company_list_text(db.today_cold_drafted_rows())
    lines = txt.splitlines()
    assert lines[0].startswith("📋 Today's list — 2 companies, 3 email(s)")
    assert lines[1] == "1. Acme — raised funding: Acme raises $5M seed led by X (Entrackr) (2 emails)"
    assert lines[2] == "2. Beta — hiring post: Backend Intern on remotive (1 email)"


def test_run_auto_draft_batch_sends_only_compact_lines_and_daily_list(settings, db, monkeypatch):
    settings.telegram_bot_token = "tok"
    settings.telegram_chat_id = "999"
    settings.gmail_alert_auto_draft = False

    def fake_run_daily(s, d, **kw):
        d.insert_lead(_row(contact_email="ada@acme.ai", contact_name="Ada Lovelace"))
        d.insert_lead(_row(contact_email="bob@acme.ai", contact_name="Bob Smith", contact_role="cto"))
        return {"drafted": 2}

    sent = []

    class FakeTG:
        def __init__(self, token, chat_id):
            pass

        def send_text(self, text):
            sent.append(text)

    monkeypatch.setattr(pl, "run_daily", fake_run_daily)
    monkeypatch.setattr(tg_mod, "TelegramBot", FakeTG)
    out = ad.run_auto_draft_batch(settings, db, run_cold=True, send_notifications=True)
    assert out["gmail_drafts_created"] == 2 and out["companies_today"] == 1 and out["emails_today"] == 2
    assert sent[0] == "Sent to the - Acme, Ada Lovelace (founder), https://acme.ai"
    assert sent[1] == "Sent to the - Acme, Bob Smith (cto), https://acme.ai"
    assert "Today's list — 1 company, 2 email(s)" in sent[-1]
    assert "1. Acme — raised funding: Acme raises $5M seed led by X (Entrackr) (2 emails)" in sent[-1]
    joined = "\n".join(sent)
    assert "SECRET BODY" not in joined and "Subject line" not in joined


def test_bot_report_draft_result_sends_only_compact_line(settings, db):
    lid = db.insert_lead(Lead(company="Beta", domain="beta.io", contact_email="ceo@beta.io", contact_name="Jane Doe",
                              contact_role="founder", subject="Hi", body="FULL BODY SHOULD NOT APPEAR",
                              status="gmail_draft", gmail_draft_id="d1", drafted_at=utcnow(), attach_resume=0))
    b = FakeBot()
    st = bot_mod._report_draft_result(lid, "gmail_draft", "", settings, db, b)
    assert st == "gmail_draft"
    texts = [p.get("text", "") for m, p in b.sent if m == "sendMessage"]
    assert texts == ["Sent to the - Beta, Jane Doe (founder), https://beta.io"]


def test_bot_today_command_lists_companies_with_reasons(settings, db):
    db.insert_lead(_row(company="Acme", domain="acme.ai", contact_email="a@acme.ai"))
    db.insert_lead(_row(company="LinkedOnly", domain="li.io", source="linkedin", lane="paste",
                        contact_email="x@li.io", funded=0, funding_stage="unknown", funding_summary=""))
    b = FakeBot()
    st = bot_mod.handle_text_message("/today", settings, db, b)
    assert st == "today"
    txt = b.sent[-1][1]["text"]
    assert "1 company, 1 email(s)" in txt and "Acme — raised funding" in txt
    assert "LinkedOnly" not in txt  # LinkedIn-post lane excluded from the daily cold list


# --------------------- 4) Follow-up days configurable + compact receipt ---------------------
def test_followup_days_setting_controls_due_leads(settings, db):
    settings.followup_day_1 = 2
    settings.followup_day_2 = 5
    assert fu._followup_days(settings) == (2.0, 5.0)
    sent_iso = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds")
    db.insert_lead(Lead(company="Acme", domain="acme.ai", contact_email="ada@acme.ai", contact_name="Ada Lovelace",
                        verify_status="valid", status="sent", sent_at=sent_iso, followup_stage=0,
                        subject="s", body="b", gmail_thread_id="t1"))
    now = datetime.now(timezone.utc)
    assert fu.due_leads(db, now=now) == []  # default Day-4 not reached after 3 days
    assert [stage for _, stage in fu.due_leads(db, now=now, day1=2, day2=5)] == [1]


def test_followup_telegram_receipt_is_compact_one_liner(settings, db, monkeypatch):
    settings.followup_auto_send = True
    sent_iso = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(timespec="seconds")
    db.insert_lead(Lead(company="Acme", domain="acme.ai", contact_email="ada@acme.ai", contact_name="Ada Lovelace",
                        contact_role="founder", contact_first="Ada", verify_status="valid", status="sent",
                        sent_at=sent_iso, followup_stage=0, subject="Backend intern: Postgres ledger",
                        body="Hi Ada,\nSECRET ORIGINAL BODY.\nBhavesh", gmail_thread_id="t1",
                        gmail_message_id="m1"))
    monkeypatch.setattr(gm, "inspect_thread_for_lead",
                        lambda s, r: {"checked": True, "reply": False, "bounce": False, "auto_reply": False,
                                      "detail": "clean", "thread_id": "t1", "rfc_message_id": "<m1@mail>"})
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))
    monkeypatch.setattr(gmod.GeminiClient, "draft_followup",
                        lambda self, prompt, **kw: {
                            "subject": "ignored",
                            "body": ("Hi Ada, quick follow-up on the Postgres ledger sync role. I would still love to help "
                                     "with webhook idempotency as a remote intern. Happy to share my resume if useful.\nBhavesh")})
    monkeypatch.setattr(gm, "send_or_draft",
                        lambda s, **kw: {"mode": "sent", "id": "m2", "threadId": "t1"})
    notes = []
    monkeypatch.setattr(fu, "_send_telegram_note", lambda s, t: notes.append(t))
    out = fu.auto_send_followups(settings, db, notify=True)
    assert out["sent"] == 1
    assert notes == ["Follow-up Day-4 sent to the - Acme, Ada Lovelace (founder), https://acme.ai"]
    assert "SECRET ORIGINAL BODY" not in notes[0] and "Hi Ada, quick follow-up" not in notes[0]


# --------------------- 5) Candidate priority, Tomba 429 breaker, cold_limit ---------------------
def test_candidate_priority_puts_fresh_funding_and_hiring_posts_before_yc():
    rss = _lead(company="Funded", domain="funded.ai", source="rss:Entrackr", funded=True)
    job = _lead(company="JobCo", domain="jobco.ai", source="remotive")
    launch = _lead(company="Launch", domain="launch.ai", source="launch:Product Hunt", funded=False)
    yc = _lead(company="YcCo", domain="ycco.ai", source="yc", funded=True)
    order = sorted([yc, launch, job, rss], key=pl.candidate_priority, reverse=True)
    assert [l.company for l in order] == ["Funded", "JobCo", "Launch", "YcCo"]


def test_run_daily_limit_processes_funded_rss_before_yc(settings, db, monkeypatch):
    _mock_all(monkeypatch)
    settings.lane_rotation = False  # pin funding-first mode regardless of today's IST day
    settings.max_candidates_per_run = 1
    yc = _lead(company="YcCo", domain="ycco.ai", source="yc", funded=True,
               contact_email="founder@ycco.ai", contact_name="Ada Lovelace", contact_first="Ada")
    rss = _lead(company="FundedCo", domain="fundedco.ai", source="rss:Entrackr", funded=True, funding_stage="seed",
                funding_days_ago=5, funding_summary="FundedCo raises $5M seed", contact_email="founder@fundedco.ai",
                contact_name="Ada Lovelace", contact_first="Ada", contact_role="founder")
    monkeypatch.setattr(pl, "collect_all", lambda settings, db=None: [yc, rss])
    out = pl.run_daily(settings, db)
    rows = db.conn.execute("SELECT company, status FROM leads WHERE subject != ''").fetchall()
    assert [(r["company"], r["status"]) for r in rows] == [("FundedCo", "drafted")]
    assert out["drafted"] == 1


def test_tomba_persistent_429_trips_run_level_breaker(settings, db, monkeypatch):
    from jobautomation.enrich import TombaClient
    settings.tomba_api_key = "tomba-key-123456"
    settings.tomba_secret_key = "tomba-secret-123456"
    settings.tomba_daily_cap = 2
    settings.tomba_timeout_seconds = 180

    class R:
        status_code = 429
        headers = {"Retry-After": "1"}
        text = ""

        def json(self):
            return {}

    calls = {"n": 0}

    def fake_get(url, **kw):
        calls["n"] += 1
        return R()

    monkeypatch.setattr(em.http, "get", fake_get)
    tc = TombaClient(settings, db)
    assert tc.find_email("Ada", "Lovelace", "acme.ai") is None  # give-up #1 (3 calls + 2 sleeps)
    assert tc.available is True and tc.disabled is False and tc.rate_limited is False
    assert tc.find_email("Ada", "Lovelace", "acme.ai") is None  # give-up #2 -> run-level breaker
    assert tc.rate_limited is True and tc.available is False and tc.disabled is False
    assert tc.skip_reason() == "throttled_429"
    n = calls["n"]
    assert tc.find_email("Ada", "Lovelace", "acme.ai") is None
    assert calls["n"] == n  # no more HTTP calls or Retry-After sleeps for the rest of the run
    assert db.tomba_daily_used() == 0


def test_auto_draft_batch_forwards_cold_limit(settings, db, monkeypatch):
    settings.gmail_alert_auto_draft = False
    seen = {}

    def fake_run_daily(s, d, **kw):
        seen.update(kw)
        return {"drafted": 0}

    monkeypatch.setattr(pl, "run_daily", fake_run_daily)
    ad.run_auto_draft_batch(settings, db, run_cold=True, send_notifications=False, cold_limit=20)
    assert seen.get("limit") == 20
