"""Cold-email consistency: no hardcoded '(depends upon the company)' wording, placeholder roles never
leak into the opener, and the subject always names the same role area as the intro line / closer."""
from jobautomation import draft_rules as dr
from jobautomation.models import Lead
from jobautomation.prompts import build_draft_prompt


def _profile():
    from jobautomation.profile import load_profile
    return load_profile()


def test_both_mode_intro_has_no_depends_upon_company_phrase():
    both = dr.intro_line("backend", "both")
    assert both == ("I'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship, "
                    "or an onsite role for Summer 2027.")
    assert "depends upon the company" not in both
    for kind in dr.ROLE_PHRASES:
        assert "depends upon the company" not in dr.intro_line(kind, "both")
        assert "or an onsite role for Summer 2027." in dr.intro_line(kind, "both")


def test_has_valid_intro_accepts_new_and_legacy_wording():
    new = ("I'm a 3rd-year EE student at PEC Chandigarh looking for a remote AI internship, "
           "or an onsite role for Summer 2027.")
    legacy = ("I'm a 3rd-year EE student at PEC Chandigarh looking for a remote AI internship "
              "(depends upon the company), or an onsite role for Summer 2027.")
    assert dr.has_valid_intro(f"Hi team,\n\n{new} I build things.\n")
    assert dr.has_valid_intro(f"Hi team,\n\n{legacy} I build things.\n")


def test_india_prompt_has_no_depends_upon_company_phrase():
    lead = Lead(company="DesiCo", domain="desico.in", source="gullyhire", lane="cold", role="Backend Intern",
                contact_name="Asha Rao", raw_text="Backend intern, Bengaluru, India.")
    prompt = build_draft_prompt(lead, _profile())
    assert "depends upon the company" not in prompt
    assert dr.intro_line("backend", "both") in prompt


def test_placeholder_role_is_never_quoted_in_opener():
    assert dr.is_placeholder_role("YC company hiring now (cold internship pitch)")
    assert dr.is_placeholder_role("remote internship (post)")
    assert not dr.is_placeholder_role("Backend Intern")
    line = dr.cold_opening_line("OneFin", "YC company hiring now (cold internship pitch)", "ai")
    assert line == "Reaching out about a remote AI internship at OneFin."
    assert "cold internship pitch" not in line and "YC company" not in line


def test_placeholder_role_does_not_drive_role_classification():
    # a scraped label must not outvote the real post/site signals
    assert dr.classify_role_kind("YC company hiring now (cold internship pitch)",
                                 "Frontend Intern. React, Next.js, TypeScript, Tailwind.",
                                 "") == "frontend"


def test_align_subject_role_rewrites_mismatched_role_words():
    assert dr.align_subject_role("Backend infra for lending APIs", "ai", "OneFin") == "AI infra for lending APIs"
    assert dr.align_subject_role("ML intern: RAG and evals", "ai", "Clear Demand") == "AI intern: RAG and evals"
    assert dr.align_subject_role("AI/ML intern at OneFin", "ai", "OneFin") == "AI intern at OneFin"
    assert dr.align_subject_role("Software engineer intern", "ai", "X") == "AI engineer intern"
    assert dr.align_subject_role("Full Stack AI Intern at Byte Byte", "ai", "Byte Byte") == "AI Intern at Byte Byte"
    assert dr.align_subject_role("Remote backend intern for eval work", "ai", "X") == "Remote AI intern for eval work"
    # direct applications keep the exact role title in the subject
    assert dr.align_subject_role("Application: Software Engineering Intern", "ai", "X") == \
        "Application: Software Engineering Intern"
    assert dr.align_subject_role("AI intern at Acme", "backend", "Acme") == "Backend intern at Acme"
    assert dr.align_subject_role("Frontend intern", "fullstack", "X") == "Full-stack intern"


def test_align_subject_role_leaves_matching_company_and_modifiers_alone():
    # role word inside the company name is protected
    assert dr.align_subject_role("Backend intern at Acme AI", "backend", "Acme AI") == "Backend intern at Acme AI"
    assert dr.align_subject_role("AI intern for data pipelines", "ai", "X") == "AI intern for data pipelines"
    assert dr.align_subject_role("AI-powered backend intern", "backend", "X") == "AI-powered backend intern"
    assert dr.align_subject_role("Data Analyst Intern", "data", "X") == "Data Analyst Intern"
    assert dr.align_subject_role("Backend intern", "backend", "X") == "Backend intern"


def test_subject_role_kind_detection():
    assert dr.subject_role_kind("Backend infra for lending APIs", "OneFin") == "backend"
    assert dr.subject_role_kind("ML intern: RAG and evals", "Clear Demand") == "ai"
    assert dr.subject_role_kind("Backend intern at Acme AI", "Acme AI") == "backend"
    assert dr.subject_role_kind("Joining your team", "OneFin") == ""


def test_tier1_opener_quoting_technical_page_is_accepted_despite_site_text_overlap():
    snippet = ("ASPI note: clarification-seeking amplifies prompt-injection vulnerability in LLM agents "
               "because the agent reveals its system prompt when asked to clarify.")
    company_text = "Acme AI builds evaluation tooling. " + snippet
    opener = ("Read your ASPI note on how clarification-seeking amplifies prompt-injection vulnerability in LLM agents, "
              "which is close to the refusal failures I keep testing.")
    assert dr.opener_is_acceptable(opener, tier=1, company="Acme AI", company_text=company_text)
    # the same sentence is still rejected as a homepage-style summary when there is no Tier-1 artifact
    assert not dr.opener_is_acceptable(opener, tier=3, company="Acme AI", company_text=company_text)
    # postprocess must keep the Tier-1 opener (not replace it with the Tier-3 role line)
    tech_site = ("Acme AI builds evaluation tooling.\n\nTechnical page (https://acme.ai/blog/aspi-note):\n" + snippet)
    lead = Lead(company="Acme AI", domain="acme.ai", source="rss:tc", lane="cold", role="AI Intern",
                contact_name="Alex Chen", contact_first="Alex", contact_role="CTO", contact_email="alex@acme.ai",
                raw_text="AI intern for LLM evaluation tooling. FastAPI, RAG, evals.", site_text=tech_site)
    raw = (f"Hi Alex,\n\n{opener} I'm a 3rd-year EE student at PEC Chandigarh looking for a remote AI internship.\n\n"
           "In AuditLens, I built an MCP audit platform with pgvector RAG that cites evidence verbatim.\n\n"
           "Thanks,\nBhavesh Sabnani")
    out, _info = dr.postprocess_body(raw, lead=lead, attach_resume=True, role_title="AI Intern", role_kind="ai",
                                     company_text=tech_site)
    assert out.startswith("Hi Alex,\n\n" + opener)
    assert "Reaching out about" not in out


def test_postprocess_replaces_placeholder_opener_and_intro_wording():
    lead = Lead(company="OneFin", domain="onefin.in", source="yc", lane="cold",
                role="YC company hiring now (cold internship pitch)", contact_name="Abhash",
                raw_text="Shopify for Financial Services. Building a plug-and-play suite of APIs and lending tech stack.",
                site_text="OneFin LOS - Powered by AI Loan Origination System. AI-Powered Software.")
    body = ("Hi Abhash,\n\nReaching out about the YC company hiring now (cold internship pitch) role at OneFin. "
            "Building a plug-and-play suite of APIs for lending is a complex infra problem. "
            "I'm a 3rd-year EE student at PEC Chandigarh looking for a remote AI internship (depends upon the company), "
            "or an onsite role for Summer 2027. "
            "In VendorBridge, I built a double-entry ledger with row locks.\n\n"
            "Thanks,\nBhavesh Sabnani")
    out, info = dr.postprocess_body(body, lead=lead, attach_resume=True,
                                    role_title=lead.role, role_kind="ai",
                                    company_text=lead.site_text)
    assert "cold internship pitch" not in out
    assert "depends upon the company" not in out
    assert dr.intro_line("ai", "both") in out
    assert out.startswith("Hi Abhash,\n\nReaching out about a remote AI internship at OneFin.")
