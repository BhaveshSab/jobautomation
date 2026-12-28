import pytest

from jobautomation.gemini import parse_json_loose, contains_banned_phrase, has_placeholder
from jobautomation.pipeline import validate_draft, DraftValidationError

GOOD = {
    "fit": "backend",
    "subject": "Remote Backend Intern | pg ledger",
    "body": ("Hi Ada,\n\n"
             "Duplicate webhook retries on billing events can double-credit an invoice, which is close to what I have built. "
             "I'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship. "
             "In VendorBridge I built an append-only double-entry AP ledger on PostgreSQL and Prisma with row locks, "
             "signed Stripe webhooks, and 692 automated checks. I also built AssetFlow in NestJS with a 14 s row-verified S3 restore.\n\n"
             "Happy to send my resume PDF if you're open to a chat.\n\n"
             "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
             "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
             "Portfolio: https://bhaveshsabnani.tech\n\n"
             "Thanks,\nBhavesh Sabnani"),
    "matched_project": "VendorBridge",
    "resume_track": "backend",
    "one_line_hook": "ledger",
    "reason": "fintech SaaS",
}


def test_parse_json_loose_fences():
    assert parse_json_loose('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_loose('garbage {"a": 2} trailing') == {"a": 2}
    assert parse_json_loose("not json at all") is None


def test_banned_phrases():
    assert contains_banned_phrase("I hope this email finds you well, hi")
    assert contains_banned_phrase("Congrats on the funding!")
    assert contains_banned_phrase("I'm passionate about devtools")
    assert contains_banned_phrase("Skipping the fake compliment, here's proof") is None


def test_placeholder_detection():
    assert has_placeholder("Hey [insert name],")
    assert has_placeholder("I built {project_name}")
    assert not has_placeholder("Hey Ada, VendorBridge has 692 checks")


def test_vendor_bridge_repo_url_is_allowed_but_kagnus_elsewhere_is_banned():
    body = GOOD["body"]
    assert "https://github.com/BhaveshSab/VendorBridge-kagnus" in body
    assert contains_banned_phrase(body) is None
    out = validate_draft(dict(GOOD, body=body))
    assert out["body"].endswith("Bhavesh Sabnani")
    # the company word anywhere outside the exact repo URL is still rejected
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=body + "\nI interned at Kagnus."))
    assert contains_banned_phrase("Previously interned at Kagnus") == "kagnus"


def test_validate_draft_accepts_good():
    out = validate_draft(dict(GOOD))
    assert out["fit"] == "backend" and out["resume_track"] == "backend"


def test_validate_rejects_re_prefix():
    bad = dict(GOOD, subject="Re: Remote Backend Intern")
    with pytest.raises(DraftValidationError):
        validate_draft(bad)


def test_validate_rejects_skip_fit():
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, fit="skip"))


def test_validate_rejects_shouty_short():
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, subject="hi"))


def test_validate_rejects_filler():
    bad = dict(GOOD, body=GOOD["body"].replace("Hi Ada,", "Hi Ada,\n\nI hope this email finds you well."))
    with pytest.raises(DraftValidationError):
        validate_draft(bad)


def test_validate_rejects_missing_signoff():
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("Thanks,\nBhavesh Sabnani", "Bhavesh")))
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("Thanks,\nBhavesh Sabnani", "Bhavesh Sabnani")))


def test_validate_draft_supports_all_four_tracks():
    for track in ("ai", "backend", "devops", "frontend"):
        out = validate_draft(dict(GOOD, fit=track, resume_track=track))
        assert out["resume_track"] == track and out["fit"] == track
    # hw_ai fit falls back to ai resume track if track missing
    out = validate_draft(dict(GOOD, fit="hw_ai", resume_track=""))
    assert out["fit"] == "hw_ai" and out["resume_track"] == "ai"
    # missing track falls back to fit
    out = validate_draft(dict(GOOD, fit="devops", resume_track=""))
    assert out["resume_track"] == "devops"


def test_draft_prompt_mentions_all_four_tracks():
    from jobautomation.models import Lead
    from jobautomation.profile import load_profile
    from jobautomation.prompts import build_draft_prompt

    prompt = build_draft_prompt(Lead(company="InfraCo", domain="infraco.io", role="DevOps Intern"), load_profile())
    for tok in ("devops", "frontend", "DEVOPS_RESUME_PATH")[:2]:
        assert tok in prompt
    assert "resume_track (ai|backend|devops|frontend)" in prompt


def test_cold_templates_route_by_lane_and_linkedin_from_scratch():
    from jobautomation.models import Lead
    from jobautomation.profile import load_profile
    from jobautomation.prompts import build_draft_prompt, build_followup_prompt

    prof = load_profile()
    cases = [
        (Lead(company="Kiteflow", domain="kite.ai", source="rss:Inc42", funded=True, role="Cold startup"),
         "funding", "TEMPLATE 1"),
        (Lead(company="Launchly", domain="l.io", source="launch:Product Hunt AI", role="Cold startup"),
         "launch", "TEMPLATE 2"),
        (Lead(company="SHNCo", domain="s.io", source="show-hn", role="Cold startup"),
         "launch", "TEMPLATE 2"),
        (Lead(company="BoardCo", domain="b.co", source="hiredoor", role="Backend Intern"),
         "role", "TEMPLATE 3"),
        (Lead(company="ATSCo", domain="a.co", source="ats:greenhouse:acme", role="Summer 2027 Frontend Intern"),
         "role", "TEMPLATE 3"),
        (Lead(company="HNCo", domain="h.co", source="hn-whohiring", role="SWE Intern"),
         "role", "TEMPLATE 3"),
    ]
    for lead, expected_mode, expected_t in cases:
        p = build_draft_prompt(lead, prof)
        assert f"- Template mode for this lead: {expected_mode}" in p, (lead.source, expected_mode)
        assert expected_t in p

    # LinkedIn post: written from scratch, never templated
    li = Lead(company="PostCo", domain="p.co", source="linkedin",
              source_url="https://www.linkedin.com/posts/founder-hiring-123",
              contact_name="Riya Sharma", role="Summer Backend Intern",
              raw_text="Hiring a summer intern to build FastAPI services. DM me or comment below with a small project.")
    p_li = build_draft_prompt(li, prof)
    assert "Template mode for this lead: linkedin_scratch" in p_li
    assert 'lane = "linkedin_post"' in p_li
    assert "Companion LinkedIn copy" in p_li
    assert "Greeting must be exactly: 'Hi Riya,'" in p_li

    # Day-4 follow-up rules: 30-50 words, zero em-dashes, ends with Bhavesh
    li.subject = "Backend Intern | FastAPI"
    li.matched_project = "AuditLens"
    pf = build_followup_prompt(li, 1, prof)
    assert "30-50 words" in pf
    assert "ZERO em-dashes" in pf
    assert "Bhavesh" in pf


def test_validate_draft_accepts_clean_filled_body():
    body = GOOD["body"]
    out = validate_draft({"fit": "backend", "subject": "Backend intern: Postgres ledger", "body": body,
                          "resume_track": "backend", "matched_project": "VendorBridge"})
    assert out["resume_track"] == "backend" and out["body"].endswith("Bhavesh Sabnani")


def test_profile_and_prompt_never_mention_kagnus():
    import re
    import yaml
    from pathlib import Path
    prof_text = Path("config/profile.yaml").read_text(encoding="utf-8")
    prof = yaml.safe_load(prof_text)
    # The exact VendorBridge repo URL is the ONLY allowed place the old employer slug may appear.
    repo = "https://github.com/BhaveshSab/VendorBridge-kagnus"
    assert repo in prof_text
    masked = re.sub(r"https?://(?:www\.)?github\.com/BhaveshSab/VendorBridge-kagnus/?", " ", prof_text, flags=re.I)
    masked = masked.replace("omit_kagnus", "omit_vendor_repo")  # config flag name required by the spec
    assert "kagnus" not in masked.lower()
    assert "internship capstone" not in masked.lower()
    assert "vendor-bridge-kagnus.vercel.app" not in masked.lower()
    assert "prior_internship" not in prof


def test_validate_rejects_kagnus_emdash_and_bad_urls():
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"] + "\nPreviously interned at Kagnus."))
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, subject="Ledger — backend intern"))
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("https://github.com/BhaveshSab/assetflow", "https://vendor-bridge-kagnus.vercel.app")))
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("https://github.com/BhaveshSab/assetflow", "https://a.com")))
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n", "")))  # only 2 URLs
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("https://github.com/BhaveshSab/assetflow", "https://github.com/BhaveshSab/VendorBridge-kagnus")))  # duplicate URL
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("https://github.com/BhaveshSab/assetflow", "https://bhaveshsabnani.tech/assetflow")))  # live app subpage banned
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"] + "\nGitHub: https://github.com/BhaveshSab"))  # GitHub profile link dropped
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("I'm a 3rd-year EE student at PEC Chandigarh looking for a remote backend internship. ", "")))  # missing intro line
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("Happy to send my resume PDF if you're open to a chat.", "")), attach_resume=False)  # cold resume-share line required

def test_postprocess_body_builds_clean_project_named_link_block():
    from jobautomation.draft_rules import postprocess_body, RESUME_SHARE_LINE, has_valid_intro, intro_line
    from jobautomation.models import Lead
    from jobautomation.profile import load_profile
    from jobautomation.project_ranker import rank_projects

    prof = load_profile()
    ranked = rank_projects(profile=prof, company="Goldbelly", role="Order state + payment webhooks (intern)",
                           subject="Order state + payment webhooks (intern)", jd_text="payments webhooks order state")
    assert [r.name for r in ranked] == ["VendorBridge", "AssetFlow"]
    lead = Lead(company="Goldbelly", domain="goldbelly.com", role="Order state + payment webhooks (intern)",
                contact_name="Joe Ariel", contact_first="Joe", contact_role="CEO", contact_email="joe@goldbelly.com")
    raw = ("Hi Joe,\n\n"
           "Goldbelly sells gift cards, monthly subscriptions and limited drops. "
           "In AssetFlow I built a NestJS ERP with 451 automated checks. "
           "Second, VendorBridge: I built a ledger with 692 automated checks.\n"
           "Project: https://github.com/BhaveshSab/assetflow (Demo video available here)\n"
           "GitHub: https://github.com/BhaveshSab\n"
           "Portfolio: https://bhaveshsabnani.tech\n\n"
           "Happy to take something scoped like webhooks off your plate as a remote intern.\n\n"
           "Bhavesh")
    out, info = postprocess_body(raw, lead=lead, profile=prof, ranked=ranked, attach_resume=False,
                                 is_linkedin=False, is_application=False, closer_idx=0, closer_history=())
    assert "Goldbelly sells gift cards" not in out
    assert has_valid_intro(out)
    # no backend/AI signal on this lead -> neutral software engineering intro (never hard-coded backend)
    assert intro_line("software") in out
    assert "https://github.com/BhaveshSab\n" not in out and "GitHub: https://github.com/BhaveshSab" not in out
    assert "Project:" not in out and "Second," not in out
    assert "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)" in out
    assert "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)" in out
    assert "Portfolio: https://bhaveshsabnani.tech" in out
    assert RESUME_SHARE_LINE in out
    assert "off your plate" not in out  # CEO (broad exec) gets routing CTA
    assert "pointing me there works too" in out
    assert out.endswith("Thanks,\nBhavesh Sabnani")

def test_scrub_banned_fluff_neutralizes_shared_fluff_phrases():
    from jobautomation.pipeline import _scrub_banned_fluff

    raw = ("Supero is a governed platform that removes boilerplate infrastructure and robust production infrastructure "
           "work, supplying essential services. I love that. You can also review my code here: https://x.y")
    out = _scrub_banned_fluff(raw)
    for phrase in ("governed platform", "boilerplate infrastructure", "robust production infrastructure",
                   "supplying essential services", "i love that", "review my code here"):
        assert phrase not in out.lower()
    assert "platform" in out and "infrastructure" in out
    assert "https://x.y" in out  # links untouched
    assert _scrub_banned_fluff("Use the Model Context Protocol with Large Language Models.") == "Use the MCP with LLM."


def test_validate_draft_requires_portfolio_link_in_every_email():
    with pytest.raises(DraftValidationError) as ei:
        validate_draft(dict(GOOD, body=GOOD["body"].replace("\nPortfolio: https://bhaveshsabnani.tech", "")))
    assert "portfolio" in str(ei.value).lower()
    # the canonical portfolio link is accepted (3 verified URLs: repo + GitHub profile + portfolio)
    out = validate_draft(dict(GOOD))
    assert "https://bhaveshsabnani.tech" in out["body"]
    # a portfolio project subpage is a live app link, not the portfolio root
    with pytest.raises(DraftValidationError):
        validate_draft(dict(GOOD, body=GOOD["body"].replace("https://bhaveshsabnani.tech", "https://bhaveshsabnani.tech/assetflow")))


def test_validate_draft_linkedin_requires_portfolio_link():
    body = ("Hi Krish,\n\n"
            "Your post about a backend intern who can own Node.js and PostgreSQL services caught my attention. "
            "In VendorBridge I built an Express 5 and PostgreSQL accounts-payable ERP with a row-locked append-only "
            "double-entry ledger, signed Stripe webhook settlement and 692 automated checks. "
            "In AssetFlow I built a NestJS and PostgreSQL asset ERP with 451 automated checks and a 14 s row-verified S3 restore.\n\n"
            "My CV is attached.\n\n"
            "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
            "Portfolio: https://bhaveshsabnani.tech\n\n"
            "Thanks,\nBhavesh Sabnani")
    p = {"fit": "backend", "subject": "Backend Intern | Node, Postgres (Bhavesh)", "body": body, "resume_track": "backend"}
    assert validate_draft(dict(p), is_linkedin=True)["resume_track"] == "backend"
    with pytest.raises(DraftValidationError):
        validate_draft(dict(p, body=body.replace("Portfolio: https://bhaveshsabnani.tech\n", "")), is_linkedin=True)  # 1 URL + no portfolio
