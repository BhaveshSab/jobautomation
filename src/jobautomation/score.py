"""0-100 lead scoring. Below threshold => not drafted, no credits spent."""
from __future__ import annotations

from datetime import datetime, timezone


def score_lead(lead, settings=None, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    text = f"{lead.raw_text} {lead.funding_summary} {lead.role}".lower()
    score = 0

    # +30: explicitly remote / worldwide / UTC+5:30-friendly
    if lead.remote or any(k in text for k in ("remote", "worldwide", "anywhere", "distributed", "utc+5:30", "ist")):
        score += 30

    # +25: fresh funding (<=30d) or fresh launch (Show HN / PH)
    if lead.funded:
        fresh = True
        if lead.pub_date:
            try:
                dt = datetime.fromisoformat(str(lead.pub_date).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                fresh = (now - dt).days <= 30
            except ValueError:
                fresh = True
        score += 25 if fresh else 10

    # +25: stack match
    if lead.stack_hits:
        score += 25

    # +20: reachable founder/CTO/Head of Eng
    role = (lead.contact_role or "").lower()
    if any(k in role for k in ("founder", "co-founder", "ceo", "cto", "founding", "head of", "vp engineering", "engineering manager")):
        score += 20
    elif lead.contact_email and not any(r in lead.contact_email.split("@")[0].lower() for r in ("info", "hello", "jobs", "careers", "hr")):
        score += 10  # personal-looking mailbox

    # Tie-breakers (small): internship-relevant wording
    if lead.intern:
        score += 5
    return min(score, 100)
