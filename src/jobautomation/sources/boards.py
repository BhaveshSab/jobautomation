"""Remote job boards: Remotive, Jobicy, RemoteOK, Arbeitnow, Himalayas. Free & keyless (Himalayas key optional).

NEVER uses the job-board's own URL as the company domain (that caused pitches to boards instead of startups).
"""
from __future__ import annotations

import logging
import os
import re

from .base import fetch_json, fresh_lead, parse_iso_date, within_days
from ..textutil import (
    canonical_company_domain, extract_emails, extract_outbound_domain, india_geo_local,
    is_blocked_domain, is_freemail, normalize_domain, strip_html,
)

log = logging.getLogger("jobauto.sources.boards")

# Titles never suitable for an internship pitch on job boards
EXCLUDED_BOARD_TITLES = re.compile(
    r"\b(senior|sr\.|manager|director|executive|volunteer|vp|vice\s+president|principal|head\s+of)\b|"
    r"\bstaff\s+(?:software\s+)?engineer\b", re.I)


def excluded_board_title(title: str) -> bool:
    return bool(EXCLUDED_BOARD_TITLES.search(title or ""))


def _domain_from(url: str) -> str:
    d = normalize_domain(url)
    if not d or is_blocked_domain(d):
        return ""
    return canonical_company_domain(d) or d


def _company_domain(company_url: str = "", html_desc: str = "", fallback_url: str = "", text: str = "") -> str:
    """Resolve the REAL employer domain: explicit company site -> external link in description -> non-freemail email."""
    d = _domain_from(company_url)
    if d:
        return d
    d = _domain_from(fallback_url) if fallback_url and not _is_board_or_ats(fallback_url) else ""
    if d:
        return d
    d = extract_outbound_domain(html_desc or "") or ""
    if d and not is_blocked_domain(d):
        return canonical_company_domain(d) or d
    for e in extract_emails(text or strip_html(html_desc)):
        ed = e.split("@")[-1]
        if not is_freemail(ed) and not is_blocked_domain(ed):
            return canonical_company_domain(ed) or ed
    return ""


def _is_board_or_ats(url: str) -> bool:
    d = normalize_domain(url)
    if not d or is_blocked_domain(d):
        return True
    # Non-blocked ATS subdomains (e.g. boards.greenhouse.io is blocked; company-specific myworkday etc.)
    return d.endswith((".myworkdayjobs.com", ".icims.com", ".bamboohr.com"))


def _geo_allowed(loc_text: str) -> bool:
    return india_geo_local(loc_text or "") is not False


def fetch_remotive(params: dict, max_age_days: int = 21) -> list:
    data = fetch_json("https://remotive.com/api/remote-jobs", params=params)
    jobs = (data or {}).get("jobs", []) if isinstance(data, dict) else []
    out = []
    for j in jobs:
        title = j.get("title") or ""
        if excluded_board_title(title):
            continue
        pub = parse_iso_date(j.get("publication_date"))
        if not within_days(pub, max_age_days):
            continue
        html_desc = j.get("description") or ""
        desc = strip_html(html_desc)
        loc = j.get("candidate_required_location") or ""
        # Board is remote-only, but candidate_required_location can exclude India (e.g. US Only)
        geo_ok = _geo_allowed(loc)
        if not geo_ok:
            continue
        text = f"{title}. {desc} | Location: {loc}"[:4000]
        d = _company_domain(j.get("company_url") or "", html_desc, "", desc)
        emails = extract_emails(desc)
        out.append(fresh_lead(
            company=j.get("company_name") or "",
            domain=d,
            source="remotive",
            source_url=j.get("url") or "",
            application_link=j.get("url") or "",
            role=title,
            raw_text=text,
            pub_date=pub,
            remote=True,  # remotive is a remote-only board; geo restriction checked above
            contact_email=emails[0] if emails else "",
            candidate_emails=emails[:5],
            intern=True if re.search(r"intern", title, re.I) else False,
        ))
    return out


def fetch_jobicy(params: dict, max_age_days: int = 14) -> list:
    data = fetch_json("https://jobicy.com/api/v2/remote-jobs", params=params)
    jobs = (data or {}).get("jobs", []) if isinstance(data, dict) else []
    out = []
    for j in jobs:
        title = j.get("jobTitle") or ""
        if excluded_board_title(title) or str(j.get("jobLevel") or "").lower() in ("senior", "director", "executive", "vp"):
            continue
        pub = parse_iso_date(j.get("pubDate") or j.get("jobPubDate"))
        if not within_days(pub, max_age_days):
            continue
        geo = str(j.get("jobGeo") or "")
        if not _geo_allowed(geo):
            continue
        html_desc = j.get("jobDescription") or j.get("jobExcerpt") or ""
        desc = strip_html(html_desc)
        salary = str(j.get("annualSalaryMin") or j.get("salary") or "")
        text = f"{title}. {desc} | Geo: {geo} | Salary: {salary}"[:4000]
        emails = extract_emails(desc)
        out.append(fresh_lead(
            company=j.get("companyName") or "",
            domain=_company_domain(j.get("companyUrl") or "", html_desc, "", desc),
            source="jobicy",
            source_url=j.get("url") or "",
            application_link=j.get("url") or "",
            role=title,
            raw_text=text,
            pub_date=pub,
            remote=True,
            contact_email=emails[0] if emails else "",
            candidate_emails=emails[:5],
            stipend_signal=bool(salary.strip("0$ ").strip()),
            intern=True if re.search(r"intern", title, re.I) else False,
        ))
    return out


def fetch_remoteok(tag_filter: list[str], max_age_days: int = 21) -> list:
    data = fetch_json("https://remoteok.com/api", timeout=30)
    if not isinstance(data, list):
        return []
    tags = {t.lower() for t in (tag_filter or [])}
    out = []
    for j in data:
        if not isinstance(j, dict) or j.get("legal"):  # skip the legal notice element
            continue
        job_tags = {str(t).lower() for t in (j.get("tags") or [])}
        title = (j.get("position") or j.get("role") or "")
        if excluded_board_title(title):
            continue
        haystack = title + " " + " ".join(job_tags)
        if tags and not any(t in haystack.lower() for t in tags):
            continue
        pub = parse_iso_date(j.get("date") or j.get("epoch"))
        if not within_days(pub, max_age_days):
            continue
        loc = str(j.get("location") or "")
        if not _geo_allowed(loc):
            continue
        html_desc = j.get("description") or ""
        desc = strip_html(html_desc)
        salary_min = j.get("salary_min") or 0
        emails = extract_emails(desc)
        out.append(fresh_lead(
            company=j.get("company") or "",
            domain=_company_domain("", html_desc, "", desc),
            source="remoteok",
            source_url=j.get("url") or j.get("apply_url") or "",
            application_link=j.get("apply_url") or j.get("url") or "",
            role=title,
            raw_text=f"{title}. {desc} | Location: {loc} | Tags: {' '.join(sorted(job_tags))}"[:4000],
            pub_date=pub,
            remote=True,
            contact_email=emails[0] if emails else "",
            candidate_emails=emails[:5],
            stipend_signal=bool(salary_min and str(salary_min) != "0") or ("stipend" in haystack.lower()),
        ))
    return out


def fetch_arbeitnow(pages: int = 2, max_age_days: int = 21) -> list:
    out = []
    for page in range(1, max(1, min(int(pages or 1), 5)) + 1):
        data = fetch_json("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
        jobs = (data or {}).get("data", []) if isinstance(data, dict) else []
        for j in jobs:
            if not j.get("remote"):
                continue
            title = j.get("title") or ""
            if excluded_board_title(title):
                continue
            html_desc = j.get("description") or ""
            desc = strip_html(html_desc)
            hay = f"{title} {' '.join(j.get('tags') or [])} {desc[:400]}".lower()
            if not any(k in hay for k in ("intern", "working student", "junior", "entry", "stipend")):
                continue
            pub = parse_iso_date(j.get("created_at"))
            if not within_days(pub, max_age_days):
                continue
            loc = str(j.get("location") or "")
            if not _geo_allowed(loc):
                continue
            emails = extract_emails(desc)
            out.append(fresh_lead(
                company=j.get("company_name") or "",
                domain=_company_domain(j.get("company_url") or "", html_desc, "", desc),
                source="arbeitnow",
                source_url=j.get("url") or "",
                application_link=j.get("url") or "",
                role=title,
                raw_text=f"{title}. {desc} | Location: {loc}"[:4000],
                pub_date=pub,
                remote=True,
                contact_email=emails[0] if emails else "",
                candidate_emails=emails[:5],
            ))
    return out


# ---------------- Himalayas ----------------
def _tz_offset_hours(val) -> float | None:
    """Convert numeric 5.5 or string '+05:30' / 'UTC+05:30' into decimal hours."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().upper()
    if not s:
        return None
    s = re.sub(r"^(UTC|GMT)", "", s).strip()
    m = re.match(r"^([+-]?)(\d{1,2})(?::?(\d{2}))?$", s)
    if not m:
        try:
            return float(s)
        except ValueError:
            return None
    sign = -1.0 if m.group(1) == "-" else 1.0
    hours = int(m.group(2))
    mins = int(m.group(3) or 0)
    return sign * (hours + mins / 60.0)


def himalayas_tz_allows_india(tz_list) -> bool:
    """Empty/None timezoneRestrictions = unrestricted; otherwise must include UTC+05:30 (5.5)."""
    if not tz_list or not isinstance(tz_list, list):
        return True
    for item in tz_list:
        off = _tz_offset_hours(item)
        if off is not None and abs(off - 5.5) < 0.01:
            return True
    return False


def himalayas_location_allows_india(locs) -> bool:
    """Empty/None locationRestrictions = unrestricted; otherwise must include India."""
    if not locs or not isinstance(locs, list):
        return True
    for loc in locs:
        l = str(loc or "").strip().lower()
        if l in ("india", "in") or "india" in l or l in ("worldwide", "anywhere", "global"):
            return True
    return False


def fetch_himalayas(params: dict | None = None, max_age_days: int = 30) -> list:
    """Query Himalayas search API with safe pagination + cursor feed on /jobs/api.

    - search: ai_training=hide, employment_type=Intern, timezone=UTC+05:30 (or config override), sort=recent
    - limit ALWAYS <= 20; paginate with page=1..N and cursor=nextCursor on /jobs/api (never offset).
    - Inspects locationRestrictions & timezoneRestrictions on EVERY job.
    - applicationLink preserved VERBATIM; pubDate recorded with pub_date_is_updated=True.
    """
    base_params = {
        "ai_training": "hide",
        "employment_type": "Intern",
        "timezone": "UTC+05:30",
        "sort": "recent",
        "limit": 20,
    }
    for k, v in (params or {}).items():
        if k.lower() == "offset":
            continue  # never use offset pagination
        if k == "limit":
            try:
                v = min(max(1, int(v)), 20)
            except (TypeError, ValueError):
                v = 20
        if v is not None:
            base_params[k] = v

    key = os.environ.get("HIMALAYAS_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else None

    raw_jobs: list[dict] = []
    seen_guids: set[str] = set()

    def _absorb(data):
        if isinstance(data, dict):
            items = data.get("jobs") or data.get("data") or data.get("results") or []
            next_cur = data.get("nextCursor") or ""
        elif isinstance(data, list):
            items, next_cur = data, ""
        else:
            return "", 0
        added = 0
        for j in items:
            if not isinstance(j, dict):
                continue
            key_id = str(j.get("guid") or j.get("applicationLink") or f"{j.get('companyName')}|{j.get('title')}|{j.get('pubDate')}")
            if key_id in seen_guids:
                continue
            seen_guids.add(key_id)
            raw_jobs.append(j)
            added += 1
        return str(next_cur or ""), added

    # 1) Search endpoint with page-based pagination (limit <= 20, never offset)
    max_pages = int(base_params.pop("max_pages", 2) or 2)
    max_pages = max(1, min(max_pages, 5))
    for page in range(1, max_pages + 1):
        p = dict(base_params, page=page)
        data = fetch_json("https://himalayas.app/jobs/api/search", params=p, headers=headers, timeout=30)
        _, added = _absorb(data)
        if not data or added == 0:
            break

    # 2) Cursor pagination on GET /jobs/api (limit <= 20, cursor param, never offset)
    cursor = ""
    for _ in range(2):
        cp = {"limit": min(int(base_params.get("limit", 20) or 20), 20)}
        if cursor:
            cp["cursor"] = cursor
        data = fetch_json("https://himalayas.app/jobs/api", params=cp, headers=headers, timeout=30)
        next_cur, added = _absorb(data)
        if not next_cur or added == 0:
            break
        cursor = next_cur

    out = []
    for j in raw_jobs:
        title = str(j.get("title") or j.get("jobTitle") or "")
        if excluded_board_title(title):
            continue
        # Location & timezone restrictions inspected on EVERY job (hard filter before any credits)
        if not himalayas_location_allows_india(j.get("locationRestrictions")):
            continue
        if not himalayas_tz_allows_india(j.get("timezoneRestrictions")):
            continue

        # pubDate is Unix epoch of last update -> flag as updated date, track first_seen_at
        pub = parse_iso_date(j.get("pubDate") or j.get("postedAt") or j.get("createdAt"))
        if pub and not within_days(pub, max_age_days):
            continue

        desc_html = str(j.get("description") or "")
        excerpt = str(j.get("excerpt") or "")
        desc = strip_html(desc_html) if desc_html else excerpt
        if excerpt and excerpt not in desc:
            desc = f"{excerpt} {desc}"

        app_link = str(j.get("applicationLink") or "")  # verbatim — never rewrite or strip params
        guid = j.get("guid")
        job_page = guid if isinstance(guid, str) and guid.startswith("http") else (str(j.get("url") or "") or app_link)

        salary_bits = []
        if j.get("minSalary") or j.get("maxSalary"):
            cur = j.get("currency") or ""
            salary_bits.append(f"{j.get('minSalary', '')}-{j.get('maxSalary', '')} {cur} ({j.get('salaryPeriod', '')})".strip())
        salary = " ".join(salary_bits) or str(j.get("salary") or "")

        # Company domain: never himalayas.app or guessed slug domain
        comp_site = j.get("companyWebsite") or j.get("companyUrl") or ""
        domain = _domain_from(str(comp_site)) or _domain_from(app_link) or \
            (extract_outbound_domain(desc_html or "") or "") or ""
        if domain and is_blocked_domain(domain):
            domain = ""
        emails = extract_emails(desc)
        if not domain:
            for e in emails:
                ed = e.split("@")[-1]
                if not is_freemail(ed) and not is_blocked_domain(ed):
                    domain = canonical_company_domain(ed) or ed
                    break

        text = f"{title}. {desc}"[:3500] + (f" | Salary: {salary}" if salary else "")
        lead = fresh_lead(
            company=str(j.get("companyName") or j.get("company") or ""),
            domain=domain,
            source="himalayas",
            source_url=job_page,
            application_link=app_link,  # verbatim Himalayas applicationLink
            role=title,
            raw_text=text,
            pub_date=pub,
            pub_date_is_updated=True,  # pubDate is 'last updated' — use local first_seen_at for age
            remote=True,
            contact_email=emails[0] if emails else "",
            candidate_emails=emails[:5],
            stipend_signal=bool(re.search(r"\d", salary)) or bool(salary.strip()),
            intern=True,
            lane="cold",
        )
        # Preserve first_seen_at separately from pubDate explicitly
        lead.first_seen_at = lead.first_seen_at or parse_iso_date(__import__("time").time())
        out.append(lead)
    return out


def fetch_boards(cfg: dict, max_age_days: int | None = None) -> list:
    out = []
    age = max_age_days or 30

    def run(name, fn):
        try:
            leads = fn()
            log.info("board %-10s -> %d leads", name, len(leads))
            out.extend(leads)
        except Exception as e:  # noqa: BLE001
            log.warning("board %s failed: %s (continuing)", name, type(e).__name__)

    if cfg.get("remotive", {}).get("enabled", True):
        run("remotive", lambda: fetch_remotive(cfg.get("remotive", {}).get("params", {"search": "intern", "limit": 50}), age))
    if cfg.get("jobicy", {}).get("enabled", True):
        run("jobicy", lambda: fetch_jobicy(cfg.get("jobicy", {}).get("params", {"count": 50, "tag": "internship"}), min(age, 14)))
    if cfg.get("remoteok", {}).get("enabled", True):
        run("remoteok", lambda: fetch_remoteok(cfg.get("remoteok", {}).get("tag_filter", ["intern", "stipend"]), age))
    if cfg.get("arbeitnow", {}).get("enabled", True):
        run("arbeitnow", lambda: fetch_arbeitnow(cfg.get("arbeitnow", {}).get("pages", 2), age))
    if cfg.get("himalayas", {}).get("enabled", True):
        run("himalayas", lambda: fetch_himalayas(cfg.get("himalayas", {}).get("params"), age))
    return out
