import pytest

from jobautomation.gemini import parse_json_loose, contains_banned_phrase, has_placeholder
from jobautomation.pipeline import validate_draft, DraftValidationError

GOOD = {
    "fit": "backend",
    "subject": "Remote Backend Intern | pg ledger",
    "body": ("Hey Ada,\n\nSkipping the fake compliment about your site. I'm Bhavesh, 3rd-year B.Tech at "
             "PEC Chandigarh, building ledgers where race conditions aren't acceptable. Looking for a "
             "remote backend internship.\n\nVendorBridge: append-only double-entry AP ledger on "
             "PostgreSQL/Prisma, row-locked approvals, 692 automated checks. AssetFlow: NestJS + BullMQ "
             "outbox, 451 checks, 14s row-verified S3 restore.\n\nHave a flaky migration in your backlog? "
             "Happy to PR a fix first.\n\nBest,\nBhavesh"),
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
    bad = dict(GOOD, body=GOOD["body"].replace("Skipping the fake compliment about your site.",
                                               "I hope this email finds you well."))
    with pytest.raises(DraftValidationError):
        validate_draft(bad)


def test_validate_rejects_missing_signoff():
    bad = dict(GOOD, body=GOOD["body"].replace("Bhavesh", "B."))
    with pytest.raises(DraftValidationError):
        validate_draft(bad)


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
