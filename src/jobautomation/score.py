"""0-100 lead scoring with symmetric two-lane signal buckets.

Two signal lanes are scored independently and combined via ``max(...)`` so funding news
can no longer outrank active hiring leads (and vice-versa):

  funding_pts  = recency (<=14d +25, <=45d +15, <=90d +8) + pre-seed/seed +10, capped 35
  hiring_pts   = hiring recency (<=7d +30, <=14d +25, <=30d +15, <=60d +8),
                 undated active listing +15, capped 30
  intent_pts   = explicit intern/fresher/0-1yr role +10, explicit remote match +5 (cap 15)
  dual_bonus   = +10 when BOTH funding_pts > 0 AND hiring_pts > 0
  stack_pts    = stack/project match, up to +25 (1 hit +15, 2 hits +20, 3+ hits +25)
  penalty_pts  = onsite -15, remote_india_eligible False -25, unpaid/equity -20, series_b_plus -10

total = clamp(0, 100, max(funding_pts, hiring_pts) + intent_pts + dual_bonus + stack_pts + penalty_pts)

Funding recency is ONLY awarded for genuinely dated funding announcements (never for YC
batch membership, old YC isHiring flags, or product launches).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from .verify import is_role_account

# Funding lane (max 35)
_FUNDING_RECENCY_PTS = {3: 25, 2: 15, 1: 8, 0: 0}
_FUNDING_STAGE_PTS = {"pre_seed": 10, "seed": 10, "series_a": 5}
_STAGE_PENALTY = {"series_b_plus": -10}

# Hiring lane (recency part max 30, intent part max 15 -> 45 combined)
_HIRING_RECENCY_PTS = ((7, 30), (14, 25), (30, 15), (60, 8))
_UNDATED_HIRING_PTS = 15
_INTERN_PTS = 10
_REMOTE_PTS = 5
_DUAL_BONUS = 10

# Sources that represent an active open role (job boards, ATS pages, YC directory, hiring posts).
HIRING_SOURCES = {
    "remotive", "jobicy", "remoteok", "arbeitnow", "himalayas", "hn-whohiring",
    "weworkremotely", "hiredoor", "bluesky", "gmail-alert", "gullyhire",
    "linkedin", "wellfound", "paste", "yc",
}

_INTERN_RX = re.compile(
    r"\b(intern|internship|interns|fresher|freshers|graduate\s+(?:engineer|role|program)|"
    r"0\s*[-–—]\s*1\s*(?:yr|yrs|year|years)|entry[- ]level)\b", re.I)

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


def is_hiring_lead(lead) -> bool:
    """True when the lead is an active open role (hiring board, YC, HN, ATS/careers page, hiring post)."""
    s = (getattr(lead, "source", "") or "").strip().lower()
    return s in HIRING_SOURCES or s.startswith("ats:") or s.startswith("gmail-")


def _hiring_recency_points(lead, now: datetime) -> int:
    if getattr(lead, "pub_date_is_updated", False):
        return _UNDATED_HIRING_PTS          # "last updated" is not a posted date -> treat as undated
    pub = getattr(lead, "pub_date", "") or ""
    if not pub:
        return _UNDATED_HIRING_PTS
    days = _days_between(now, pub)
    if days is None:
        return _UNDATED_HIRING_PTS
    days = max(0, days)
    for limit, pts in _HIRING_RECENCY_PTS:
        if days <= limit:
            return pts
    return 0


def _stack_points(lead) -> int:
    """Stack/project match, capped at +25: 1 hit +15, 2 hits +20, 3+ hits +25."""
    hits = getattr(lead, "stack_hits", None)
    if not hits:
        return 0
    return min(25, 10 + 5 * len(hits))


def score_breakdown(lead, now: datetime | None = None) -> dict:
    """Compute the full structured score breakdown (also mutates funding_tier on the lead)."""
    now = now or datetime.now(timezone.utc)

    tier, days = funding_recency(lead, now)
    try:
        lead.funding_tier = tier
        if days is not None and getattr(lead, "funding_days_ago", None) is None:
            lead.funding_days_ago = days
    except Exception:  # noqa: BLE001 — tolerate dict/mocked leads
        pass

    # ---- funding lane (max 35) ----
    stage = (getattr(lead, "funding_stage", "unknown") or "unknown").lower()
    funding_pts = _FUNDING_RECENCY_PTS[tier] + _FUNDING_STAGE_PTS.get(stage, 0)
    funding_pts = max(0, min(35, funding_pts))

    # ---- hiring lane (recency max 30) + intent (max 15) ----
    hiring_lane = is_hiring_lead(lead)
    hiring_pts = 0
    intent_pts = 0
    if hiring_lane:
        hiring_pts = _hiring_recency_points(lead, now)
        role_text = f"{getattr(lead, 'role', '') or ''} {getattr(lead, 'raw_text', '') or ''}"
        intern_signal = bool(getattr(lead, "intern", False)) or bool(_INTERN_RX.search(role_text))
        if intern_signal:
            intent_pts += _INTERN_PTS
        if (getattr(lead, "work_mode", "unclear") or "unclear").lower() == "remote" or getattr(lead, "remote", False):
            intent_pts += _REMOTE_PTS
        intent_pts = min(15, intent_pts)

    dual_bonus = _DUAL_BONUS if (funding_pts > 0 and hiring_pts > 0) else 0

    # ---- stack / project match (existing logic kept as-is) ----
    stack_pts = _stack_points(lead)

    # ---- penalties (existing negatives kept) ----
    penalty_pts = 0
    work_mode = (getattr(lead, "work_mode", "unclear") or "unclear").lower()
    if work_mode == "onsite":
        penalty_pts -= 15
    rie = getattr(lead, "remote_india_eligible", None)
    if rie is False:
        penalty_pts -= 25
    pay = (getattr(lead, "pay_status", "unknown") or "unknown").lower()
    if pay in ("unpaid", "equity_only"):
        penalty_pts -= 20
    penalty_pts += _STAGE_PENALTY.get(stage, 0)

    total = max(funding_pts, hiring_pts) + intent_pts + dual_bonus + stack_pts + penalty_pts
    total = max(0, min(100, int(total)))

    if funding_pts > 0 and hiring_pts > 0:
        lane = "dual"
    elif hiring_lane:
        lane = "hiring"
    elif funding_pts > 0:
        lane = "funded"
    else:
        lane = "none"

    return {
        "lane": lane,
        "funding_pts": int(funding_pts),
        "hiring_pts": int(hiring_pts),
        "intent_pts": int(intent_pts),
        "dual_bonus": int(dual_bonus),
        "stack_pts": int(stack_pts),
        "penalty_pts": int(penalty_pts),
        "total": int(total),
        "funding_tier": int(tier),
    }


def score_lead(lead, settings=None, now: datetime | None = None) -> int:
    """Compute and persist the 0-100 score + breakdown on the lead (returns the integer total)."""
    b = score_breakdown(lead, now)
    try:
        lead.score = b["total"]
        lead.score_lane = b["lane"]
        lead.score_breakdown = json.dumps(b, separators=(",", ":"))
    except Exception:  # noqa: BLE001 — tolerate dict/mocked leads
        pass
    return b["total"]
