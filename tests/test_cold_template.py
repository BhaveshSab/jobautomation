"""Cold-email template tests (updated Dec 29 review): every cold email
  * opens STRAIGHT with the role/problem ("I'm applying for the <role> role at <Company>.") - no fake-flattery
    "I've been following your work..." opener and no summary of what the company sells/builds
  * tells projects with varied, impact-first stems - never the copy-pasted "Recently, I worked on X, which taught
    me how to Y." mad-lib
  * closes with the single attached-resume line ("I've attached my resume. Happy to share more if this feels like
    a fit.") - no "I'm looking for an internship where I can grow and contribute to a team doing meaningful work."
  * always attaches the tailored resume PDF (no more resume-share-only cold emails).
"""
from __future__ import annotations

from jobautomation.autofill.qa_writer import lint_structured, load_facts
from jobautomation.draft_rules import (
    COLD_INTERNSHIP_LINE, COLD_OPENING_PREFIX, INTRO_LINE, PROJECT_STORY_TEMPLATE, RESUME_SHARE_LINE,
    cold_opening_line, has_valid_intro, postprocess_body,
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
    lead = _cold_lead(**{k: kw.pop(k) for k in list(kw) if k in (
        "company", "role", "source", "lane", "raw_text", "site_text",
        "contact_role", "contact_name", "contact_first", "contact_email")})
    out, info = postprocess_body(
        raw, lead=lead, profile={}, ranked=[], attach_resume=kw.pop("attach_resume", True),
        closer=kw.pop("closer", "I'd be glad to take a small, well-scoped prompt-injection or refusal-eval task as a remote intern. If someone else owns that area, pointing me there works too."),
        **kw)
    return out, info


def test_cold_body_opens_with_direct_role_line_and_has_resume_line():
    raw = ("Hi Priya,\n\nI'm writing about the AI intern role. "
           "I built AssetFlow with 451 automated checks.\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw, raw_text="Hiring an AI intern.")
    assert out.startswith("Hi Priya,\n\n")
    assert f"{COLD_OPENING_PREFIX} the AI Intern role at Acme AI." in out
    assert has_valid_intro(out)
    # sentence order: direct opener first, mandatory role-aware intro line right after it
    assert out.index(f"{COLD_OPENING_PREFIX} the AI Intern role at Acme AI.") < out.index("I'm a 3rd-year EE student")
    assert "I've been following your work" not in out
    # the redundant "I'm writing about the ... role." sentence is dropped when the opener is inserted
    assert "I'm writing about the AI intern role" not in out
    assert COLD_INTERNSHIP_LINE in out and "I've attached my resume" in out
    assert "grow and contribute" not in out and "meaningful work" not in out
    assert "My CV is attached." not in out
    assert RESUME_SHARE_LINE not in out
    assert out.endswith("Thanks,\nBhavesh Sabnani")


def test_cold_body_replaces_company_summary_opener_with_direct_role_line():
    raw = ("Hi Priya,\n\nAcme AI builds AI agents for recruiting teams. "
           "I built AssetFlow with 451 automated checks.\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw, raw_text="Hiring an AI intern.",
                          company_text="Acme AI builds AI agents for recruiting teams.")
    assert f"{COLD_OPENING_PREFIX} the AI Intern role at Acme AI." in out
    assert "Acme AI builds AI agents" not in out
    assert "AssetFlow" in out


def test_tier2_failure_mode_replaces_summary_when_jd_stack_exists():
    raw = ("Hi Priya,\n\nAcme AI builds AI agents for recruiting teams. "
           "I built AssetFlow with 451 automated checks.\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw, company_text="Acme AI builds AI agents for recruiting teams.")
    assert "Keeping LLM answers grounded" in out
    assert COLD_OPENING_PREFIX not in out
    assert "Acme AI builds AI agents" not in out
    assert "AssetFlow" in out


def test_cold_body_strips_fake_flattery_opener_and_adds_resume_line_once():
    raw = ("Hi Priya,\n\nI've been following your work at Acme AI, specifically your focus on AI agents for recruiting "
           "teams. I built AssetFlow with 451 automated checks.\n\n"
           + COLD_INTERNSHIP_LINE + "\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw, raw_text="Hiring an AI intern.")
    assert out.count(COLD_OPENING_PREFIX) == 1
    # fake-flattery / site-summary opener is removed and replaced with the direct role opener
    assert "I've been following your work" not in out
    assert "specifically your focus on AI agents" not in out
    assert f"{COLD_OPENING_PREFIX} the AI Intern role at Acme AI." in out
    assert out.count(COLD_INTERNSHIP_LINE) == 1
    assert out.count("I've attached my resume") == 1
    assert "Happy to share more if this feels like a fit." in out


def test_cold_body_rewrites_copy_pasted_project_stem_with_varied_stems():
    raw = ("Hi Priya,\n\nI'm applying for the AI Intern role at Acme AI.\n\n"
           "Recently, I worked on VendorBridge, which taught me how to build an append-only ledger with row locks. "
           "Recently, I worked on AssetFlow, which taught me how to provision AWS infrastructure with Terraform."
           "\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw)
    assert "Recently, I worked on" not in out
    assert "which taught me how to" not in out
    assert "I worked on VendorBridge, a Node + Postgres ledger ERP, where I built an append-only ledger with row locks." in out
    assert "For AssetFlow, a NestJS + Postgres asset ERP, I provisioned AWS infrastructure with Terraform." in out


def test_recruiter_closer_asks_directly_not_point_me_or_forward_resume():
    import jobautomation.draft_rules as dr
    opts = dict(dr.closer_options("non_engineering", "HR Executive", role_kind="fullstack"))
    assert opts, "recruiter closers expected"
    joined = " ".join(opts.values()).lower()
    assert "point me to who owns" not in joined and "forward my resume" not in joined
    assert "full-stack intern role" in joined
    assert any(k.startswith("recruiter_") for k in opts)
    # other non-engineering teams keep the routing ask but no longer ask to forward the resume
    sales = " ".join(dict(dr.closer_options("non_engineering", "Sales Manager", role_kind="fullstack")).values()).lower()
    assert "point me to who owns" in sales and "forward my resume" not in sales


def test_old_filler_closer_is_stripped_even_if_model_writes_it():
    raw = ("Hi Priya,\n\nI'm applying for the AI Intern role at Acme AI.\n\n"
           "I built AssetFlow with 451 automated checks.\n\n"
           "I'm looking for an internship where I can grow and contribute to a team doing meaningful work. "
           "I've attached my resume. Happy to share more if this feels like a fit.\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw)
    assert "grow and contribute" not in out and "meaningful work" not in out
    assert out.count("I've attached my resume") == 1


def test_gmail_alert_keeps_cv_attached_wording_not_cold_template():
    raw = ("Hi team,\n\nI built AssetFlow with 451 automated checks.\n\nThanks,\nBhavesh Sabnani")
    lead = _cold_lead(source="gmail-alert", lane="cold")
    out, _ = postprocess_body(raw, lead=lead, profile={}, ranked=[], attach_resume=True,
                              closer="I'd be glad to take a small, well-scoped backend task as a remote intern. If someone else owns that area, pointing me there works too.")
    assert "My CV is attached." in out
    assert COLD_INTERNSHIP_LINE not in out
    assert COLD_OPENING_PREFIX not in out


def test_cold_prompt_has_new_template_and_attaches_resume():
    prof = load_profile()
    prompt = build_draft_prompt(_cold_lead(), prof)
    assert "Set attach_resume=true" in prompt
    assert "Set attach_resume=false" not in prompt
    assert RESUME_SHARE_LINE not in prompt
    # 3-tier opener: this lead's JD mentions AI agents -> Tier 2 (real failure mode from the JD stack)
    assert "COLD OPENING — TIER 2" in prompt
    assert "Keeping LLM answers grounded" in prompt
    assert "OPENER HARD BANS (sentence 1)" in prompt and "listed on your site" in prompt
    assert "Recently, I worked on X, which taught me how to Y." in prompt   # shown only as banned
    assert "never merge two separate facts" in prompt
    assert "the 14 s row-verified S3 restore and the 451 automated checks are two separate facts" in prompt
    assert COLD_INTERNSHIP_LINE in prompt
    assert 'CLOSING LINE (cold emails, exact, verbatim): "I\'ve attached my resume.' in prompt


def test_cold_lint_accepts_new_template_with_attached_resume():
    prof = load_profile()
    body = (
        "Hi Joe,\n\n"
        f"I'm applying for the Backend intern role at Goldbelly. {INTRO_LINE} "
        "In VendorBridge, I built an append-only double-entry AP ledger on PostgreSQL with row locks so two payments "
        "can never post twice; 692 automated checks cover it. For AssetFlow, I set up one-command AWS backups with "
        "Terraform so a deleted record comes back in 14 s.\n\n"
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


def test_opener_tier_prefers_technical_page_then_failure_mode_then_honest_fallback():
    import jobautomation.draft_rules as dr
    # Tier 3: agency site with only marketing copy + recruiter post -> honest role-only opener
    helios = _cold_lead(company="Helios Tech Labs", role="full-stack intern", source="hr",
                        contact_role="HR Executive",
                        raw_text="HR Executive HIRING Finance/ BDM/ PROJECT COORDINATOR/ FULL STACK / MARKETING INTERNS",
                        site_text="Zoho Consultant & Software Development | Helios Tech Labs Services Website Development")
    assert dr.opener_tier(helios, helios.site_text, "fullstack")["tier"] == 3
    assert dr.cold_opening_line("Helios Tech Labs", "full-stack intern", "fullstack") == \
        "Reaching out about the full-stack intern role at Helios Tech Labs."
    # Tier 2: JD names the stack -> one real failure mode hint (never homepage copy)
    payflow = _cold_lead(company="Payflow", role="Backend Intern", source="rss:Inc42",
                         raw_text="Backend intern: Stripe webhook retries, Postgres order state, reconciliation.")
    t2 = dr.opener_tier(payflow, "Payflow helps teams manage billing.", "backend")
    assert t2["tier"] == 2 and "webhook" in t2["hint"].lower()
    # Tier 1: a fetched technical page in site_text wins over everything
    scale = _cold_lead(company="Scale AI", role="Backend Intern", source="rss:Inc42",
                       raw_text="Backend intern for LLM evaluation tooling.",
                       site_text="Scale AI builds AI data services.\n\nTechnical page (https://scale.com/blog/aspi-note):\n"
                                 "ASPI note: clarification-seeking shifts prompt-injection risk in LLM agents; measured on "
                                 "a 153-row benchmark with a refusal-versus-unsafe-tool-call trade-off.")
    t1 = dr.opener_tier(scale, scale.site_text, "ai")
    assert t1["tier"] == 1 and t1["tech_url"] == "https://scale.com/blog/aspi-note"
    # a /careers page is NOT a technical artifact
    careers = _cold_lead(company="X", role="Backend Intern", raw_text="backend intern",
                         site_text="X builds things.\n\nTechnical page (https://x.com/careers):\n" + "Open roles " * 30)
    assert dr.technical_artifact(careers.site_text) == ("", "")


def test_tier3_replaces_unsupported_personalized_opener_with_honest_role_line():
    raw = ("Hi Kanika,\n\nI noticed on your site that Helios Tech Labs offers custom software development and Zoho "
           "ecosystem integrations. I'm a 3rd-year EE student at PEC Chandigarh looking for a remote full-stack internship."
           "\n\nI built a Node.js and React 19 ERP with a row-locked double-entry ledger.\n\n"
           "You're hiring for the full-stack intern role, so I'd love to be considered for it.\n"
           "I've attached my resume. Happy to share more if this feels like a fit.\n\nThanks,\nBhavesh Sabnani")
    lead = _cold_lead(company="Helios Tech Labs", role="full-stack intern", source="hr", contact_role="HR Executive",
                      raw_text="HR Executive HIRING ... FULL STACK ...",
                      site_text="Zoho Consultant & Software Development | Services")
    out, _ = postprocess_body(raw, lead=lead, profile={}, ranked=[], attach_resume=True,
                              role_title="full-stack intern", role_kind="fullstack")
    assert "Reaching out about the full-stack intern role at Helios Tech Labs." in out
    assert "I noticed on your site" not in out and "Zoho ecosystem integrations" not in out


def test_tier1_keeps_concrete_technical_opener_from_fetched_page():
    raw = ("Hi Alex,\n\nRead your ASPI note on how clarification-seeking shifts prompt-injection risk in LLM agents, "
           "which is close to the refusal failures I have been testing against. "
           "I'm a 3rd-year EE student at PEC Chandigarh looking for a remote AI internship.\n\n"
           "In AuditLens, I built 17 prompt-injection cases so wrong non-refusals stay at 0. "
           "In CueBolt, I added intent and UI fencing that blocked 3 queued clicks with 0 stray clicks.\n\n"
           "Happy to dig into one specific issue on your stack and show my work.\n"
           "I've attached my resume. Happy to share more if this feels like a fit.\n\nThanks,\nBhavesh Sabnani")
    lead = _cold_lead(company="Scale AI", role="AI Intern", source="rss:Inc42", contact_role="CTO",
                      raw_text="AI intern for LLM evaluation tooling.",
                      site_text="Scale AI builds AI data services.\n\nTechnical page (https://scale.ai/blog/aspi-note):\n"
                                "ASPI note: clarification-seeking shifts prompt-injection risk in LLM agents, measured "
                                "on a 153-row benchmark with a refusal-versus-unsafe-tool-call trade-off.")
    out, _ = postprocess_body(raw, lead=lead, profile={}, ranked=[], attach_resume=True,
                              role_title="AI Intern", role_kind="ai")
    assert out.split("\n\n")[1].startswith("Read your ASPI note on how clarification-seeking shifts prompt-injection risk")
    assert "Reaching out about" not in out
    # new cold-email guidelines: no AI/ML, no off your plate, cause-first AuditLens, project context, CueBolt mid-stream
    assert "AI/ML" not in out and "off your plate" not in out
    assert "refusal gate and verbatim citations keep wrong non-refusals at 0" in out
    assert "I built 17 prompt-injection test cases so wrong non-refusals" not in out
    assert "AuditLens is a FastAPI + pgvector audit platform" in out
    assert "CueBolt, a TypeScript computer-use agent" in out
    assert "queued clicks mid-stream" in out
    assert out.count("Happy to ") <= 1


def test_cold_dedupes_double_happy_to_and_removes_ai_ml_task():
    raw = ("Hi Alex,\n\nI'm applying for the AI Intern role at Acme AI. "
           "In AuditLens, I built 17 prompt-injection test cases so wrong non-refusals stay at 0 across 153 rows.\n\n"
           "Happy to take a small, well-scoped AI/ML task off your plate as a remote intern. "
           "Happy to share more if this feels like a fit.\n\nThanks,\nBhavesh Sabnani")
    out, _ = _postprocess(raw, raw_text="Hiring an AI intern for LLM evals.")
    assert "AI/ML" not in out and "off your plate" not in out
    assert out.count("Happy to ") <= 1
    assert "refusal gate and verbatim citations" in out
    assert "AuditLens, a FastAPI + pgvector audit platform" in out or "AuditLens is a FastAPI + pgvector audit platform" in out
