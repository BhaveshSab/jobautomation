"""Careers-page URL lane: sending a careers/job page link to the bot reads the page, picks the role the
user linked to (URL #fragment / path / typed note, else the entry-level role), follows the page's
"How to apply" block and saves the application as a Gmail draft.

Regression (Supero, https://www.supero.dev/careers/#interns): a bare careers-page link used to be ignored
("Send a LinkedIn link ... or paste the full post text"). Now the page is fetched, line-structured,
sliced to the intern role (not the USA-only co-founder role listed beside it) and drafted from the
page's own apply instructions.
"""
import pytest

from jobautomation import bot as bot_mod
from jobautomation.jobpost import application_instructions, slice_careers_page
from jobautomation.textutil import html_to_text_lines
from test_application_questions import (
    EXPECTED_QUESTIONS,
    _CF_ANCHOR_HEX,
    _CF_SPAN_HEX,
    _SuperoGemini,
)

SUPERO_URL = "https://www.supero.dev/careers/#interns"

# html_to_text_lines() output of the real careers page (line-preserved, Cloudflare emails decoded).
SUPERO_CAREERS_LINES = [
    "Careers \u00b7 Supero",
    "Skip to content",
    "Open roles",
    "Software Engineering Intern, Full-stack & AI India \u00b7 Remote \u00b7 6 months \u00b7 Paid 2 openings",
    "Co-Founder, Investor Relations & Growth USA only \u00b7 Equity, salary after funding 1 opening",
    "2 openings \u00b7 India",
    "Software Engineering Intern, Full-stack & AI",
    "Location",
    "India, fully remote",
    "Duration",
    "6 months, full-time",
    "Pay",
    "Paid monthly stipend",
    "Reports to",
    "VP of Engineering",
    "Apply for this role info@supero.dev",
    "You'll build real applications on Supero using AI coding agents, then help us make the platform harder to break. "
    "Expect to ship working apps in your first weeks and to own a piece of our test and integration coverage by the end.",
    "What you'll do",
    "Build reference apps on Supero through MCP with Claude, Cursor or Copilot: data models, UI, roles and workflows",
    "Publish and maintain example apps in our public GitHub repo",
    "Write end-to-end tests, including adversarial cases that mimic careless or hostile users",
    "Test connectors and integrations (auth providers, databases, payments, cloud deploys) and report clear, reproducible bugs",
    "Improve docs and examples on docs.supero.dev from what you learn building",
    "What we're looking for",
    "Final-year student or recent graduate in CS, IT or a related field",
    "Solid JavaScript or TypeScript, plus Python or another backend language",
    "Comfort with REST APIs, SQL databases and Git",
    "Something you've built and can show us, ideally made with AI coding tools",
    "Available full-time for 6 months, with good written English for async work",
    "Nice to have",
    "Experience with test automation, multi-tenant apps or OAuth",
    "Open-source contributions",
    "Answer these in your application",
    "Read supero.dev and docs.supero.dev first. A few honest sentences for each is enough; we care more about your thinking than polish.",
    "What do you like about Supero, and what made you want to apply?",
    "In your own words, what does the Supero platform do?",
    "Why would a team want a platform like Supero instead of having AI write the whole backend from scratch?",
    "What will you bring to the team? Share one thing you've built and what you learned from it.",
    "1 opening \u00b7 USA only",
    "Co-Founder, Investor Relations & Growth",
    "Location",
    "United States",
    "Type",
    "Co-founder, full-time",
    "Compensation",
    "Co-founder equity, standard vesting",
    "Apply for this role info@supero.dev",
    "We're looking for a co-founder who will own taking Supero to the next level.",
    "What you'll own",
    "Lead the seed raise end to end.",
    "How to apply",
    "Email us with the role name in the subject line. We read every application and reply to shortlisted candidates within two weeks.",
    "info@supero.dev info@supero.dev",
    "Interns: your resume, a GitHub or portfolio link, and your answers to the four questions in the intern role above.",
    "Co-founder: your LinkedIn, the rounds you've raised or helped raise, and a short note on why Supero and why now.",
    "Subject line: Application: Software Engineering Intern (India) or Application: Co-Founder, Investor Relations & Growth (USA) .",
    "The complete production platform for AI-built applications.",
]


class _Bot:
    def __init__(self):
        self.chat_id = "999"
        self.sent = []

    def available(self):
        return True

    def api(self, method, **params):
        self.sent.append((method, params))
        return {"message_id": len(self.sent)}

    def send_text(self, text):
        self.sent.append(("sendMessage", {"text": text}))


# ---------------- html_to_text_lines ----------------

def test_html_to_text_lines_keeps_block_lines_and_decodes_cloudflare_emails():
    html = (
        "<html><body><nav>Home</nav><h1>Open roles</h1>"
        "<div><h2>Software Engineering Intern, Full-stack &amp; AI</h2><p>Location</p><p>India, fully remote</p></div>"
        '<a href="/cdn-cgi/l/email-protection#%s" aria-label="Apply for this role">Apply for this role</a>'
        "<p>How to apply</p><p>Email us with the role name in the subject line. "
        '<span class="__cf_email__" data-cfemail="%s">[email&#160;protected]</span> '
        "Interns: your resume, a GitHub or portfolio link.</p></body></html>" % (_CF_ANCHOR_HEX, _CF_SPAN_HEX)
    )
    lines = html_to_text_lines(html)
    assert "Software Engineering Intern, Full-stack & AI" in lines
    assert "Location" in lines and "India, fully remote" in lines
    assert "How to apply" in lines
    joined = "\n".join(lines)
    assert "info@supero.dev" in joined and "[email protected]" not in joined
    assert any(ln.startswith("Apply for this role") and "info@supero.dev" in ln for ln in lines)
    assert any("Interns: your resume" in ln for ln in lines)


# ---------------- role slicing ----------------

def test_slice_careers_page_picks_linked_intern_role_and_its_apply_block():
    sl = slice_careers_page(SUPERO_CAREERS_LINES, hint="/careers/ interns")
    assert sl["role"] == "Software Engineering Intern, Full-stack & AI"
    role_text, apply_text = sl["role_text"], sl["apply_text"]
    assert "India, fully remote" in role_text
    assert "Paid monthly stipend" in role_text
    assert "Answer these in your application" in role_text
    for q in EXPECTED_QUESTIONS:
        assert q in role_text
    # the other role on the same page (USA only, equity) must not leak into the intern slice
    assert "Co-Founder" not in role_text and "USA only" not in role_text and "equity" not in role_text.lower()
    assert "VP of Engineering" in role_text  # "Reports to" value is part of the role block, not a new heading
    # shared How-to-apply block, with the co-founder-only line filtered out
    assert apply_text.startswith("How to apply")
    assert "info@supero.dev" in apply_text
    assert "Interns: your resume" in apply_text
    assert "Subject line:" in apply_text
    assert "Co-founder:" not in apply_text
    assert "The complete production platform" not in role_text


def test_slice_careers_page_hint_selects_the_linked_role_and_default_prefers_intern():
    assert slice_careers_page(SUPERO_CAREERS_LINES, hint="co-founder")["role"] == \
        "Co-Founder, Investor Relations & Growth"
    assert slice_careers_page(SUPERO_CAREERS_LINES, hint="")["role"] == \
        "Software Engineering Intern, Full-stack & AI"


def test_slice_single_role_page_keeps_whole_page():
    lines = [
        "Backend Engineering Intern",
        "Location",
        "Remote (India)",
        "Pay",
        "Paid stipend",
        "Apply now: jobs@acme.example",
    ]
    sl = slice_careers_page(lines, hint="")
    assert sl["role"] == "Backend Engineering Intern"
    assert sl["apply_text"] == ""
    assert "jobs@acme.example" in sl["role_text"] and "Remote (India)" in sl["role_text"]


# ---------------- lead from URL ----------------

def test_web_lead_from_careers_url_passes_policy_and_reads_apply_block():
    from jobautomation import pipeline as pl
    from jobautomation.config import Settings
    from jobautomation.bot import web_lead_from_page

    lead = web_lead_from_page(SUPERO_URL, SUPERO_CAREERS_LINES, ["info@supero.dev", "security@supero.dev"])
    assert lead.company == "Supero"
    assert lead.domain == "supero.dev" and lead.company_domain == "supero.dev"
    assert lead.role == "Software Engineering Intern, Full-stack & AI"
    assert lead.contact_email == "info@supero.dev"
    assert lead.source == "paste" and lead.lane == "paste"
    assert lead.source_url == SUPERO_URL
    assert lead.remote is True and lead.intern is True and lead.stipend_signal is True and lead.unpaid_signal is False
    assert "--- careers page ---" in lead.raw_text
    # the role block (before the marker) drives the policy gate: India, fully remote, paid
    assert "USA only" not in pl._post_body(lead.raw_text)
    assert pl.policy_violations(lead, Settings()) == []
    info = application_instructions(lead.raw_text)
    assert info["apply_email"] == "info@supero.dev" and info["is_email_apply"] is True
    assert info["asks_resume"] is True and info["asks_linkedin_profile"] is False
    assert info["subject_line"] == "Application: Software Engineering Intern (India)"
    assert info["questions"] == EXPECTED_QUESTIONS


# ---------------- Telegram routing ----------------

def test_handle_text_message_routes_bare_careers_url_to_web_draft(settings, db, monkeypatch):
    calls = []
    monkeypatch.setattr(bot_mod, "draft_from_web_url",
                        lambda url, extra, s, d, b, **kw: calls.append((url, extra)) or "gmail_draft")
    b = _Bot()
    st = bot_mod.handle_text_message("https://www.supero.dev/careers/#interns", settings, db, b)
    assert st == "gmail_draft"
    assert calls == [("https://www.supero.dev/careers/#interns", "")]
    # URL plus a short note: the note is forwarded as instructions
    bot_mod.handle_text_message("https://www.supero.dev/careers/#interns focus on the intern role", settings, db, b)
    assert calls[-1] == ("https://www.supero.dev/careers/#interns", "focus on the intern role")


def test_pasted_post_containing_a_link_still_goes_to_the_paste_lane(settings, db, monkeypatch):
    web_calls = []
    monkeypatch.setattr(bot_mod, "draft_from_web_url",
                        lambda *a, **kw: web_calls.append(a) or "error")
    seen = []

    def fake_process(lead, st, d, g, enr, prof, **kw):
        seen.append(lead)
        return "drafted"

    post = ("We are hiring a Backend Intern (remote, paid stipend).\n"
            "Apply here: https://acme.example/jobs/123\n"
            "Send your resume to jobs@acme.example")
    st = bot_mod.handle_text_message(post, settings, db, _Bot(), gemini=object(), enricher=object(),
                                     profile={}, process_lead_fn=fake_process)
    assert web_calls == []
    assert len(seen) == 1 and seen[0].raw_text.startswith("We are hiring a Backend Intern")


# ---------------- end-to-end: URL -> Gmail draft ----------------

def test_draft_from_web_url_saves_gmail_draft_with_cv_subject_and_answers(settings, db, monkeypatch):
    from jobautomation import pipeline as pl, review
    from jobautomation.enrich import Enricher
    from jobautomation.profile import load_profile

    settings.paste_require_email = True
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
                        lambda domain, s, **kw: careers_calls.append(domain) or "")
    monkeypatch.setattr(Enricher, "_verify_with_meta", lambda self, email: ("valid", "test:valid", "zerobounce"))
    captured = []
    monkeypatch.setattr(review.gmail, "send_or_draft",
                        lambda s, **kw: captured.append(kw) or {"mode": "draft", "id": "gd-url", "message_id": "m9",
                                                                "threadId": "t9"})
    b = _Bot()
    st = bot_mod.draft_from_web_url(
        SUPERO_URL, "", settings, db, b,
        gemini=gem, enricher=Enricher(settings, db, gemini=gem), profile=load_profile(),
        fetch_lines_fn=lambda url: (SUPERO_CAREERS_LINES, url, ["info@supero.dev", "security@supero.dev"]),
    )
    assert st == "gmail_draft"
    assert careers_calls == []  # the page's own How-to-apply block is already in raw_text (no second fetch)
    row = db.find_by_source_url(SUPERO_URL)
    assert row is not None
    row = db.get_lead(row["id"])
    assert row["company"] == "Supero" and row["domain"] == "supero.dev"
    assert row["role"] == "Software Engineering Intern, Full-stack & AI"
    assert row["contact_email"] == "info@supero.dev"
    assert row["subject"] == "Application: Software Engineering Intern, Full-stack & AI"
    assert row["attach_resume"] == 1
    assert "My CV is attached" in row["body"]
    assert len(captured) == 1
    assert captured[0]["to_addr"] == "info@supero.dev"
    assert captured[0]["attachment_path"] == settings.backend_resume_path
    prompt = gem.prompts[0]
    assert "ANSWER THESE 4 QUESTIONS" in prompt
    for q in EXPECTED_QUESTIONS:
        assert q in prompt
    joined = "\n".join(str(p.get("text", "")) for _, p in b.sent)
    assert "Supero" in joined and "Hi team" not in joined  # one-line receipt, never the email body
