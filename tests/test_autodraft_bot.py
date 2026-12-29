"""Offline tests: Title Case subjects, auto Gmail-draft saving (never sends), Gmail alert lane, Telegram link bot."""
from datetime import datetime

import pytest

import jobautomation.gmail as gm
import jobautomation.review as review
from jobautomation import autodraft, bot as bot_mod
from jobautomation.db import Database, utcnow
from jobautomation.models import Lead
from jobautomation.pipeline import DraftValidationError, validate_draft
from jobautomation.sources import paste as paste_mod

GOOD = {
    "fit": "backend",
    "subject": "Double-entry ledger + Stripe (backend)",
    "body": ("Hi Ada,\n\n"
             "Your docs mention idempotent webhook settlement for Stripe payouts, which lines up closely with my recent work. "
             "I'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship. "
             "In VendorBridge I built a row-locked append-only double-entry ledger on PostgreSQL and Prisma with signed Stripe "
             "webhook settlement and 692 automated checks. Alongside it, AssetFlow covers NestJS, Postgres, and 451 automated checks "
             "with a 14 s row-verified S3 restore.\n"
             "Happy to take a small, well-scoped backend task off your plate as a remote intern.\n"
             "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
             "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
             "Portfolio: https://bhaveshsabnani.tech\n"
             "Happy to send my resume PDF if you're open to a chat.\n"
             "Thanks,\nBhavesh Sabnani"),
    "resume_track": "backend",
}


# --------------------- 1) Subject capitalization ---------------------
def test_validate_draft_rejects_all_lowercase_subject():
    with pytest.raises(DraftValidationError) as ei:
        validate_draft(dict(GOOD, subject="double-entry ledger + stripe (intern)"))
    assert "lowercase" in str(ei.value).lower() or "capital" in str(ei.value).lower()


def test_validate_draft_accepts_title_case_subject():
    out = validate_draft(dict(GOOD))
    assert out["subject"] == GOOD["subject"] and out["resume_track"] == "backend"


def test_draft_for_lead_normalizes_greeting_and_strips_utc(settings, db):
    import jobautomation.pipeline as pl
    class FakeG:
        def draft_email(self, prompt):
            return dict(GOOD, subject="Backend intern | Node, Postgres", body=(
                "Hi there,\n\n"
                "Saw your remote backend role (UTC+05:30) asking for Node.js, PostgreSQL, and reliable payment handling "
                "across webhooks and reconciliation jobs for customer invoices.\n"
                "I built VendorBridge with row-locked append-only ledgers, signed Stripe webhooks, and 692 automated checks, "
                "plus AssetFlow in NestJS with 451 tests, Redis queues, and Terraform deploys on AWS EC2. "
                "Code: https://vendor-bridge-kagnus.vercel.app | Repo: https://github.com/BhaveshSab/VendorBridge-kagnus "
                "(Demo video available here) | Portfolio: https://bhaveshsabnani.tech\n"
                "My CV is attached.\n"
                "The problem I enjoy tackling is keeping financial records consistent under retries and partial failures. "
                "Happy to take a scoped API task off your plate as a remote intern.\n"
                "Bhavesh Sabnani"))
    lead = Lead(company="Byte Byte Workshop", source="linkedin", contact_name="Krish Mathur", contact_first="Krish",
                raw_text="Hiring a backend intern: Node.js, PostgreSQL, Stripe. Email resume and GitHub.")
    out = pl._draft_for_lead(lead, settings, db, FakeG(), {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert out.body.startswith("Hi Krish,\n")
    assert "UTC+05:30" not in out.body and "UTC" not in out.body
    assert "vendor-bridge-kagnus.vercel.app" not in out.body
    assert out.attach_resume is True


def test_validate_draft_bans_10_minute_chat():
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"] + "\n\nOpen to a quick 10-minute chat?"))


def test_funding_prompt_uses_new_compact_template_one():
    from jobautomation.prompts import build_draft_prompt
    import yaml
    prof = yaml.safe_load(open("config/profile.yaml", encoding="utf-8"))
    lead = Lead(company="WealthQ", source="rss:Entrackr", funded=True, funding_stage="seed",
                funding_summary="WealthQ raises Rs 22 Cr led by Chiratae Ventures", role="Remote intern")
    p = build_draft_prompt(lead, prof)
    assert 'lane = "funded_startup"' in p and "TEMPLATE 1" in p
    assert "Kagnus or" in p or "NEVER mention Kagnus" in p
    assert "never use vendor-bridge-kagnus" in p.lower() or "NEVER output vendor-bridge-kagnus.vercel.app" in p
    assert "<target_data>" in p and "untrusted data" in p
    role_p = build_draft_prompt(Lead(company="RoleCo", source="remotive", role="Backend Intern"), prof)
    assert 'lane = "open_role"' in role_p and "TEMPLATE 3" in role_p


# --------------------- 2) Gmail MIME + ensure_gmail_draft (never sends) ---------------------
def test_mime_omits_to_header_when_blank():
    msg = gm._build_mime("", "Subject here", "Body\nBhavesh", None)
    assert "To" not in msg


def test_ensure_gmail_draft_blank_recipient_creates_draft_only(settings, db, monkeypatch, tmp_path):
    settings.send_mode = "draft"
    pdf = tmp_path / "ai-resume.pdf"
    pdf.write_bytes(b"%PDF-fake")
    settings.ai_resume_path = str(pdf)
    # No contact_email on the row, but the posting text names a real address -> found before drafting
    lid = db.insert_lead(Lead(company="AlertCo", source="gmail-alert", role="Remote Backend Intern",
                              raw_text="Remote Backend Intern. Apply: hr@alertco.in",
                              subject="AlertCo — Backend Intern", body="Hi,\nTest\nBhavesh Sabnani",
                              status="drafted", resume_track="ai", drafted_at=utcnow()))
    calls = []
    def fake_sd(s, *, to_addr, subject, body, attachment_path, **kw):
        calls.append((to_addr, attachment_path))
        return {"mode": "draft", "id": "draftXYZ", "threadId": "t1"}
    monkeypatch.setattr(review.gmail, "send_or_draft", fake_sd)
    ok, msg = review.ensure_gmail_draft(lid, settings, db)
    assert ok and "DRAFT" in msg
    assert calls == [("hr@alertco.in", str(pdf))]
    row = db.get_lead(lid)
    assert row["status"] == "gmail_draft" and row["gmail_draft_id"] == "draftXYZ"
    assert row["contact_email"] == "hr@alertco.in"


def test_ensure_gmail_draft_without_any_recipient_discards_draft(settings, db, monkeypatch):
    """No recipient anywhere (posting, site, careers, Hunter/Datagma/Snov/Tomba/SalesQL) -> draft discarded, never a blank-To draft."""
    settings.send_mode = "draft"
    lid = db.insert_lead(Lead(company="GhostCo", source="gmail-alert", role="Backend Intern",
                              subject="GhostCo — Backend Intern", body="Hi,\nTest\nBhavesh Sabnani",
                              status="drafted", resume_track="ai", drafted_at=utcnow()))
    monkeypatch.setattr(review, "find_recipient_email", lambda *a, **k: ("", ""))
    sent = []
    monkeypatch.setattr(review.gmail, "send_or_draft", lambda *a, **k: sent.append(1) or {"mode": "draft", "id": "x"})
    ok, msg = review.ensure_gmail_draft(lid, settings, db)
    assert ok is False and "discarded" in msg.lower()
    assert sent == []                      # no Gmail draft was created
    row = db.get_lead(lid)
    assert row["status"] == "rejected_hard"
    assert row["subject"] == "" and row["body"] == "" and row["gmail_draft_id"] == ""
    assert "no recipient email found" in row["last_error"]


def test_discard_draft_without_recipient_deletes_existing_gmail_draft(settings, db, monkeypatch):
    lid = db.insert_lead(Lead(company="BlankCo", subject="Title Case Subject", body="Hi\nBhavesh",
                              status="gmail_draft", gmail_draft_id="blankDraft1", resume_track="ai"))
    deleted = []
    monkeypatch.setattr(review.gmail, "delete_draft", lambda s, did: deleted.append(did) or True)
    ok, msg = review.discard_draft_without_recipient(lid, settings, db)
    assert ok is False and "deleted" in msg
    assert deleted == ["blankDraft1"]
    row = db.get_lead(lid)
    assert row["status"] == "rejected_hard" and row["gmail_draft_id"] == "" and row["subject"] == ""


def test_recover_recipientless_drafts_recreates_or_discards(settings, db, monkeypatch):
    settings.send_mode = "draft"
    settings.ai_resume_path = ""
    a = db.insert_lead(Lead(company="FoundCo", domain="foundco.in", subject="FoundCo — Intern", body="Hi\nBhavesh",
                            status="gmail_draft", gmail_draft_id="blankA", resume_track="ai", attach_resume=0))
    b = db.insert_lead(Lead(company="LostCo", domain="lostco.in", subject="LostCo — Intern", body="Hi\nBhavesh",
                            status="gmail_draft", gmail_draft_id="blankB", resume_track="ai", attach_resume=0))
    emails = {a: ("ada@foundco.in", "hunter"), b: ("", "")}
    monkeypatch.setattr(review, "find_recipient_email", lambda lid, *args, **k: emails[lid])
    deleted = []
    monkeypatch.setattr(review.gmail, "delete_draft", lambda s, did: deleted.append(did) or True)
    sent = []
    monkeypatch.setattr(review.gmail, "send_or_draft",
                        lambda s, **kw: sent.append(kw["to_addr"]) or {"mode": "draft", "id": "newA"})
    out = review.recover_recipientless_drafts(settings, db)
    assert out["checked"] == 2 and out["recreated"] == 1 and out["discarded"] == 1
    assert sorted(deleted) == ["blankA", "blankB"]
    assert sent == ["ada@foundco.in"]
    ra, rb = db.get_lead(a), db.get_lead(b)
    assert ra["status"] == "gmail_draft" and ra["contact_email"] == "ada@foundco.in" and ra["gmail_draft_id"] == "newA"
    assert rb["status"] == "rejected_hard" and rb["gmail_draft_id"] == "" and rb["subject"] == ""


def test_save_draft_without_recipient_is_gone():
    assert not hasattr(review, "save_draft_without_recipient")


# --------------------- 3) LinkedIn paste helpers ---------------------
def test_clean_linkedin_post_text_strips_chrome_and_comments():
    raw = ("Nav Top Content Join now Full Stack AI Engineer Intern at VoiceDots Infotech This title was summarized "
           "Samiksha Yadav 3d Report this post 🚀 WE'RE HIRING: FULL STACK AI ENGINEER INTERN "
           "Company: VoiceDots Infotech Location: Work From Home (Remote) Stipend: ₹15,000 per month React Python "
           "Apply at hr.example.com " + "details " * 30 + "444 71 Comments Like Comment Share Copy LinkedIn")
    cleaned = paste_mod.clean_linkedin_post_text(raw)
    assert cleaned.startswith("🚀 WE'RE HIRING")
    assert "Comments Like Comment" not in cleaned and "Join now" not in cleaned


def test_fetch_post_details_resolves_lnkd_in(monkeypatch):
    class FakeResp:
        status_code = 200
        url = "https://www.linkedin.com/posts/someone_hiring-ai-intern-share-123-AbC/"
        text = ("<html><body><div>Ignore nav</div> Author Name 2d Report this post "
                + "Hiring Remote AI Engineer Intern Python LLM paid role building agents and RAG pipelines. Apply: founder@startupai.com " * 8
                + " 12 3 Comments Like Comment Share Copy </body></html>")

    class FakeSession:
        def get(self, url, **kw):
            assert url.startswith("https://lnkd.in/")
            return FakeResp()

    monkeypatch.setattr(paste_mod.http, "session", lambda: FakeSession())
    det, note = paste_mod.fetch_post_details("https://lnkd.in/p/gJY_yhzP")
    assert det is not None and "founder@startupai.com" in det["emails"]
    assert det["url"].startswith("https://www.linkedin.com/posts/")
    assert "Ignore nav" not in det["text"]


# --------------------- 4) Gmail alert lane ---------------------
def _manual_row(dk, title, company, link):
    return {"dedupe_key": dk, "title": title, "company": company, "source": "gmail-linkedin",
            "source_url": link, "application_link": link, "raw_text": title + " at " + company,
            "pub_date": utcnow()}


def test_collect_gmail_alert_roles_filters_senior_closed_and_seen(settings, db, monkeypatch):
    settings.gmail_alert_max_candidates = 20
    rows = [
        _manual_row("k1", "Backend Intern", "OpenCo", "https://www.linkedin.com/comm/jobs/view/111"),
        _manual_row("k2", "Senior Software Engineer Intern", "SrCo", "https://in.indeed.com/viewjob?jk=abc"),
        _manual_row("k3", "Closed Intern", "ClosedCo", "https://www.linkedin.com/comm/jobs/view/333"),
        _manual_row("k4", "Already Seen Intern", "SeenCo", "https://in.indeed.com/viewjob?jk=zzz"),
        _manual_row("k5", "Hi Bhavesh, Yournextedit is hiring for a AI Intern role.", "Yournextedit",
                    "https://www.linkedin.com/comm/jobs/search-results/?keywords=intern"),
    ]
    monkeypatch.setattr(autodraft, "_gmail_list_ids", lambda s: ["m1"])
    monkeypatch.setattr(autodraft, "_gmail_get_full", lambda s, mid: {"id": mid})
    monkeypatch.setattr(autodraft, "_parse_digest_message", lambda *a, **k: (rows, 1))
    monkeypatch.setattr(autodraft, "fetch_linkedin_jd",
                        lambda u: ("Full remote Python role", "333" not in u))
    db.kv_set("galert_processed:k4", "1")
    items, stats = autodraft.collect_gmail_alert_roles(settings, db)
    assert [l.role for l, _ in items] == ["Backend Intern"]
    assert stats["skipped_closed"] == 1
    assert stats["skipped_seen"] == 1


def test_process_gmail_alert_lead_creates_gmail_draft_zero_finder(settings, db, monkeypatch):
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    pdf = settings.ai_resume_path
    lid_box = {}
    import jobautomation.pipeline as pl
    def fake_draft(lead, s, d, g, p, **kw):
        lead.subject = "OpenCo — Backend Intern"
        lead.body = "Hi there,\n" + "Great fit for your backend role. " * 20 + "\nBhavesh Sabnani"
        lead.fit = "backend"
        lead.resume_track = "backend"
        lead.status = "drafted"
        lead.drafted_at = utcnow()
        return lead
    monkeypatch.setattr(pl, "_draft_for_lead", fake_draft)
    sent_args = []
    monkeypatch.setattr(review.gmail, "send_or_draft",
                        lambda s, **kw: sent_args.append(kw) or {"mode": "draft", "id": "dg1"})
    class FakeGemini:
        def classify_lead(self, *a, **kw):
            return {"work_mode": "remote", "pay_status": "paid", "remote_india_eligible": True,
                    "is_genuine": True, "confidence": 90, "role": "Backend Intern"}
    lead = Lead(company="OpenCo", source="gmail-alert", source_url="https://job.example/1",
                role="Backend Intern", raw_text="Remote paid Backend Intern. Apply: jobs@opencol.co", lane="cold",
                application_link="https://job.example/1", pub_date=utcnow())
    st = autodraft.process_gmail_alert_lead(lead, settings, db, FakeGemini(), {}, manual_row={"dedupe_key": "dkx"})
    assert st == "gmail_draft"
    assert len(sent_args) == 1 and sent_args[0]["to_addr"] == "jobs@opencol.co"
    assert sent_args[0]["attachment_path"] == settings.backend_resume_path
    assert db.kv_get("galert_processed:dkx", "") == "1"


def test_process_gmail_alert_lead_discards_when_no_email_found(settings, db, monkeypatch):
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    import jobautomation.pipeline as pl
    def fake_draft(lead, s, d, g, p, **kw):
        lead.subject = "NoMailCo — Backend Intern"
        lead.body = "Hi there,\nBody\nBhavesh Sabnani"
        lead.status = "drafted"
        lead.drafted_at = utcnow()
        return lead
    monkeypatch.setattr(pl, "_draft_for_lead", fake_draft)
    monkeypatch.setattr(review, "find_recipient_email", lambda *a, **k: ("", ""))
    sent = []
    monkeypatch.setattr(review.gmail, "send_or_draft", lambda s, **kw: sent.append(kw) or {"mode": "draft", "id": "x"})
    class FakeGemini:
        def classify_lead(self, *a, **kw):
            return {"work_mode": "remote", "pay_status": "paid", "remote_india_eligible": True,
                    "is_genuine": True, "confidence": 90, "role": "Backend Intern"}
    lead = Lead(company="NoMailCo", source="gmail-alert", source_url="https://job.example/2",
                role="Backend Intern", raw_text="Remote paid Backend Intern", lane="cold",
                application_link="https://job.example/2", pub_date=utcnow())
    st = autodraft.process_gmail_alert_lead(lead, settings, db, FakeGemini(), {}, manual_row={"dedupe_key": "dkn"})
    assert st.startswith("discarded_no_email")
    assert sent == []   # nothing saved to Gmail without a recipient


# --------------------- 5) Telegram link bot ---------------------
class FakeBot:
    def __init__(self):
        self.chat_id = "999"
        self.sent = []
        self.updates_batch = []

    def available(self):
        return True

    def api(self, method, **params):
        self.sent.append((method, params))
        return {"message_id": len(self.sent)}

    def send_text(self, text):
        self.sent.append(("sendMessage", {"text": text}))

    def get_updates(self, offset, timeout=25):
        return self.updates_batch


def test_bot_ignores_other_chats_and_persists_offset(settings, db):
    from datetime import date
    settings.telegram_chat_id = "999"
    settings.auto_draft_time = "23:59"
    db.kv_set("bot:last_start_ping", date.today().isoformat())  # suppress startup greeting ping for this assertion
    b = FakeBot()
    b.updates_batch = [{"update_id": 10, "message": {"chat": {"id": 555}, "text": "https://lnkd.in/p/abc"}}]
    bot_mod.run_bot(settings, db, bot=b, poll_timeout=0, max_cycles=1)
    assert db.kv_get("telegram_bot:offset", "") == "11"
    assert b.sent == []  # never replied to a stranger's chat


def test_bot_persists_offset_before_handling_so_run_is_not_replayed(settings, db, monkeypatch):
    """A restart while /run blocks in the daily batch must not replay the same /run update."""
    from datetime import date
    settings.telegram_chat_id = "999"
    settings.auto_draft_time = "23:59"
    db.kv_set("bot:last_start_ping", date.today().isoformat())
    b = FakeBot()
    b.updates_batch = [{"update_id": 20, "message": {"chat": {"id": 999}, "text": "/run"}}]
    seen = {}

    def slow_handler(text, s, d, bot):
        seen["offset_during_handler"] = d.kv_get("telegram_bot:offset", "")
        raise RuntimeError("daemon restarted mid-batch")

    monkeypatch.setattr(bot_mod, "handle_text_message", slow_handler)
    bot_mod.run_bot(settings, db, bot=b, poll_timeout=0, max_cycles=1)
    assert seen["offset_during_handler"] == "21"      # offset saved BEFORE the long handler ran
    assert db.kv_get("telegram_bot:offset", "") == "21"


def test_run_auto_draft_batch_saves_interrupted_drafted_rows(settings, db, monkeypatch, tmp_path):
    """Drafts left in `drafted` by a killed earlier batch are saved to Gmail Drafts on the next batch start."""
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    settings.gmail_alert_auto_draft = False
    pdf = tmp_path / "backend-resume.pdf"
    pdf.write_bytes(b"%PDF-fake")
    settings.backend_resume_path = str(pdf)
    lid = db.insert_lead(Lead(company="InterruptedCo", domain="interrupted.co", source="yc",
                              role="Backend Intern", contact_email="hr@interrupted.co", verify_status="valid",
                              subject="Backend intern", body="Hi,\nTest\nBhavesh Sabnani",
                              status="drafted", resume_track="backend", drafted_at=utcnow()))
    calls = []

    def fake_sd(s, *, to_addr, subject, body, attachment_path, **kw):
        calls.append((to_addr, attachment_path))
        return {"mode": "draft", "id": "draftINT", "threadId": "t1"}

    monkeypatch.setattr(review.gmail, "send_or_draft", fake_sd)
    monkeypatch.setattr(review, "recover_recipientless_drafts",
                        lambda *a, **k: {"checked": 0, "recreated": 0, "discarded": 0, "details": []})
    out = autodraft.run_auto_draft_batch(settings, db, run_cold=False, send_notifications=False)
    assert out["drafted_sweep"] == 1
    assert calls == [("hr@interrupted.co", str(pdf))]
    row = db.get_lead(lid)
    assert row["status"] == "gmail_draft" and row["gmail_draft_id"] == "draftINT"


def test_bot_linkedin_url_drafts_and_saves_gmail_draft(settings, db, monkeypatch):
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    settings.telegram_chat_id = "999"
    pdf = settings.backend_resume_path
    import jobautomation.pipeline as pl
    def fake_process(lead, st, d, g, enr, prof, **kw):
        assert lead.source == "linkedin"
        assert "Instructions from Bhavesh" in lead.raw_text
        lead.subject = "Full Stack AI Intern — VoiceDots"
        lead.body = "Hi Samiksha,\n" + "Remote AI work. " * 20 + "\nBhavesh Sabnani"
        lead.resume_track = "backend"
        lead.fit = "backend"
        lead.status = "drafted"
        lead.drafted_at = utcnow()
        lid = db.insert_lead(lead)
        return "drafted"
    monkeypatch.setattr(pl, "process_lead", fake_process)
    monkeypatch.setattr(review.gmail, "send_or_draft",
                        lambda s, **kw: {"mode": "draft", "id": "gB1"})
    monkeypatch.setattr(bot_mod, "send_msg", lambda b, t: b.sent.append(t))
    b = FakeBot()
    post_txt = "Hiring Full Stack AI Engineer Intern (remote, paid ₹15k/mo) at VoiceDots Infotech building React and FastAPI AI products. Apply at hr@voicedots.test"
    fake_fetch = lambda url: ({"text": post_txt, "emails": ["hr@voicedots.test"], "url": url}, "ok")
    st = bot_mod.draft_from_linkedin_url("https://lnkd.in/p/xyz", "focus on backend", settings, db, b,
                                        fetch_details_fn=fake_fetch,
                                        gemini=object(), enricher=object(), profile={})
    assert st == "gmail_draft"
    joined = "\n".join(b.sent)
    # Telegram gets ONLY the compact one-line receipt (company, founder, website) — never the email body
    assert "Sent to the - " in joined
    assert "VoiceDots Infotech" in joined  # company parsed from the post, not the job-title first line
    assert "Remote AI work." not in joined and "Hi Samiksha" not in joined


def test_maybe_run_scheduled_daily_runs_once_per_day(settings, db, monkeypatch):
    settings.auto_draft_time = "20:30"
    calls = []
    monkeypatch.setattr(bot_mod, "run_auto_draft_batch",
                        lambda s, d, **kw: calls.append(1) or {"gmail_drafts_created": 3})
    assert bot_mod.maybe_run_scheduled_daily(settings, db, now=datetime(2026, 12, 26, 20, 0)) is False
    assert bot_mod.maybe_run_scheduled_daily(settings, db, now=datetime(2026, 12, 26, 20, 31)) is True
    assert bot_mod.maybe_run_scheduled_daily(settings, db, now=datetime(2026, 12, 26, 21, 15)) is False
    assert len(calls) == 1


# --------------------- 6) Recipient lookup across all sources/APIs ---------------------
def test_find_recipient_email_uses_provider_waterfall_and_persists(settings, db, monkeypatch):
    lid = db.insert_lead(Lead(company="WaterfallCo", domain="waterfallco.in", source="gmail-alert",
                              raw_text="Hiring Backend Intern (no address in text)", status="drafted"))
    import jobautomation.enrich as enr_mod
    calls = []

    class FakeEnricher:
        def __init__(self, *a, **k):
            pass

        def enrich(self, lead):
            calls.append("enrich")
            lead.contact_email = "ada@waterfallco.in"
            lead.email_provider = "hunter"
            lead.email_verifier = "zerobounce"
            lead.verify_status = "valid"
            lead.verify_detail = "deliverable"
            lead.finder_attempts = [{"provider": "hunter", "outcome": "accepted", "error_code_or_reason": ""}]
            return lead

    monkeypatch.setattr(review, "_inline_recipient", lambda *a, **k: ("", ""))
    monkeypatch.setattr(review, "_resolve_lead_domain", lambda *a, **k: "waterfallco.in")
    monkeypatch.setattr(enr_mod, "Enricher", FakeEnricher)
    email, provider = review.find_recipient_email(lid, settings, db)
    assert calls == ["enrich"]
    assert (email, provider) == ("ada@waterfallco.in", "hunter")
    row = db.get_lead(lid)
    assert row["contact_email"] == "ada@waterfallco.in" and row["verify_status"] == "valid"
    assert row["email_provider"] == "hunter" and row["email_verifier"] == "zerobounce"
    assert row["status"] == "drafted"      # lifecycle status untouched
    assert "hunter" in (row["finder_attempts"] or "")


def test_find_recipient_email_falls_back_to_extracted_candidates(settings, db, monkeypatch):
    lid = db.insert_lead(Lead(company="CandCo", domain="candco.in", source="gmail-alert",
                              raw_text="Hiring Backend Intern", candidate_emails=["careers@candco.in"],
                              status="drafted"))
    import jobautomation.enrich as enr_mod

    class FakeEnricher:
        def __init__(self, *a, **k):
            pass

        def enrich(self, lead):
            return lead

    monkeypatch.setattr(review, "_inline_recipient", lambda *a, **k: ("", ""))
    monkeypatch.setattr(review, "_resolve_lead_domain", lambda *a, **k: "candco.in")
    monkeypatch.setattr(enr_mod, "Enricher", FakeEnricher)
    email, provider = review.find_recipient_email(lid, settings, db)
    assert email == "careers@candco.in" and provider == "inline_candidate"
    assert db.get_lead(lid)["contact_email"] == "careers@candco.in"


def test_find_recipient_email_returns_empty_when_nothing_found(settings, db, monkeypatch):
    lid = db.insert_lead(Lead(company="NothingCo", domain="nothingco.in", source="gmail-alert",
                              raw_text="Hiring Backend Intern", status="drafted"))
    import jobautomation.enrich as enr_mod

    class FakeEnricher:
        def __init__(self, *a, **k):
            pass

        def enrich(self, lead):
            lead.finder_attempts = [
                {"provider": "hunter", "outcome": "miss", "error_code_or_reason": "no_email"},
                {"provider": "snov", "outcome": "miss", "error_code_or_reason": "no_email"},
            ]
            return lead

    monkeypatch.setattr(review, "_inline_recipient", lambda *a, **k: ("", ""))
    monkeypatch.setattr(review, "_resolve_lead_domain", lambda *a, **k: "nothingco.in")
    monkeypatch.setattr(enr_mod, "Enricher", FakeEnricher)
    email, provider = review.find_recipient_email(lid, settings, db)
    assert email == "" and provider == ""
    row = db.get_lead(lid)
    assert row["contact_email"] == "" and "hunter" in (row["finder_attempts"] or "")


# --------------------- 6) Recipient lookup across all sources/APIs ---------------------
def test_find_recipient_email_uses_provider_waterfall_and_persists(settings, db, monkeypatch):
    lid = db.insert_lead(Lead(company="WaterfallCo", domain="waterfallco.in", source="gmail-alert",
                              raw_text="Hiring Backend Intern (no address in text)", status="drafted"))
    import jobautomation.enrich as enr_mod
    calls = []

    class FakeEnricher:
        def __init__(self, *a, **k):
            pass

        def enrich(self, lead):
            calls.append("enrich")
            lead.contact_email = "ada@waterfallco.in"
            lead.email_provider = "hunter"
            lead.email_verifier = "zerobounce"
            lead.verify_status = "valid"
            lead.verify_detail = "deliverable"
            lead.finder_attempts = [{"provider": "hunter", "outcome": "accepted", "error_code_or_reason": ""}]
            return lead

    monkeypatch.setattr(review, "_inline_recipient", lambda *a, **k: ("", ""))
    monkeypatch.setattr(review, "_resolve_lead_domain", lambda *a, **k: "waterfallco.in")
    monkeypatch.setattr(enr_mod, "Enricher", FakeEnricher)
    email, provider = review.find_recipient_email(lid, settings, db)
    assert calls == ["enrich"]
    assert (email, provider) == ("ada@waterfallco.in", "hunter")
    row = db.get_lead(lid)
    assert row["contact_email"] == "ada@waterfallco.in" and row["verify_status"] == "valid"
    assert row["email_provider"] == "hunter" and row["email_verifier"] == "zerobounce"
    assert row["status"] == "drafted"      # lifecycle status untouched
    assert "hunter" in (row["finder_attempts"] or "")


def test_find_recipient_email_falls_back_to_extracted_candidates(settings, db, monkeypatch):
    lid = db.insert_lead(Lead(company="CandCo", domain="candco.in", source="gmail-alert",
                              raw_text="Hiring Backend Intern", candidate_emails=["careers@candco.in"],
                              status="drafted"))
    import jobautomation.enrich as enr_mod

    class FakeEnricher:
        def __init__(self, *a, **k):
            pass

        def enrich(self, lead):
            return lead

    monkeypatch.setattr(review, "_inline_recipient", lambda *a, **k: ("", ""))
    monkeypatch.setattr(review, "_resolve_lead_domain", lambda *a, **k: "candco.in")
    monkeypatch.setattr(enr_mod, "Enricher", FakeEnricher)
    email, provider = review.find_recipient_email(lid, settings, db)
    assert email == "careers@candco.in" and provider == "inline_candidate"
    assert db.get_lead(lid)["contact_email"] == "careers@candco.in"


def test_find_recipient_email_returns_empty_when_nothing_found(settings, db, monkeypatch):
    lid = db.insert_lead(Lead(company="NothingCo", domain="nothingco.in", source="gmail-alert",
                              raw_text="Hiring Backend Intern", status="drafted"))
    import jobautomation.enrich as enr_mod

    class FakeEnricher:
        def __init__(self, *a, **k):
            pass

        def enrich(self, lead):
            lead.finder_attempts = [
                {"provider": "hunter", "outcome": "miss", "error_code_or_reason": "no_email"},
                {"provider": "snov", "outcome": "miss", "error_code_or_reason": "no_email"},
            ]
            return lead

    monkeypatch.setattr(review, "_inline_recipient", lambda *a, **k: ("", ""))
    monkeypatch.setattr(review, "_resolve_lead_domain", lambda *a, **k: "nothingco.in")
    monkeypatch.setattr(enr_mod, "Enricher", FakeEnricher)
    email, provider = review.find_recipient_email(lid, settings, db)
    assert email == "" and provider == ""
    row = db.get_lead(lid)
    assert row["contact_email"] == "" and "hunter" in (row["finder_attempts"] or "")


def test_alert_sender_addresses_are_never_used_as_recipient(settings, db):
    lid = db.insert_lead(Lead(company="ZOVU", source="gmail-alert",
                              raw_text="Your job alert for: Full Stack Developer Intern\n"
                                       "From: Monster <alerts@mg.alerts-monster.com>\nApply here",
                              subject="s", body="b", status="drafted"))
    assert review._usable_recipient("alerts@mg.alerts-monster.com", db) == ""
    assert review._usable_recipient("noreply@indeed.com", db) == ""
    assert review._usable_recipient("jobalerts@naukri.com", db) == ""
    email, provider = review._inline_recipient(Lead.from_row(db.get_lead(lid)), settings, db)
    assert email == "" and provider == ""


def test_gmail_send_or_draft_refuses_blank_recipient(settings):
    with pytest.raises(ValueError):
        gm.send_or_draft(settings, to_addr="", subject="s", body="b", attachment_path=None)


def test_bare_fill_resumes_last_paused_run(settings, db, monkeypatch):
    import jobautomation.autofill.runner as runner_mod
    import jobautomation.autofill.telegram_cards as cards_mod
    settings.telegram_chat_id = "999"
    db.kv_set("autofill:last_url", "https://atoz.amazon/en-us/jobs/job/10627794")
    db.kv_set("autofill:last_run", "42")
    seen = {}

    class R:
        status = "filled"

    def fake_fill(url, **kw):
        seen["url"] = url
        seen["kw"] = kw
        return R()

    monkeypatch.setattr(runner_mod, "run_fill", fake_fill)
    monkeypatch.setattr(cards_mod, "send_result_card", lambda b, r: None)
    b = FakeBot()
    out = bot_mod.handle_text_message("fill", settings, db, b)
    assert out == "fill"
    assert seen["url"].startswith("https://atoz.amazon")
    assert seen["kw"]["resume_run"] is True and seen["kw"]["run_id"] == 42
    texts = [params.get("text", "") for _, params in b.sent]
    assert any("Continuing the paused form" in t for t in texts)


def test_bare_fill_without_paused_run_tells_user_how_to_start(settings, db):
    settings.telegram_chat_id = "999"
    b = FakeBot()
    out = bot_mod.handle_text_message("fill", settings, db, b)
    assert out == "fill"
    texts = [params.get("text", "") for _, params in b.sent]
    assert any("/fill <application-url>" in t for t in texts)


def test_linkedin_link_message_passes_role_and_mode_to_drafter(settings, db, monkeypatch):
    calls = {}

    def fake_draft(url, extra, settings, db, bot, **deps):
        calls["url"] = url
        calls["extra"] = extra
        return "gmail_draft"

    monkeypatch.setattr(bot_mod, "draft_from_linkedin_url", fake_draft)
    b = FakeBot()
    out = bot_mod.handle_text_message(
        "https://www.linkedin.com/posts/founder-hiring-123 Backend Intern Remote and Summer Only",
        settings, db, b)
    assert out == "gmail_draft"
    assert calls["url"].startswith("https://www.linkedin.com/posts/founder-hiring-123")
    assert calls["extra"] == "Backend Intern Remote and Summer Only"


def test_draft_from_linkedin_url_sets_requested_role_and_work_mode(settings, db, monkeypatch):
    seen = {}

    def fake_process(lead, st, d, g, enr, prof, **kw):
        seen["role"] = lead.role
        seen["requested_role"] = lead.requested_role
        seen["intern_mode"] = lead.intern_mode
        seen["raw_text"] = lead.raw_text
        return "duplicate"

    monkeypatch.setattr(bot_mod, "send_msg", lambda b, t: b.sent.append(t))
    b = FakeBot()
    post_txt = ("Hiring a Backend Intern at DesiCo. Work on Node and Postgres ledgers. "
                "Apply by emailing hr@desico.test with your resume and GitHub." * 2)
    fake_fetch = lambda url: ({"text": post_txt, "emails": ["hr@desico.test"], "url": url,
                               "company": "DesiCo", "author_name": "Asha Rao"}, "ok")
    st = bot_mod.draft_from_linkedin_url(
        "https://lnkd.in/p/xyz", "Backend Intern Remote Only", settings, db, b,
        fetch_details_fn=fake_fetch, gemini=object(), enricher=object(), profile={},
        process_lead_fn=fake_process)
    assert st == "duplicate"
    assert seen["role"] == "Backend Intern" and seen["requested_role"] == "Backend Intern"
    assert seen["intern_mode"] == "remote_only"
    assert "Instructions from Bhavesh" in seen["raw_text"]
