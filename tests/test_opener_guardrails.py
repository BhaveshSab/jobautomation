"""Hard lint rules for opener metric bleed, project repo URLs, repeated stems and subject names."""
from __future__ import annotations

from jobautomation.autofill.qa_writer import lint_structured, load_facts
from jobautomation.draft_rules import COLD_INTERNSHIP_LINE, INTRO_LINE
from jobautomation.profile import load_profile
from jobautomation.prompts import build_draft_prompt
from jobautomation.models import Lead

PROF = load_profile()
FACTS = load_facts(PROF)

GOOD_BODY = (
    "Hi Alex,\n\n"
    "Read Scale's ASPI note on how clarification-seeking shifts prompt-injection risk in LLM agents, "
    "which is close to the refusal failures I've been testing against. "
    f"{INTRO_LINE}\n\n"
    "- AuditLens (https://github.com/BhaveshSab/auditlens): FastAPI + pgvector audit platform where a "
    "refusal gate and verbatim citations kept wrong non-refusals at 0 across 17 prompt-injection cases "
    "(153 rows) in a 62-case synthetic harness.\n"
    "- CueBolt (https://github.com/BhaveshSab/cuebolt): TypeScript computer-use agent with intent and "
    "UI fencing that blocked 3 queued clicks mid-stream with 0 stray clicks.\n\n"
    "I'd be glad to help expand prompt-injection or refusal evals as a remote intern. "
    "If someone else owns that area, pointing me there works too.\n\n"
    f"{COLD_INTERNSHIP_LINE}\n\n"
    "Portfolio: https://bhaveshsabnani.tech\n\n"
    "Thanks,\nBhavesh Sabnani"
)
META = {"kind": "cold", "role_title": "AI Intern", "greeting": "Hi Alex,",
        "featured_project": "AuditLens", "recipient_email": "alex@scale.com",
        "recipient_role": "engineering", "recipient_first": "Alex", "company": "Scale AI"}
JD = "AI Intern for prompt-injection evals, refusal gates, LLM agents and computer-use agents."


def _codes(body=GOOD_BODY, subject="Prompt-injection & refusal-gate evals (AI Intern)"):
    errs = lint_structured(
        body, facts=FACTS, jd_excerpt=JD, tier=("email", 0, 500), job_title="AI Intern",
        mode="email", email_meta=META, attach_resume=True,
        company_text="Scale AI builds AI systems.", subject=subject)
    return [e.code for e in errs if e.severity == "hard"], errs


def test_good_scale_draft_has_no_hard_errors():
    hard, errs = _codes()
    assert hard == [], [e.to_dict() for e in errs]


def test_opener_metric_bleed_is_hard_and_exempt_when_project_named():
    leak = GOOD_BODY.replace(
        "Read Scale's ASPI note on how clarification-seeking shifts prompt-injection risk in LLM agents, "
        "which is close to the refusal failures I've been testing against.",
        "Clarification-seeking shifts prompt-injection risk in LLM agents, measured on a 153-row "
        "benchmark with a refusal-versus-unsafe-tool-use classifier.")
    hard, _ = _codes(leak)
    assert "OPENER_METRIC_BLEED" in hard
    own = GOOD_BODY.replace(
        "Read Scale's ASPI note on how clarification-seeking shifts prompt-injection risk in LLM agents, "
        "which is close to the refusal failures I've been testing against.",
        "In AuditLens, 17 prompt-injection cases keep wrong non-refusals at 0, close to Scale's ASPI note.")
    hard2, _ = _codes(own)
    assert "OPENER_METRIC_BLEED" not in hard2


def test_missing_project_repo_url_and_bare_profile_are_hard():
    missing = GOOD_BODY.replace(" (https://github.com/BhaveshSab/auditlens)", "")
    hard, _ = _codes(missing)
    assert "MISSING_PROJECT_REPO_URL" in hard
    bare = GOOD_BODY.replace("Portfolio: https://bhaveshsabnani.tech",
                             "GitHub: https://github.com/BhaveshSab\nPortfolio: https://bhaveshsabnani.tech")
    hard2, _ = _codes(bare)
    assert "REDUNDANT_PROFILE_LINK" in hard2


def test_repeated_stem_duplicate_word_and_subject_project_are_hard():
    rep = GOOD_BODY.replace(
        "I'd be glad to help expand prompt-injection or refusal evals as a remote intern. "
        "If someone else owns that area, pointing me there works too.",
        "Recently, I worked on an evals pipeline. Recently, I worked on a refusal gate.")
    hard, _ = _codes(rep)
    assert "REPEATED_SENTENCE_STEM" in hard
    dup = GOOD_BODY.replace("with intent and UI fencing that blocked",
                            "with intent and UI fencing fenced that blocked")
    hard2, _ = _codes(dup)
    assert "DUPLICATE_WORD_GUARD" in hard2
    hard3, _ = _codes(subject="AuditLens evals (AI Intern)")
    assert "INTERNAL_PROJECT_IN_SUBJECT" in hard3


def test_prompt_carries_opener_source_and_metric_bleed_rules():
    lead = Lead(company="Scale AI", domain="scale.com", source="rss:Inc42", role="AI Intern",
                contact_name="Alex", contact_role="engineering",
                raw_text="AI intern for LLM evaluation tooling.",
                site_text="Scale AI builds AI data services.\n\nTechnical page (https://scale.com/blog/aspi-note):\n"
                          "ASPI note: clarification-seeking shifts prompt-injection risk in LLM agents.",
                lane="cold")
    p = build_draft_prompt(lead, PROF)
    assert "OPENER METRIC" in p
    assert "actually read" in p or "what you read" in p


def test_email_name_mismatch_flags_foreign_greeting():
    meta = dict(META, recipient_email="priya.shah@acme.com", recipient_first="Priya",
                greeting="Hi Jordan,")
    body = GOOD_BODY.replace("Hi Alex,", "Hi Jordan,")
    hard, _ = _codes(body, subject="Prompt-injection & refusal-gate evals (AI Intern)")
    errs = lint_structured(
        body, facts=FACTS, jd_excerpt=JD, tier=("email", 0, 500), job_title="AI Intern",
        mode="email", email_meta=meta, attach_resume=True,
        company_text="Scale AI builds AI systems.", subject="Prompt-injection & refusal-gate evals (AI Intern)")
    codes = [e.code for e in errs]
    assert "EMAIL_NAME_MISMATCH" in codes
    # greeting that actually matches the local-part passes cleanly
    ok_body = GOOD_BODY.replace("Hi Alex,", "Hi Priya,")
    errs_ok = lint_structured(
        ok_body, facts=FACTS, jd_excerpt=JD, tier=("email", 0, 500), job_title="AI Intern",
        mode="email", email_meta=meta, attach_resume=True,
        company_text="Scale AI builds AI systems.", subject="Prompt-injection & refusal-gate evals (AI Intern)")
    assert "EMAIL_NAME_MISMATCH" not in [e.code for e in errs_ok]


def test_role_keyword_mismatch_only_on_first_person_family_claims():
    meta = dict(META, role_title="Backend Engineer Intern", greeting="Hi Alex,")
    jd_be = "Backend Engineer Intern for our Node.js and PostgreSQL billing pipeline."

    def _codes_for(body):
        errs = lint_structured(
            body, facts=FACTS, jd_excerpt=jd_be, tier=("email", 0, 500), job_title="Backend Engineer Intern",
            mode="email", email_meta=meta, attach_resume=True,
            company_text="Acme builds billing software.", subject="Backend intern: Node + PG")
        return [e.code for e in errs]

    # the blessed good body (backend lane) never trips it
    assert "ROLE_KEYWORD_MISMATCH" not in _codes_for(GOOD_BODY)
    # an explicit identity claim for a different family does trip it
    bad = GOOD_BODY.replace("Hi Alex,\n\n", "Hi Alex,\n\nAs a frontend developer, I ship fast UIs. ")
    assert "ROLE_KEYWORD_MISMATCH" in _codes_for(bad)
    assert "ROLE_KEYWORD_MISMATCH" not in _codes_for(
        GOOD_BODY + "\n\nThe stack mentions Terraform state backends for restore drills.")


def test_terraform_backup_fluff_is_style_and_precise():
    fluff = GOOD_BODY.replace("UI fencing that blocked", "UI fencing with Terraform backups that blocked")
    errs = lint_structured(
        fluff, facts=FACTS, jd_excerpt=JD, tier=("email", 0, 500), job_title="AI Intern",
        mode="email", email_meta=META, attach_resume=True,
        company_text="Scale AI builds AI systems.", subject="Prompt-injection & refusal-gate evals (AI Intern)")
    by_code = {e.code: e for e in errs}
    assert "TERRAFORM_BACKUP" in by_code
    assert by_code["TERRAFORM_BACKUP"].severity == "style"
    # plain "Terraform on AWS EC2" (the real AssetFlow deployment detail) is NOT the fluff phrase
    real = GOOD_BODY.replace("UI fencing that blocked", "UI fencing deployed with Terraform on AWS that blocked")
    errs_real = lint_structured(
        real, facts=FACTS, jd_excerpt=JD, tier=("email", 0, 500), job_title="AI Intern",
        mode="email", email_meta=META, attach_resume=True,
        company_text="Scale AI builds AI systems.", subject="Prompt-injection & refusal-gate evals (AI Intern)")
    assert "TERRAFORM_BACKUP" not in [e.code for e in errs_real]


def test_availability_remote_onsite_mismatch_warns():
    onsite_jd = "Backend Engineer Intern. 100% onsite in Bengaluru, no remote, Mon–Fri."
    errs = lint_structured(
        GOOD_BODY, facts=FACTS, jd_excerpt=onsite_jd, tier=("email", 0, 500), job_title="Backend Engineer Intern",
        mode="email", email_meta=dict(META, role_title="Backend Engineer Intern"), attach_resume=True,
        company_text="Acme is onsite-only.", subject="Backend intern: NestJS + PG")
    codes = [e.code for e in errs]
    assert "AVAILABILITY_REMOTE_ONSITE_MISMATCH" in codes
    sev = {e.code: e.severity for e in errs}["AVAILABILITY_REMOTE_ONSITE_MISMATCH"]
    assert sev == "warn"
    # the standard remote JD does not warn
    errs_ok = lint_structured(
        GOOD_BODY, facts=FACTS, jd_excerpt=JD, tier=("email", 0, 500), job_title="AI Intern",
        mode="email", email_meta=META, attach_resume=True,
        company_text="Scale AI builds AI systems.", subject="Prompt-injection & refusal-gate evals (AI Intern)")
    assert "AVAILABILITY_REMOTE_ONSITE_MISMATCH" not in [e.code for e in errs_ok]


def test_draft_prompt_keeps_static_prefix_before_dynamic_target_data():
    """DeepSeek/OpenAI prefix caching: the byte-stable system+rules block must come first;
    <target_data> (the only per-lead-varying part) may only appear after it."""
    lead = Lead(company="Scale AI", domain="scale.com", source="rss:Inc42", role="AI Intern",
                contact_name="Alex", contact_role="engineering",
                raw_text="AI intern for LLM evaluation tooling.",
                site_text="Scale AI builds AI data services.",
                lane="cold")
    p = build_draft_prompt(lead, PROF)
    sys_pos = p.find("You write concise, human-sounding outreach emails")
    dyn_pos = p.find("<target_data>")
    assert sys_pos != -1 and dyn_pos != -1
    assert sys_pos < dyn_pos
    from jobautomation.prompts import DRAFT_SYSTEM_PROMPT_COMPACT
    assert p.startswith(DRAFT_SYSTEM_PROMPT_COMPACT)
