"""Global outreach pipeline (credit-conserving order):

1. Collect cold-outreach leads only (YC, HN, Show HN, funding/launch RSS, ATS watchlists, boards, Himalayas).
   JSearch & Gmail job digests stay strictly in `manual_jobs` (apply_manual track — never cold-emailed).
2. Deduplicate & merge signals by canonical company domain.
3. Fast unambiguous pre-filters (cooldown, hard unpaid/volunteer/certificate rejects, age limits,
   PASTE_REQUIRE_EMAIL, explicit India-ineligible geo rules).
4. Fetch site text for ALL surviving candidates BEFORE any score drop (never pre_score < threshold-20 pre-fetch).
5. Gemini (gemini-3.5-flash-lite) structured JSON classification of ambiguous pay/remote/work-mode/funding/people.
6. Nuanced lane gating + 0-100 scoring.
7. Global sort BEFORE any paid credit call by (funding_tier DESC, score DESC, signal_date DESC)
   + FUNDED_DAILY_RESERVED_SLOTS for recently funded startups.
8. Enrich & verify from top of sorted queue down (inline ZeroBounce -> Hunter Verifier fallback; missing: Hunter Finder -> Datagma fallback),
   stopping at DAILY_DRAFT_CAP or credit caps; catch-all held at held_accept_all.
9. Draft with validation retry (never discarding paid enrichment on draft failure) -> human approval.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import os
from collections import Counter
from datetime import datetime, timezone

from .company_search import resolve_company_domain
from .db import Database, IST, utcnow
from .enrich import Enricher, fetch_careers_page_text, fetch_site_text_detailed
from .gemini import GeminiClient, contains_banned_phrase, has_placeholder
from .jobpost import application_instructions, looks_like_role_title
from . import eligibility, project_ranker
from .draft_rules import (
    INTRO_TEMPLATE, RESUME_SHARE_LINE, align_subject_role, classify_role_kind, has_valid_intro, postprocess_body,
    detect_human_review_items, recipient_kind, greeting_line, greeting_first_name, is_role_inbox,
    first_name_from_email, pick_closer, normalize_copy, is_hr_inbox,
)
from .models import (
    DRAFT_PENDING_STATUSES, Lead, STATUS_DRAFTED, STATUS_ENRICHED, STATUS_FAILED_FETCH,
    STATUS_HELD_ACCEPT_ALL, STATUS_NEW, STATUS_REJECTED_HARD, STATUS_REJECTED_SCORE,
)
from .prompts import build_draft_prompt
from .profile import load_profile
from .score import is_hiring_lead, score_lead
from .sources import collect_all
from .sources.manual_track import run_manual_track
from .textutil import (
    canonical_company_domain, extract_emails, find_paid_evidence, hard_reject_reason,
    india_geo_local, is_blocked_domain, is_summer_intern_text, looks_hybrid, looks_onsite, looks_paid,
    looks_remote, parse_funding_stage_local, normalize_domain, scam_or_paid_program_reason,
    stack_hits,
)

log = logging.getLogger("jobauto.pipeline")

JOB_LIKE = {"remotive", "jobicy", "remoteok", "arbeitnow", "himalayas", "hn-whohiring",
            "weworkremotely", "hiredoor", "bluesky", "gmail-alert", "gullyhire"}
PASTE_LIKE = {"linkedin", "wellfound", "paste"}


def is_job_like(source: str) -> bool:
    return source in JOB_LIKE or source.startswith("ats:") or source in PASTE_LIKE


def is_paste_like(source: str) -> bool:
    return source in PASTE_LIKE


def is_job_board_lane(source: str) -> bool:
    return source in JOB_LIKE or source.startswith("ats:")


def is_funding_rss(lead: Lead) -> bool:
    return lead.source.startswith("rss:") and bool(lead.funded)


def is_startup_cold_pitch(lead: Lead) -> bool:
    """Startup directory / funding-news / launch leads (cold pitch of a remote internship, not a specific posted job)."""
    s = lead.source or ""
    return s == "yc" or s == "show-hn" or s.startswith("rss:") or s.startswith("launch:")


def _parse_dt(s: str) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


# ----------------------- hard & hybrid policy gates -----------------------
def pre_ai_violations(lead: Lead, settings) -> list[str]:
    """Minimal PRE-AI filter (Stage 3): only unambiguous local facts that never need context to judge.

    Work mode / WFH / hybrid / remote_india_eligible / pay-strength are deliberately NOT decided here —
    Gemini classifies them on post + site text FIRST (Stage 5), and policy_violations runs on AI fields after.
    """
    reasons: list[str] = []
    snippet = lead.raw_text or ""
    if getattr(settings, "reject_unpaid", True) and hard_reject_reason(snippet):
        reasons.append(f"explicitly unpaid / equity-only / certificate-only ({hard_reject_reason(snippet)})")
    local_scam = scam_or_paid_program_reason(f"{snippet} {lead.funding_summary or ''} {lead.role or ''}")
    if local_scam:
        reasons.append(f"scam / paid-program / gig-bait red flag ({local_scam}) — never email")
    return reasons


def policy_violations(lead: Lead, settings, classification: dict | None = None) -> list[str]:
    """Pure rule gate (no LLM call inside) — works on local signals before site fetch OR enriched Gemini fields after."""
    reasons: list[str] = []
    snippet = lead.raw_text or ""
    text = f"{snippet} {lead.funding_summary or ''} {lead.role or ''}".strip()

    # 1) Unambiguous local rejections (negations-aware: 'not unpaid' and 'volunteer matching app' do NOT trigger)
    hard_local = hard_reject_reason(snippet)
    pay = (lead.pay_status or "unknown").lower()

    # 2) REJECT_UNPAID: hard-reject unpaid & equity_only across ALL lanes; unknown allowed per lane rules below
    if getattr(settings, "reject_unpaid", True):
        if pay in ("unpaid", "equity_only") or (pay == "unknown" and hard_local):
            reasons.append(f"explicitly unpaid / equity-only / volunteer ({hard_local or pay})")

    # 2b) Anti-scam / anti-paid-program / gig-bait gate (runs pre-site AND post-Gemini, before any paid credit)
    local_scam = scam_or_paid_program_reason(text)
    llm_scam = False
    if lead.classification_json:
        try:
            llm_scam = bool(json.loads(lead.classification_json).get("is_scam_or_paid_program"))
        except Exception:  # noqa: BLE001
            llm_scam = False
    if local_scam or llm_scam:
        reasons.append(f"scam / paid-program / gig-bait red flag ({local_scam or 'Gemini flagged scam/paid program'}) — never email")

    # 3) Pay strength on job / paste lanes (funding RSS, Show HN, YC cold pitches allow unknown pay)
    if is_paste_like(lead.source):
        if getattr(settings, "paste_require_stipend", False) and pay != "paid" and not looks_paid(text):
            reasons.append("post mentions no stipend or paid compensation (PASTE_REQUIRE_STIPEND=1)")
        if getattr(settings, "paste_require_email", True):
            has_email = bool(extract_emails(snippet) or lead.contact_email or lead.candidate_emails)
            if not has_email:
                reasons.append("post contains no email address (PASTE_REQUIRE_EMAIL=1)")
        else:
            # PASTE_REQUIRE_EMAIL=0: allow when we have an email OR a company domain / founder / company name
            has_email = bool(extract_emails(snippet) or lead.contact_email or lead.candidate_emails)
            has_identity = bool(
                (lead.domain or lead.company_domain)
                or lead.contact_name
                or (lead.decision_makers or [])
                or (lead.company and lead.company.lower() not in ("unknown company", ""))
            )
            if not (has_email or has_identity):
                reasons.append("no email, company domain, or founder/company identity (PASTE_REQUIRE_EMAIL=0)")
    elif is_job_board_lane(lead.source):
        if getattr(settings, "require_explicit_paid_on_jobs", False) and pay != "paid" and not looks_paid(text):
            reasons.append("job pay_status not explicitly paid (REQUIRE_EXPLICIT_PAID_ON_JOBS=1)")

    # 4) Remote & geo gate (REQUIRE_REMOTE + config job_search.preferred_work_modes / eligible_regions).
    #    Work-mode and region preferences come ONLY from config (eligibility.py: env > profile.yaml job_search).
    #    This filter is an AUTO-DISCOVERY rule (leads found from Gmail job alerts and sourcing). A post the user
    #    pasted manually is drafted as-is for human review, never rejected by it.
    manual_paste = is_paste_like(lead.source) or (lead.lane or "") == "paste"
    want_remote = ("remote" in eligibility.preferred_work_modes()) and bool(getattr(settings, "require_remote", True))
    if want_remote and not manual_paste:
        ai_classified = bool(lead.classification_json)
        wm = (lead.work_mode or "unclear").lower()
        full_remote_text = f"{text} {(lead.site_text or '')[:3000]}"
        if wm == "unclear" and not ai_classified:
            # Local heuristic only when Gemini did NOT classify
            if looks_onsite(text) and not looks_remote(full_remote_text):
                wm = "onsite"
            elif looks_hybrid(text) and not looks_remote(full_remote_text):
                wm = "hybrid"
            elif lead.remote or looks_remote(full_remote_text):
                wm = "remote"
        elif wm == "unclear" and looks_remote(full_remote_text):
            # AI left unclear but explicit remote / WFH phrase exists in post or company site -> treat as remote
            wm = "remote"
        rie = lead.remote_india_eligible
        if rie is None and not ai_classified and eligibility.india_selected():
            # A pasted post is judged on the post itself: the fetched careers page may list OTHER roles
            # (e.g. a "USA only" co-founder role next to the India internship the user pasted).
            geo_text = (_post_body(snippet) + " " + (lead.role or "")) if is_paste_like(lead.source) else text
            geo_local = india_geo_local(geo_text)
            if geo_local is False:
                rie = False

        if rie is False and eligibility.india_selected():
            reasons.append("remote/geo restrictions exclude India (remote_india_eligible=false)")
        elif wm in ("onsite", "hybrid"):
            reasons.append(f"work_mode is {wm} (REQUIRE_REMOTE=1; AI-classified or explicit onsite/hybrid)")
        elif wm == "unclear":
            # Funded-startup cold outreach (and Show HN / product-launch cold pitches) exempt ONLY on unclear work_mode
            if not is_startup_cold_pitch(lead):
                if not lead.remote and not looks_remote(full_remote_text):
                    reasons.append("not marked remote (work_mode unclear on non-cold-pitch lane)")
    return reasons


def _post_work_mode(lead: Lead) -> str:
    """Work mode stated by the POST itself (remote | hybrid | onsite | unclear), used by the linter to block
    false 'your remote role' claims on strictly onsite postings. The user's work_mode_ask is NOT included here."""
    wm = str(getattr(lead, "work_mode", "") or "").strip().lower()
    if wm in ("remote", "hybrid", "onsite"):
        return wm
    text = str(getattr(lead, "raw_post_text", "") or getattr(lead, "raw_text", "") or "")
    if looks_onsite(text) and not looks_remote(text):
        return "onsite"
    if looks_hybrid(text) and not looks_remote(text):
        return "hybrid"
    if getattr(lead, "remote", False) or looks_remote(text):
        return "remote"
    return "unclear"


def age_violation(lead: Lead, settings, db_first_seen: str = "", now: datetime | None = None) -> str:
    """Separate age limits: jobs MAX_JOB_AGE_DAYS(30), funding news MAX_FUNDING_AGE_DAYS(90), posts MAX_POST_AGE_DAYS(45).
    Never trust 'updated_at'/'pubDate' bumps blindly: use local first_seen_at when pub_date_is_updated or known in DB.
    """
    now = now or datetime.now(timezone.utc)
    ref_iso = lead.pub_date or ""
    if is_funding_rss(lead):
        limit = int(getattr(settings, "max_funding_age_days", 90) or 90)
        ref_iso = lead.funding_pub_date or lead.pub_date
        label = "MAX_FUNDING_AGE_DAYS"
    elif is_job_board_lane(lead.source):
        if is_summer_intern_text(f"{lead.role or ''} {(lead.raw_text or '')[:400]}"):
            # Summer internship recruiting opens months ahead -> allow longer window than generic jobs
            limit = int(getattr(settings, "max_summer_intern_age_days", 120) or 120)
            label = "MAX_SUMMER_INTERN_AGE_DAYS"
        else:
            limit = int(getattr(settings, "max_job_age_days", 30) or 30)
            label = "MAX_JOB_AGE_DAYS"
        fs = db_first_seen or lead.first_seen_at
        if lead.pub_date_is_updated or db_first_seen:
            ref_iso = fs or ref_iso
    else:
        limit = int(getattr(settings, "max_post_age_days", 45) or 45)
        label = "MAX_POST_AGE_DAYS"
        if lead.pub_date_is_updated and (db_first_seen or lead.first_seen_at):
            ref_iso = db_first_seen or lead.first_seen_at

    dt = _parse_dt(ref_iso)
    if dt is None:
        return ""
    days = (now - dt).days
    if days > limit:
        return f"older than {label}={limit}d (age={days}d, ref={ref_iso[:10]})"
    return ""


def genuineness_check(lead: Lead, gemini, settings) -> tuple[bool, str]:
    """Single-lead genuineness helper (used by process_lead / callers). Uses hybrid classifier with fallback."""
    text = lead.raw_text or ""
    if gemini and gemini.available:
        cls = gemini.classify_lead(text, lane="paste", source=lead.source, company_hint=lead.company)
    else:
        cls = gemini.heuristic_classify(text) if gemini else None
    if not isinstance(cls, dict):
        return False, "classifier unavailable"
    if not cls.get("is_genuine", False):
        return False, f"not genuine ({cls.get('confidence', '?')}/100): {cls.get('reason', '')[:120]}"
    if settings.reject_unpaid and cls.get("pay_status") in ("unpaid", "equity_only"):
        return False, f"classifier pay_status={cls['pay_status']}"
    if cls.get("is_scam_or_paid_program"):
        return False, f"classifier flagged scam/paid program: {cls.get('scam_evidence', '')[:100]}"
    if settings.paste_require_stipend and cls.get("pay_status") != "paid":
        return False, "classifier: pay status not confirmed paid"
    return True, f"genuine ({cls.get('confidence', '?')}/100)"


# ----------------------- draft validation -----------------------
class DraftValidationError(Exception):
    pass


VALID_RESUME_TRACKS = ("ai", "backend", "devops", "frontend")


# Verified links allowed in outreach mail: GitHub links + the portfolio root (never live app links such as *.vercel.app
# or portfolio project subpages like bhaveshsabnani.tech/assetflow). The portfolio link is included in EVERY email.
PORTFOLIO_URL = "https://bhaveshsabnani.tech"
_VERIFIED_URLS = {
    "https://github.com/bhaveshsab",
    "https://github.com/bhaveshsab/vendorbridge-kagnus",
    "https://github.com/bhaveshsab/assetflow",
    "https://github.com/bhaveshsab/auditlens",
    "https://github.com/bhaveshsab/cuebolt",
    "https://bhaveshsab.github.io/assetflow/demo",
    "https://bhaveshsab.github.io/auditlens/demo",
    "https://bhaveshsab.github.io/cuebolt/demo",
    "https://bhaveshsabnani.tech",
}
_DEMO_VIDEO_PHRASE = "demo video available here"
_GITHUB_PROFILE_LINE = "GitHub: https://github.com/BhaveshSab"
_PORTFOLIO_LINE = "Portfolio: https://bhaveshsabnani.tech"


def _ensure_required_links(body: str) -> str:
    """Deprecated: the clean project-named link block is now built by draft_rules.postprocess_body."""
    return body or ""


def validate_draft(parsed: dict, is_linkedin: bool = False, cold_mode: str = "",
                   questions: list[str] | None = None, subject_max: int | None = None,
                   attach_resume: bool | None = None) -> dict:
    fit = str(parsed.get("fit", "skip")).lower()
    if fit not in ("ai", "backend", "devops", "frontend", "hw_ai"):
        raise DraftValidationError(f"fit={fit} — model chose to skip")
    subject = str(parsed.get("subject", "")).strip()
    questions = [q for q in (questions or []) if q]
    subj_max = int(subject_max or (50 if is_linkedin else 58))
    if not (8 <= len(subject) <= subj_max):
        raise DraftValidationError(f"subject length {len(subject)} outside 8–{subj_max}")
    if re_match_re(subject):
        raise DraftValidationError("subject has Re:/Fwd:/!")
    if "—" in subject:
        raise DraftValidationError("subject contains an em-dash (—) — use : | , or parentheses instead")
    m_alpha = re.search(r"[A-Za-z]", subject)
    if subject.islower() or (m_alpha and m_alpha.group(0).islower()):
        raise DraftValidationError("subject must start with a capital letter (sentence case or Title Case — never all-lowercase)")
    subj_banned = contains_banned_phrase(subject)
    if subj_banned:
        raise DraftValidationError(f"banned phrase in subject: {subj_banned!r}")
    # No internal project names in LinkedIn subjects per spec (cold also avoids them)
    if is_linkedin and re.search(r"\b(VendorBridge|AssetFlow|AuditLens|CueBolt|OpenClaw)\b", subject, re.I):
        raise DraftValidationError("LinkedIn subject must not contain an internal project name")
    parsed["subject"] = subject

    body = str(parsed.get("body", "")).strip()
    words = len(body.split())
    # Cold emails carry the direct role/problem opener (no flattery) and the attached-resume closing line
    # (deterministic, ~15 words), so their ceiling is 40 words higher.
    cold_extra = 40 if (not is_linkedin and not questions) else 0
    min_w, max_w = (70, 170) if is_linkedin else (65, 160 + 45 * len(questions) + cold_extra)
    if words < min_w or words > max_w:
        if questions:
            band = f"140-{max_w} (each posted question answered in 2-3 sentences)"
        else:
            band = "80-145 (ceiling 170)" if is_linkedin else f"100-150 (ceiling {160 + cold_extra})"
        raise DraftValidationError(f"body {words} words outside allowed range — target {band} words")
    if "—" in body:
        raise DraftValidationError("body contains an em-dash (—) — use commas, periods, colons, or parentheses")
    banned = contains_banned_phrase(body)
    if banned:
        raise DraftValidationError(f"banned filler phrase: {banned!r}")
    # The exact VendorBridge repo URL contains the old employer slug and is allowed; anywhere else the word is banned.
    body_no_repo = re.sub(r"https?://(?:www\.)?github\.com/BhaveshSab/VendorBridge-kagnus/?", " ", body, flags=re.I)
    if re.search(r"kagnus|internship capstone|vendor-bridge-kagnus", body_no_repo, re.I):
        raise DraftValidationError("mentions Kagnus / capstone / banned URL — present VendorBridge purely as a shipped project")
    if has_placeholder(body) or "{{" in body or "}}" in body or re.search(r"\bTBD\b", body) or re.search(r"<[A-Za-z_][A-Za-z_ /]{0,30}>", body):
        raise DraftValidationError("unfilled placeholder or HTML/angle-bracket tag in body")
    if "**" in body:
        raise DraftValidationError("markdown bold (**) in body — plain text only")
    if not is_linkedin and "linkedin" in body.lower():
        raise DraftValidationError("do not mention 'LinkedIn' inside non-LinkedIn email lanes")
    if not is_linkedin and not has_valid_intro(body):
        raise DraftValidationError(
            f"body is missing the mandatory intro line verbatim: \"{INTRO_TEMPLATE}\" with the role that fits this "
            f"company (AI, frontend, full-stack, backend, software engineering, data, mobile or DevOps) right after sentence 1")
    urls = re.findall(r"https?://[^\s)<>]+", body)
    norm = [re.sub(r"^https?://", "https://", u.rstrip("/.,;:")).lower() for u in urls]
    if len(set(norm)) != len(norm):
        raise DraftValidationError("body must contain distinct URLs (2 project repos + portfolio, no repeats)")
    for u, n in zip(urls, norm):
        if n not in _VERIFIED_URLS:
            raise DraftValidationError(
                f"unverified or live app URL in body: {u} — use only the verified GitHub links and the portfolio link "
                f"{PORTFOLIO_URL} (never *.vercel.app or portfolio project subpages)")
    if "https://github.com/bhaveshsab" in norm:
        raise DraftValidationError(
            "drop the GitHub profile link https://github.com/BhaveshSab — label the specific project repo URLs instead")
    if "https://bhaveshsabnani.tech" not in norm:
        raise DraftValidationError(f"body must include the portfolio link {PORTFOLIO_URL} (mandatory in every email)")
    if not any(n.startswith("https://github.com/bhaveshsab/") or n.startswith("https://bhaveshsab.github.io/") for n in norm):
        raise DraftValidationError("body must include at least one specific project repo link (github.com/BhaveshSab/<repo>)")
    if len(urls) > 4:
        raise DraftValidationError(
            f"body has {len(urls)} URLs — max 4 (2 project repos + portfolio + optional CueBolt demo_url)")
    if not is_linkedin and len(urls) < 3:
        raise DraftValidationError(
            f"email body must contain 3-4 verified URLs (2 project repos + portfolio {PORTFOLIO_URL}, optional demo_url, "
            f"found {len(urls)})")
    if is_linkedin and len(urls) < 2:
        raise DraftValidationError(
            f"LinkedIn body must contain 2-4 verified URLs (project repo(s) + portfolio {PORTFOLIO_URL}, found {len(urls)})")
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if len(lines) < 2 or lines[-1] != "Bhavesh Sabnani" or lines[-2] != "Thanks,":
        raise DraftValidationError(
            "body must end strictly with the two-line sign-off 'Thanks,' then 'Bhavesh Sabnani' "
            "(bare 'Bhavesh' or missing 'Thanks,' is rejected)")
    if attach_resume is False and not is_linkedin and RESUME_SHARE_LINE not in body:
        raise DraftValidationError(
            f"cold email without an attachment must include the resume-share line verbatim: {RESUME_SHARE_LINE!r}")
    track = str(parsed.get("resume_track", "")).strip().lower()
    if track not in VALID_RESUME_TRACKS:
        track = fit if fit in VALID_RESUME_TRACKS else "ai"  # legacy hw_ai or missing track -> ai
    parsed["resume_track"] = track
    return parsed

def re_match_re(subject: str) -> bool:
    import re
    return bool(re.match(r"(?i)^(re|fwd)\s*:", subject)) or "!" in subject


def _clean_emdashes(text: str) -> str:
    t = str(text or "").replace("—", ", ")
    t = t.replace(",,", ",").replace(" ,", ",").replace(",.", ".")
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t


_FLUFF_REPLACEMENTS = [
    (re.compile(r"\brobust production infrastructure\b", re.I), "production infrastructure"),
    (re.compile(r"\bboilerplate infrastructure\b", re.I), "infrastructure"),
    (re.compile(r"\bgoverned platform\b", re.I), "platform"),
    (re.compile(r"\bsupply(?:ing)? essential services\b", re.I), "essential services"),
    (re.compile(r"\byou can also review my code here\b", re.I), "the code is here"),
    (re.compile(r"\bi love that\b", re.I), "I like that"),
    (re.compile(r"\bto the team,?\s+i bring\b", re.I), "I bring"),
]


def _scrub_banned_fluff(text: str) -> str:
    """Neutralize the fixed shared fluff phrases and expanded acronyms deterministically (same idea as the em-dash
    cleaner) so a draft is never review-blocked just for one boilerplate phrase or spelled-out acronym."""
    t = text or ""
    for rx, repl in _FLUFF_REPLACEMENTS:
        t = rx.sub(repl, t)
    try:
        from .autofill import qa_writer as _qw
        for acr, rx, _pl in _qw._ACRONYM_RULES:
            t = rx.sub(acr, t)
    except Exception:  # noqa: BLE001
        pass
    return t


def _strip_banned_url_and_utc(text: str) -> str:
    t = re.sub(r"https?://vendor-bridge-kagnus\.vercel\.app[^\s]*", "https://github.com/BhaveshSab", text or "", flags=re.I)
    t = re.sub(r"vendor-bridge-kagnus\.vercel\.app", "github.com/BhaveshSab", t, flags=re.I)
    # The portfolio link is included in every email: canonicalize any portfolio subpage (e.g. /assetflow) to the root.
    t = re.sub(r"https?://(?:www\.)?bhaveshsabnani\.tech(?:/[A-Za-z0-9/_\-]*)?", "https://bhaveshsabnani.tech", t, flags=re.I)
    t = re.sub(r"(?<![/\w.])(?:www\.)?bhaveshsabnani\.tech(?:/[A-Za-z0-9/_\-]*)?", "bhaveshsabnani.tech", t, flags=re.I)
    t = re.sub(r"\s*\(\s*UTC\s*\+\s*0?5[:.]30\s*\)", "", t, flags=re.I)
    t = re.sub(r"\bUTC\s*\+\s*0?5[:.]30\b", "", t, flags=re.I)
    return t


_ANSWER_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "you", "your", "are", "was", "were", "have", "has", "had",
    "will", "would", "can", "could", "should", "about", "into", "from", "they", "them", "their", "what",
    "when", "where", "which", "who", "why", "how", "not", "but", "our", "out", "its", "one", "thing",
    "things", "like", "also", "more", "most", "some", "any", "all", "than", "then", "there", "here", "been",
    "being", "does", "did", "doing", "make", "made", "want", "wanted", "need", "use", "used", "using",
}


def _content_tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]{3,}", (s or "").lower()) if w not in _ANSWER_STOPWORDS}


def _validate_question_answers(parsed: dict, questions: list[str]) -> None:
    """A posting that lists application questions must get every question answered inside the body."""
    answers = parsed.get("question_answers")
    if not isinstance(answers, list) or len(answers) != len(questions):
        raise DraftValidationError(
            f"the post asks candidates to answer {len(questions)} question(s) in the application: return "
            f"'question_answers' with exactly {len(questions)} entries (one per posted question, same order) "
            "and include every answer in the body")
    body_tokens = _content_tokens(parsed.get("body", ""))
    for i, q in enumerate(questions, 1):
        item = answers[i - 1]
        ans = str(item.get("answer") or "").strip() if isinstance(item, dict) else str(item or "").strip()
        words = len(ans.split())
        if words < 8:
            raise DraftValidationError(
                f"answer to application question {i} is too short ({words} words) — write 2-3 honest sentences: {q!r}")
        toks = _content_tokens(ans)
        if toks:
            covered = len(toks & body_tokens) / len(toks)
            if covered < 0.6:
                raise DraftValidationError(
                    f"the body does not contain the answer to application question {i} ({q!r}) — every posted "
                    "question must be answered in the body, in order")


_APPLICATION_PITCH_RE = re.compile(
    r"off your plate|open to a chat|happy to (?:share|send) (?:my |over my )?(?:resume|cv)|"
    r"(?:send|share) (?:over |you )?my (?:resume|cv)(?: pdf)? (?:if|on reply|when)|"
    r"would you (?:like|want) me to send (?:my |over my )?(?:resume|cv)", re.I)


def _check_application_body(body: str) -> None:
    m = _APPLICATION_PITCH_RE.search(body or "")
    if m:
        raise DraftValidationError(
            f"this is a direct application to a posted role, not a cold pitch: remove {m.group(0)!r} "
            "(no 'off your plate' line, no 'open to a chat', no offering the resume on reply)")


def _links_audit_line(body: str, facts, role_match: dict) -> str:
    """Audit line: which project each link belongs to and whether it is the exact repo URL."""
    from .autofill import qa_writer as _qw
    urls = [u.rstrip(".,;:!?)") for u in re.findall(r"https?://[^\s)<>]+", body or "")]
    feat = str((role_match or {}).get("featured_project") or "")
    expected = str(((role_match or {}).get("github_urls") or {}).get(feat) or "")
    url_norms = {_qw._norm_url(u) for u in urls}
    parts: list[str] = []
    if feat and expected:
        if _qw._norm_url(expected) in url_norms:
            parts.append(f"{feat} -> {expected} (OK)")
        elif any(n in _qw._PROFILE_ROOT_URLS for n in url_norms):
            parts.append(f"ERROR: profile URL / repo mismatch — expected {feat} -> {expected}")
        elif any((facts.url_info(u) or {}).get("kind") == "github" and (facts.url_info(u) or {}).get("project") not in ("", feat)
                 for u in urls):
            parts.append(f"ERROR: wrong project repo — expected {feat} -> {expected}")
    for u in urls:
        nu = _qw._norm_url(u)
        info = facts.url_info(u) if facts is not None else None
        if info is None:
            line = f"ERROR: unverified URL {u}"
        elif info.get("kind") == "github":
            line = f"{info.get('project') or 'repo'} -> {u} (OK)"
        elif nu in _qw._PROFILE_ROOT_URLS:
            line = (f"portfolio URL {u} (OK)" if "bhaveshsabnani.tech" in nu
                    else f"profile URL {u} (not a project repo)")
        else:
            line = f"{info.get('project') or info.get('kind') or 'link'} -> {u} (OK)"
        if line not in parts:
            parts.append(line)
    return "Links: " + ("; ".join(parts[:4]) if parts else "none")


def _render_audit_summary(audit, posting: dict, role_match: dict, lead, facts) -> str:
    """Compact audit lines for the Telegram pre-send review card (sub-questions, links, JD, eligibility, channel, docs)."""
    from . import question_parser as _qp, role_matcher as _rm
    from .autofill import qa_writer as _qw
    body = lead.body or ""
    lines: list[str] = []
    if audit is not None and (audit.coverage or {}).get("total"):
        lines.append(_qp.coverage_line(audit.coverage))
    else:
        lines.append("Sub-questions: none posted")
    lines.append(_links_audit_line(body, facts, role_match or {}))
    # JD matches actually surfaced in the body
    advs = list((role_match or {}).get("advantages") or [])
    if advs:
        surfaced = [a for a in advs if _qw._any_advantage_surfaced(body, [a], facts)]
        if surfaced:
            lines.append("JD matches surfaced: " + "; ".join(surfaced[:2]))
        else:
            lines.append("JD matches surfaced: none (MISSED_JD_ADVANTAGE)")
    else:
        lines.append("JD matches surfaced: none")
    # eligibility flag
    gaps = list((role_match or {}).get("eligibility_gaps") or [])
    if gaps:
        unaddressed = any(e.code == "ELIGIBILITY_GAP_UNADDRESSED" for e in (audit.errors if audit else []))
        bits = []
        for g in gaps:
            tag = "needs your confirmation" if g.get("needs_human") else "disclosed"
            if unaddressed:
                tag = "NOT addressed"
            bits.append(f"{g.get('requirement')} ({tag})")
        note = "Eligibility flag: " + "; ".join(bits)
        if any(g.get("needs_human") for g in gaps):
            note += " — confirm availability yourself before sending"
        lines.append(note)
    else:
        lines.append("Eligibility flag: none found")
    # channel note
    ch = (posting or {}).get("apply_channel") or {}
    ch_warn = [w for w in ((posting or {}).get("warnings") or []) if w.get("code") == "APPLY_CHANNEL_WARNING"]
    if ch_warn:
        lines.append("Channel note: APPLY_CHANNEL_WARNING — " + str(ch_warn[0].get("message") or "")[:160])
    elif ch.get("type"):
        lines.append(f"Channel note: {ch.get('type')}" + (f" -> {ch.get('email')}" if ch.get("email") else "")
                     + (" (form button also present)" if ch.get("form_button") else ""))
    else:
        lines.append("Channel note: unknown")
    # docs check
    docs = (posting or {}).get("docs_snapshot") or {}
    if docs.get("status") == "ok":
        lines.append("Docs check: read " + ", ".join(docs.get("urls") or []))
    elif docs.get("status") == "not_fetched" and docs.get("warning"):
        lines.append("Docs check: NOT read — " + str(docs.get("warning")))
    else:
        lines.append("Docs check: no required reading")
    if audit is not None:
        if audit.hard_errors:
            lines.insert(0, "⛔ REVIEW-BLOCKED — hard errors: " + ", ".join(audit.hard_codes)
                            + " (draft kept for review only; fix before sending, never auto-sent)")
        elif audit.soft_codes:
            lines.insert(0, "⚠ Soft warnings: " + ", ".join(audit.soft_codes))
        if audit.review_codes:
            lines.append("Review flag: " + ", ".join(audit.review_codes))
    return "\n".join(lines)


def _draft_for_lead(lead: Lead, settings, db: Database, gemini: GeminiClient, profile: dict, note: str = "", *,
                    max_rewrites: int = 2, closer_history=(), closer_index: int | None = None,
                    attach_override: bool | None = None, attachment_size_bytes: int | None = None,
                    skip_docs_fetch: bool = False) -> Lead:
    from .prompts import is_linkedin_lead
    from . import question_parser, role_matcher
    from .autofill import qa_writer as qa_engine

    is_li = is_linkedin_lead(lead)
    post_lane = is_li or is_paste_like(lead.source) or (lead.lane or "") == "paste"
    app_info = application_instructions(lead.raw_text or "") if post_lane else {}
    questions = list(app_info.get("questions") or []) if post_lane else []
    posted_subject = str(app_info.get("subject_line") or "").strip() if post_lane else ""
    is_application = bool(post_lane and not is_li and (
        app_info.get("is_email_apply") or questions or posted_subject or app_info.get("asks_resume")))
    # shared posting parse + role match (pasted/URL posts). Required-reading URLs in the post are fetched ONCE
    # here before drafting, same-site allowlist, <=10 s per page, so the model actually reads them.
    # regenerate-drafts passes skip_docs_fetch=True to keep zero external discovery/scraping calls.
    posting = question_parser.parse_posting(
        lead.raw_text or "", role=lead.role or "", company=lead.company or "",
        apply_email=(lead.contact_email or ""),
        company_domain=lead.company_domain or lead.domain or "",
        docs_fetcher=None if skip_docs_fetch else question_parser.default_docs_fetcher) if post_lane else {}
    sub_questions = list(posting.get("sub_questions") or []) if is_application else []
    req_role = str(getattr(lead, "requested_role", "") or "").strip()
    role_title = str(posting.get("role_title") or lead.role or "").strip() if post_lane else ""
    if req_role:
        # Explicit role typed by Bhavesh in Telegram (post link / /hr) wins over the post's parsed role.
        role_title = req_role
        lead.role = req_role

    # attachment decision (moved before drafting so the deterministic post-processor knows which tail to build)
    # Every outreach email attaches the tailored CV/resume PDF, cold emails included (Bhavesh's rule).
    is_gmail_alert = (lead.source or "").lower() == "gmail-alert"
    if attach_override is not None:
        attach_resume = bool(attach_override)
    else:
        attach_resume = True

    # dynamic project ordering: Project #1 matches company problem, opening hook, JD and subject
    try:
        ranked = project_ranker.rank_projects(
            profile=profile, company=lead.company or "", role=lead.role or "", subject=posted_subject or "",
            jd_text=(lead.raw_text or ""), company_text=(getattr(lead, "site_text", "") or ""))
    except Exception:  # noqa: BLE001
        ranked = []

    # recipient-role-aware rotated closer (cold emails only); task noun + intro follow the company's likely role
    rkind = recipient_kind(str(lead.contact_role or ""))
    if req_role:
        role_kind = classify_role_kind(req_role, "", "")
    else:
        role_kind = classify_role_kind(role_title or (lead.role or ""), lead.raw_text or "",
                                       getattr(lead, "site_text", "") or "")
    cidx = int(closer_index if closer_index is not None else (getattr(lead, "id", 0) or 0))
    if not is_li and not is_application:
        closer_key, closer_text = pick_closer(rkind, cidx, closer_history, str(lead.contact_role or ""),
                                              role_kind=role_kind)
    else:
        closer_key, closer_text = "", ""

    base_prompt = build_draft_prompt(lead, profile, posting=posting or None, ranked_projects=ranked,
                                     closer_key=closer_key or None, closer=closer_text or None)
    if note:
        base_prompt += f"\nEXTRA INSTRUCTION FROM BHAVESH (must obey, never override truth rules): {note}\n"

    role_match = role_matcher.match_role(
        lead.raw_text or "", profile=profile, duration_hint=posting.get("duration") or "") if is_application else {}
    if ranked:
        rm_gh = dict(role_match.get("github_urls") or {})
        for rp in ranked:
            rm_gh.setdefault(rp.name, rp.github_url)
        role_match = {**role_match, "github_urls": rm_gh,
                      "featured_project": role_match.get("featured_project") or ranked[0].name,
                      "secondary_project": role_match.get("secondary_project") or (ranked[1].name if len(ranked) > 1 else "")}
    facts = qa_engine.load_facts(profile)
    shared_audit = None
    last_pinfo: dict = {}
    last_meta: dict = {}

    def _run(prompt_text: str):
        nonlocal shared_audit, last_pinfo, last_meta
        parsed = gemini.draft_email(prompt_text)
        if parsed is None:
            raise DraftValidationError("gemini returned unparseable JSON")
        req_track = str(getattr(lead, "requested_resume_track", "") or "").strip().lower()
        if req_track in VALID_RESUME_TRACKS:
            parsed["resume_track"] = req_track
        body_clean = _strip_banned_url_and_utc(str(parsed.get("body") or "").strip())
        body_clean = _clean_emdashes(body_clean)
        body_clean = _scrub_banned_fluff(body_clean)
        body_clean, pinfo = postprocess_body(
            body_clean, lead=lead, profile=profile, ranked=ranked, attach_resume=attach_resume,
            is_linkedin=is_li, is_application=is_application, closer_idx=cidx,
            closer_history=closer_history, role_title=role_title,
            closer=(closer_text or None), closer_key=(closer_key or None),
            company_text=(getattr(lead, "site_text", "") or ""), role_kind=role_kind)
        parsed["body"] = body_clean
        parsed["subject"] = normalize_copy(_clean_emdashes(parsed.get("subject", "")),
                                           protect=[lead.company or ""])
        if posted_subject:
            subj_clean = _clean_emdashes(posted_subject).strip()
            if 6 <= len(subj_clean) <= 80:
                parsed["subject"] = subj_clean
        if is_application and role_title:
            _norm_subj = lambda s: re.sub(r"\s+", " ", str(s or "")).strip().lower()  # noqa: E731
            if _norm_subj(role_title) not in _norm_subj(parsed.get("subject")):
                exact_subject = _clean_emdashes(f"Application: {role_title}")
                if len(exact_subject) <= 100:
                    parsed["subject"] = exact_subject
        if not is_application and not posted_subject:
            # Cold subjects must name the SAME role area as the intro line / closer (never backend in the
            # subject with an "AI internship" intro, or "ML intern" with an "AI internship" intro).
            parsed["subject"] = align_subject_role(parsed.get("subject", ""), role_kind, lead.company or "")
        cold_mode = "linkedin" if is_li else "cold"
        parsed = validate_draft(parsed, is_linkedin=is_li, cold_mode=cold_mode, questions=questions,
                                subject_max=80 if posted_subject else None, attach_resume=attach_resume)
        if questions:
            _validate_question_answers(parsed, questions)
        if is_application:
            _check_application_body(parsed["body"])
        lead.fit = parsed["fit"]
        lead.subject = parsed["subject"]
        lead.body = parsed["body"]
        lead.matched_project = str(parsed.get("matched_project", ""))[:200]
        lead.one_line_hook = str(parsed.get("one_line_hook", ""))[:300]
        lead.resume_track = req_track or parsed.get("resume_track", "ai")
        lead.attach_resume = bool(attach_resume)
        if is_li:
            lead.linkedin_comment = _clean_emdashes(parsed.get("linkedin_comment", ""))[:600]
            lead.linkedin_dm = _clean_emdashes(parsed.get("linkedin_dm", ""))[:1200]
            lead.linkedin_connect_note = _clean_emdashes(parsed.get("linkedin_connect_note", ""))[:290]
        else:
            lead.linkedin_comment = lead.linkedin_dm = lead.linkedin_connect_note = ""
        if attach_resume:
            attached_mention = re.search(
                r"(?:attach(?:ed|ing)?|enclos(?:ed|ing)?)[^.\n]{0,40}\b(?:cv|resume|r[eé]sum[eé])\b"
                r"|\b(?:cv|resume|r[eé]sum[eé])\b[^.\n]{0,25}\b(?:is|are)?\s*(?:attached|enclosed)\b",
                parsed["body"], re.I)
            if not attached_mention:
                raise DraftValidationError(
                    "the tailored CV/resume PDF is attached to this email: the body must state that the CV/resume is attached "
                    "(for example 'My CV is attached'), not offer to send it on reply")
        lead.personalization_evidence = str(parsed.get("personalization_evidence", ""))[:400]
        deadline = str(parsed.get("apply_deadline") or "").strip()
        if not deadline:
            m_dl = re.search(r"\bapply by\s+([A-Za-z]{3,9}\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s*\d{4})?|\d{1,2}\s+[A-Za-z]{3,9})", lead.raw_text or "", re.I)
            if m_dl:
                deadline = f"Apply by {m_dl.group(1)}"
        lead.apply_deadline = deadline[:120]
        answers_map = parsed.get("answers") if isinstance(parsed.get("answers"), dict) else None
        needs_human_items = detect_human_review_items(lead.raw_text or "", role_title or (lead.role or ""))
        email_meta = {
            "kind": "linkedin" if is_li else ("application" if is_application else "cold"),
            "role_title": role_title or (lead.role or ""),
            # Explicit user override on pasted / zero-JD posts: target_role must be named in subject + body,
            # and a work_mode_ask must stay a question (never a false 'your remote role' claim).
            "target_role": req_role or "",
            "explicit_target_role": bool(req_role),
            "work_mode_ask": getattr(lead, "work_mode_ask", "") or "",
            "jd_work_mode": _post_work_mode(lead),
            "greeting": pinfo.get("greeting") or greeting_line(lead),
            "featured_project": str((ranked[0].name if ranked else role_match.get("featured_project")) or ""),
            "attach_resume": bool(attach_resume),
            "docs": posting.get("docs_snapshot") or {},
            "recipient_email": lead.contact_email or "",
            "recipient_role": lead.contact_role or "",
            "recipient_first": greeting_first_name(lead),
            "company": lead.company or "",
            "closer_history": list(closer_history or ()),
            "attachment_size_bytes": attachment_size_bytes,
            "needs_human_items": needs_human_items,
        }
        shared_audit = qa_engine.audit_text(
            parsed["body"], facts=facts, mode="email", jd_excerpt=lead.raw_text or "",
            question="\n".join(questions), job_title=role_title or (lead.role or ""),
            sub_questions=sub_questions or None, email_meta=email_meta, role_match=role_match,
            docs=posting.get("docs_snapshot") or {},
            company_text=(((lead.raw_text or "") + "\n" + (lead.site_text or "")) if is_application
                          else (getattr(lead, "site_text", "") or "")),
            subject=parsed["subject"], attach_resume=bool(attach_resume), answers_map=answers_map)
        last_pinfo = dict(pinfo)
        last_meta = dict(email_meta)
        return parsed

    parsed = _run(base_prompt)
    attempts = 0
    while shared_audit is not None and (shared_audit.hard_errors or shared_audit.soft_errors) and attempts < max_rewrites:
        issues = [e for e in shared_audit.errors if e.severity in ("hard", "warn", "style")]
        if not issues:
            break
        rw_block = "\n".join(f"- [{e.code}] {e.message}" for e in issues)
        rw_prompt = (base_prompt
                     + "\n=== SHARED LINTER VIOLATIONS — FIX EVERY ONE WITH THE SMALLEST POSSIBLE EDIT ===\n"
                     + rw_block
                     + "\nKeep the exact subject/greeting, the mandatory intro line, the project order, the numbered "
                       "sub-question format, the exact repo URL and the 'Thanks,' / 'Bhavesh Sabnani' sign-off. Do not "
                       "rewrite sentences that have no listed issue, and never introduce a new banned word, cliché or "
                       "expanded acronym.\n")
        try:
            if _offpeak_regen_blocked(gemini):
                log.info("targeted regen skipped: outside DEEPSEEK_OFFPEAK_UTC window "
                         "(off-peak draft regeneration is opt-in) — keeping the previous valid draft")
                break
            parsed = _run(rw_prompt)
        except Exception as e:  # noqa: BLE001
            log.info("email targeted rewrite rejected (%s) — keeping the previous valid draft", e)
            break
        attempts += 1

    lead.review_blocked = bool(shared_audit is not None and shared_audit.hard_errors)
    if shared_audit is not None:
        audit_payload = shared_audit.to_dict()
        audit_payload["posting"] = {
            "role_title": posting.get("role_title") or "",
            "location": posting.get("location") or "",
            "duration": posting.get("duration") or "",
            "work_mode": posting.get("work_mode") or "",
            "reports_to": posting.get("reports_to") or "",
            "apply_channel": posting.get("apply_channel") or {},
            "sub_questions": sub_questions,
            "warnings": posting.get("warnings") or [],
            "docs_snapshot": {k: v for k, v in (posting.get("docs_snapshot") or {}).items() if k != "text"},
        }
        audit_payload["role_match"] = {
            "featured_project": role_match.get("featured_project") or "",
            "secondary_project": role_match.get("secondary_project") or "",
            "advantages": role_match.get("advantages") or [],
            "eligibility_gaps": role_match.get("eligibility_gaps") or [],
            "needs_human_review": bool(role_match.get("needs_human_review")),
            "unverified_assumptions": role_match.get("unverified_assumptions") or [],
        }
        audit_payload["ranked_projects"] = [rp.name for rp in ranked]
        audit_payload["needs_human_items"] = list(last_meta.get("needs_human_items") or [])
        audit_payload["needs_human_review"] = bool(audit_payload["needs_human_items"]) or bool(lead.review_blocked)
        audit_payload["attachment_size_bytes"] = attachment_size_bytes
        audit_payload["recipient_kind"] = last_pinfo.get("recipient_kind") or rkind
        audit_payload["closer_key"] = last_pinfo.get("closer_key") or closer_key
        lead.audit_json = json.dumps(audit_payload, ensure_ascii=False)[:8000]
        lead.audit_summary = _render_audit_summary(shared_audit, posting, role_match, lead, facts)[:2000]
    else:
        lead.audit_json = ""
        lead.audit_summary = ""
    lead.status = STATUS_DRAFTED
    if not lead.drafted_at:
        lead.drafted_at = utcnow()
    return lead

def _draft_with_retry(lead: Lead, settings, db: Database, gemini: GeminiClient, profile: dict,
                      note: str = "", **kwargs) -> Lead:
    # Up to 2 corrective retries — costs only LLM tokens, never re-spends Hunter/Datagma enrichment credits.
    cur_note = note
    for attempt in range(3):
        try:
            return _draft_for_lead(lead, settings, db, gemini, profile, note=cur_note, **kwargs)
        except DraftValidationError as first_err:
            if attempt == 2:
                raise
            extra = (
                " Write a COMPLETE 100-150 word email: keep the specific opener, the mandatory intro line, two "
                "concrete project sentences grounded in verified resume_facts, the CV-attached line, the project "
                "link block and the sign-off. Never reply with a terse 1-3 sentence application note."
            ) if "words outside allowed range" in str(first_err) else ""
            retry_note = (f"A previous draft was rejected for this exact reason: {first_err}. Fix ONLY that violation and "
                          f"obey every length, URL, zero-em-dash, and banned-phrase rule strictly.{extra}")
            cur_note = f"{note}\n{retry_note}" if note else retry_note


def _draft_extra_contacts(lead: Lead, lead_id: int | None, settings, db: Database,
                          gemini: GeminiClient, profile: dict) -> list[int]:
    """Draft a separate email for each additional verified contact collected for this company.

    Target model: 20 unique cold emails/day = 10 companies x 2 people. Each extra verified contact
    (stored by the enricher in `decision_makers`) becomes its own lead row with the same company /
    domain but a different recipient, so it gets its own Gmail draft, daily-cap slot and its own
    Day-4/Day-10 follow-up thread. The LinkedIn-post lane is never expanded (always 1 contact).
    Returns the ids of the newly drafted extra-contact rows.
    """
    if lead.lane == "paste" or lead.source in ("linkedin", "paste"):
        return []
    max_contacts = max(1, int(getattr(settings, "max_contacts_per_company", 2) or 2))
    max_extra = max_contacts - 1
    dms = list(lead.decision_makers or [])
    if max_extra <= 0 or not dms:
        return []
    from .textutil import clean_email_address
    from .verify import is_role_account, normalize_verify_status

    primary_email = (lead.contact_email or "").strip().lower()
    created: list[int] = []
    changed = False
    for dm in dms:
        if not isinstance(dm, dict) or dm.get("drafted") or dm.get("lead_id"):
            continue
        if len(created) >= max_extra:
            break
        email = str(dm.get("email") or "").strip().lower()
        if not email or email == primary_email or not clean_email_address(email):
            continue
        # HR/recruiter mailboxes (hr@, careers@, jobs@, talent@, recruiting@) ARE valid extra contacts;
        # other generic role mailboxes are still skipped (never duplicate a company's info@ inbox).
        if (is_role_account(email) and not is_hr_inbox(email)) or db.email_bounced(email) or db.lead_exists_for_email(email):
            dm["drafted"] = True  # already covered by another lead row — never duplicate
            changed = True
            continue
        vstatus = normalize_verify_status(dm.get("verify_status") or dm.get("status") or "")
        if vstatus == "catch_all":
            if not settings.allow_accept_all_send:
                continue
        elif vstatus not in settings.sendable_verify_statuses:
            continue
        if db.drafts_made_today() >= settings.daily_draft_cap:
            break
        first = str(dm.get("first") or "").strip()
        last = str(dm.get("last") or "").strip()
        name = str(dm.get("name") or f"{first} {last}".strip()).strip()
        if not first and name:
            first = name.split()[0]
        if not last and len(name.split()) > 1:
            last = name.split()[-1]
        clone = copy.copy(lead)
        clone.id = None
        clone.contact_email = email
        clone.contact_name = name
        clone.contact_first = first
        clone.contact_last = last
        clone.contact_role = str(dm.get("role") or "unknown")
        clone.verify_status = vstatus or "valid"
        clone.verify_detail = f"extra contact ({dm.get('email_provider') or 'finder'})"
        clone.email_provider = str(dm.get("email_provider") or lead.email_provider or "")
        clone.email_verifier = str(dm.get("email_verifier") or lead.email_verifier or "")
        clone.email_verification_status = clone.verify_status
        clone.subject = ""
        clone.body = ""
        clone.fit = ""
        clone.matched_project = ""
        clone.one_line_hook = ""
        clone.resume_track = ""
        clone.personalization_evidence = ""
        clone.apply_deadline = ""
        clone.audit_json = ""
        clone.audit_summary = ""
        clone.review_blocked = False
        clone.linkedin_comment = clone.linkedin_dm = clone.linkedin_connect_note = ""
        clone.status = STATUS_NEW
        clone.last_error = ""
        clone.drafted_at = ""
        clone.sent_at = ""
        clone.followup_stage = 0
        clone.gmail_draft_id = clone.gmail_message_id = clone.gmail_thread_id = ""
        clone.decision_makers = []
        clone.finder_attempts = []
        clone.verifier_attempts = []
        try:
            clone = _draft_with_retry(clone, settings, db, gemini, profile)
        except DraftValidationError as e:
            clone.status = STATUS_ENRICHED  # kept for `jobauto draft-pending`, no credits lost
            clone.last_error = f"extra-contact draft failed validation: {e}"
            _persist(db, clone)
            dm["drafted"] = True
            changed = True
            continue
        cid = _persist(db, clone)
        if cid:
            created.append(cid)
            dm["drafted"] = True
            dm["lead_id"] = cid
            changed = True
    if changed and lead_id:
        db.update_lead(lead_id, decision_makers=json.dumps(dms, ensure_ascii=False))
    return created


# ----------------------- global merge, sort & reserved slots -----------------------
def _merge_two(primary: Lead, other: Lead) -> Lead:
    # Union of source labels
    src_list = [s for s in (primary.sources or primary.source or "").split(",") if s]
    for s in [other.source] + (other.sources or "").split(","):
        if s and s not in src_list:
            src_list.append(s)
    primary.sources = ",".join(src_list)

    # Union of candidate emails (preserving primary's verified/inline priority)
    ce: list[str] = []
    for e in list(primary.candidate_emails or []) + ([primary.contact_email] if primary.contact_email else []) + \
             list(other.candidate_emails or []) + ([other.contact_email] if other.contact_email else []):
        if e and e not in ce:
            ce.append(e)
    primary.candidate_emails = ce[:12]
    if not primary.contact_email and other.contact_email:
        primary.contact_email = other.contact_email
        if not primary.contact_name and other.contact_name:
            primary.contact_name = other.contact_name

    # Merge raw_text with source attribution
    if other.raw_text and other.raw_text[:120] not in primary.raw_text:
        primary.raw_text = f"{primary.raw_text}\n\n[also from {other.source}]\n{other.raw_text}"[:9000]
    primary.stack_hits = list(dict.fromkeys(list(primary.stack_hits or []) + list(other.stack_hits or [])))
    dm_names = {str(d.get("name", "")).lower() for d in (primary.decision_makers or []) if isinstance(d, dict)}
    for d in (other.decision_makers or []):
        if isinstance(d, dict) and str(d.get("name", "")).lower() not in dm_names:
            primary.decision_makers.append(d)
            dm_names.add(str(d.get("name", "")).lower())

    # Funding signals: freshest dated funding wins; YC directory never injects recency
    if other.funded:
        primary.funded = True
    if other.funding_days_ago is not None:
        if primary.funding_days_ago is None or other.funding_days_ago < primary.funding_days_ago:
            primary.funding_days_ago = other.funding_days_ago
    if other.funding_pub_date and other.funding_pub_date > (primary.funding_pub_date or ""):
        primary.funding_pub_date = other.funding_pub_date
    if other.funding_summary and (not primary.funding_summary or (other.funded and not is_funding_rss(primary))):
        primary.funding_summary = other.funding_summary
    if (primary.funding_stage or "unknown") in ("unknown", "none") and (other.funding_stage or "unknown") not in ("unknown", "none"):
        primary.funding_stage = other.funding_stage

    if not primary.application_link and other.application_link:
        primary.application_link = other.application_link
    elif primary.source != "himalayas" and other.source == "himalayas" and other.application_link:
        primary.application_link = other.application_link  # keep verbatim Himalayas applicationLink available

    primary.remote = bool(primary.remote or other.remote)
    primary.intern = bool(primary.intern or other.intern)
    primary.stipend_signal = bool(primary.stipend_signal or other.stipend_signal)
    if not primary.contact_role or primary.contact_role in ("unknown", ""):
        if other.contact_role and other.contact_role not in ("unknown", ""):
            primary.contact_role = other.contact_role
    # Earliest local first_seen_at wins (never reset age clock on re-collection)
    fs_vals = [x for x in (primary.first_seen_at, other.first_seen_at) if x]
    if fs_vals:
        primary.first_seen_at = min(fs_vals)
    return primary


def deduplicate_and_merge(leads: list[Lead], settings, db: Database | None = None) -> list[tuple[Lead, int | None]]:
    """Merge leads by canonical company domain (or source_url when domain unknown). Returns [(lead, retry_row_id)]."""
    # Prioritize funding/YC/launch startup signals as primary so company.source reflects cold-pitch lane
    def _prim_rank(l: Lead):
        return (1 if is_startup_cold_pitch(l) else 0, 1 if l.funded else 0, 1 if l.funding_pub_date else 0)

    ordered = sorted(leads, key=_prim_rank, reverse=True)
    groups: dict[str, Lead] = {}
    order: list[str] = []
    for l in ordered:
        if getattr(l, "lane", "cold") != "cold":
            continue  # strict isolation: apply_manual jobs NEVER enter cold pipeline
        cdom = canonical_company_domain(l.domain or "") or canonical_company_domain(l.company_domain or "")
        if cdom:
            l.domain = cdom
            l.company_domain = cdom
            key = f"dom:{cdom}"
        else:
            l.company_domain = ""
            key = f"url:{l.source_url}" if l.source_url else f"co:{l.company.lower()}|{l.role}"
        if key not in groups:
            groups[key] = l
            order.append(key)
        else:
            _merge_two(groups[key], l)

    out: list[tuple[Lead, int | None]] = []
    for key in order:
        lead = groups[key]
        retry_id = None
        db_first_seen = ""
        if db is not None:
            db_row = None
            if lead.source_url:
                try:
                    db_row = db.find_by_source_url(lead.source_url)
                except Exception:  # noqa: BLE001
                    db_row = None
            if db_row is None and lead.company_domain:
                try:
                    failed_rows = db.find_leads_by_domain(lead.company_domain, statuses=(STATUS_FAILED_FETCH,), limit=5)
                    # Pick a failed_fetch row whose source_url matches OR a fresh merged lead for that company
                    db_row = next((r for r in failed_rows if r["source_url"] == lead.source_url), failed_rows[0] if failed_rows and not lead.source_url else None)
                except Exception:  # noqa: BLE001
                    db_row = None
            if db_row is not None:
                db_first_seen = db_row["first_seen_at"] or ""
                if db_row["status"] == STATUS_FAILED_FETCH and int(db_row["retry_count"] or 0) < int(getattr(settings, "max_fetch_retries", 3)):
                    retry_id = int(db_row["id"])
                    lead.retry_count = int(db_row["retry_count"] or 0)
                elif lead.source_url and db_row["source_url"] == lead.source_url and db_row["status"] in (
                        "drafted", "pending_approval", "sent", "gmail_draft", "approved", "enriched",
                        "held_accept_all", "rejected_hard", "rejected_score", "skipped"):
                    # Exact same posting already handled in a non-retryable state -> don't burn site/Gemini credits again
                    lead.status = STATUS_NEW
                    lead.last_error = f"__duplicate_source_url__ (existing status={db_row['status']})"
            if db_row is not None and not (lead.domain or lead.company_domain):
                # Reuse a domain already resolved for this source_url on retries (no second web lookup)
                saved_dom = (db_row["domain"] or db_row["company_domain"] or "").strip()
                if saved_dom and not is_blocked_domain(saved_dom):
                    lead.domain = saved_dom
                    lead.company_domain = canonical_company_domain(saved_dom) or saved_dom
            if db_first_seen and (not lead.first_seen_at or db_first_seen < lead.first_seen_at):
                lead.first_seen_at = db_first_seen
        out.append((lead, retry_id))
    return out


def _signal_ts(lead: Lead) -> float:
    dt = _parse_dt(lead.funding_pub_date or lead.pub_date or lead.first_seen_at or "")
    return dt.timestamp() if dt else 0.0


def lane_rotation_day(settings=None, *, now: datetime | None = None) -> tuple[int, bool]:
    """IST day-of-month and whether today is funding-first (odd) or YC/hiring-first (even)."""
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    day = now.astimezone(IST).day
    enabled = True if settings is None else bool(getattr(settings, "lane_rotation", True))
    # Rotation off -> always funding-first (legacy behaviour); on -> odd funding-first, even YC/hiring-first.
    return day, ((not enabled) or (day % 2 == 1))


# ----------------------- India + AI startup daily guarantee -----------------------
_INDIAN_CITY_RX = re.compile(
    r"\b(?:bengaluru|bangalore|hyderabad|mumbai|navi mumbai|pune|chennai|new delhi|delhi ncr|delhi|"
    r"gurgaon|gurugram|noida|greater noida|ahmedabad|jaipur|chandigarh|mohali|panchkula|indore|kochi|"
    r"kozhikode|kolkata|surat|vadodara|lucknow|nagpur|coimbatore|trivandrum|thiruvananthapuram|"
    r"bhubaneswar|mysuru|mysore|goa|dehradun|bhopal|visakhapatnam|vijayawada|remote \(india\))\b", re.I)
_INDIA_SOURCES = {"gullyhire", "hiredoor", "rss:inc42", "rss:entrackr", "rss:yourstory"}
_AI_STARTUP_RX = re.compile(
    r"\b(?:ai|artificial intelligence|machine learning|ml|llms?|gen ?ai|generative ai|rag|agentic|nlp|"
    r"computer vision|deep learning|data science|ai/ml|ai agents?|ai platform|ai startup)\b", re.I)


def is_indian_startup(lead: Lead) -> bool:
    """True when the lead is an Indian startup (Indian boards/media, .in domain, or Indian city/location).
    India is only a preference when config (job_search.eligible_regions / ELIGIBLE_REGIONS) includes India."""
    if not eligibility.india_selected():
        return False
    src = (getattr(lead, "source", "") or "").strip().lower()
    if src in _INDIA_SOURCES:
        return True
    dom = (getattr(lead, "domain", "") or getattr(lead, "company_domain", "") or "").strip().lower()
    if dom.endswith(".in") or dom.endswith(".co.in"):
        return True
    hay = " ".join(str(x or "") for x in (
        getattr(lead, "raw_text", ""), getattr(lead, "site_text", ""), getattr(lead, "role", ""),
        getattr(lead, "funding_summary", ""), getattr(lead, "company", "")))
    return bool(_INDIAN_CITY_RX.search(hay))


def is_ai_startup(lead: Lead) -> bool:
    """True when the company/role is AI/ML/GenAI focused (AI startup or AI intern role)."""
    hay = " ".join(str(x or "") for x in (
        getattr(lead, "company", ""), getattr(lead, "role", ""), getattr(lead, "raw_text", ""),
        getattr(lead, "site_text", ""), getattr(lead, "funding_summary", ""), getattr(lead, "stack_hits", "")))
    return bool(_AI_STARTUP_RX.search(hay))


def candidate_priority(lead: Lead, *, funding_first: bool = True) -> tuple:
    """Pre-classification priority (higher = processed first within MAX_CANDIDATES_PER_RUN).

    Indian AI startups first, then other Indian startups (so >=3 Indian companies incl. an AI startup are
    drafted every day), then the lane rotation: odd IST days funding news first, even days YC/hiring first.
    """
    s = (lead.source or "").strip().lower()
    fresh_funding = 1 if (is_funding_rss(lead) and lead.funded) else 0
    hiring_post = 1 if (is_job_like(s) and not is_paste_like(s)) else 0
    pitch = 1 if is_startup_cold_pitch(lead) else 0
    india_boost = 2 if (is_indian_startup(lead) and is_ai_startup(lead)) else (1 if is_indian_startup(lead) else 0)
    if funding_first:
        return (india_boost, 1 if s != "yc" else 0, fresh_funding, hiring_post,
                pitch, int(lead.funded or 0), 1 if lead.intern else 0, 0)
    return (india_boost, 1 if (s == "yc" or hiring_post) else 0, 1 if s == "yc" else 0, hiring_post,
            fresh_funding, pitch, int(lead.funded or 0), 1 if lead.intern else 0)


def _pre_score_floor(lead: Lead, settings) -> int:
    floor = max(0, int(getattr(settings, "score_threshold", 50) or 50) - 15)
    if (lead.source or "").strip().lower() == "yc":
        floor = min(floor, max(0, int(getattr(settings, "yc_pre_score_floor", 15) or 0)))
    return floor


def _final_score_threshold(lead: Lead, settings) -> int:
    threshold = max(0, int(getattr(settings, "score_threshold", 50) or 50))
    if (lead.source or "").strip().lower() == "yc":
        threshold = min(threshold, max(0, int(getattr(settings, "yc_score_threshold", 30) or 0)))
    return threshold


def sort_leads_globally(leads: list[Lead]) -> list[Lead]:
    """Global sort BEFORE paid calls: (funding_tier DESC, score DESC, signal_date DESC)."""
    return sorted(leads, key=lambda l: (int(l.funding_tier or 0), int(l.score or 0), _signal_ts(l)), reverse=True)


def enrichment_order(leads: list[Lead], settings, *, funding_first: bool = True) -> list[Lead]:
    """Paid-credit queue order.

    Funding-first days: FUNDED_DAILY_RESERVED_SLOTS gives recently funded startups first claim,
    then global (funding_tier, score, signal_date) order.
    YC/hiring-first days: YC and hiring posts lead, funded reserved slots are disabled, then
    global (funding_tier, score, signal_date) order within each lane.
    """
    if not funding_first:
        return sorted(leads, key=lambda l: (candidate_priority(l, funding_first=False)[:4],
                                            int(l.funding_tier or 0), int(l.score or 0), _signal_ts(l)), reverse=True)
    ordered = sort_leads_globally(leads)
    reserved_n = max(0, int(getattr(settings, "funded_daily_reserved_slots", 3) or 0))
    reserved = [l for l in ordered if int(l.funding_tier or 0) >= 1][:reserved_n]
    used = {id(l) for l in reserved}
    rest = [l for l in ordered if id(l) not in used]
    return reserved + rest


# ----------------------- two-lane daily slot allocation -----------------------
def _company_key(lead: Lead) -> str:
    return ((getattr(lead, "company_domain", "") or "")
            or canonical_company_domain(getattr(lead, "domain", "") or "")
            or (getattr(lead, "domain", "") or "")
            or (getattr(lead, "company", "") or "")
            or (getattr(lead, "source_url", "") or "")).strip().lower()


def lead_slot_lane(lead: Lead) -> str:
    """Slot lane for allocation: 'hiring' (active open role, incl. dual) or 'funded' (funding-only)."""
    lane = (getattr(lead, "score_lane", "") or "").strip().lower()
    if lane in ("hiring", "dual"):
        return "hiring"
    if lane == "funded":
        return "funded"
    return "hiring" if is_hiring_lead(lead) else "funded"


def plan_daily_selection(leads: list[Lead], settings, *, funding_first: bool = False,
                         now: datetime | None = None) -> tuple[list[Lead], dict]:
    """Two-lane company-level daily slot allocation with spillover.

    * Only leads with ``score >= threshold`` qualify (YC keeps its relaxed gate).
    * Companies are bucketed into ``hiring`` (active open role, incl. dual-signal leads) and
      ``funded`` (funding signal only, no open role); each bucket is ranked by score DESC, recency.
    * Picks up to HIRING_DAILY_RESERVED_SLOTS hiring companies and FUNDED_DAILY_RESERVED_SLOTS
      funded companies (both counted in COMPANIES, not drafts/contacts).
    * Spillover fills any remaining company capacity (DAILY_DRAFT_CAP // max_contacts_per_company)
      with the highest-scoring leftover companies from either lane, so unused slots never go to waste.
    """
    thr_default = max(0, int(getattr(settings, "score_threshold", 50) or 50))
    yc_thr = max(0, int(getattr(settings, "yc_score_threshold", 30) or 30))
    cap = max(1, int(getattr(settings, "daily_draft_cap", 10) or 10))
    per_company = max(1, int(getattr(settings, "max_contacts_per_company", 2) or 2))
    max_companies = max(1, (cap + per_company - 1) // per_company)   # ceil(cap / per_company): 20/2=10, 3/2=2
    hiring_quota = min(max(0, int(getattr(settings, "hiring_daily_reserved_slots", 3) or 0)), max_companies)
    funded_quota = min(max(0, int(getattr(settings, "funded_daily_reserved_slots", 2) or 0)),
                       max_companies - hiring_quota)

    def _qualifies(l: Lead) -> bool:
        t = yc_thr if (l.source or "").strip().lower() == "yc" else thr_default
        return int(l.score or 0) >= t

    def _rank(l: Lead):
        return (int(l.score or 0), _signal_ts(l))

    best: dict[str, Lead] = {}
    for l in leads:
        if not _qualifies(l):
            continue
        ck = _company_key(l)
        cur = best.get(ck)
        if cur is None or _rank(l) > _rank(cur):
            best[ck] = l

    below_keys: dict[str, set] = {"hiring": set(), "funded": set()}
    for l in leads:
        ck = _company_key(l)
        if ck in best:
            continue
        below_keys[lead_slot_lane(l)].add(ck)
    below = {k: len(v) for k, v in below_keys.items()}

    hiring_pool = sorted([l for l in best.values() if lead_slot_lane(l) == "hiring"], key=_rank, reverse=True)
    funded_pool = sorted([l for l in best.values() if lead_slot_lane(l) == "funded"], key=_rank, reverse=True)

    # --- daily India + AI startup guarantee: >=3 Indian startup companies (incl. >=1 AI startup) every day ---
    india_quota = min(max(0, int(getattr(settings, "india_daily_reserved_slots", 3) or 0)), max_companies)
    india_ai_quota = min(max(0, int(getattr(settings, "india_ai_daily_reserved_slots", 1) or 0)), india_quota)
    india_ai_pool = sorted([l for l in best.values() if is_indian_startup(l) and is_ai_startup(l)],
                           key=_rank, reverse=True)
    india_pool = sorted([l for l in best.values() if is_indian_startup(l)], key=_rank, reverse=True)
    picked_india: list[Lead] = list(india_ai_pool[:india_ai_quota])
    used_india = {id(l) for l in picked_india}
    for l in india_pool:
        if len(picked_india) >= india_quota:
            break
        if id(l) in used_india:
            continue
        picked_india.append(l)
        used_india.add(id(l))
    india_companies = len(picked_india)
    india_ai_companies = sum(1 for l in picked_india if is_ai_startup(l))

    hiring_pool = [l for l in hiring_pool if id(l) not in used_india]
    funded_pool = [l for l in funded_pool if id(l) not in used_india]
    remaining_after_india = max(0, max_companies - india_companies)
    h_quota = min(hiring_quota, remaining_after_india)
    f_quota = min(funded_quota, max(0, remaining_after_india - h_quota))
    picked_h = hiring_pool[:h_quota]
    picked_f = funded_pool[:f_quota]
    remaining_slots = max(0, max_companies - india_companies - len(picked_h) - len(picked_f))
    leftovers = sorted(hiring_pool[h_quota:] + funded_pool[f_quota:], key=_rank, reverse=True)
    spill = leftovers[:remaining_slots]

    # India/AI picks are placed first so they are drafted before the daily cap can be reached.
    ordered = ((picked_india + picked_f + picked_h + spill) if funding_first
               else (picked_india + picked_h + picked_f + spill))

    spill_h = sum(1 for l in spill if lead_slot_lane(l) == "hiring")
    spill_f = len(spill) - spill_h
    h_companies = len(picked_h) + spill_h
    f_companies = len(picked_f) + spill_f
    stats = {
        "hiring_companies": h_companies,
        "funded_companies": f_companies,
        "india_companies": india_companies,
        "india_ai_companies": india_ai_companies,
        "india_quota": india_quota,
        "india_ai_quota": india_ai_quota,
        "india_pool_available": len(india_pool),
        "india_ai_pool_available": len(india_ai_pool),
        "hiring_drafts": min(cap, h_companies * per_company),
        "funded_drafts": min(cap, f_companies * per_company),
        "india_drafts": min(cap, india_companies * per_company),
        "spillover": len(spill),
        "spillover_hiring": spill_h,
        "spillover_funded": spill_f,
        "dropped_below_threshold": below,
        "max_companies": max_companies,
        "per_company": per_company,
        "hiring_quota": hiring_quota,
        "funded_quota": funded_quota,
        "selected_companies": len(ordered),
        "unselected_qualified": max(0, len(best) - len(ordered)),
    }
    stats["summary"] = (
        f"selected hiring={h_companies} companies ({h_companies * per_company} drafts), "
        f"funded={f_companies} companies ({f_companies * per_company} drafts), "
        f"spillover={len(spill)}, "
        f"dropped_below_threshold={{hiring: {below['hiring']}, funded: {below['funded']}}}, "
        f"india={india_companies} (ai={india_ai_companies})"
    )
    return ordered, stats


# ----------------------- persistence helpers -----------------------
def _persist(db: Database, lead: Lead, existing_id: int | None = None) -> int | None:
    lead.company_domain = lead.company_domain or canonical_company_domain(lead.domain or "") or lead.domain
    if not lead.first_seen_at:
        lead.first_seen_at = utcnow()
    if not lead.email_verification_status:
        lead.email_verification_status = lead.verify_status or "unknown"
    return db.save_new_lead(lead, existing_id)


def _apply_classification(lead: Lead, cls: dict) -> None:
    lead.work_mode = cls.get("work_mode", "unclear") or "unclear"
    lead.remote_india_eligible = cls.get("remote_india_eligible")
    lead.pay_status = cls.get("pay_status", "unknown") or "unknown"
    lead.pay_evidence = cls.get("pay_evidence", "") or ""

    # Funding stage & recency: NEVER award funding recency from YC directory or Show HN / job boards
    local_stage = parse_funding_stage_local(f"{lead.funding_summary} {lead.raw_text[:1200]}")
    cls_stage = cls.get("funding_stage") or "unknown"
    if cls_stage not in ("unknown", "none"):
        lead.funding_stage = cls_stage
    elif local_stage != "unknown":
        lead.funding_stage = local_stage

    if lead.source == "yc" or lead.source == "show-hn" or lead.source.startswith("launch:"):
        lead.funding_days_ago = None
        if lead.source in ("show-hn",) or lead.source.startswith("launch:"):
            lead.funded = False
            lead.funding_stage = "none" if lead.source.startswith("launch:") or lead.source == "show-hn" else lead.funding_stage
    elif is_funding_rss(lead):
        # Dated RSS pubDate (computed at ingestion) is authoritative over LLM relative-day arithmetic
        if lead.funding_days_ago is None and cls.get("funding_days_ago") is not None:
            lead.funding_days_ago = cls["funding_days_ago"]
    else:
        # Job boards / paste are not funding announcements unless genuinely dated funding text exists
        if not lead.funded:
            lead.funding_days_ago = None

    if cls.get("decision_makers"):
        # Merge grounded classifier people with any already present (dedup by name)
        seen = {str(d.get("name", "")).lower() for d in (lead.decision_makers or [])}
        for d in cls["decision_makers"]:
            if str(d.get("name", "")).lower() not in seen:
                lead.decision_makers.append(d)
                seen.add(str(d.get("name", "")).lower())
    cls_company = str(cls.get("company") or "").strip()
    cls_role = str(cls.get("role") or "").strip()
    if cls_company and (
        not lead.company
        or lead.company in ("HN startup", "Unknown company")
        or (is_paste_like(lead.source) and looks_like_role_title(lead.company))
    ):
        lead.company = cls_company
    if cls_role and (
        not lead.role
        or lead.role.startswith("Cold startup")
        or lead.role.startswith("Founding engineer (")
        or lead.role in ("Remote internship (post)", "Unknown role", "Unknown")
    ):
        lead.role = cls_role
    lead.is_genuine = bool(cls.get("is_genuine", True))
    lead.genuineness_confidence = int(cls.get("confidence") or 0)
    lead.classification_json = json.dumps({k: v for k, v in cls.items() if not k.startswith("_")}, ensure_ascii=False)
    lead.remote = bool(lead.work_mode == "remote") or (bool(lead.remote) and lead.work_mode == "unclear")
    if lead.pay_status == "paid":
        lead.stipend_signal = True
    if cls.get("is_scam_or_paid_program"):
        # Never treat 'write up to 10k/mo' style bait as a paid stipend, and ensure policy_violations blocks it
        lead.pay_status = "unknown"
        lead.pay_evidence = ""
        lead.stipend_signal = False
        lead.is_genuine = False


# ----------------------- single-lead pipeline (manual paste / add-url / process_lead) -----------------------
_ROLE_PLACEHOLDERS = {"", "remote internship (post)", "unknown", "unknown role", "unknown company"}
_WORD_RE = re.compile(r"[a-z0-9+#]{2,}")


_POST_BODY_SPLIT_RE = re.compile(r"--- (?:site|careers page) ---")


def _post_body(text: str) -> str:
    """The user-supplied post text only (site/careers-page text the bot fetched is appended after a marker)."""
    return _POST_BODY_SPLIT_RE.split(text or "", maxsplit=1)[0]


def _post_signature(text: str) -> str:
    t = _post_body(text)
    t = re.sub(r"\s+", " ", t).strip().lower()
    if not t:
        return ""
    return hashlib.sha1(t[:6000].encode("utf-8", "ignore")).hexdigest()


def _post_tokens(text: str) -> set[str]:
    t = _post_body(text).lower()
    return set(_WORD_RE.findall(t))


def _norm_role(role: str) -> str:
    r = re.sub(r"\s+", " ", (role or "")).strip().lower()
    return "" if r in _ROLE_PLACEHOLDERS else r


def _same_post_lead_id(db: Database, lead: Lead) -> int | None:
    """Existing lead row created from the same user-supplied post.

    Matches the same URL, the exact same post text, or (when the user re-copies the post from the page with
    extra footer/privacy text or slight edits) the same company + a high word overlap with the earlier post.
    """
    url = (lead.source_url or "").strip()
    if url:
        row = db.find_by_source_url(url)
        if row is not None:
            return int(row["id"])
    dom = lead.company_domain or lead.domain
    sig = _post_signature(lead.raw_text)
    new_tokens = _post_tokens(lead.raw_text)
    new_role = _norm_role(lead.role)
    if not dom or not new_tokens:
        return None
    try:
        rows = db.find_leads_by_domain(dom, limit=20)
    except Exception:  # noqa: BLE001
        return None
    fuzzy_id = None
    for row in rows:
        if (row["source"] or "") not in ("paste", "linkedin"):
            continue
        rraw = row["raw_text"] or ""
        if sig and _post_signature(rraw) == sig:
            return int(row["id"])
        r_role = _norm_role(row["role"] or "")
        r_tokens = _post_tokens(rraw)
        if not r_tokens:
            continue
        overlap = len(new_tokens & r_tokens) / max(1, min(len(new_tokens), len(r_tokens)))
        # An explicit user target_role (e.g. "Product Engineering") can differ from the role scraped
        # from the old pasted post ("Product Engineering Data Analytics & AI"): high post overlap wins.
        if (new_role and r_role and new_role != r_role
                and not (getattr(lead, "requested_role", "") and overlap >= 0.6)):
            continue  # clearly a different role at the same company
        if overlap >= 0.5 and fuzzy_id is None:
            fuzzy_id = int(row["id"])
    return fuzzy_id


_REUSABLE_POST_STATUSES = ("new", "rejected_hard", "rejected_score", "failed_fetch", "enriched")


def _apply_careers_instructions(lead: Lead, settings) -> bool:
    """A pasted job post often stops at the role block ("Apply for this role" is a button/mailto), so the
    "How to apply" section (apply email, subject line, CV request, screening questions) is missing.
    Fetch the company's careers page and read the application instructions from it before any policy check.
    """
    if (lead.source or "").strip().lower() != "paste" or not lead.domain:
        return False
    if "--- careers page ---" in (lead.raw_text or ""):
        return False  # the careers page / its "How to apply" block is already part of the post text (URL lane)
    from .jobpost import application_instructions as _app_instr, needs_apply_lookup
    if not needs_apply_lookup(_post_body(lead.raw_text)):
        return False
    careers_text = fetch_careers_page_text(lead.domain, settings, role_hint=lead.role)
    if not careers_text:
        return False
    lead.raw_text = ((lead.raw_text or "").rstrip() + "\n\n--- careers page ---\n" + careers_text)[:16000]
    from .textutil import extract_emails as _extract_emails
    for e in _extract_emails(careers_text):
        if e not in lead.candidate_emails:
            lead.candidate_emails.append(e)
    post_info = _app_instr(lead.raw_text)
    apply_mail = str(post_info.get("apply_email") or "").strip()
    if apply_mail and (post_info.get("is_email_apply") or post_info.get("asks_resume")) \
            and apply_mail != (lead.contact_email or "").strip().lower():
        lead.contact_email = apply_mail
        lead.candidate_emails = [apply_mail] + [e for e in lead.candidate_emails if e != apply_mail]
    return True


def process_lead(lead: Lead, settings, db: Database, gemini: GeminiClient, enricher: Enricher,
                 profile: dict, *, skip_cap: bool = False, force: bool = False,
                 notify_fn=None) -> str:
    """Full single-lead pipeline used by `jobauto add-url` / `jobauto add-text` (global run uses run_daily)."""
    domain = canonical_company_domain(lead.domain or lead.company_domain) or lead.domain
    lead.domain = domain
    lead.company_domain = canonical_company_domain(domain) if domain else ""
    manual_paste = is_paste_like(lead.source) or (lead.lane or "") == "paste"
    draft_auto = (settings.send_mode == "draft" and getattr(settings, "auto_gmail_drafts", True))
    # A manually pasted post goes into a human-reviewed Gmail Draft; discovery score floors must not
    # silently skip a post the user explicitly asked us to draft. Safety/policy checks still run.
    paste_draft_relaxed = draft_auto and manual_paste
    existing_id = None
    stale_draft_id = ""
    if not force and lead.company_domain:
        on_cd, why = db.is_company_on_cooldown(lead.company_domain, settings.company_cooldown_days)
        if on_cd:
            # Re-sending the SAME post (user pasted it again, e.g. after a rules fix) regenerates that lead
            # in place instead of being blocked by the company cooldown. A different post at the same company
            # is still a duplicate.
            if is_paste_like(lead.source):
                existing_id = _same_post_lead_id(db, lead)
            if existing_id is None:
                return "duplicate"
        elif is_paste_like(lead.source):
            # Same post again after a rejected / failed / parked attempt (never contacted): reuse that row
            # instead of piling up duplicate rows for the same posting.
            cand = _same_post_lead_id(db, lead)
            if cand is not None:
                crow = db.get_lead(cand)
                if crow is not None and (crow["status"] or "") in _REUSABLE_POST_STATUSES:
                    existing_id = cand
        if existing_id is not None:
            lead.id = existing_id
            old_row = db.get_lead(existing_id)
            stale_draft_id = str((old_row["gmail_draft_id"] if old_row is not None else "") or "")
            db.update_lead(existing_id, status=STATUS_NEW, gmail_draft_id="", gmail_message_id="",
                           gmail_thread_id="", subject="", body="", attach_resume=0, drafted_at="",
                           last_error="")

    # Read the posting's own application instructions (careers page) before the policy gate: a pasted post
    # that only says "Apply for this role" still names its apply email on the careers page.
    if not force:
        try:
            _apply_careers_instructions(lead, settings)
        except Exception as e:  # noqa: BLE001
            log.info("careers-page instruction lookup skipped: %s", type(e).__name__)

    reasons = policy_violations(lead, settings) if not force else []
    av = age_violation(lead, settings) if not force else ""
    if av:
        reasons.append(av)
    if reasons:
        lead.status = STATUS_REJECTED_HARD
        lead.last_error = "; ".join(reasons)
        _persist(db, lead, existing_id)
        return lead.status

    target = lead.domain or ("" if "linkedin.com" in (lead.source_url or "").lower() else lead.source_url)
    if target:
        site_text, meta = fetch_site_text_detailed(target, settings)
        lead.site_text = site_text
        lead.site_fetched = True
        for e in meta.get("emails", []):
            if e not in lead.candidate_emails:
                lead.candidate_emails.append(e)
        if not site_text and meta.get("transient") and len(lead.raw_text.strip()) < 200 and not lead.contact_email:
            lead.status = STATUS_FAILED_FETCH
            lead.retry_count = 1
            lead.last_attempt_at = utcnow()
            lead.last_error = "transient site fetch failure — retryable next run"
            _persist(db, lead, existing_id)
            return lead.status

    combined = f"{lead.raw_text[:5000]}\n\n{lead.site_text[:4500]}".strip()
    if _llm_job_budget_take(settings):
        cls = gemini.classify_lead(combined, lane=lead.lane, source=lead.source, company_hint=lead.company)
    else:
        cls = None  # MAX_LLM_JOBS_PER_RUN reached — local heuristic only, 0 LLM tokens
        log.info("MAX_LLM_JOBS_PER_RUN reached — classifying %s with the local heuristic", lead.company or lead.source)
    if not isinstance(cls, dict):
        cls = gemini.heuristic_classify(combined)
    _apply_classification(lead, cls)
    lead.score = score_lead(lead, settings)

    if not force:
        if is_paste_like(lead.source) and not lead.is_genuine:
            lead.status = STATUS_REJECTED_HARD
            lead.last_error = f"classifier: not genuine ({lead.genuineness_confidence})"
            _persist(db, lead, existing_id)
            return lead.status
        post_reasons = policy_violations(lead, settings)
        if post_reasons:
            lead.status = STATUS_REJECTED_HARD
            lead.last_error = "; ".join(post_reasons)
            _persist(db, lead, existing_id)
            return lead.status
        pre_floor = _pre_score_floor(lead, settings)
        if lead.score < pre_floor and not paste_draft_relaxed:
            lead.status = STATUS_REJECTED_SCORE
            lead.last_error = f"post-site score {lead.score} below pre-enrichment floor {pre_floor}"
            _persist(db, lead, existing_id)
            return lead.status

    if not skip_cap and db.drafts_made_today() >= settings.daily_draft_cap:
        lead.status = STATUS_ENRICHED  # nothing persisted yet for unpaid? Don't insert; caller checks return
        return "daily_cap"

    enricher.enrich(lead)
    if paste_draft_relaxed:
        # Explicit user-supplied post link: human reviews every draft in Gmail before hitting Send.
        # Allow inline emails even if catch-all held or verifier credits capped — never 'invalid' ones.
        if lead.status == STATUS_HELD_ACCEPT_ALL and lead.contact_email:
            lead.status = STATUS_ENRICHED
            lead.last_error = ""
        if lead.contact_email and lead.verify_status in ("invalid", "bounced"):
            lead.contact_email = ""
        if not lead.contact_email:
            from .textutil import clean_email_address
            for cand in (lead.candidate_emails or []):
                ce = clean_email_address(cand or "")
                if ce and not db.email_bounced(ce):
                    lead.contact_email = ce
                    lead.verify_status = lead.verify_status or "unknown"
                    lead.email_verification_status = lead.verify_status
                    break
    if lead.status == STATUS_HELD_ACCEPT_ALL:
        _persist(db, lead, existing_id)
        return lead.status
    if not paste_draft_relaxed and (not lead.contact_email or lead.verify_status not in settings.sendable_verify_statuses):
        lead.status = STATUS_REJECTED_HARD
        lead.last_error = lead.last_error or f"email verification failed/unusable ({lead.verify_status})"
        _persist(db, lead, existing_id)
        return lead.status

    lead.score = score_lead(lead, settings)
    final_threshold = _final_score_threshold(lead, settings)
    if lead.score < final_threshold and not force and not paste_draft_relaxed:
        lead.status = STATUS_REJECTED_SCORE
        lead.last_error = f"post-enrichment score {lead.score} < {final_threshold}"
        _persist(db, lead, existing_id)
        return lead.status

    if gemini.available:
        try:
            _draft_with_retry(lead, settings, db, gemini, profile)
        except DraftValidationError as e:
            # Keep paid enrichment intact for later `jobauto draft-pending`
            lead.status = STATUS_ENRICHED
            lead.last_error = f"draft failed validation after retry: {e}"
            _persist(db, lead, existing_id)
            return lead.status
    else:
        lead.status = STATUS_ENRICHED
        lead.last_error = "no LLM API key (Gemini/OpenRouter/Groq) — enriched & parked for `jobauto draft-pending`"

    lid = _persist(db, lead, existing_id)
    if lid and draft_auto and lead.status == STATUS_DRAFTED:
        from .review import ensure_gmail_draft
        ensure_gmail_draft(lid, settings, db, gemini=gemini, enricher=enricher)
        row = db.get_lead(lid)
        if row is not None:
            lead.status = row["status"]
    if stale_draft_id and lid and lead.status == "gmail_draft":
        # The same post was regenerated: remove the superseded Gmail draft so only the corrected one remains.
        new_row = db.get_lead(lid)
        new_draft = str((new_row["gmail_draft_id"] if new_row is not None else "") or "")
        if new_draft and new_draft != stale_draft_id:
            try:
                from . import gmail as gmail_mod
                gmail_mod.delete_draft(settings, stale_draft_id)
            except (Exception, SystemExit) as e:  # noqa: BLE001
                log.info("could not delete superseded Gmail draft %s: %s", stale_draft_id, type(e).__name__)
    if notify_fn and lid and lead.status in DRAFT_PENDING_STATUSES + ("gmail_draft",):
        try:
            where = "Gmail Drafts" if lead.status == "gmail_draft" else "approval queue"
            notify_fn(f"📬 Draft in {where}: {lead.company} — {lead.subject}")
        except Exception:  # noqa: BLE001
            pass
    return lead.status


# --- MAX_LLM_JOBS_PER_RUN: per-run budget for LLM lead classification (feeds are prefiltered in pure Python) ---
import threading as _threading
_LLM_JOB_LOCK = _threading.Lock()
_LLM_JOB_CALLS = 0
_LLM_JOB_RUN_TOKEN = ""


def _offpeak_regen_blocked(gemini_client) -> bool:
    """Opt-in cost guard for the targeted rewrite pass (DeepSeek off-peak pricing).
    Never triggers unless DEEPSEEK_OFFPEAK_ONLY_REGEN=1 and the window is configured and we are OUTSIDE it.
    Fakes/tests lack the helper methods -> no gating (unchanged behaviour)."""
    only = str(os.environ.get("DEEPSEEK_OFFPEAK_ONLY_REGEN", "")).strip().lower() in ("1", "true", "yes", "on")
    if not only:
        return False
    conf = getattr(gemini_client, "_offpeak_gate_configured", None)
    act = getattr(gemini_client, "_deepseek_offpeak_active", None)
    try:
        return bool(callable(conf) and conf() and callable(act) and not act())
    except Exception:
        return False


def _llm_job_budget_take(settings) -> bool:
    """One LLM-classification slot per job per run, capped by MAX_LLM_JOBS_PER_RUN (default 30).

    Pure-Python prefilters still run on every collected lead; only the LLM call is budgeted.
    Budget counts per process via a module counter; reset at every run_daily().
    """
    global _LLM_JOB_CALLS
    cap = max(1, int(getattr(settings, "max_llm_jobs_per_run", 30) or 30))
    with _LLM_JOB_LOCK:
        if _LLM_JOB_CALLS >= cap:
            return False
        _LLM_JOB_CALLS += 1
        return True


def reset_llm_job_budget() -> None:
    global _LLM_JOB_CALLS
    with _LLM_JOB_LOCK:
        _LLM_JOB_CALLS = 0


# ----------------------- daily global pipeline -----------------------
def run_daily(settings, db: Database, *, limit: int | None = None, dry_run: bool = False,
              notify_fn=None) -> dict:
    summary: Counter = Counter()
    warnings: list[str] = []

    reset_llm_job_budget()
    leads = _call_collect(settings, db)
    summary["collected"] = len(leads)
    by_source = Counter(l.source for l in leads)

    if dry_run:
        cdoms = {canonical_company_domain(l.domain or "") for l in leads if l.domain}
        print("DRY RUN — cold sources collected:", dict(by_source))
        print(f"total candidate leads: {len(leads)} across {len(cdoms)} canonical company domains (nothing written to DB, 0 API credits spent)")
        return {"dry_run": True, "total": len(leads), "by_source": dict(by_source)}

    # Manual-apply track (JSearch / Gmail digest) -> manual_jobs ONLY, 0 enrichment credits, never cold-emailed
    try:
        manual_counts = run_manual_track(settings, db)
        summary["manual_jobs_added"] = sum(manual_counts.values())
    except Exception as e:  # noqa: BLE001
        log.warning("manual-apply track skipped: %s", type(e).__name__)

    gemini = GeminiClient(settings)
    enricher = Enricher(settings, db, gemini=gemini)  # shared Gemini rate pacing across classification & people lookup
    profile = load_profile()
    _day, funding_first = lane_rotation_day(settings)
    log.info("lane rotation: IST day %d -> %s", _day, "funding-first" if funding_first else "YC/hiring-first")

    # Stage 2: merge & dedup by canonical company domain; separate retries from fresh leads
    merged = deduplicate_and_merge(leads, settings, db)
    to_process: list[tuple[Lead, int | None]] = []
    cooldown_skips = 0
    pre_rejected = 0

    for lead, retry_id in merged:
        if lead.last_error.startswith("__duplicate_source_url__"):
            summary["duplicate"] += 1
            lead.last_error = ""
            continue
        if lead.company_domain and not retry_id:
            on_cd, why = db.is_company_on_cooldown(lead.company_domain, settings.company_cooldown_days)
            if on_cd:
                summary["duplicate"] += 1
                cooldown_skips += 1
                continue
        # Stage 3: minimal pre-AI filters (age + explicit unpaid + deterministic scam). AI categorizes work_mode/geo/pay FIRST.
        db_fs = lead.first_seen_at
        av = age_violation(lead, settings, db_first_seen=db_fs)
        local_reasons = pre_ai_violations(lead, settings)
        reasons = ([av] if av else []) + local_reasons
        if reasons:
            lead.status = STATUS_REJECTED_HARD
            lead.last_error = "; ".join(dict.fromkeys(reasons))
            _persist(db, lead, retry_id)
            pre_rejected += 1
            summary[STATUS_REJECTED_HARD] += 1
            continue
        to_process.append((lead, retry_id))

    # Rough pre-batch order so `--limit` and MAX_CANDIDATES_PER_RUN follow today's lane rotation:
    # odd IST days funding-first, even IST days YC/hiring-first.
    to_process.sort(key=lambda pair: candidate_priority(pair[0], funding_first=funding_first), reverse=True)
    max_batch = limit if limit is not None else int(getattr(settings, "max_candidates_per_run", 80) or 80)
    capped_for_run = max(0, len(to_process) - max(0, max_batch)) if max_batch > 0 else len(to_process)
    to_process = to_process[:max(0, max_batch)] if max_batch > 0 else []

    # Stage 3.5: resolve the official website for domain-less hiring/board (and funding) leads
    # BEFORE site fetch + scoring. Job-board posts often have no company domain; without this
    # they get board-page site text, low stack scores, and die with `no_email_found` at enrichment.
    resolutions_used = 0
    max_resolutions = int(getattr(settings, "max_domain_resolutions_per_run", 12) or 0)
    resolve_cache: dict[str, str] = {}
    if getattr(settings, "resolve_company_domain", True) and max_resolutions > 0:
        for lead, _rid in to_process:
            s = (lead.source or "").lower()
            if (lead.domain or lead.company_domain or resolutions_used >= max_resolutions
                    or is_paste_like(s) or not (is_job_like(s) or is_funding_rss(lead))):
                continue
            ckey = (lead.company or "").strip().lower()
            if len(ckey) < 2:
                continue
            if ckey in resolve_cache:
                dom = resolve_cache[ckey]
            else:
                ctx = " ".join([(lead.role or ""), (lead.raw_text or "")[:240]])
                dom = resolve_company_domain(lead.company, context=ctx,
                                             article_url=lead.source_url or "", gemini=gemini)
                resolve_cache[ckey] = dom
                resolutions_used += 1
            if dom:
                lead.domain = dom
                lead.company_domain = canonical_company_domain(dom) or dom
                lead.site_fetched = False
                lead.site_text = ""
                summary["domains_resolved_early"] += 1

    # Stage 4: fetch site text for ALL surviving candidates BEFORE any score drop
    survivors: list[tuple[Lead, int | None]] = []
    for lead, retry_id in to_process:
        target = lead.domain or lead.source_url
        if target:
            host = normalize_domain(target)
            if not host or is_blocked_domain(host):
                target = lead.domain if lead.domain and not is_blocked_domain(lead.domain) else ""
        if target:
            try:
                site_text, meta = fetch_site_text_detailed(target, settings)
            except Exception as e:  # noqa: BLE001
                site_text, meta = "", {"ok": False, "transient": True, "homepage_ok": False, "emails": []}
                log.info("site fetch error for %s: %s", target, type(e).__name__)
            lead.site_text = site_text
            lead.site_fetched = True
            for e in meta.get("emails", []):
                if e and e not in lead.candidate_emails:
                    lead.candidate_emails.append(e)
            if not site_text and meta.get("transient"):
                lead.retry_count = int(lead.retry_count or 0) + 1
                lead.last_attempt_at = utcnow()
                if lead.retry_count >= int(getattr(settings, "max_fetch_retries", 3) or 3):
                    lead.status = STATUS_REJECTED_HARD
                    lead.last_error = f"site fetch failed {lead.retry_count} times (exhausted max retries)"
                    _persist(db, lead, retry_id)
                    summary[STATUS_REJECTED_HARD] += 1
                else:
                    lead.status = STATUS_FAILED_FETCH
                    lead.last_error = "transient site fetch failure — will retry (up to MAX_FETCH_RETRIES)"
                    _persist(db, lead, retry_id)
                    summary[STATUS_FAILED_FETCH] += 1
                continue
        else:
            lead.site_fetched = True  # no fetch target (e.g. inline email only) — classify snippet directly

        # Stage 5: Gemini structured classification on post + site text
        combined = f"{(lead.raw_text or '')[:5500]}\n\nCompany site text:\n{(lead.site_text or '')[:4500]}".strip()
        try:
            cls = gemini.classify_lead(combined, lane=lead.lane, source=lead.source, company_hint=lead.company)
        except Exception as e:  # noqa: BLE001
            log.warning("classify_lead failed for %s: %s — heuristic fallback", lead.company, type(e).__name__)
            cls = None
        if not isinstance(cls, dict):
            cls = gemini.heuristic_classify(combined)
        _apply_classification(lead, cls)

        # Stage 6: lane gating + score
        post_reasons = []
        if not lead.is_genuine and (is_paste_like(lead.source) or (lead.genuineness_confidence or 0) >= 70):
            post_reasons.append(f"classifier flagged not genuine ({lead.genuineness_confidence}/100)")
        post_reasons.extend(policy_violations(lead, settings))
        if post_reasons:
            lead.status = STATUS_REJECTED_HARD
            lead.last_error = "; ".join(dict.fromkeys(post_reasons))
            _persist(db, lead, retry_id)
            summary[STATUS_REJECTED_HARD] += 1
            continue

        lead.score = score_lead(lead, settings)  # also sets funding_tier
        pre_floor = _pre_score_floor(lead, settings)
        if lead.score < pre_floor:
            # Score drop happens ONLY AFTER site fetch + Gemini classification (spec Section 1.4)
            lead.status = STATUS_REJECTED_SCORE
            lead.last_error = f"post-site score {lead.score} < pre-enrichment floor {pre_floor} (no enrichment credits spent)"
            _persist(db, lead, retry_id)
            summary[STATUS_REJECTED_SCORE] += 1
            continue
        survivors.append((lead, retry_id))

    # Stage 7: Global sort before ANY paid credit call + funded reserved slots
    survivor_leads = [l for l, _ in survivors]
    sorted_survivors = sort_leads_globally(survivor_leads)
    # Keep mapping lead -> retry_id (key by id())
    retry_map = {id(l): rid for l, rid in survivors}
    ordered_leads, selection = plan_daily_selection(sorted_survivors, settings, funding_first=funding_first)
    summary["selection_summary"] = selection["summary"]
    summary["selection"] = selection
    log.info("daily slot allocation: %s", selection["summary"])

    # ONE verified email is enough — a company is never dropped for lacking a 2nd contact.
    # Queue the remaining qualified companies AFTER the planned ones; they are only enriched when the
    # daily draft cap is still open after the planned companies (e.g. each yielded 1 email instead of 2).
    # When the planned companies already fill the cap, backfill rows are never touched (0 extra credits).
    planned_keys = {_company_key(l) for l in ordered_leads}
    planned_ids = {id(l) for l in ordered_leads}
    backfill: list[Lead] = []
    seen_bf: set[str] = set()
    for l in sorted_survivors:
        if id(l) in planned_ids:
            continue
        ck = _company_key(l)
        if ck in planned_keys or ck in seen_bf:
            continue
        seen_bf.add(ck)
        backfill.append(l)
    if backfill:
        selection["backfill_queued"] = len(backfill)
        ordered_leads = list(ordered_leads) + backfill

    # Stage 8 & 9: enrich from top of sorted queue down, stop at DAILY_DRAFT_CAP / caps
    drafted_this_run = 0
    summary["daily_cap"] = 0
    summary["gmail_drafts_created"] = 0
    gmail_auto = settings.send_mode == "draft" and getattr(settings, "auto_gmail_drafts", True)
    for idx, lead in enumerate(ordered_leads):
        if db.drafts_made_today() >= settings.daily_draft_cap:
            # Leave remaining queue untouched (no credits spent, retrievable next run)
            remaining = len(ordered_leads) - idx
            summary["daily_cap"] += remaining
            warnings.append(f"daily draft cap ({settings.daily_draft_cap}) reached — remaining {remaining} scored leads deferred to tomorrow (0 enrichment credits spent on them)")
            break

        rid = retry_map.get(id(lead))
        try:
            enricher.enrich(lead)
        except Exception as e:  # noqa: BLE001
            log.warning("enrich failed for %s: %s", lead.company, type(e).__name__)
            lead.last_error = f"enrich error: {type(e).__name__}"

        if lead.status == STATUS_HELD_ACCEPT_ALL or lead.verify_status in ("accept_all", "accept-all", "catch_all"):
            lead.status = STATUS_HELD_ACCEPT_ALL
            lead.verify_status = "catch_all"
            lead.email_verification_status = "catch_all"
            _persist(db, lead, rid)
            summary[STATUS_HELD_ACCEPT_ALL] += 1
            continue

        if not lead.contact_email or lead.verify_status not in settings.sendable_verify_statuses:
            lead.status = STATUS_REJECTED_HARD
            lead.last_error = lead.last_error or f"email not sendable-verified ({lead.verify_status or 'none'})"
            _persist(db, lead, rid)
            summary[STATUS_REJECTED_HARD] += 1
            continue

        lead.score = score_lead(lead, settings)
        final_threshold = _final_score_threshold(lead, settings)
        if lead.score < final_threshold:
            lead.status = STATUS_REJECTED_SCORE
            lead.last_error = f"post-enrichment score {lead.score} < {final_threshold}"
            _persist(db, lead, rid)
            summary[STATUS_REJECTED_SCORE] += 1
            continue

        if gemini.available:
            try:
                _draft_with_retry(lead, settings, db, gemini, profile)
            except DraftValidationError as e:
                # Do NOT discard paid enrichment on draft validation failure — keep in enriched pool for draft-pending
                lead.status = STATUS_ENRICHED
                lead.last_error = f"draft failed after retry (enrichment preserved): {e}"
                _persist(db, lead, rid)
                summary["draft_failed_kept_enriched"] += 1
                continue
        else:
            lead.status = STATUS_ENRICHED
            lead.last_error = "no LLM API key (Gemini/OpenRouter/Groq) — enriched & parked for `jobauto draft-pending`"

        lid = _persist(db, lead, rid)
        if lead.status == STATUS_DRAFTED:
            summary[STATUS_DRAFTED] += 1
            summary["companies_drafted"] += 1
            drafted_this_run += 1
            # Save this draft to Gmail right away (not only in the end-of-run sweep): if the daemon or
            # machine stops mid-batch, every draft already written is still in Gmail Drafts.
            if lid and gmail_auto:
                try:
                    from .review import ensure_gmail_draft
                    ok, _msg = ensure_gmail_draft(lid, settings, db, gemini=gemini, enricher=enricher)
                    if ok:
                        summary["gmail_drafts_created"] += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("gmail draft save failed for %s: %s", lead.company, type(e).__name__)
            # 2nd verified contact at the same company -> its own email draft (2 people per company)
            if lid and gemini.available and not is_paste_like(lead.source):
                try:
                    extra_ids = _draft_extra_contacts(lead, lid, settings, db, gemini, profile)
                except Exception as e:  # noqa: BLE001
                    log.warning("extra-contact drafting failed for %s: %s", lead.company, type(e).__name__)
                    extra_ids = []
                if extra_ids:
                    summary[STATUS_DRAFTED] += len(extra_ids)
                    drafted_this_run += len(extra_ids)
                    summary["extra_contacts_drafted"] += len(extra_ids)
                    if gmail_auto:
                        try:
                            from .review import ensure_gmail_draft
                            for eid in extra_ids:
                                ok, _msg = ensure_gmail_draft(eid, settings, db, gemini=gemini, enricher=enricher)
                                if ok:
                                    summary["gmail_drafts_created"] += 1
                        except Exception as e:  # noqa: BLE001
                            log.warning("gmail draft save failed for extra contacts of %s: %s", lead.company, type(e).__name__)
            if notify_fn:
                try:
                    notify_fn(f"📬 Draft ready for approval #{lid}: {lead.company} → {lead.contact_email} (provider={lead.email_provider}, status={lead.email_verification_status}) — subject: {lead.subject}. Run `jobauto review`.")
                except Exception:  # noqa: BLE001
                    pass
        else:
            summary[lead.status] += 1

    # Qualified companies that did not fit into today's company slots were deferred only because
    # the daily draft cap is already full — count them under `daily_cap` for the summary.
    if db.drafts_made_today() >= settings.daily_draft_cap:
        queued_bf = int(selection.get("backfill_queued") or 0)
        summary["daily_cap"] += max(0, int(selection.get("unselected_qualified") or 0) - queued_bf)

    # Also draft any previously enriched backlog if daily draft cap still has room and Gemini is available
    if gemini.available and db.drafts_made_today() < settings.daily_draft_cap:
        try:
            bp = draft_pending(settings, db, gemini=gemini, profile=profile)
            summary[STATUS_DRAFTED] += int(bp.get("drafted") or 0)
        except Exception as e:  # noqa: BLE001
            log.info("backlog drafting skipped: %s", type(e).__name__)

    # Auto-save any ready drafts still in `drafted` into Gmail Drafts (with role-matched PDF attached, NEVER sent)
    # for night review. Normally already done per-lead above; this sweeps backlog/extra rows.
    # A recipient email is mandatory: drafts without one are discarded (all sources/APIs are checked first).
    summary.setdefault("gmail_drafts_created", 0)
    if gmail_auto:
        from .review import ensure_gmail_draft
        for row in db.list_leads(status=STATUS_DRAFTED, limit=max(20, settings.daily_draft_cap * 3)):
            ok, _msg = ensure_gmail_draft(row["id"], settings, db, gemini=gemini, enricher=enricher)
            if ok:
                summary["gmail_drafts_created"] += 1

    # Persist source watermarks ONLY on non-dry-run completion and ONLY for sources that succeeded
    try:
        from .sources import last_health as current_health
        health = current_health or getattr(collect_all, "last_health", {}) or {}
        _update_watermarks(settings, db, health)
    except Exception as e:  # noqa: BLE001
        log.info("watermark update skipped: %s", type(e).__name__)

    out = dict(summary)
    out.setdefault("collected", len(leads))
    out["by_source"] = dict(by_source)
    out["warnings"] = warnings
    out["drafts_made_today"] = db.drafts_made_today()
    return out


def _call_collect(settings, db: Database) -> list[Lead]:
    try:
        return collect_all(settings, db=db)
    except TypeError:
        # Compatibility with tests monkeypatching collect_all(settings) with a 1-arg lambda
        return collect_all(settings)


def _update_watermarks(settings, db: Database, health: dict) -> None:
    now_iso = utcnow()
    db.set_watermark("rss", now_iso) if health.get("rss-funding", True) else None
    if health.get("yc", True):
        db.set_watermark("yc", now_iso)
    if health.get("hn-whohiring", True):
        db.set_watermark("hn-whohiring", now_iso)
    if health.get("show-hn", True):
        db.set_watermark("show-hn", now_iso)
    if health.get("boards", True):
        db.set_watermark("boards", now_iso)
    if health.get("ats-watchlist", True):
        db.set_watermark("ats-watchlist", now_iso)
    if health.get("bluesky"):
        db.set_watermark("bluesky", now_iso)
    for key, ok in (health or {}).items():
        if ok and (key.startswith("rss:") or key.startswith("launch:")):
            db.set_watermark(key, now_iso)


RESCORE_PENDING_STATUSES = ("new", "discovered", "enriched", "verified", "pending", "failed_fetch")


def rescore_pending(settings, db: Database, *, dry_run: bool = False, limit: int | None = None) -> dict:
    """Re-score un-drafted / pending leads with the current balanced score model.

    Only touches pending statuses (RESCORE_PENDING_STATUSES) — never drafted, sent, replied,
    bounced or rejected rows. Returns before/after lane counts above the threshold.
    """
    q = ("SELECT * FROM leads WHERE status IN (%s) ORDER BY id" % ",".join("?" * len(RESCORE_PENDING_STATUSES)))
    params: list = list(RESCORE_PENDING_STATUSES)
    if limit:
        q += " LIMIT ?"
        params.append(int(limit))
    rows = db.conn.execute(q, params).fetchall()
    thr = max(0, int(getattr(settings, "score_threshold", 50) or 50))
    yc_thr = max(0, int(getattr(settings, "yc_score_threshold", 30) or 30))
    lanes = ("hiring", "funded", "dual", "none")
    before = {**{k: 0 for k in lanes}, "below": 0}
    after = {**{k: 0 for k in lanes}, "below": 0}
    changed = 0
    samples: list[dict] = []
    for row in rows:
        lead = Lead.from_row(row)
        old_score = int(lead.score or 0)
        old_lane = (lead.score_lane or "").strip().lower() or ("hiring" if is_hiring_lead(lead) else "funded")
        old_thr = yc_thr if (lead.source or "").strip().lower() == "yc" else thr
        if old_score >= old_thr:
            before[old_lane if old_lane in before else "none"] += 1
        else:
            before["below"] += 1

        new_score = score_lead(lead, settings)
        new_lane = (lead.score_lane or "none").strip().lower()
        new_thr = _final_score_threshold(lead, settings)
        if new_score >= new_thr:
            after[new_lane if new_lane in after else "none"] += 1
        else:
            after["below"] += 1
        if new_score != old_score or (lead.score_lane or "") != (row["score_lane"] or ""):
            changed += 1
            if len(samples) < 15:
                samples.append({"id": row["id"], "company": row["company"], "source": row["source"],
                                "status": row["status"], "old_score": old_score, "new_score": new_score,
                                "old_lane": old_lane, "new_lane": new_lane})
        if not dry_run:
            db.update_lead(row["id"], score=new_score, funding_tier=int(lead.funding_tier or 0),
                           funding_days_ago=lead.funding_days_ago,
                           score_lane=lead.score_lane, score_breakdown=lead.score_breakdown)
    return {"dry_run": dry_run, "scanned": len(rows), "changed": changed,
            "before_above_threshold": before, "after_above_threshold": after, "samples": samples}


def draft_pending(settings, db: Database, limit: int | None = None, *,
                  gemini: GeminiClient | None = None, profile: dict | None = None) -> dict:
    """Draft any enriched/verified leads parked earlier (e.g. Gemini key missing, or draft validation retry later)."""
    gemini = gemini or GeminiClient(settings)
    profile = profile or load_profile()
    base_thr = max(0, int(getattr(settings, "score_threshold", 50) or 50))
    yc_thr = max(0, int(getattr(settings, "yc_score_threshold", 30) or 30))
    rows = db.conn.execute(
        "SELECT * FROM leads WHERE status IN ('enriched','verified') AND contact_email != '' AND subject = '' "
        "AND score >= CASE WHEN lower(source) = 'yc' THEN MIN(?, ?) ELSE ? END "
        "ORDER BY funding_tier DESC, score DESC, id DESC LIMIT ?",
        (base_thr, yc_thr, base_thr, (limit or settings.daily_draft_cap) * 2)).fetchall()
    done = 0
    for row in rows:
        if db.drafts_made_today() >= settings.daily_draft_cap:
            break
        if limit and done >= limit:
            break
        lead = Lead.from_row(row)
        # Only auto-draft sendable-verified emails (or explicit manual override)
        if lead.verify_status not in settings.sendable_verify_statuses and not lead.manual_override:
            continue
        try:
            lead = _draft_for_lead(lead, settings, db, gemini, profile)
            db.update_lead(row["id"], fit=lead.fit, subject=lead.subject, body=lead.body,
                           matched_project=lead.matched_project, one_line_hook=lead.one_line_hook,
                           resume_track=lead.resume_track, status=STATUS_DRAFTED, last_error="",
                           attach_resume=int(lead.attach_resume),
                           personalization_evidence=lead.personalization_evidence,
                           apply_deadline=lead.apply_deadline,
                           linkedin_comment=lead.linkedin_comment, linkedin_dm=lead.linkedin_dm,
                           linkedin_connect_note=lead.linkedin_connect_note,
                           audit_json=lead.audit_json, audit_summary=lead.audit_summary,
                           review_blocked=int(bool(lead.review_blocked)),
                           drafted_at=lead.drafted_at)
            done += 1
        except DraftValidationError as e:
            db.update_lead(row["id"], last_error=f"draft still failing validation: {e}")  # stays enriched
    return {"drafted": done}
