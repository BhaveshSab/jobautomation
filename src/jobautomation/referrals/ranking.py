"""Pure deterministic referral prospect ranker — zero LLM calls.

Tier ordering (lower is better):
  0_connected_pec  — 1st-degree connection, PEC alumnus (fast track to DM)
  0_connected_other— 1st-degree connection, other/unknown school (fast track)
  1_pec            — PEC Chandigarh alumni (ALL rank ahead of non-PEC)
  2_other_college  — other engineering-college prospects matching role keywords
  3_peer           — relevant engineers/peers with missing school info
"""
from __future__ import annotations

import re
from datetime import date

def normalize_linkedin_url(url_or_slug: str) -> str:
    s = (url_or_slug or "").strip().lower()
    m = re.search(r"/in/([a-z0-9\-%]+)", s)
    slug = m.group(1) if m else s.strip("/").split("/")[-1]
    slug = slug.rstrip("/").split("?")[0].split("#")[0]
    return f"https://www.linkedin.com/in/{slug}" if slug else ""


def slug_of(url_or_slug: str) -> str:
    u = normalize_linkedin_url(url_or_slug)
    return u.rsplit("/in/", 1)[-1] if u else ""


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())


def _contains_school(school_raw: str, schools: list[str]) -> bool:
    hay = _norm(school_raw)
    for school in schools or []:
        s = _norm(school)
        if not s:
            continue
        # full-name substring match OR token match with 2+ significant tokens
        if s in hay:
            return True
        toks = [t for t in s.split() if len(t) > 2 and t not in {"the", "of", "and", "for"}]
        if len(toks) >= 2 and all(re.search(rf"\b{re.escape(t)}\b", hay) for t in toks):
            return True
        # PEC-specific shorthand
        if "pec" in {t for t in toks} and re.search(r"\bpec\b", hay) and (
            "chandigarh" in hay or "engineering" in hay or "university" in hay or "punjab" in hay or "panjab" in hay):
            return True
    return False


def _matches_any(text: str, keywords: list[str]) -> str | None:
    hay = _norm(text)
    for kw in keywords or []:
        k = _norm(kw)
        if k and re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", hay):
            return kw
        # multi-word keywords as substring
        if k and " " in k and k in hay:
            return kw
    return None


def _ic_engineer(title: str) -> bool:
    return bool(re.search(r"\b(sde|software engineer|engineer i\b|engineer ii\b|associate engineer|engineer 1|engineer 2|full stack engineer|backend engineer|frontend engineer|ai engineer)\b", _norm(title)))


def _years_since(graduation_year, today: date | None = None):
    try:
        y = int(str(graduation_year).strip()[:4])
    except (ValueError, TypeError):
        return None
    today = today or date.today()
    return today.year - y


DEGREE_LEVELS = ("1st", "2nd", "3rd", "unknown")


def score_prospect(raw: dict, referrals_cfg: dict, *, today: date | None = None,
                   allow_avoid: bool = False) -> dict | None:
    """Score one raw prospect dict. Returns None when excluded outright."""
    full_name = str(raw.get("full_name") or "").strip()
    slug = slug_of(str(raw.get("linkedin_url") or ""))
    if not full_name or not slug:
        return None
    title = str(raw.get("current_title") or raw.get("headline") or "").strip()
    headline = str(raw.get("headline") or title).strip()
    school_raw = str(raw.get("school_raw") or raw.get("school") or "").strip()
    text = f"{title} {headline}"
    avoid_hit = _matches_any(text, referrals_cfg.get("avoid_role_keywords") or [])
    role_hit = _matches_any(text, referrals_cfg.get("target_role_keywords") or [])
    eng_like = bool(re.search(r"\b(engineer|developer|programmer|swe|sde)\b", _norm(text)))

    primary = referrals_cfg.get("primary_alumni_schools") or []
    secondary = referrals_cfg.get("secondary_tier_schools") or []
    depts = referrals_cfg.get("preferred_departments") or []

    is_pec = _contains_school(school_raw, primary)
    is_secondary_school = _contains_school(school_raw, secondary)
    ee_branch = _matches_any(f"{school_raw} {raw.get('major') or ''}", depts) is not None

    years = _years_since(raw.get("graduation_year"), today)
    recent = years is not None and 0 <= years <= 5
    ic = _ic_engineer(title)
    degree_level = str(raw.get("degree_level") or "unknown").lower()
    has_school_info = bool(school_raw.strip())

    base = 0
    bonuses: list[str] = []
    if is_pec:
        tier = "1_pec"
        base = 100
        if ee_branch:
            base += 15
            bonuses.append("EE branch")
    elif has_school_info and (role_hit or is_secondary_school):
        tier = "2_other_college"
        base = 50
        if ee_branch:
            base += 15
            bonuses.append("EE branch")
        if is_secondary_school:
            bonuses.append("preferred school")
    elif role_hit or eng_like or (not has_school_info and role_hit):
        tier = "3_peer"
        base = 20
    else:
        if not allow_avoid:
            return None
        tier = "3_peer"
        base = 5
        bonuses.append("fallback (avoid-keyword backfill)")

    if avoid_hit:
        if not allow_avoid:
            return None
        base -= 20
        bonuses.append(f"avoid:{avoid_hit}")

    if role_hit and tier != "3_peer":
        base += 25
        bonuses.append(role_hit)
    elif role_hit and tier == "3_peer":
        base += 10
        bonuses.append(role_hit)
    if recent:
        base += 10
        bonuses.append(f"recent ({years}y)")
    if ic:
        base += 10
        bonuses.append("IC engineer")
    if degree_level == "2nd":
        base += 5
        bonuses.append("2nd degree")

    reason_bits = []
    if is_pec:
        bits = ["PEC alumnus"]
        yr = str(raw.get("graduation_year") or "").strip()[:4]
        if yr and yr.isdigit():
            bits[0] += f" ({'EE ' + chr(39) + yr[2:]})" if ee_branch else f" ('{yr[2:]})"
        reason_bits.append(" ".join(bits))
    elif tier == "2_other_college":
        reason_bits.append(_clean_school(school_raw)[:60] or "engineering college")
    else:
        reason_bits.append("peer engineer")
    if role_hit:
        reason_bits.append(role_hit)
    elif title:
        reason_bits.append(title.split("|")[0].split("·")[0].split(",")[0].strip()[:48])
    if degree_level in ("2nd", "1st"):
        reason_bits.append(f"{degree_level} degree")
    score_reason = " • ".join(b for b in reason_bits if b)[:160]

    return {
        "full_name": full_name,
        "linkedin_url": normalize_linkedin_url(raw.get("linkedin_url")),
        "headline": str(raw.get("headline") or title)[:280],
        "current_title": title[:160],
        "school_raw": school_raw[:200],
        "graduation_year": str(raw.get("graduation_year") or "").strip()[:9],
        "degree_level": degree_level if degree_level in DEGREE_LEVELS else "unknown",
        "is_pec_alumni": bool(is_pec),
        "tier": tier,
        "priority_score": int(base),
        "score_reason": score_reason,
    }


def _clean_school(s: str) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s


def rank_prospects(raws: list[dict], referrals_cfg: dict, *, today: date | None = None,
                   allow_avoid: bool = False) -> list[dict]:
    """Score, dedupe by slug (keep best), deterministic order."""
    best: dict[str, dict] = {}
    for raw in raws or []:
        scored = score_prospect(raw, referrals_cfg, today=today, allow_avoid=allow_avoid)
        if scored is None:
            continue
        key = slug_of(scored["linkedin_url"])
        cur = best.get(key)
        if cur is None or scored["priority_score"] > cur["priority_score"]:
            best[key] = scored
    return sorted(best.values(), key=lambda p: (p["tier"], -p["priority_score"], p["full_name"].lower()))
