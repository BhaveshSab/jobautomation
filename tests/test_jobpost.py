"""Pasted job-post application instructions + LinkedIn posts without an inline email.

Regression: a pasted MAGDOX job post ("Email us - Send your CV or LinkedIn profile to careers@magdox.io,
with a few lines on why this role suits you") was saved with company = the job title, no CV attached and a
generic cold pitch ("Happy to take something scoped ... off your plate"). A LinkedIn post with no email
produced a blank-To draft without trying the post author or anyone at the company.
"""
import pytest

from jobautomation.jobpost import (
    application_instructions, company_from_domain, extract_company, extract_role_title, looks_like_role_title,
)
from jobautomation.models import Lead

MAGDOX_POST = """Software Engineer Intern (Full Stack)
Build features, fix bugs and write tests across our Go backend, React web app and Python analysis engines. A full-time remote internship in India.
Engineering
Employment
Internship, 3 months, full-time
Location
Remote, based in India
Experience
Freshers welcome
Equipment
Your own laptop (BYOD)
After the internship
Full-time role for interns who do well
Posted
7 December 2026
About the role
About MAGDOX
MAGDOX Private Limited is an early-stage cybersecurity startup based in India. We build FDIE (Firmware Delta Intelligence Engine), a platform that checks the firmware inside connected devices such as cameras, routers and IoT products for security problems, so device makers can find and fix issues before a test lab, tender or customer does.
The role
We're looking for a Full-Stack Software Engineer Intern to help build and improve FDIE, working on new features, bug fixes, tests and automation across our backend, web app and analysis engines. This is a full-time, remote internship based in India. Interns who do well will be offered a full-time role.
What you'll do
Build features and fix bugs in our Go and PostgreSQL backend
Improve our web app built with TypeScript, React and Next.js
Make our Python analysis engines more robust
Write tests and take part in code reviews
Learn how firmware security works in your first month
What we're looking for
A degree in Computer Science, IT, Electronics and Communication, or a related field
Programming skills in Python and Go
SQL with PostgreSQL, including joins
Web basics: HTML, CSS, TypeScript or JavaScript, and React
Git, the Linux command line, and writing tests
Clear written English
Good to have
Next.js, Docker, CI or JSON APIs
Projects on GitHub or open-source contributions
How you'll learn
A structured two-week onboarding
A supervisor who supports you daily
A review of every change you make
Work setup
This is a Bring Your Own Device role
Your own laptop with updates, full-disk encryption, screen lock and antivirus turned on
A smartphone for two-step sign-in, and a reliable internet connection
All work happens inside our secure environment, and you'll sign a confidentiality agreement before starting
Why join us
Work on a real security product from day one
A small team where your work is visible
A path to a full-time role
1
Email us

Send your CV or LinkedIn profile to careers@magdox.io, with a few lines on why this role suits you.

2
We reply

A person on our team reads every application and replies by email.

3
A short task

Shortlisted candidates get a short practical task, about two hours: a small program in Go or Python with a SQL query and tests, and a few lines explaining your choices.

4
A conversation

We talk about you and the role, and answer your questions about the team and the product.

5
An offer in writing

If it fits both sides, we put the role and its terms in writing.
"""

# Valid application body: intro line, 2 project-named repos + portfolio, CV attached, Thanks / Bhavesh Sabnani.
GOOD_APPLICATION_BODY = (
    "Hi team,\n\n"
    "I'm applying for the Software Engineer Intern (Full Stack) role at MAGDOX. I'm a 3rd-year EE student at PEC "
    "Chandigarh looking for a remote backend internship. My degree is in Electrical Engineering, not CS or IT, and "
    "I'd rather say that up front.\n\n"
    "In AssetFlow I built a NestJS and PostgreSQL asset ERP deployed with Terraform on AWS EC2, backed by 451 "
    "automated checks and a 14 s row-verified S3 restore.\n\n"
    "In VendorBridge I built an Express 5 and PostgreSQL accounts-payable ERP on a 25-model schema with 66 REST "
    "endpoints, a row-locked append-only ledger and signed Stripe webhooks.\n\n"
    "My CV is attached.\n\n"
    "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
    "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
    "Portfolio: https://bhaveshsabnani.tech\n\n"
    "Thanks,\nBhavesh Sabnani"
)

def test_jobpost_parses_magdox_application_instructions():
    info = application_instructions(MAGDOX_POST)
    assert info["apply_email"] == "careers@magdox.io"
    assert info["asks_resume"] is True
    assert info["asks_linkedin_profile"] is True
    assert info["is_email_apply"] is True
    assert "why this role suits you" in info["screening_ask"]
    assert extract_company(MAGDOX_POST, "magdox.io") == "MAGDOX"
    assert extract_role_title(MAGDOX_POST) == "Software Engineer Intern (Full Stack)"
    assert looks_like_role_title("Software Engineer Intern (Full Stack)") is True
    assert looks_like_role_title("MAGDOX Private Limited") is False
    assert company_from_domain("magdox.io") == "Magdox"
    assert company_from_domain("lnkd.in") == ""


def test_paste_lead_uses_post_company_role_and_apply_email():
    from jobautomation.sources import collect_paste_text

    lead, _note = collect_paste_text(MAGDOX_POST)
    assert lead.source == "paste"
    assert lead.company == "MAGDOX"          # not "Software Engineer Intern (Full Stack)"
    assert lead.role == "Software Engineer Intern (Full Stack)"
    assert lead.contact_email == "careers@magdox.io"
    assert lead.candidate_emails[0] == "careers@magdox.io"
    assert lead.domain == "magdox.io"


def test_linkedin_post_company_parsed_from_headline_not_title():
    from jobautomation.sources import paste as paste_mod

    post = ("Hiring Full Stack AI Engineer Intern (remote, paid Rs 15k/mo) at VoiceDots Infotech building React and "
            "FastAPI AI products. Apply at hr@voicedots.test")
    lead = paste_mod.build_lead_from_payload(url="https://www.linkedin.com/posts/x_y-123", text=post)
    assert lead.company == "VoiceDots Infotech"
    assert lead.contact_email == "hr@voicedots.test"


def test_apply_classification_fixes_title_as_company_and_placeholder_role():
    from jobautomation import pipeline as pl

    lead = Lead(company="Software Engineer Intern (Full Stack)", domain="magdox.io", source="paste",
                role="Remote internship (post)", raw_text=MAGDOX_POST)
    pl._apply_classification(lead, {"company": "MAGDOX", "role": "Software Engineer Intern (Full Stack)",
                                    "work_mode": "remote", "pay_status": "unknown", "is_genuine": True,
                                    "confidence": 90, "remote_india_eligible": True})
    assert lead.company == "MAGDOX"
    assert lead.role == "Software Engineer Intern (Full Stack)"


def test_draft_prompt_carries_application_instructions_and_attach_rule():
    from jobautomation.profile import load_profile
    from jobautomation.prompts import build_draft_prompt
    from jobautomation.sources import collect_paste_text

    lead, _ = collect_paste_text(MAGDOX_POST)
    prompt = build_draft_prompt(lead, load_profile())
    assert "=== APPLICATION INSTRUCTIONS IN THE POST (MANDATORY) ===" in prompt
    assert "careers@magdox.io" in prompt
    assert "attach_resume MUST be true" in prompt
    assert "My CV is attached" in prompt
    assert "why this role suits you" in prompt
    assert "NOT an unsolicited cold pitch" in prompt
    # Hard rule line for this draft overrides the generic cold rule
    hard = [ln for ln in prompt.splitlines() if ln.startswith("- lane = ")]
    assert hard and "Set attach_resume=true" in hard[0]
    assert "Set attach_resume=false" not in hard[0]


class _FakeDraftGemini:
    def __init__(self, body):
        self.body = body
        self.prompts = []

    def draft_email(self, prompt):
        self.prompts.append(prompt)
        return {
            "fit": "backend",
            "subject": "Application: Software Engineer Intern (Full Stack)",
            "body": self.body,
            "matched_project": "VendorBridge + AssetFlow",
            "resume_track": "backend",
            "one_line_hook": "Go/Postgres + React/Python intern application",
            "attach_resume": False,  # model output is overridden by the post's explicit CV request
            "personalization_evidence": "Build features and fix bugs in our Go and PostgreSQL backend",
            "apply_deadline": "",
            "linkedin_comment": "", "linkedin_dm": "", "linkedin_connect_note": "",
            "reason": "direct application to a posted role",
        }


def test_draft_for_lead_attaches_resume_for_email_application_post(settings, db):
    from jobautomation import pipeline as pl
    from jobautomation.sources import collect_paste_text

    lead, _ = collect_paste_text(MAGDOX_POST)
    gem = _FakeDraftGemini(GOOD_APPLICATION_BODY)
    out = pl._draft_for_lead(lead, settings, db, gem, {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert out.attach_resume is True
    assert "My CV is attached" in out.body
    assert "APPLICATION INSTRUCTIONS IN THE POST" in gem.prompts[0]


def test_draft_for_lead_rewrites_resume_offer_to_canonical_cv_attached_line(settings, db):
    from jobautomation import pipeline as pl
    from jobautomation.sources import collect_paste_text

    lead, _ = collect_paste_text(MAGDOX_POST)
    bad_body = GOOD_APPLICATION_BODY.replace("My CV is attached.", "Happy to share my resume on reply.")
    out = pl._draft_for_lead(lead, settings, db, _FakeDraftGemini(bad_body),
                             {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert "My CV is attached." in out.body
    assert "share my resume on reply" not in out.body.lower()


def test_cold_outreach_lead_always_attaches_resume_with_new_template(settings, db):
    """Cold emails now always attach the tailored resume and use the new opening / closing template."""
    from jobautomation import pipeline as pl
    from jobautomation.draft_rules import COLD_INTERNSHIP_LINE, COLD_OPENING_PREFIX, has_valid_intro

    lead = Lead(company="Kiteflow", domain="kite.ai", source="rss:Inc42", funded=True, role="Cold startup",
                contact_email="founder@kite.ai", raw_text="Kiteflow raised a seed round to build billing infra.")
    gem = _FakeDraftGemini(GOOD_APPLICATION_BODY.replace("My CV is attached.", ""))
    out = pl._draft_for_lead(lead, settings, db, gem, {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert out.attach_resume is True
    assert "Portfolio: https://bhaveshsabnani.tech" in gem.prompts[0]  # portfolio link is required in every email
    assert COLD_INTERNSHIP_LINE in out.body and "I've attached my resume" in out.body
    assert out.body.startswith("Hi ")
    assert "I'm applying for the Software Engineer Intern (Full Stack) role" in out.body
    assert "I've been following your work" not in out.body
    assert has_valid_intro(out.body)
    hard = [ln for ln in gem.prompts[0].splitlines() if ln.startswith("- lane = ")]
    assert hard and "Set attach_resume=true" in hard[0]
    assert "Set attach_resume=false" not in gem.prompts[0]


def test_draft_for_lead_builds_clean_link_block_even_when_model_omits_links(settings, db):
    """Regression (Supero paste): missing links are rebuilt deterministically as a clean project-named block."""
    from jobautomation import pipeline as pl
    from jobautomation.sources import collect_paste_text

    lead, _ = collect_paste_text(MAGDOX_POST)
    body_without_links = GOOD_APPLICATION_BODY.replace(
        "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
        "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
        "Portfolio: https://bhaveshsabnani.tech\n\n", "")
    gem = _FakeDraftGemini(body_without_links)
    out = pl._draft_for_lead(lead, settings, db, gem, {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert "Portfolio: https://bhaveshsabnani.tech" in out.body
    assert out.attach_resume is True
    assert "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)" in out.body
    assert "GitHub: https://github.com/BhaveshSab" not in out.body
    assert "(Demo video available here)" not in out.body

def test_gmail_alert_hiring_mail_always_attaches_resume(settings, db):
    from jobautomation import pipeline as pl

    lead = Lead(company="AlertCo", domain="alertco.in", source="gmail-alert", role="Backend Intern",
                contact_email="hr@alertco.in",
                raw_text="Remote Backend Intern. Apply: hr@alertco.in with your resume.")
    gem = _FakeDraftGemini(GOOD_APPLICATION_BODY)
    out = pl._draft_for_lead(lead, settings, db, gem, {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert out.attach_resume is True
    assert "My CV is attached" in out.body
    hard = [ln for ln in gem.prompts[0].splitlines() if ln.startswith("- lane = ")]
    assert hard and "Set attach_resume=true" in hard[0] and "Gmail job-alert" in hard[0]
    # even when the model omits the CV line, the deterministic post-processor restores the canonical attached line
    out2 = pl._draft_for_lead(lead, settings, db, _FakeDraftGemini(GOOD_APPLICATION_BODY.replace("My CV is attached.", "")),
                              {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert out2.attach_resume is True and "My CV is attached." in out2.body

def test_linkedin_hiring_post_always_attaches_resume_even_when_post_is_silent(settings, db):
    from jobautomation import pipeline as pl

    lead = Lead(company="StealthCo", domain="stealthco.io", source="linkedin",
                source_url="https://www.linkedin.com/posts/stealthco_backend-intern",
                contact_name="Krish Mathur", contact_first="Krish",
                raw_text="Hiring a backend intern: Node.js, PostgreSQL. Email jobs@stealthco.io.")
    body = ("Hi Krish,\n\n"
            "Your post about a backend intern who can own Node.js and PostgreSQL services caught my attention.\n"
            "In VendorBridge I built an Express 5 and PostgreSQL accounts-payable ERP with a row-locked append-only "
            "double-entry ledger, signed Stripe webhook settlement and 692 automated checks.\n"
            "In AssetFlow I built a NestJS and PostgreSQL asset ERP with 451 automated checks and a 14 s row-verified S3 restore.\n\n"
            "My CV is attached.\n\n"
            "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
            "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
            "Portfolio: https://bhaveshsabnani.tech\n\n"
            "Thanks,\nBhavesh Sabnani")
    gem = _FakeDraftGemini(body)
    out = pl._draft_for_lead(lead, settings, db, gem, {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert out.attach_resume is True  # model returned attach_resume=False; LinkedIn hiring posts always attach
    assert "My CV is attached" in out.body
    assert out.body.endswith("Thanks,\nBhavesh Sabnani")
    hard = [ln for ln in gem.prompts[0].splitlines() if ln.startswith("- lane = ")]
    assert hard and "Set attach_resume=true" in hard[0]

# ---------------- LinkedIn post with no email -> author, then any company member ----------------

class _UnavailableClient:
    available = False
    disabled = False
    last_error = ""

    def skip_reason(self):
        return "no_key"

    def finder_cap_reached(self):
        return False

    def cap_reached(self):
        return False


class _FakeSnov:
    available = True
    disabled = False
    last_error = ""

    def __init__(self):
        self.calls = []

    def skip_reason(self):
        return ""

    def find_by_name(self, first, last, domain):
        self.calls.append(("name", first, domain))
        return []

    def domain_search(self, domain, limit=5):
        self.calls.append(("domain", domain))
        return [{"email": "priya@acme.ai", "name": "Priya Nair", "first": "Priya", "last": "Nair",
                 "position": "Talent Acquisition", "role": "talent acquisition",
                 "verification_status": "valid", "linkedin_url": ""}]


def test_linkedin_post_without_email_finds_company_member_after_author_miss(settings, db, monkeypatch):
    from jobautomation import enrich as em
    from jobautomation.enrich import Enricher

    enr = Enricher(settings, db)
    fake_snov = _FakeSnov()
    enr.hunter = _UnavailableClient()
    enr.datagma = _UnavailableClient()
    enr.tomba = _UnavailableClient()
    enr.salesql = _UnavailableClient()
    enr.snov = fake_snov
    enr.zerobounce = _UnavailableClient()
    enr.reoon = _UnavailableClient()
    monkeypatch.setattr(em, "verify_email_detailed", lambda *a, **k: ("valid", "ok", "fake"))

    lead = Lead(company="Acme", domain="acme.ai", company_domain="acme.ai", source="linkedin", lane="paste",
                source_url="https://www.linkedin.com/posts/recruiter_hiring-123",
                contact_name="Shubhashree M", contact_first="Shubhashree", contact_last="M",
                raw_text="We're hiring AI Interns (paid, remote). Comment below or DM me.", site_fetched=True,
                site_text="Acme builds healthcare SaaS products.")
    enr.enrich(lead)
    # 1) poster/author looked up first by name, 2) missed -> company-domain search for ANY member
    assert fake_snov.calls == [("name", "Shubhashree", "acme.ai"), ("domain", "acme.ai")]
    assert lead.contact_email == "priya@acme.ai"
    assert lead.contact_name == "Priya Nair"
    assert lead.verify_status == "valid"


class _MagdoxGemini:
    available = True

    def __init__(self):
        self.prompts = []

    def classify_lead(self, text, **kw):
        return {"is_genuine": True, "confidence": 92, "work_mode": "remote", "remote_india_eligible": True,
                "pay_status": "unknown", "pay_evidence": "", "is_scam_or_paid_program": False,
                "scam_evidence": "", "funding_stage": "none", "funding_days_ago": None,
                "decision_makers": [], "role": "Software Engineer Intern (Full Stack)",
                "company": "MAGDOX", "reason": "genuine remote internship"}

    def extract_people(self, text):
        return []

    def draft_email(self, prompt):
        self.prompts.append(prompt)
        return {
            "fit": "backend",
            "subject": "Application: Software Engineer Intern (Full Stack)",
            "body": GOOD_APPLICATION_BODY,
            "matched_project": "VendorBridge + AssetFlow",
            "resume_track": "backend",
            "one_line_hook": "Go/Postgres + React/Python intern application",
            "attach_resume": True,
            "personalization_evidence": "Build features and fix bugs in our Go and PostgreSQL backend",
            "apply_deadline": "", "linkedin_comment": "", "linkedin_dm": "", "linkedin_connect_note": "",
            "reason": "direct application to a posted role",
        }


def _wire_magdox(settings, monkeypatch):
    import jobautomation.enrich as enrich_mod
    from jobautomation import pipeline as pl, review
    from jobautomation.enrich import Enricher

    settings.paste_require_email = False
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    settings.reject_unpaid = True
    settings.require_remote = True
    gem = _MagdoxGemini()
    monkeypatch.setattr(pl, "fetch_site_text_detailed",
                        lambda target, s, **kw: ("MAGDOX builds FDIE firmware security for connected devices.",
                                                 {"ok": True, "transient": False, "emails": []}))
    monkeypatch.setattr(enrich_mod.Enricher, "_verify_with_meta",
                        lambda self, email: ("valid", "test:valid", "zerobounce"))
    captured = []
    monkeypatch.setattr(review.gmail, "send_or_draft",
                        lambda s, **kw: captured.append(kw) or {"mode": "draft", "id": "gd1", "message_id": "m1", "threadId": "t1"})
    return gem, Enricher(settings, db_ref[0], gemini=gem), captured


db_ref = [None]


def test_process_lead_magdox_paste_creates_gmail_draft_with_cv_attached(settings, db, monkeypatch):
    from jobautomation import pipeline as pl
    from jobautomation.profile import load_profile
    from jobautomation.sources import collect_paste_text

    lead, _ = collect_paste_text(MAGDOX_POST)
    db_ref[0] = db
    gem, enr, captured = _wire_magdox(settings, monkeypatch)
    st = pl.process_lead(lead, settings, db, gem, enr, load_profile(), skip_cap=True, force=False, notify_fn=None)
    assert st == "gmail_draft"
    row = db.get_lead(lead.id)
    assert row["company"] == "MAGDOX"
    assert row["role"] == "Software Engineer Intern (Full Stack)"
    assert row["contact_email"] == "careers@magdox.io"
    assert row["attach_resume"] == 1
    assert row["status"] == "gmail_draft"
    assert len(captured) == 1
    assert captured[0]["to_addr"] == "careers@magdox.io"
    assert captured[0]["attachment_path"] == settings.backend_resume_path
    assert "My CV is attached" in captured[0]["body"]
    assert "off your plate" not in captured[0]["body"]
    assert "APPLICATION INSTRUCTIONS IN THE POST" in gem.prompts[0]


def test_repasting_same_post_regenerates_instead_of_duplicate(settings, db, monkeypatch):
    from jobautomation import pipeline as pl
    from jobautomation.models import Lead as L
    from jobautomation.profile import load_profile
    from jobautomation.sources import collect_paste_text

    old_id = db.insert_lead(L(company="MAGDOX", domain="magdox.io", company_domain="magdox.io", source="paste",
                              raw_text=MAGDOX_POST, contact_email="careers@magdox.io", subject="Old subject",
                              body="old body without cv", status="gmail_draft", gmail_draft_id="oldDraft",
                              attach_resume=0, resume_track="backend"))
    lead, _ = collect_paste_text(MAGDOX_POST)
    db_ref[0] = db
    gem, enr, captured = _wire_magdox(settings, monkeypatch)
    st = pl.process_lead(lead, settings, db, gem, enr, load_profile(), skip_cap=True, force=False, notify_fn=None)
    assert st == "gmail_draft"
    rows = db.find_leads_by_domain("magdox.io")
    assert len(rows) == 1 and rows[0]["id"] == old_id  # updated in place, no duplicate row
    row = db.get_lead(old_id)
    assert row["company"] == "MAGDOX" and row["attach_resume"] == 1
    assert row["subject"] == "Application: Software Engineer Intern (Full Stack)"
    assert "My CV is attached" in row["body"]
    assert row["gmail_draft_id"] == "gd1"
    assert captured[0]["to_addr"] == "careers@magdox.io"

    # A DIFFERENT role at the same company is still a duplicate (cooldown respected)
    other_post = ("Marketing Intern (Remote)\n"
                  "Help grow our content and social channels for FDIE. Remote in India, 3 months. "
                  "Apply by emailing careers@magdox.io with your portfolio.")
    lead2, _ = collect_paste_text(other_post)
    assert pl.process_lead(lead2, settings, db, gem, enr, load_profile(), skip_cap=True, force=False, notify_fn=None) == "duplicate"


def test_repasting_post_with_extra_footer_regenerates_old_placeholder_lead(settings, db, monkeypatch):
    """Re-copying the post from the site adds footer/privacy text; it must still count as the same post
    (the pre-fix row stored role='Remote internship (post)' and company as the job title)."""
    from jobautomation import pipeline as pl
    from jobautomation.models import Lead as L
    from jobautomation.profile import load_profile
    from jobautomation.sources import collect_paste_text

    old_id = db.insert_lead(L(company="Software Engineer Intern (Full Stack)", domain="magdox.io",
                              company_domain="magdox.io", source="paste", role="Remote internship (post)",
                              raw_text=MAGDOX_POST, contact_email="careers@magdox.io", subject="Old subject",
                              body="old body", status="gmail_draft", gmail_draft_id="oldDraft",
                              attach_resume=0, resume_track="backend"))
    recopied = (MAGDOX_POST + "\n\nWe keep your application and keep it for 12 months after our last contact. "
                "See the Privacy Policy.\nhttps://magdox.io/privacy-policy")
    lead, _ = collect_paste_text(recopied)
    assert lead.company == "MAGDOX" and lead.role == "Software Engineer Intern (Full Stack)"
    db_ref[0] = db
    gem, enr, captured = _wire_magdox(settings, monkeypatch)
    st = pl.process_lead(lead, settings, db, gem, enr, load_profile(), skip_cap=True, force=False, notify_fn=None)
    assert st == "gmail_draft"
    rows = db.find_leads_by_domain("magdox.io")
    assert len(rows) == 1 and rows[0]["id"] == old_id
    row = db.get_lead(old_id)
    assert row["company"] == "MAGDOX" and row["attach_resume"] == 1
    assert "My CV is attached" in row["body"]
    assert captured[0]["to_addr"] == "careers@magdox.io"


def test_report_draft_result_explains_missing_recipient(settings, db, monkeypatch):
    from jobautomation import bot as bot_mod

    class FakeBot:
        chat_id = "999"
        sent = []

        def api(self, method, **params):
            self.sent.append(params.get("text", ""))
            return {}

    monkeypatch.setattr(bot_mod, "send_msg", lambda b, t: b.sent.append(t))
    lid = db.insert_lead(Lead(company="Unknown company", source="linkedin", lane="paste",
                              contact_name="Shubhashree M", contact_email="",
                              status="rejected_hard",
                              last_error="no recipient email found after checking the posting, company site, "
                                         "careers page, Hunter, Datagma, Snov, Tomba, SalesQL and verification — "
                                         "draft discarded (not saved to Gmail)",
                              resume_track="ai"))
    b = FakeBot()
    st = bot_mod._report_draft_result(lid, "rejected_hard", "", settings, db, b)
    msg = "\n".join(b.sent)
    assert st == "discarded_no_email"
    assert "Draft discarded" in msg and "no recipient email" in msg
    assert "NOT saved to Gmail" in msg
