"""Pasted job posts that ask candidates to answer application questions / follow a "How to apply" block.

Regression (Supero, https://www.supero.dev/careers/#interns): the user pasted the intern role block. The
"Apply for this role" button and the "How to apply" section (apply email info@supero.dev, subject line
"Application: Software Engineering Intern (India)", resume + GitHub link + answers to four questions) were
not in the copied text, so the bot emailed a finder-guessed address (live@supero.dev) with a generic cold
pitch ("Happy to take ... off your plate", "I can send over my resume PDF if you are open to a chat").
"""
import pytest

from jobautomation.jobpost import application_instructions, needs_apply_lookup
from jobautomation.models import Lead
from jobautomation.textutil import decode_cloudflare_emails, extract_emails, strip_html

SUPERO_PASTE = """Software Engineering Intern, Full-stack & AI
Location
India, fully remote
Duration
6 months, full-time
Pay
Paid monthly stipend
Reports to
VP of Engineering
Apply for this role
You'll build real applications on Supero using AI coding agents, then help us make the platform harder to break. Expect to ship working apps in your first weeks and to own a piece of our test and integration coverage by the end.
What you'll do
Build reference apps on Supero through MCP with Claude, Cursor or Copilot: data models, UI, roles and workflows
Publish and maintain example apps in our public GitHub repo
Write end-to-end tests, including adversarial cases that mimic careless or hostile users
Test connectors and integrations (auth providers, databases, payments, cloud deploys) and report clear, reproducible bugs
Improve docs and examples on docs.supero.dev from what you learn building
What we're looking for
Final-year student or recent graduate in CS, IT or a related field
Solid JavaScript or TypeScript, plus Python or another backend language
Comfort with REST APIs, SQL databases and Git
Something you've built and can show us, ideally made with AI coding tools
Available full-time for 6 months, with good written English for async work
Nice to have
Experience with test automation, multi-tenant apps or OAuth
Open-source contributions
Answer these in your application
Read supero.dev and docs.supero.dev first. A few honest sentences for each is enough; we care more about your thinking than polish.
What do you like about Supero, and what made you want to apply?
In your own words, what does the Supero platform do?
Why would a team want a platform like Supero instead of having AI write the whole backend from scratch?
What will you bring to the team? Share one thing you've built and what you learned from it.
links to read before answering 
https://www.supero.dev/
https://docs.supero.dev/
"""

# strip_html() output of the careers page (single line, questions inline, emails decoded from Cloudflare hex).
SUPERO_CAREERS_TEXT = (
    "Supero \u00b7 The complete production platform for AI-built applications Skip to content Platform How Supero works "
    "Careers Help us build the backend that AI-built apps run on Open roles Software Engineering Intern, Full-stack & AI "
    "India \u00b7 Remote \u00b7 6 months \u00b7 Paid 2 openings Co-Founder, Investor Relations & Growth USA only "
    "Software Engineering Intern, Full-stack & AI Location India, fully remote Duration 6 months, full-time Pay Paid monthly "
    "stipend Reports to VP of Engineering Apply for this role info@supero.dev You'll build real applications on Supero using AI "
    "coding agents, then help us make the platform harder to break. What you'll do Build reference apps on Supero through MCP "
    "with Claude, Cursor or Copilot. What we're looking for Solid JavaScript or TypeScript, plus Python or another backend "
    "language. Nice to have Experience with test automation, multi-tenant apps or OAuth. "
    "Answer these in your application Read supero.dev and docs.supero.dev first. A few honest sentences for each is enough; "
    "we care more about your thinking than polish. What do you like about Supero, and what made you want to apply? In your own "
    "words, what does the Supero platform do? Why would a team want a platform like Supero instead of having AI write the whole "
    "backend from scratch? What will you bring to the team? Share one thing you've built and what you learned from it. "
    "1 opening \u00b7 USA only Co-Founder, Investor Relations & Growth Location United States Type Co-founder, full-time "
    "Apply for this role info@supero.dev We're looking for a co-founder who will own taking Supero to the next level. "
    "What you'll own Lead the seed raise end to end. Nice to have Prior exit or a senior role at a B2B company. "
    "What's already built You won't be starting from a slide. The platform is live. MCP server Teams build with their own AI. "
    "How to apply Email us with the role name in the subject line. We read every application and reply to shortlisted "
    "candidates within two weeks. info@supero.dev Interns: your resume, a GitHub or portfolio link, and your answers to the "
    "four questions in the intern role above. Co-founder: your LinkedIn, the rounds you've raised or helped raise, and a "
    "short note on why Supero and why now. Subject line: Application: Software Engineering Intern (India) or Application: "
    "Co-Founder, Investor Relations & Growth (USA) . The complete production platform for AI-built applications."
)

EXPECTED_QUESTIONS = [
    "What do you like about Supero, and what made you want to apply?",
    "In your own words, what does the Supero platform do?",
    "Why would a team want a platform like Supero instead of having AI write the whole backend from scratch?",
    "What will you bring to the team? Share one thing you've built and what you learned from it.",
]

# Real Cloudflare hex from the Supero careers page: info@supero.dev?subject=Application: Software Engineering Intern (India)
_CF_ANCHOR_HEX = ("036a6d656c4370767366716c2d6766753c707661696660773e4273736f6a6062776a6c6d263042263133"
                  "506c657774627166263133466d646a6d6666716a6d642631334a6d7766716d26313326313b4a6d676a6226313a")
_CF_SPAN_HEX = "7b12151d143b080e0b1e0914"  # info@supero.dev

SUPERO_ANSWER_BODY = (
    "Hi team,\n\n"
    "What draws me to Supero is the bet that AI should write the app while the platform owns sign-in, tenants, roles and "
    "deploys, and I want to build on that seam. My CV is attached.\n\n"
    "In my own words, Supero is the production backend for AI-built applications: multi-tenant auth, role and field "
    "permissions, APIs, workflows, 40+ integrations and deployment, driven through an MCP server from Claude, Cursor or "
    "Copilot.\n\n"
    "A team would choose a platform like Supero over asking AI to write the whole backend from scratch because tenant "
    "isolation, permissions, audit and transactional rollback are the parts that fail quietly; owning them per app means "
    "every gap is yours to find and keep fixing.\n\n"
    "I would bring a testing habit. In AssetFlow I built a NestJS and PostgreSQL ERP deployed with Terraform on AWS EC2, "
    "backed by 451 automated tests and a 14s row-verified S3 restore: https://github.com/BhaveshSab/assetflow "
    "(Demo video available here: https://bhaveshsab.github.io/assetflow/demo/). In AuditLens I built a FastAPI "
    "investigation engine with MCP read-only tools and pgvector RAG for verbatim audit citations: "
    "https://github.com/BhaveshSab/auditlens. That taught me to verify every claim against the source.\n\n"
    "Portfolio: https://bhaveshsabnani.tech\n\n"
    "I would welcome the chance to build reference apps on Supero and write adversarial integration tests for it.\n\n"
    "Bhavesh"
)

SUPERO_QUESTION_ANSWERS = [
    {"question": EXPECTED_QUESTIONS[0],
     "answer": "What draws me to Supero is the bet that AI should write the app while the platform owns sign-in, "
               "tenants, roles and deploys, and I want to build on that seam."},
    {"question": EXPECTED_QUESTIONS[1],
     "answer": "In my own words, Supero is the production backend for AI-built applications: multi-tenant auth, role "
               "and field permissions, APIs, workflows, 40+ integrations and deployment, driven through an MCP server "
               "from Claude, Cursor or Copilot."},
    {"question": EXPECTED_QUESTIONS[2],
     "answer": "A team would choose a platform like Supero over asking AI to write the whole backend from scratch "
               "because tenant isolation, permissions, audit and transactional rollback are the parts that fail "
               "quietly; owning them per app means every gap is yours to find and keep fixing."},
    {"question": EXPECTED_QUESTIONS[3],
     "answer": "I would bring a testing habit. In AssetFlow I built a NestJS and PostgreSQL ERP deployed with "
               "Terraform on AWS EC2, backed by 451 automated tests and a 14s row-verified S3 restore: "
               "https://github.com/BhaveshSab/assetflow (Demo video available here: "
               "https://bhaveshsab.github.io/assetflow/demo/). In AuditLens I built a FastAPI investigation engine "
               "with MCP read-only tools and pgvector RAG for verbatim audit citations: "
               "https://github.com/BhaveshSab/auditlens. That taught me to verify every claim against the source."},
]

# Shared-engine compliant rewrite: exact full role title in the subject, every atomic sub-question answered
# in the page's numbered format (1a, 1b, 2, 3, 4a, 4b, 4c), eligibility gap disclosed honestly, exact repo URL,
# "My CV is attached.", sign-off "Thanks,\nBhavesh Sabnani". 0 hard / 0 soft linter findings.
SUPERO_GOOD_SUBJECT = "Application: Software Engineering Intern, Full-stack & AI"
SUPERO_GOOD_BODY = (
    "Hi team,\n\n"
    "I'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship.\n\n"
    "1a. What I like about Supero is that it treats the backend as the product: sign-in, tenants, roles, workflows "
    "and deploys come ready, so the part AI writes can stay small.\n\n"
    "1b. I'm applying because the role asks for the two things I practise most: building on AI coding agents and "
    "writing tests that try to break them. The posting also says the platform is live, so the bugs I find would "
    "matter to real users.\n\n"
    "2. In my own words, Supero gives AI-built apps a production backend: data models, sign-in, role and field "
    "permissions, APIs, workflows, integrations and deployment, all driven from Claude, Cursor or Copilot through "
    "an MCP server. The app keeps its own UI and logic; Supero owns the parts that must not fail quietly.\n\n"
    "3. A team would pick a platform like Supero because writing a backend from scratch means re-solving tenant "
    "isolation, permissions, audit trails and rollback for every app. Those are the parts that break under real "
    "users, and each gap becomes the team's to find and fix. A shared platform gets them right once.\n\n"
    "4a. I'd bring a habit of testing the unhappy path. I'm a 3rd-year Electrical Engineering student at Punjab "
    "Engineering College, not a final-year CS or IT student, so I don't meet that requirement as written. I'm "
    "available full-time for 6 months, remote, in India time.\n\n"
    "4b. In AssetFlow, I built a NestJS and PostgreSQL ERP deployed with Terraform on AWS EC2, backed by 451 "
    "automated checks and a 14 s row-verified S3 restore. Other projects are on my portfolio.\n\n"
    "4c. AssetFlow taught me to verify a restore row by row: the check reads every restored row back from S3 and "
    "compares it with the database, so a partial restore fails loudly instead of passing silently.\n\n"
    "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n\n"
    "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n\n"
    "Portfolio: https://bhaveshsabnani.tech\n\n"
    "My CV is attached.\n\n"
    "Thanks,\nBhavesh Sabnani"
)
SUPERO_GOOD_ANSWERS = [
    {"question": EXPECTED_QUESTIONS[0],
     "answer": "What I like about Supero is that it treats the backend as the product: sign-in, tenants, roles, "
               "workflows and deploys come ready, so the part AI writes can stay small. I'm applying because the "
               "role asks for the two things I practise most: building on AI coding agents and writing tests that "
               "try to break them."},
    {"question": EXPECTED_QUESTIONS[1],
     "answer": "In my own words, Supero gives AI-built apps a production backend: data models, sign-in, role and "
               "field permissions, APIs, workflows, integrations and deployment, all driven from Claude, Cursor or "
               "Copilot through an MCP server. The app keeps its own UI and logic; Supero owns the parts that must "
               "not fail quietly."},
    {"question": EXPECTED_QUESTIONS[2],
     "answer": "A team would pick a platform like Supero because writing a backend from scratch means re-solving "
               "tenant isolation, permissions, audit trails and rollback for every app. Those are the parts that "
               "break under real users, and each gap becomes the team's to find and fix. A shared platform gets "
               "them right once."},
    {"question": EXPECTED_QUESTIONS[3],
     "answer": "I'd bring a habit of testing the unhappy path. In AssetFlow, I built a NestJS and PostgreSQL ERP "
               "deployed with Terraform on AWS EC2, backed by 451 automated checks and a 14 s row-verified S3 "
               "restore. AssetFlow taught me to verify a restore row by row: the check reads every restored row "
               "back from S3 and compares it with the database, so a partial restore fails loudly."},
]


def test_cloudflare_obfuscated_apply_email_is_decoded():
    html = (
        '<a class="btn" href="/cdn-cgi/l/email-protection#%s" aria-label="Apply for this role">Apply for this role</a>'
        '<span class="__cf_email__" data-cfemail="%s">[email&#160;protected]</span>' % (_CF_ANCHOR_HEX, _CF_SPAN_HEX)
    )
    decoded = decode_cloudflare_emails(html)
    assert "mailto:info@supero.dev?subject=Application%3A%20Software%20Engineering%20Intern%20%28India%29" in decoded
    text = strip_html(html)
    assert "info@supero.dev" in text and "[email protected]" not in text
    assert "info@supero.dev" in extract_emails(decoded)
    # Unrelated markup is untouched
    assert decode_cloudflare_emails("<p>Hello</p>") == "<p>Hello</p>"


def test_supero_pasted_block_parses_four_application_questions():
    info = application_instructions(SUPERO_PASTE)
    assert info["questions"] == EXPECTED_QUESTIONS
    assert info["apply_email"] == ""
    assert info["is_email_apply"] is False
    assert info["asks_resume"] is False
    assert info["subject_line"] == ""
    # The paste asks candidates to apply ("Apply for this role") but names no address -> look up the careers page
    assert needs_apply_lookup(SUPERO_PASTE) is True


def test_supero_careers_page_gives_apply_email_subject_resume_and_questions():
    info = application_instructions(SUPERO_CAREERS_TEXT)
    assert info["apply_email"] == "info@supero.dev"
    assert info["is_email_apply"] is True
    assert info["asks_resume"] is True
    assert info["asks_links"] is True
    assert info["subject_line"] == "Application: Software Engineering Intern (India)"
    assert info["questions"] == EXPECTED_QUESTIONS
    assert info["screening_ask"] == ""  # explicit question list supersedes the generic "a few lines" ask
    assert needs_apply_lookup(SUPERO_CAREERS_TEXT) is False


def test_paste_plus_careers_page_reads_instructions_from_the_careers_part():
    combined = SUPERO_PASTE + "\n\n--- careers page ---\n" + SUPERO_CAREERS_TEXT
    info = application_instructions(combined)
    assert info["apply_email"] == "info@supero.dev"
    assert info["asks_resume"] is True
    assert info["subject_line"] == "Application: Software Engineering Intern (India)"
    assert info["questions"] == EXPECTED_QUESTIONS
    assert combined.startswith("Software Engineering Intern")


def test_fetch_careers_page_text_decodes_apply_email(monkeypatch):
    from jobautomation import enrich as em

    html = (
        "<html><body><h1>Careers</h1><p>Software Engineering Intern, Full-stack & AI. India, fully remote.</p>"
        "<p>Answer these in your application What do you like about Supero? What will you bring to the team?</p>"
        '<a href="/cdn-cgi/l/email-protection#%s">Apply for this role</a>'
        "<p>How to apply Email us with the role name in the subject line. "
        '<span class="__cf_email__" data-cfemail="%s">[email&#160;protected]</span> '
        "Interns: your resume, a GitHub or portfolio link, and your answers to the questions above. "
        "Subject line: Application: Software Engineering Intern (India)</p></body></html>" % (_CF_ANCHOR_HEX, _CF_SPAN_HEX)
    )

    class _Resp:
        status_code = 200
        text = html

    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if url.endswith("/careers") or url.endswith("/careers/"):
            return _Resp()
        return type("R", (), {"status_code": 404, "text": ""})()

    monkeypatch.setattr(em.http, "get", fake_get)
    text = em.fetch_careers_page_text("supero.dev", object(), role_hint="Software Engineering Intern, Full-stack & AI")
    assert text and "info@supero.dev" in text and "[email protected]" not in text
    info = application_instructions(text)
    assert info["apply_email"] == "info@supero.dev"
    assert info["subject_line"] == "Application: Software Engineering Intern (India)"
    assert info["asks_resume"] is True
    assert calls and calls[0].startswith("https://supero.dev/careers")


# ---------------- draft prompt + validation for application questions ----------------

class _FakeQuestionGemini:
    def __init__(self, body=SUPERO_ANSWER_BODY, answers=SUPERO_QUESTION_ANSWERS, subject="Supero MCP apps + intern"):
        self.body = body
        self.answers = answers
        self.subject = subject
        self.prompts = []

    def draft_email(self, prompt):
        self.prompts.append(prompt)
        out = {
            "fit": "backend",
            "subject": self.subject,
            "body": self.body,
            "matched_project": "AssetFlow + AuditLens",
            "resume_track": "backend",
            "one_line_hook": "MCP tools + adversarial tests intern application",
            "attach_resume": False,  # the post's CV request must override the model's own flag
            "personalization_evidence": "Build reference apps on Supero through MCP with Claude, Cursor or Copilot",
            "apply_deadline": "",
            "linkedin_comment": "", "linkedin_dm": "", "linkedin_connect_note": "",
            "reason": "direct application to a posted role",
        }
        if self.answers is not None:
            out["question_answers"] = self.answers
        return out


def _supero_lead():
    from jobautomation.sources import collect_paste_text

    lead, _ = collect_paste_text(SUPERO_PASTE)
    lead.raw_text = (lead.raw_text + "\n\n--- careers page ---\n" + SUPERO_CAREERS_TEXT)[:16000]
    lead.contact_email = "info@supero.dev"
    return lead


def test_draft_prompt_lists_questions_subject_and_answers_contract(settings):
    from jobautomation.profile import load_profile
    from jobautomation.prompts import build_draft_prompt

    lead = _supero_lead()
    prompt = build_draft_prompt(lead, load_profile())
    assert "=== APPLICATION INSTRUCTIONS IN THE POST (MANDATORY) ===" in prompt
    assert "ANSWER THESE 4 QUESTIONS" in prompt
    for q in EXPECTED_QUESTIONS:
        assert q in prompt
    assert 'exact subject line: "Application: Software Engineering Intern (India)"' in prompt
    assert '"question_answers"' in prompt
    assert "GitHub or portfolio link" in prompt
    assert "OVERRIDE the 95-140 word rule" in prompt
    assert "NOT an unsolicited cold pitch" in prompt
    hard = [ln for ln in prompt.splitlines() if ln.startswith("- lane = ")]
    assert hard and "Set attach_resume=true" in hard[0]


def test_draft_for_lead_uses_posted_subject_attaches_cv_and_answers_questions(settings, db):
    from jobautomation import pipeline as pl

    lead = _supero_lead()
    gem = _FakeQuestionGemini()
    out = pl._draft_for_lead(lead, settings, db, gem, {"resume_facts": "", "templates": "", "routing_rules": ""})
    # posted subject must carry the exact full role title (never the truncated "... Intern (India)" variant)
    assert out.subject == "Application: Software Engineering Intern, Full-stack & AI"
    assert out.attach_resume is True
    assert "My CV is attached" in out.body
    assert "off your plate" not in out.body
    assert "open to a chat" not in out.body
    assert "question_answers" in gem.prompts[0]
    # the old unnumbered body survives only as a review-blocked draft (hard shared-linter errors)
    assert out.review_blocked is True
    assert "MISSING_SUBQUESTION" in (out.audit_json or "") and "UNNUMBERED_PROMPT_LIST" in (out.audit_json or "")


def test_draft_rejects_missing_question_answers(settings, db):
    from jobautomation import pipeline as pl

    lead = _supero_lead()
    with pytest.raises(pl.DraftValidationError) as ei:
        pl._draft_for_lead(lead, settings, db, _FakeQuestionGemini(answers=None),
                           {"resume_facts": "", "templates": "", "routing_rules": ""})
    msg = str(ei.value)
    assert "4 question" in msg and "question_answers" in msg


def test_draft_rejects_answer_not_present_in_body(settings, db):
    from jobautomation import pipeline as pl

    lead = _supero_lead()
    answers = [dict(a) for a in SUPERO_QUESTION_ANSWERS]
    answers[2]["answer"] = ("A team would pick Supero because provisioning tenants, permissions and audit trails by hand "
                            "slows every product down and hides costly mistakes until customers find them.")
    with pytest.raises(pl.DraftValidationError) as ei:
        pl._draft_for_lead(lead, settings, db, _FakeQuestionGemini(answers=answers),
                           {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert "does not contain the answer to application question 3" in str(ei.value)


def test_draft_rejects_too_short_question_answer(settings, db):
    from jobautomation import pipeline as pl

    lead = _supero_lead()
    answers = [dict(a) for a in SUPERO_QUESTION_ANSWERS]
    answers[0]["answer"] = "I like Supero."
    with pytest.raises(pl.DraftValidationError) as ei:
        pl._draft_for_lead(lead, settings, db, _FakeQuestionGemini(answers=answers),
                           {"resume_facts": "", "templates": "", "routing_rules": ""})
    assert "too short" in str(ei.value) and "question 1" in str(ei.value)


def test_draft_strips_cold_pitch_phrases_on_application(settings, db):
    """Cold-pitch lines the model slips into an application are rewritten out deterministically, and the
    canonical 'My CV is attached.' line replaces them (the drafter no longer crashes on them)."""
    from jobautomation import pipeline as pl

    lead = _supero_lead()
    for phrase in ("Happy to take building reference apps off your plate as a remote intern.",
                   "I can send over my resume PDF if you are open to a chat."):
        body = SUPERO_ANSWER_BODY.replace("I would welcome the chance to build reference apps on Supero and write "
                                          "adversarial integration tests for it.", phrase)
        out = pl._draft_for_lead(lead, settings, db, _FakeQuestionGemini(body=body),
                                 {"resume_facts": "", "templates": "", "routing_rules": ""})
        assert out.attach_resume is True
        assert "off your plate" not in out.body
        assert "open to a chat" not in out.body
        assert "My CV is attached." in out.body
        assert out.body.rstrip().endswith("Thanks,\nBhavesh Sabnani")
        # the legacy unnumbered body still stays behind the review gate (hard shared-linter errors)
        assert out.review_blocked is True


def test_validate_draft_allows_longer_body_when_questions_are_posted():
    from jobautomation import pipeline as pl

    words = len(SUPERO_GOOD_BODY.split())
    assert 200 <= words <= 340
    parsed = {"fit": "backend", "subject": SUPERO_GOOD_SUBJECT, "body": SUPERO_GOOD_BODY,
              "resume_track": "backend"}
    out = pl.validate_draft(dict(parsed), questions=EXPECTED_QUESTIONS, subject_max=80)
    assert out["subject"] == SUPERO_GOOD_SUBJECT
    with pytest.raises(pl.DraftValidationError):
        pl.validate_draft(dict(parsed))  # without the question allowance the same body exceeds 160 words


# ---------------- published apply email vs role-account rejection ----------------

class _NoClient:
    available = False
    disabled = False
    last_error = ""

    def skip_reason(self):
        return "no_key"

    def finder_cap_reached(self):
        return False

    def cap_reached(self):
        return False


def _bare_enricher(settings, db, monkeypatch, verify_result):
    from jobautomation import enrich as em
    from jobautomation.enrich import Enricher

    enr = Enricher(settings, db)
    for attr in ("hunter", "datagma", "snov", "tomba", "salesql", "zerobounce", "reoon"):
        setattr(enr, attr, _NoClient())
    monkeypatch.setattr(Enricher, "_verify_with_meta", lambda self, email: verify_result)
    monkeypatch.setattr(em, "has_mx", lambda email: True)
    return enr


def test_published_role_apply_email_is_accepted_even_if_verifier_rejects_role_accounts(settings, db, monkeypatch):
    enr = _bare_enricher(settings, db, monkeypatch,
                         ("invalid", "reoon:role_account (skipped for named contact) (power)", "reoon"))
    lead = _supero_lead()
    lead.site_fetched = True
    lead.site_text = "Supero is the production backend platform for AI-built applications."
    lead.verify_status = ""
    enr.enrich(lead)
    assert lead.contact_email == "info@supero.dev"
    assert lead.verify_status == "valid"
    assert "published apply address" in lead.verify_detail


def test_role_account_is_not_accepted_when_post_did_not_publish_it(settings, db, monkeypatch):
    enr = _bare_enricher(settings, db, monkeypatch,
                         ("invalid", "reoon:role_account (skipped for named contact) (power)", "reoon"))
    lead = Lead(company="Kiteflow", domain="kite.ai", company_domain="kite.ai", source="paste", lane="cold",
                raw_text="Backend intern wanted. Apply through the portal.", contact_email="info@kite.ai",
                candidate_emails=["info@kite.ai"], site_fetched=True, site_text="Kiteflow builds billing infra.")
    enr.enrich(lead)
    assert lead.verify_status != "valid"


# ---------------- end-to-end pasted Supero post ----------------

class _SuperoGemini:
    available = True

    def __init__(self):
        self.prompts = []

    def classify_lead(self, text, **kw):
        return {"is_genuine": True, "confidence": 92, "work_mode": "remote", "remote_india_eligible": True,
                "pay_status": "paid", "pay_evidence": "Paid monthly stipend", "is_scam_or_paid_program": False,
                "scam_evidence": "", "funding_stage": "none", "funding_days_ago": None,
                "decision_makers": [], "role": "Software Engineering Intern, Full-stack & AI",
                "company": "Supero", "reason": "genuine paid remote internship"}

    def extract_people(self, text):
        return []

    def draft_email(self, prompt):
        self.prompts.append(prompt)
        return _FakeQuestionGemini(body=SUPERO_GOOD_BODY, answers=SUPERO_GOOD_ANSWERS,
                                   subject=SUPERO_GOOD_SUBJECT).draft_email(prompt)


def test_process_lead_supero_paste_uses_careers_apply_email_subject_cv_and_answers(settings, db, monkeypatch):
    from jobautomation import pipeline as pl, review
    from jobautomation.enrich import Enricher
    from jobautomation.profile import load_profile
    from jobautomation.sources import collect_paste_text

    settings.paste_require_email = True  # the pasted block has no email: the careers page must supply it before the gate
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    settings.reject_unpaid = True
    settings.require_remote = True
    gem = _SuperoGemini()
    monkeypatch.setattr(pl, "fetch_site_text_detailed",
                        lambda target, s, **kw: ("Supero is the production backend platform for AI-built applications.",
                                                 {"ok": True, "transient": False, "emails": []}))
    careers_calls = []
    monkeypatch.setattr(pl, "fetch_careers_page_text",
                        lambda domain, s, **kw: careers_calls.append((domain, kw)) or SUPERO_CAREERS_TEXT)
    monkeypatch.setattr(Enricher, "_verify_with_meta", lambda self, email: ("valid", "test:valid", "zerobounce"))
    captured = []
    monkeypatch.setattr(review.gmail, "send_or_draft",
                        lambda s, **kw: captured.append(kw) or {"mode": "draft", "id": "gd1", "message_id": "m1", "threadId": "t1"})

    lead, _ = collect_paste_text(SUPERO_PASTE)
    assert lead.company == "Supero" and lead.contact_email == ""
    enr = Enricher(settings, db, gemini=gem)
    st = pl.process_lead(lead, settings, db, gem, enr, load_profile(), skip_cap=True, force=False, notify_fn=None)
    assert st == "gmail_draft"
    assert careers_calls and careers_calls[0][0] == "supero.dev"
    row = db.get_lead(lead.id)
    assert row["company"] == "Supero"
    assert row["contact_email"] == "info@supero.dev"        # not a finder-guessed live@supero.dev
    assert row["subject"] == "Application: Software Engineering Intern, Full-stack & AI"
    assert row["attach_resume"] == 1
    assert "My CV is attached" in row["body"]
    assert "off your plate" not in row["body"] and "open to a chat" not in row["body"]
    assert row["review_blocked"] == 0
    assert len(captured) == 1
    assert captured[0]["to_addr"] == "info@supero.dev"
    assert captured[0]["subject"] == "Application: Software Engineering Intern, Full-stack & AI"
    assert captured[0]["attachment_path"] == settings.backend_resume_path
    prompt = gem.prompts[0]
    assert "ANSWER THESE 4 QUESTIONS" in prompt
    for q in EXPECTED_QUESTIONS:
        assert q in prompt
    assert "--- careers page ---" in row["raw_text"]


def test_process_lead_reuses_rejected_same_post_row_instead_of_inserting_a_duplicate(settings, db, monkeypatch):
    from jobautomation import pipeline as pl, review
    from jobautomation.enrich import Enricher
    from jobautomation.profile import load_profile
    from jobautomation.sources import collect_paste_text

    settings.paste_require_email = True
    settings.send_mode = "draft"
    settings.auto_gmail_drafts = True
    old_id = db.insert_lead(Lead(company="Supero", domain="supero.dev", company_domain="supero.dev", source="paste",
                                 role="Software Engineering Intern, Full-stack & AI", raw_text=SUPERO_PASTE,
                                 status="rejected_hard", last_error="post contains no email address"))
    gem = _SuperoGemini()
    monkeypatch.setattr(pl, "fetch_site_text_detailed",
                        lambda target, s, **kw: ("Supero is the production backend platform for AI-built applications.",
                                                 {"ok": True, "transient": False, "emails": []}))
    monkeypatch.setattr(pl, "fetch_careers_page_text", lambda domain, s, **kw: SUPERO_CAREERS_TEXT)
    monkeypatch.setattr(Enricher, "_verify_with_meta", lambda self, email: ("valid", "test:valid", "zerobounce"))
    monkeypatch.setattr(review.gmail, "send_or_draft",
                        lambda s, **kw: {"mode": "draft", "id": "gd2", "message_id": "m2", "threadId": "t2"})
    lead, _ = collect_paste_text(SUPERO_PASTE)
    enr = Enricher(settings, db, gemini=gem)
    st = pl.process_lead(lead, settings, db, gem, enr, load_profile(), skip_cap=True, force=False, notify_fn=None)
    assert st == "gmail_draft"
    rows = db.find_leads_by_domain("supero.dev")
    assert len(rows) == 1 and rows[0]["id"] == old_id
    row = db.get_lead(old_id)
    assert row["contact_email"] == "info@supero.dev" and row["status"] == "gmail_draft"
