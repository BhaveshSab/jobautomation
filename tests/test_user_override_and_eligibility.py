"""Config-driven discovery eligibility + explicit user overrides on pasted / zero-JD posts.

Covers:
  1. pasted zero-JD founder post + "ask them for remote AI intern available" -> draft names "AI Intern"
     and asks about remote availability as a question (never asserts the role is remote);
  2. strictly onsite JD claiming "your remote role" -> AVAILABILITY_REMOTE_ONSITE_MISMATCH hard error,
     while the question form ("Would you be open to a remote arrangement?") passes;
  3. discovery filters follow config (ELIGIBLE_REGIONS / PREFERRED_WORK_MODES / ELIGIBLE_TIMEZONES),
     with no hardcoded India/remote preference blocking a non-India buyer;
  4. DeepSeek static-prefix-cache ordering intact: the user instruction block sits AFTER the static
     system prefix and does not disturb <target_data> ordering.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from jobautomation import draft_rules as dr
from jobautomation import eligibility
from jobautomation.models import Lead

AMBITIO_POST = (
    "Hiring a AI Intern to work directly with me & Dhruv (https://www.linkedin.com/in/dhruv-kaushik-88947a193/) "
    "at Ambitio (https://www.linkedin.com/company/ambitio-club/). You'd mostly work on AIRA, our AI agent. "
    "There's no JD. Email me at dk@ambitio.in and tell me what you've built. Instinct reads every email first. "
    "Get past it, and I'll read yours myself."
)
AMBITIO_MSG = AMBITIO_POST + "\nask them for remote AI intern available"

ONSITE_POST = (
    "Backend Intern at OnsiteCo. This is an on-site only role in Bengaluru; you will work from the office "
    "5 days a week. Apply by emailing jobs@onsiteco.in with your resume."
)
GOOD_ONSITE_BODY = (
    "Hi team,\n\n"
    "Reaching out about the Backend Intern role at OnsiteCo. I'm a 3rd-year EE student at PEC Chandigarh "
    "looking for a remote backend internship. Would you be open to a remote arrangement? I've shipped "
    "end-to-end projects and enjoy working on backend systems.\n\n"
    "Thanks,\nBhavesh Sabnani"
)
BAD_ONSITE_BODY = GOOD_ONSITE_BODY.replace(
    "Would you be open to a remote arrangement?", "I'm applying for your remote Backend Intern role."
)


def _min_profile() -> dict:
    return {"resume_facts": "", "templates": "", "routing_rules": ""}


def _ambitio_lead():
    from jobautomation.sources import collect_paste_text
    post_text, instruction = dr.split_post_and_instruction(AMBITIO_MSG)
    lead, _ = collect_paste_text(post_text)
    lead.raw_post_text = post_text
    lead.lane = "paste"
    dr.apply_user_instruction(lead, instruction, raw_post_text=post_text)
    return lead


# ---------------------------------------------------------------------------
# 1) pasted zero-JD founder post + explicit instruction
# ---------------------------------------------------------------------------

def test_split_post_and_instruction_keeps_post_clean():
    post, instr = dr.split_post_and_instruction(AMBITIO_MSG)
    assert instr == "ask them for remote AI intern available"
    assert post.startswith("Hiring a AI Intern")
    assert "ask them for remote" not in post
    # a normal post line is never mistaken for an instruction
    p2, i2 = dr.split_post_and_instruction("Backend Intern at Acme.\nApply for this role here: https://acme.example/jobs/1")
    assert i2 == "" and p2.startswith("Backend Intern at Acme.")


def test_parse_user_instruction_role_and_work_mode_ask():
    assert dr.parse_user_instruction("ask them for remote AI intern available")[0:2] == ("AI Intern", "remote")
    assert dr.parse_user_instruction("Backend Intern Remote Only")[0:2] == ("Backend Intern", "")
    assert dr.parse_user_instruction("focus on backend")[0:2] == ("", "")
    assert dr.availability_question("remote") == "Would you be open to a remote arrangement?"
    assert dr.availability_question("hybrid") == "Would you be open to a hybrid arrangement?"


def test_pasted_zero_jd_post_draft_names_target_role_and_asks_about_remote(settings, db):
    from jobautomation import pipeline as pl
    from jobautomation.prompts import DRAFT_SYSTEM_PROMPT_COMPACT, build_draft_prompt
    from jobautomation.profile import load_profile

    lead = _ambitio_lead()
    assert lead.role == "AI Intern" and lead.requested_role == "AI Intern"
    assert lead.work_mode_ask == "remote"
    assert lead.user_instruction == "ask them for remote AI intern available"
    assert lead.raw_post_text.startswith("Hiring a AI Intern")
    assert "ask them for remote" not in lead.raw_post_text
    assert lead.source == "paste" and lead.lane == "paste"

    prompt = build_draft_prompt(lead, load_profile())
    # instruction block is dynamic, high priority, AFTER the static system prefix, BEFORE <target_data>
    i_instr = prompt.index("=== USER INSTRUCTION FOR THIS EMAIL")
    assert i_instr > len(DRAFT_SYSTEM_PROMPT_COMPACT)
    assert i_instr < prompt.index("=== VERIFIED CANDIDATE PROFILE & RULES ===")
    assert i_instr < prompt.rindex("<target_data>")
    block = prompt[i_instr:prompt.index("=== VERIFIED CANDIDATE PROFILE & RULES ===")]
    assert "AI Intern" in block
    assert "ask them for remote AI intern available" in block
    assert "Would you be open to a remote arrangement?" in block
    assert "NEVER state or imply" in block
    # the raw instruction never leaks into the untrusted post data
    td = prompt[prompt.rindex("<target_data>"):prompt.rindex("</target_data>")]
    assert "ask them for remote" not in td
    assert "dk@ambitio.in" in td

    body = (
        "Hi team,\n\n"
        "Reaching out about the AI Intern role at Ambitio. I'm a 3rd-year EE student at PEC Chandigarh "
        "looking for a remote AI internship. Your note about AIRA caught my attention because I have spent "
        "the last year building retrieval and agent workflows end to end, including an audit platform where "
        "a refusal gate and verbatim citations keep wrong answers at zero, and a computer-use agent where "
        "intent and UI fencing stopped stray clicks mid-stream. I enjoy owning the backend surface of AI "
        "products: API design, data integrity and grounded retrieval, and I would be glad to share what I "
        "have built. My CV is attached.\n\n"
        "Thanks,\nBhavesh Sabnani"
    )

    class FakeGem:
        def __init__(self):
            self.prompts = []

        def draft_email(self, p):
            self.prompts.append(p)
            return {
                "fit": "ai", "subject": "AI Intern application", "body": body,
                "matched_project": "VendorBridge", "resume_track": "ai", "one_line_hook": "AI intern",
                "attach_resume": True, "personalization_evidence": "AIRA, our AI agent",
                "apply_deadline": "", "linkedin_comment": "", "linkedin_dm": "",
                "linkedin_connect_note": "", "reason": "pasted post",
            }

    gem = FakeGem()
    out = pl._draft_for_lead(lead, settings, db, gem, _min_profile())
    assert "=== USER INSTRUCTION FOR THIS EMAIL" in gem.prompts[0]
    assert "AI Intern" in out.subject
    assert "AI Intern" in out.body
    assert "Would you be open to a remote arrangement?" in out.body
    assert "your remote" not in out.body.lower()
    assert "the role is remote" not in out.body.lower()
    codes = json.loads(out.audit_json).get("hard", [])
    assert "ROLE_KEYWORD_MISMATCH" not in codes
    assert "AVAILABILITY_REMOTE_ONSITE_MISMATCH" not in codes


# ---------------------------------------------------------------------------
# 2) strictly onsite JD: false remote claim blocked, question form respected
# ---------------------------------------------------------------------------

def _audit(body, *, jd_post=ONSITE_POST, email_meta=None):
    from jobautomation.autofill import qa_writer
    from jobautomation.profile import load_profile
    facts = qa_writer.load_facts(load_profile())
    meta = {
        "kind": "application", "role_title": "Backend Intern", "company": "OnsiteCo",
        "target_role": "Backend Intern", "explicit_target_role": True,
        "work_mode_ask": "remote", "jd_work_mode": "onsite",
    }
    if email_meta:
        meta.update(email_meta)
    return qa_writer.audit_text(
        body, facts=facts, mode="email", jd_excerpt=jd_post, job_title="Backend Intern",
        email_meta=meta, subject="Application: Backend Intern",
        company_text=jd_post, attach_resume=True)


def test_strictly_onsite_jd_blocks_remote_claim_but_allows_question():
    good = _audit(GOOD_ONSITE_BODY)
    assert "AVAILABILITY_REMOTE_ONSITE_MISMATCH" not in good.hard_codes
    assert "ROLE_KEYWORD_MISMATCH" not in good.hard_codes

    bad = _audit(BAD_ONSITE_BODY)
    assert "AVAILABILITY_REMOTE_ONSITE_MISMATCH" in bad.hard_codes
    assert any(e.code == "AVAILABILITY_REMOTE_ONSITE_MISMATCH" and "strictly onsite" in e.message
               for e in bad.errors if e.severity == "hard")

    # jd_excerpt alone (no jd_work_mode hint) still detects a strictly onsite posting
    bad2 = _audit(BAD_ONSITE_BODY, email_meta={"jd_work_mode": ""})
    assert "AVAILABILITY_REMOTE_ONSITE_MISMATCH" in bad2.hard_codes

    # explicit user target_role must be named in the body outside the generic intro line
    missing = GOOD_ONSITE_BODY.replace("Backend Intern", "Software Intern").replace(
        "backend systems", "software systems")
    miss = _audit(missing)
    assert "ROLE_KEYWORD_MISMATCH" in miss.hard_codes


def test_postprocess_adds_question_and_pipeline_detects_onsite_post():
    from jobautomation import pipeline as pl
    lead = Lead(company="OnsiteCo", domain="onsiteco.in", source="paste", lane="paste",
                role="Backend Intern", requested_role="Backend Intern", work_mode_ask="remote",
                raw_post_text=ONSITE_POST, raw_text=ONSITE_POST)
    assert pl._post_work_mode(lead) == "onsite"
    out, info = dr.postprocess_body(
        "Hi team,\n\nI'm applying for your Backend Intern role. I'm a 3rd-year EE student at PEC Chandigarh "
        "looking for a remote backend internship. In VendorBridge, I built a ledger with row locks.\n\n"
        "Thanks,\nBhavesh Sabnani",
        lead=lead, attach_resume=True, is_application=True, role_title="Backend Intern", role_kind="backend")
    assert "Would you be open to a remote arrangement?" in out
    assert info["work_mode_ask"] == "remote"
    # already asked -> never duplicated
    out2, _ = dr.postprocess_body(out, lead=lead, attach_resume=True, is_application=True,
                                  role_title="Backend Intern", role_kind="backend")
    assert out2.count("Would you be open to a remote arrangement?") == 1


# ---------------------------------------------------------------------------
# 3) discovery filters respect config values (no hardcoded India/remote strings)
# ---------------------------------------------------------------------------

def _iso(days_ago: float = 1) -> str:
    return datetime.fromtimestamp(time.time() - days_ago * 86400, tz=timezone.utc).isoformat()


def test_discovery_filters_follow_config_regions(monkeypatch):
    from jobautomation.sources import boards

    # default config: India + remote (preserves current behaviour)
    assert eligibility.region_allowed("India") is True
    assert eligibility.region_allowed("Remote (India)") is True
    assert eligibility.region_allowed("Remote") is True
    assert eligibility.region_allowed("United States") is False
    assert eligibility.region_allowed("Worldwide") is True
    assert boards.himalayas_location_allows_india(["India"]) is True
    assert boards.himalayas_location_allows_india(["United States"]) is False

    # a non-India buyer: no hardcoded India filter blocks them, and India-only jobs are excluded
    monkeypatch.setenv("ELIGIBLE_REGIONS", "usa,canada")
    assert eligibility.region_allowed("India") is False
    assert eligibility.region_allowed("Remote (India)") is False
    assert eligibility.region_allowed("New York, USA") is True
    assert eligibility.region_allowed("Worldwide") is True
    assert boards._geo_allowed("India") is False
    assert boards._geo_allowed("United States") is True
    assert boards.himalayas_location_allows_india(["India"]) is False
    assert boards.himalayas_location_allows_india(["United States"]) is True
    assert boards.himalayas_location_allows_india([]) is True

    # timezone-restricted boards use ELIGIBLE_TIMEZONES
    assert boards.himalayas_tz_allows_india([5.5]) is True
    monkeypatch.setenv("ELIGIBLE_TIMEZONES", "UTC-05:00")
    assert boards.himalayas_tz_allows_india([5.5]) is False
    assert boards.himalayas_tz_allows_india([-5]) is True


def test_boards_and_gates_use_configured_work_modes_and_regions(monkeypatch):
    from jobautomation import pipeline as pl
    from jobautomation.config import Settings
    from jobautomation.sources import boards

    monkeypatch.setenv("ELIGIBLE_REGIONS", "usa")
    jobs = {"jobs": [
        {"title": "Backend Intern", "company_name": "IndiaCo", "company_url": "https://indiaco.in",
         "url": "https://remotive.com/remote-jobs/1", "publication_date": _iso(1),
         "description": "Python intern role", "candidate_required_location": "India"},
        {"title": "Backend Intern", "company_name": "UsCo", "company_url": "https://usco.io",
         "url": "https://remotive.com/remote-jobs/2", "publication_date": _iso(1),
         "description": "Python intern role", "candidate_required_location": "United States"},
    ]}
    monkeypatch.setattr(boards, "fetch_json", lambda *a, **k: jobs)
    leads = boards.fetch_remotive({}, max_age_days=30, db=None, min_interval_seconds=0)
    assert [l.company for l in leads] == ["UsCo"]
    # default config (eligible_regions: india): India job allowed, US-only job filtered by config
    monkeypatch.delenv("ELIGIBLE_REGIONS", raising=False)
    leads_default = boards.fetch_remotive({}, max_age_days=30, db=None, min_interval_seconds=0)
    assert {l.company for l in leads_default} == {"IndiaCo"}
    # config listing both regions lets both through (no hardcoded exclusion either way)
    monkeypatch.setenv("ELIGIBLE_REGIONS", "india,usa")
    leads_both = boards.fetch_remotive({}, max_age_days=30, db=None, min_interval_seconds=0)
    assert {l.company for l in leads_both} == {"IndiaCo", "UsCo"}
    monkeypatch.delenv("ELIGIBLE_REGIONS", raising=False)

    # onsite-only buyer: remote-only boards are skipped without spending an HTTP call
    monkeypatch.setenv("PREFERRED_WORK_MODES", "onsite")
    monkeypatch.setattr(boards, "fetch_json", lambda *a, **k: pytest.fail("HTTP must not happen for a skipped mode"))
    assert boards.fetch_remotive({}, db=None, min_interval_seconds=0) == []
    assert boards.fetch_remoteok(["intern"]) == []

    # policy gate: remote requirement is off when config prefers onsite, on for default remote
    lead = Lead(company="OnsiteCo", domain="onsiteco.com", source="rss:tc", role="Backend Intern",
                raw_text="Backend Intern. On-site only role in the office 5 days a week.", work_mode="onsite")
    st = Settings()
    assert st.require_remote is True
    assert pl.policy_violations(lead, st) == []
    monkeypatch.delenv("PREFERRED_WORK_MODES", raising=False)
    reasons = pl.policy_violations(lead, st)
    assert any("work_mode is onsite" in r for r in reasons)

    # India reserved slots are config-driven, not hardcoded
    monkeypatch.setenv("ELIGIBLE_REGIONS", "usa")
    st2 = Settings()
    assert st2.india_daily_reserved_slots == 0 and st2.india_ai_daily_reserved_slots == 0
    monkeypatch.delenv("ELIGIBLE_REGIONS", raising=False)
    st3 = Settings()
    assert st3.india_daily_reserved_slots == 3 and st3.india_ai_daily_reserved_slots == 1

    # ATS discovery queries and JSearch query derive from config, not hardcoded strings
    from jobautomation import ats_discovery
    from jobautomation.sources import manual_track
    assert '"India" OR "Remote"' in ats_discovery.DEFAULT_QUERIES[0]
    monkeypatch.setenv("ELIGIBLE_REGIONS", "usa")
    monkeypatch.setenv("PREFERRED_WORK_MODES", "hybrid")
    q = ats_discovery.default_queries()
    assert "India" not in q[0] and '"United States" OR "Hybrid"' in q[0]
    assert eligibility.jsearch_query() == "software engineer internship hybrid in United States"
    assert eligibility.jsearch_country() == "us"


# ---------------------------------------------------------------------------
# 4) DeepSeek static-prefix-cache ordering intact
# ---------------------------------------------------------------------------

def test_user_instruction_comes_after_static_prefix_and_target_data_order_intact():
    from jobautomation.prompts import DRAFT_SYSTEM_PROMPT_COMPACT, build_draft_prompt
    from jobautomation.profile import load_profile

    prof = load_profile()
    cold_a = Lead(company="AlphaCo", domain="alphaco.io", source="yc", role="Backend Intern",
                  raw_text="Backend intern at AlphaCo. Python and Postgres.", user_instruction="focus on backend")
    cold_a.work_mode_ask = "remote"
    cold_b = Lead(company="BetaCo", domain="betaco.io", source="yc", role="AI Intern",
                  raw_text="AI intern at BetaCo. LLM agents.")
    p_a = build_draft_prompt(cold_a, prof)
    p_b = build_draft_prompt(cold_b, prof)

    # identical static system prefix (everything before the dynamic blocks) for both requests
    i_a = p_a.index("=== USER INSTRUCTION FOR THIS EMAIL")
    i_b = p_b.index("=== VERIFIED CANDIDATE PROFILE & RULES ===")
    static_prefix = p_a[:i_a]
    assert static_prefix == p_b[:i_b]
    assert static_prefix.startswith(DRAFT_SYSTEM_PROMPT_COMPACT)
    assert len(static_prefix) > len(DRAFT_SYSTEM_PROMPT_COMPACT)

    # dynamic instruction block is after the static prefix and before the profile rules / <target_data>
    assert (i_a < p_a.index("=== VERIFIED CANDIDATE PROFILE & RULES ===") < p_a.rindex("<target_data>")
            < p_a.rindex("</target_data>") < p_a.rindex("Output STRICT JSON ONLY"))
    assert "focus on backend" in p_a[i_a:p_a.index("=== VERIFIED CANDIDATE PROFILE & RULES ===")]
    # <target_data> ordering is not disturbed: same keys in the same order in both prompts
    td_a = p_a[p_a.rindex("<target_data>"):p_a.rindex("</target_data>")]
    td_b = p_b[p_b.rindex("<target_data>"):p_b.rindex("</target_data>")]
    keys = lambda td: [ln.split(":", 1)[0] for ln in td.splitlines() if ":" in ln and not ln.startswith("<")]  # noqa: E731
    assert keys(td_a)[:6] == keys(td_b)[:6]
    assert "focus on backend" not in td_a


# ---------------------------------------------------------------------------
# 5) manual pasted posts bypass discovery score gates (but discovered leads do not)
# ---------------------------------------------------------------------------

def test_pasted_post_low_score_still_drafts_while_discovered_lead_is_rejected(settings, db, monkeypatch):
    from jobautomation import pipeline as pl
    from jobautomation import review

    monkeypatch.setattr(pl, "fetch_site_text_detailed", lambda *a, **k: ("", {}))
    monkeypatch.setattr(pl, "_apply_careers_instructions", lambda *a, **k: False)
    monkeypatch.setattr(pl, "score_lead", lambda lead, settings: 40)
    monkeypatch.setattr(review, "ensure_gmail_draft", lambda *a, **k: None)

    body = (
        "Hi team,\n\n"
        "Reaching out about the AI Intern role at Ambitio. I'm a 3rd-year EE student at PEC Chandigarh "
        "looking for a remote AI internship. Your note about AIRA caught my attention because I have spent "
        "the last year building retrieval and agent workflows end to end, including an audit platform where "
        "a refusal gate and verbatim citations keep wrong answers at zero, and a computer-use agent where "
        "intent and UI fencing stopped stray clicks mid-stream. I enjoy owning the backend surface of AI "
        "products: API design, data integrity and grounded retrieval, and I would be glad to share what I "
        "have built. My CV is attached.\n\n"
        "Thanks,\nBhavesh Sabnani"
    )

    class FakeGem:
        available = True

        def classify_lead(self, combined, **kw):
            if kw.get("source") == "paste":
                # zero-JD founder post: no work mode stated, so the availability question must be added
                return {"work_mode": "unclear", "pay_status": "unknown"}
            return {"work_mode": "remote", "remote_india_eligible": True, "pay_status": "unknown"}

        def draft_email(self, p):
            return {
                "fit": "ai", "subject": "AI Intern application", "body": body,
                "matched_project": "VendorBridge", "resume_track": "ai", "one_line_hook": "AI intern",
                "attach_resume": True, "personalization_evidence": "AIRA, our AI agent",
                "apply_deadline": "", "linkedin_comment": "", "linkedin_dm": "",
                "linkedin_connect_note": "", "reason": "pasted post",
            }

    class FakeEnricher:
        def enrich(self, lead):
            pass

    gem, enricher = FakeGem(), FakeEnricher()
    lead = _ambitio_lead()
    status = pl.process_lead(lead, settings, db, gem, enricher, _min_profile(), skip_cap=True, force=False)
    assert status != "rejected_score"
    assert "post-enrichment score" not in (lead.last_error or "")
    assert lead.status == "drafted"
    assert "AI Intern" in lead.subject and "Would you be open to a remote arrangement?" in lead.body

    # A discovered lead with the same low score is still rejected by the discovery gate.
    discovered = Lead(company="OtherCo", domain="otherco.io", source="hiredoor", role="AI Intern",
                      raw_text=AMBITIO_POST, contact_email="dk@ambitio.in", verify_status="valid",
                      work_mode="remote", remote_india_eligible=True)
    d_status = pl.process_lead(discovered, settings, db, gem, enricher, _min_profile(), skip_cap=True, force=False)
    assert d_status == "rejected_score"
    assert "post-enrichment score 40 <" in (discovered.last_error or "")


# ---------------------------------------------------------------------------
# 6) "apply for <role> and send <track> resume" pasted instruction
# ---------------------------------------------------------------------------

KANINI_POST = (
    "KANINI is inviting applications for its 2027 and 2028 graduating batches for internship opportunities "
    "in the following domains: Product Engineering, Data Analytics & AI. Eligibility: Students pursuing "
    "B.E./B.Tech, graduating in 2027 or 2028. Application Dates: January 1 - January 8, 2027. How to Apply: "
    "Share your updated resume at internships@kanini.com within the application window."
)
KANINI_MSG = KANINI_POST + "\napply for Product Engineering and send backend resume"


def test_apply_for_role_and_send_backend_resume_instruction():
    post, instr = dr.split_post_and_instruction(KANINI_MSG)
    assert instr == "apply for Product Engineering and send backend resume"
    assert post == KANINI_POST
    assert dr.parse_user_instruction(instr)[:2] == ("Product Engineering", "")
    assert dr.parse_resume_track(instr) == "backend"
    # a post line that merely tells candidates to apply is NOT an instruction
    p2, i2 = dr.split_post_and_instruction("Backend Intern at Acme.\nApply for this role here: https://acme.example/j/1")
    assert i2 == "" and "Apply for this role" in p2


def test_apply_for_role_and_resume_track_draft_recovers_from_short_body(settings, db):
    from jobautomation import pipeline as pl
    from jobautomation.prompts import build_draft_prompt
    from jobautomation.profile import load_profile

    post, instr = dr.split_post_and_instruction(KANINI_MSG)
    from jobautomation.sources import collect_paste_text
    lead, _ = collect_paste_text(post)
    lead.raw_post_text = post
    lead.lane = "paste"
    dr.apply_user_instruction(lead, instr, raw_post_text=post)
    assert lead.role == "Product Engineering" and lead.requested_role == "Product Engineering"
    assert lead.requested_resume_track == "backend"

    prompt = build_draft_prompt(lead, load_profile())
    i0 = prompt.index("=== USER INSTRUCTION FOR THIS EMAIL")
    i1 = prompt.index("=== VERIFIED CANDIDATE PROFILE & RULES ===")
    block = prompt[i0:i1]
    assert "apply for Product Engineering and send backend resume" in block
    assert '"resume_track": "backend"' in block
    assert "write a complete 100-150 word email body" in block
    assert "apply for Product Engineering" not in prompt[prompt.rindex("<target_data>"):prompt.rindex("</target_data>")]

    short_body = (
        "Hi team,\n\nI'm applying for the Product Engineering internship at KANINI. My CV is attached.\n\n"
        "Thanks,\nBhavesh Sabnani"
    )
    full_body = (
        "Hi team,\n\n"
        "Reaching out about the Product Engineering internship at KANINI. I'm a 3rd-year EE student at "
        "PEC Chandigarh looking for a remote internship. The 2027 and 2028 internship opening caught my "
        "attention because I have spent the last year building backend systems end to end, including a "
        "ledger ERP where row locks and double-entry checks keep duplicate payments from posting, and an "
        "audit platform where a refusal gate and verbatim citations keep wrong answers at zero, checked by "
        "a 62-case harness. I would be glad to contribute to Product Engineering with that backend focus. "
        "My CV is attached.\n\n"
        "Thanks,\nBhavesh Sabnani"
    )

    class FakeGem:
        def __init__(self):
            self.prompts = []

        def draft_email(self, p):
            self.prompts.append(p)
            body = short_body if len(self.prompts) == 1 else full_body
            return {
                "fit": "backend", "subject": "Application: Product Engineering", "body": body,
                "matched_project": "VendorBridge", "resume_track": "ai", "one_line_hook": "backend",
                "attach_resume": True, "personalization_evidence": "2027 and 2028 graduating batches",
                "apply_deadline": "", "linkedin_comment": "", "linkedin_dm": "",
                "linkedin_connect_note": "", "reason": "pasted post",
            }

    gem = FakeGem()
    out = pl._draft_with_retry(lead, settings, db, gem, _min_profile())
    assert len(gem.prompts) >= 3
    assert any("words outside allowed range" in p for p in gem.prompts)
    assert any("COMPLETE 100-150 word email" in p for p in gem.prompts)
    assert "Product Engineering" in out.subject and "Product Engineering" in out.body
    assert out.resume_track == "backend"
    codes = json.loads(out.audit_json).get("hard", [])
    assert "ROLE_KEYWORD_MISMATCH" not in codes
    assert "AVAILABILITY_REMOTE_ONSITE_MISMATCH" not in codes


def test_repaste_with_explicit_role_matches_old_post_under_company_cooldown(settings, db, monkeypatch):
    """An earlier failed paste stored the instruction inside raw_text and scraped a broader role;
    re-pasting the same post with the now-split instruction must regenerate that row, not hit cooldown."""
    from jobautomation import pipeline as pl
    from jobautomation import review
    from jobautomation.sources import collect_paste_text

    monkeypatch.setattr(pl, "fetch_site_text_detailed", lambda *a, **k: ("", {}))
    monkeypatch.setattr(pl, "_apply_careers_instructions", lambda *a, **k: False)
    monkeypatch.setattr(review, "ensure_gmail_draft", lambda *a, **k: None)

    old = Lead(company="Kanini", domain="kanini.com", company_domain="kanini.com", source="paste",
               role="Product Engineering Data Analytics & AI",
               raw_text=KANINI_MSG, contact_email="internships@kanini.com", verify_status="valid",
               status="enriched", last_error="draft failed validation after retry: body 57 words outside allowed range")
    old_id = db.insert_lead(old)

    post, instr = dr.split_post_and_instruction(KANINI_MSG)
    lead, _ = collect_paste_text(post)
    lead.raw_post_text = post
    lead.lane = "paste"
    dr.apply_user_instruction(lead, instr, raw_post_text=post)
    assert lead.role == "Product Engineering" and lead.requested_role == "Product Engineering"
    assert pl._same_post_lead_id(db, lead) == old_id

    body = (
        "Hi team,\n\n"
        "Reaching out about the Product Engineering internship at KANINI. I'm a 3rd-year EE student at "
        "PEC Chandigarh looking for a remote internship. The 2027 and 2028 internship opening caught my "
        "attention because I have spent the last year building backend systems end to end, including a "
        "ledger ERP where row locks and double-entry checks keep duplicate payments from posting, and an "
        "audit platform where a refusal gate and verbatim citations keep wrong answers at zero, checked by "
        "a 62-case harness. I would be glad to contribute to Product Engineering with that backend focus. "
        "My CV is attached.\n\n"
        "Thanks,\nBhavesh Sabnani"
    )

    class FakeGem:
        available = True

        def classify_lead(self, combined, **kw):
            return {"work_mode": "unclear", "pay_status": "unknown"}

        def draft_email(self, p):
            return {
                "fit": "backend", "subject": "Application: Product Engineering", "body": body,
                "matched_project": "VendorBridge", "resume_track": "backend", "one_line_hook": "backend",
                "attach_resume": True, "personalization_evidence": "2027 and 2028 graduating batches",
                "apply_deadline": "", "linkedin_comment": "", "linkedin_dm": "",
                "linkedin_connect_note": "", "reason": "pasted post",
            }

    class FakeEnricher:
        def enrich(self, lead):
            pass

    status = pl.process_lead(lead, settings, db, FakeGem(), FakeEnricher(), _min_profile(),
                             skip_cap=True, force=False)
    assert status != "duplicate"
    assert lead.id == old_id
    assert status == "drafted"
    assert lead.resume_track == "backend"
    assert "Product Engineering" in lead.subject
