"""0-100 lead scoring with explicit funding recency tiers & stage weights.

Below threshold => not enriched/drafted. Funding recency is ONLY awarded for genuinely
dated funding announcements (never for YC batch membership, old YC isHiring flags, or
product launches).
"""
from __future__ import annotations

from datetime import datetime, timezone

from .verify import is_role_account

_STAGE_BOOST = {
    "pre_seed": 15,
    "seed": 15,
    "series_a": 10,
    "series_b_plus": -10,
}

_DM_KEYWORDS = ("founder", "co-founder", "ceo", "cto", "founding", "head of",
                "vp engineering", "vp of engineering", "engineering manager")


def _days_between(now: datetime, iso_str: str) -> int | None:
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (now - dt).days
    except (ValueError, TypeError):
        return None


def funding_recency(lead, now: datetime | None = None) -> tuple[int, int | None]:
    """Returns (funding_tier, funding_days_ago).

    Tier 3 (0–14d) / Tier 2 (15–45d) / Tier 1 (46–90d) / Tier 0 (none or >90d).
    YC directory entries, job boards and Show HN launches never earn funding recency
    merely from batch/pub_date/launched_at — only an explicit funding_days_ago or
    dated funding_pub_date on a funding lane counts.
    """
    now = now or datetime.now(timezone.utc)
    days = getattr(lead, "funding_days_ago", None)
    source = (getattr(lead, "source", "") or "").lower()
    funding_pub = getattr(lead, "funding_pub_date", "") or ""
    is_funding_lane = source.startswith("rss:") and not source.startswith("rss:launch:")
    if days is None and funding_pub and (is_funding_lane or getattr(lead, "funded", False)):
        days = _days_between(now, funding_pub)
    if days is None or days < 0 or not getattr(lead, "funded", False):
        return 0, days
    if days <= 14:
        return 3, days
    if days <= 45:
        return 2, days
    if days <= 90:
        return 1, days
    return 0, days


def score_lead(lead, settings=None, now: datetime | None = None) -> int:
    text = " ".join(filter(None, [
        getattr(lead, "raw_text", "") or "",
        getattr(lead, "funding_summary", "") or "",
        getattr(lead, "role", "") or "",
    ])).lower()

    tier, days = funding_recency(lead, now)
    try:
        lead.funding_tier = tier
        if days is not None and getattr(lead, "funding_days_ago", None) is None:
            lead.funding_days_ago = days
    except Exception:  # noqa: BLE001 — tolerate dict/mocked leads
        pass

    score = 0
    # Funding recency: Tier 3 +35, Tier 2 +20, Tier 1 +10, Tier 0 +0
    score += {3: 35, 2: 20, 1: 10, 0: 0}[tier]

    # Funding stage boost / penalty (Series B+/C/D down-weighted; YC 'Early'/'Growth' is NOT a stage)
    stage = (getattr(lead, "funding_stage", "unknown") or "unknown").lower()
    score += _STAGE_BOOST.get(stage, 0)

    # Remote fit & India eligibility
    work_mode = (getattr(lead, "work_mode", "unclear") or "unclear").lower()
    rie = getattr(lead, "remote_india_eligible", None)
    if work_mode == "remote" or getattr(lead, "remote", False):
        score += 25
    elif work_mode == "hybrid":
        score += 5
    elif work_mode == "onsite":
        score -= 15

    if rie is True:
        score += 5
    elif rie is False:
        score -= 25
    elif any(k in text for k in ("worldwide", "anywhere", "utc+5:30", "utc+05:30", "ist friendly")) and work_mode != "onsite":
        score += 5

    # Stack match (up to +25)
    if getattr(lead, "stack_hits", None):
        score += min(25, max(15, len(lead.stack_hits) * 5)) if len(lead.stack_hits) < 3 else 25

    # Pay status (Gemini pay_status takes precedence over loose regex when set)
    pay = (getattr(lead, "pay_status", "unknown") or "unknown").lower()
    if pay in ("unpaid", "equity_only"):
        score -= 20
    elif pay == "paid" or getattr(lead, "stipend_signal", False):
        score += 10

    # Decision-maker bonus:
    # - Generic role accounts (info@/hr@/jobs@/careers@...) and contact_role 'generic' NEVER get DM points.
    # - Unknown role is NEVER promoted to 'founder'; a non-role personal mailbox gets a modest +6,
    #   while a known founder/CTO/exec role gets +15.
    role = (getattr(lead, "contact_role", "") or "").strip().lower()
    email = (getattr(lead, "contact_email", "") or "").strip()
    if email and not is_role_account(email) and role != "generic":
        if role not in ("", "unknown", "other", "n/a") and any(k in role for k in _DM_KEYWORDS):
            score += 15
        else:
            score += 6

    if getattr(lead, "intern", False):
        score += 5

    return max(0, min(100, int(score)))
