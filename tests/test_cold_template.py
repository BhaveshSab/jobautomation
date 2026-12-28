"""Cold-email template tests (Bhavesh's request): every cold email
  * opens with "I've been following your work at <Company>..."
  * tells each project as "Recently, I worked on <Project>, which taught me how to <lesson>."
  * closes with the exact "I'm looking for an internship..." + "I've attached my resume..." line
  * always attaches the tailored resume PDF (no more resume-share-only cold emails).
"""
from __future__ import annotations

from jobautomation.autofill.qa_writer import lint_structured, load_facts
from jobautomation.draft_rules import (
    COLD_INTERNSHIP_LINE, COLD_OPENING_PREFIX, INTRO_LINE, PROJECT_STORY_TEMPLATE, RESUME_SHARE_LINE,
    has_valid_intro, postprocess_body,
)
from jobautomation.models import Lead
from jobautomation.profile import load_profile
from jobautomation.prompts import build_draft_prompt


def _cold_lead(**kw) -> Lead:
    base = dict(company="Acme AI", domain="acme.ai", source="rss:Inc42", lane="cold",
                role="AI Intern", contact_name="Priya Nair", contact_first="Priya", contact_role="CTO",
                contact_email="priya@acme.ai",
                raw_text="Acme AI builds AI agents for recruiting teams. Hiring an AI intern.")
    base.update(kw)
    return Lead(**base)


def _postprocess(raw: str, **kw):
    lead = _cold_lead(**{k: kw.pop(k) for k in list(kw) if k in ("company", "role", "source", "lane")})
    out, info = postprocess_body(
        raw, lead=lead, profile={}, ranked=[], attach_resume=kw.pop("attach_resume", True),
        closer=kw.pop("closer", "Happy to take a small, well-scoped AI/ML task off your plate as a remote intern."),
        **kw)
    return out, info


def test_cold_body_opens_with_following_line_and_has_internship_resume_line():
    raw = ("Hi Priya,\n\nI'm writing about the AI intern role. "
           "I built AssetFlow with 451 automated checks.\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw)
    assert out.startswith("Hi Priya,\n\n")
    assert f"{COLD_OPENING_PREFIX} Acme AI." in out
    assert has_valid_intro(out)
    # sentence order: opening line first, mandatory role-aware intro line right after it
    assert out.index(f"{COLD_OPENING_PREFIX} Acme AI.") < out.index("I'm a 3rd-year EE student")
    assert COLD_INTERNSHIP_LINE in out and "I've attached my resume" in out
    assert "My CV is attached." not in out
    assert RESUME_SHARE_LINE not in out
    assert out.endswith("Thanks,\nBhavesh Sabnani")


def test_cold_body_replaces_company_summary_opener_with_following_line():
    raw = ("Hi Priya,\n\nAcme AI builds AI agents for recruiting teams. "
           "I built AssetFlow with 451 automated checks.\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw, company_text="Acme AI builds AI agents for recruiting teams.")
    assert f"{COLD_OPENING_PREFIX} Acme AI." in out
    assert "Acme AI builds AI agents" not in out
    assert "AssetFlow" in out


def test_cold_body_keeps_model_following_line_and_adds_internship_line_once():
    raw = ("Hi Priya,\n\nI've been following your work at Acme AI on your recruiting agents. "
           "I built AssetFlow with 451 automated checks.\n\n"
           + COLD_INTERNSHIP_LINE + "\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw)
    assert out.count(COLD_OPENING_PREFIX) == 1
    assert "I've been following your work at Acme AI on your recruiting agents." in out
    assert out.count(COLD_INTERNSHIP_LINE) == 1
    assert out.count("I've attached my resume") == 1
    assert "Happy to share more if this feels like a fit." in out


def test_gmail_alert_keeps_cv_attached_wording_not_cold_template():
    raw = ("Hi team,\n\nI built AssetFlow with 451 automated checks.\n\nThanks,\nBhavesh Sabnani")
    lead = _cold_lead(source="gmail-alert", lane="cold")
    out, _ = postprocess_body(raw, lead=lead, profile={}, ranked=[], attach_resume=True,
                              closer="Happy to take a small, well-scoped AI/ML task off your plate as a remote intern.")
    assert "My CV is attached." in out
    assert COLD_INTERNSHIP_LINE not in out
    assert COLD_OPENING_PREFIX not in out


def test_cold_prompt_has_new_template_and_attaches_resume():
    prof = load_profile()
    prompt = build_draft_prompt(_cold_lead(), prof)
    assert "Set attach_resume=true" in prompt
    assert "Set attach_resume=false" not in prompt
    assert RESUME_SHARE_LINE not in prompt
    assert f"{COLD_OPENING_PREFIX} Acme AI" in prompt
    assert "which taught me how to" in prompt
    assert PROJECT_STORY_TEMPLATE.split("{")[0].strip() in prompt   # "Recently, I worked on"
    assert COLD_INTERNSHIP_LINE in prompt


def test_cold_lint_accepts_new_template_with_attached_resume():
    prof = load_profile()
    body = (
        "Hi Joe,\n\n"
        f"I've been following your work at Goldbelly. {INTRO_LINE} "
        "Recently, I worked on VendorBridge, which taught me how to build an append-only double-entry AP ledger on "
        "PostgreSQL with row locks. Recently, I worked on AssetFlow, which taught me how to provision AWS "
        "infrastructure with Terraform.\n\n"
        "I'd be glad to pick up one concrete backend intern task and run with it.\n\n"
        f"{COLD_INTERNSHIP_LINE}\n\n"
        "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
        "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
        "Portfolio: https://bhaveshsabnani.tech\n\n"
        "Thanks,\nBhavesh Sabnani"
    )
    meta = {"kind": "cold", "role_title": "Backend intern", "greeting": "Hi Joe,", "featured_project": "VendorBridge",
            "recipient_email": "joe@goldbelly.com", "recipient_role": "CTO", "recipient_first": "Joe",
            "company": "Goldbelly"}
    errs = lint_structured(
        body, facts=load_facts(prof), jd_excerpt="Backend intern, PostgreSQL, AWS", tier=("email", 0, 500),
        job_title="Backend intern", mode="email", email_meta=meta, attach_resume=True,
        company_text="Goldbelly sells gift cards.", subject="Payment webhooks + backend intern")
    assert [e.code for e in errs if e.severity == "hard"] == []
    assert not any(e.code == "WEAK_OPENER" for e in errs)
    # the old resume-share-only variant is now a hard false-attachment style mismatch when resume is attached
    old_style = body.replace(COLD_INTERNSHIP_LINE, RESUME_SHARE_LINE)
    old_errs = lint_structured(
        old_style, facts=load_facts(prof), jd_excerpt="Backend intern, PostgreSQL, AWS", tier=("email", 0, 500),
        job_title="Backend intern", mode="email", email_meta=meta, attach_resume=True,
        company_text="Goldbelly sells gift cards.", subject="Payment webhooks + backend intern")
    assert "MISSING_ATTACHMENT_CLAIM" in {e.code for e in old_errs if e.severity == "hard"}
