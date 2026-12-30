"""Remote job boards: Remotive, Jobicy, RemoteOK, Arbeitnow, Himalayas. Free & keyless (Himalayas key optional).

NEVER uses the job-board's own URL as the company domain (that caused pitches to boards instead of startups).
"""
from __future__ import annotations

import logging
import os
import re

import json
from datetime import datetime, timezone

from .. import http
from .base import fetch_json, fetch_text, fresh_lead, parse_iso_date, utc_now_iso, within_days
from .. import eligibility
from ..textutil import (
    canonical_company_domain, extract_emails, extract_outbound_domain,
    is_blocked_domain, is_freemail, is_summer_intern_text, normalize_domain, strip_html,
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
    """Region eligibility comes from config only (job_search.eligible_regions / ELIGIBLE_REGIONS)."""
    return eligibility.region_allowed(loc_text)


def _remote_preferred() -> bool:
    """True when config job_search.preferred_work_modes includes remote (all these boards are remote-only)."""
    return eligibility.work_mode_allowed("remote")


def _age_ok(j, title_var, pub: str, max_age_days: int) -> bool:
    """Keep within normal board age window OR wider 120-day window for explicit Summer internships."""
    if within_days(pub, max_age_days):
        return True
    t = str(title_var or (j.get("title") if isinstance(j, dict) else "") or "")
    return bool(is_summer_intern_text(t)) and within_days(pub, 120)


def _positive_number(v) -> float:
    try:
        return float(str(v).replace(",", "").replace("$", "").strip() or 0)
    except (TypeError, ValueError):
        return 0.0


def _poll_allowed(db, key: str, min_interval_seconds: float) -> bool:
    """Persisted per-board poll cooldown (SQLite kv). No-op when db is None (pure/unit calls)."""
    if db is None or min_interval_seconds <= 0:
        return True
    last = db.kv_get(f"board:last_poll:{key}", "")
    if not last:
        return True
    try:
        dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() >= float(min_interval_seconds)
    except ValueError:
        return True


def _mark_polled(db, key: str) -> None:
    if db is not None:
        db.kv_set(f"board:last_poll:{key}", utc_now_iso())


def fetch_remotive(params: dict, max_age_days: int = 21, *, db=None, url: str = "https://remotive.com/api/remote-jobs",
                   max_daily_calls: int = 4, min_interval_seconds: float = 31) -> list:
    """Remotive free API: delayed 24h, >2 req/min blocked -> <=4 calls/day local ledger + interval guard.

    Attribution: source_url/application_link keep the Remotive listing URL and raw_text credits Remotive.
    """
    if not _remote_preferred():
        return []
    daily_key = f"remotive_calls_{datetime.now(timezone.utc).date().isoformat()}"
    if db is not None:
        try:
            used = int(float(db.kv_get(daily_key, "0") or 0))
        except ValueError:
            used = 0
        if used >= max(1, int(max_daily_calls or 4)):
            log.info("remotive daily poll cap reached (%d/%d) — skipping until tomorrow", used, max_daily_calls)
            return []
    if not _poll_allowed(db, "remotive", min_interval_seconds):
        log.info("remotive interval guard: polled < %.0fs ago — skipping this run", min_interval_seconds)
        return []

    if db is not None:
        db.kv_incr(daily_key, 1)
    _mark_polled(db, "remotive")
    data = fetch_json(url or "https://remotive.com/api/remote-jobs", params=params)
    jobs = (data or {}).get("jobs", []) if isinstance(data, dict) else []
    out = []
    for j in jobs:
        title = j.get("title") or ""
        if excluded_board_title(title):
            continue
        pub = parse_iso_date(j.get("publication_date"))
        if not _age_ok(locals().get("j"), locals().get("title"), pub, max_age_days):
            continue
        html_desc = j.get("description") or ""
        desc = strip_html(html_desc)
        loc = j.get("candidate_required_location") or ""
        # Board is remote-only, but candidate_required_location can exclude India (e.g. US Only)
        geo_ok = _geo_allowed(loc)
        if not geo_ok:
            continue
        listing_url = j.get("url") or "https://remotive.com/remote-jobs"
        text = f"{title}. {desc} | Location: {loc} | Source: Remotive listing ({listing_url})"[:4000]
        d = _company_domain(j.get("company_url") or "", html_desc, "", desc)
        emails = extract_emails(desc)
        out.append(fresh_lead(
            company=j.get("company_name") or "",
            domain=d,
            source="remotive",
            source_url=listing_url,
            application_link=j.get("url") or "",
            role=title,
            raw_text=text,
            pub_date=pub,
            remote=_remote_preferred(),  # remote-only board; geo restriction checked above via config regions
            contact_email=emails[0] if emails else "",
            candidate_emails=emails[:5],
            intern=True if re.search(r"intern", title, re.I) else False,
        ))
    return out


def fetch_jobicy(params: dict, max_age_days: int = 14, *, db=None, url: str = "https://jobicy.com/api/v2/remote-jobs",
                 min_interval_minutes: float = 60, intern_only: bool = True) -> list:
    """Jobicy keyless API: poll at most once/hour (persisted kv guard), internship-filtered, Jobicy link kept.

    tag=internship on Jobicy still returns full-time roles live — jobTypeSlugs/jobType or title must confirm intern.
    """
    if not _remote_preferred():
        return []
    if not _poll_allowed(db, "jobicy", float(min_interval_minutes or 60) * 60.0):
        log.info("jobicy 1-hour poll guard active — skipping HTTP request this run")
        return []
    _mark_polled(db, "jobicy")
    data = fetch_json(url or "https://jobicy.com/api/v2/remote-jobs", params=params)
    jobs = (data or {}).get("jobs", []) if isinstance(data, dict) else []
    out = []
    for j in jobs:
        title = j.get("jobTitle") or ""
        if excluded_board_title(title) or str(j.get("jobLevel") or "").lower() in ("senior", "director", "executive", "vp"):
            continue
        jtypes = j.get("jobTypeSlugs") or j.get("jobType") or []
        if isinstance(jtypes, str):
            jtypes = [jtypes]
        type_text = " ".join(str(t).lower() for t in jtypes)
        is_intern = ("intern" in type_text) or bool(re.search(r"\bintern(?:ship)?\b", title, re.I))
        if intern_only and not is_intern:
            continue
        pub = parse_iso_date(j.get("pubDate") or j.get("jobPubDate"))
        if not _age_ok(locals().get("j"), locals().get("title"), pub, max_age_days):
            continue
        geo = str(j.get("jobGeo") or "")
        if not _geo_allowed(geo):
            continue
        html_desc = j.get("jobDescription") or j.get("jobExcerpt") or ""
        desc = strip_html(html_desc)
        salary_min = _positive_number(j.get("annualSalaryMin") or j.get("salaryMin"))
        salary_max = _positive_number(j.get("annualSalaryMax") or j.get("salaryMax"))
        cur = str(j.get("salaryCurrency") or "").strip()
        salary_txt = ""
        if salary_min > 0 or salary_max > 0:
            lo, hi = (f"{salary_min:,.0f}" if salary_min else ""), (f"{salary_max:,.0f}" if salary_max else "")
            salary_txt = f"{cur} {lo}-{hi} per year".replace(" -", " ").strip()
        listing_url = j.get("url") or ""
        salary_part = f" | Salary: {salary_txt}" if salary_txt else ""  # never render $0 salary as pay evidence
        text = (f"{title}. {desc} | Geo: {geo}{salary_part} | Source: Jobicy listing ({listing_url})")[:4000]
        emails = extract_emails(desc)
        out.append(fresh_lead(
            company=j.get("companyName") or "",
            domain=_company_domain(j.get("companyUrl") or "", html_desc, "", desc),
            source="jobicy",
            source_url=listing_url,
            application_link=j.get("url") or "",
            role=title,
            raw_text=text,
            pub_date=pub,
            remote=_remote_preferred(),
            contact_email=emails[0] if emails else "",
            candidate_emails=emails[:5],
            stipend_signal=bool(salary_txt),
            intern=True if is_intern else False,
        ))
    return out


def fetch_remoteok(tag_filter: list[str], max_age_days: int = 21, *, url: str = "https://remoteok.com/api") -> list:
    """RemoteOK API: index 0 is a legal notice -> slice data[1:]; salary_min=0 is NOT paid evidence."""
    if not _remote_preferred():
        return []
    data = fetch_json(url or "https://remoteok.com/api", timeout=30)
    if not isinstance(data, list):
        return []
    items = data[1:] if (data and isinstance(data[0], dict) and (data[0].get("legal") or "last_updated" in data[0])) else data
    tags = {t.lower() for t in (tag_filter or [])}
    out = []
    for j in items:
        if not isinstance(j, dict) or j.get("legal"):  # skip the legal notice element defensively too
            continue
        job_tags = {str(t).lower() for t in (j.get("tags") or [])}
        title = (j.get("position") or j.get("role") or "")
        if excluded_board_title(title):
            continue
        haystack = title + " " + " ".join(job_tags)
        if tags and not any(t in haystack.lower() for t in tags):
            continue
        pub = parse_iso_date(j.get("date") or j.get("epoch"))
        if not _age_ok(locals().get("j"), locals().get("title"), pub, max_age_days):
            continue
        loc = str(j.get("location") or "")
        if not _geo_allowed(loc):
            continue
        html_desc = j.get("description") or ""
        desc = strip_html(html_desc)
        salary_min = _positive_number(j.get("salary_min"))
        listing_url = j.get("url") or ""
        emails = extract_emails(desc)
        out.append(fresh_lead(
            company=j.get("company") or "",
            domain=_company_domain("", html_desc, "", desc),
            source="remoteok",
            source_url=listing_url or (j.get("apply_url") or ""),
            application_link=j.get("apply_url") or listing_url or "",
            role=title,
            raw_text=f"{title}. {desc} | Location: {loc} | Tags: {' '.join(sorted(job_tags))} | Source: RemoteOK listing ({listing_url})"[:4000],
            pub_date=pub,
            remote=_remote_preferred(),
            contact_email=emails[0] if emails else "",
            candidate_emails=emails[:5],
            stipend_signal=bool(salary_min > 0) or ("stipend" in haystack.lower()),
        ))
    return out


def fetch_arbeitnow(pages: int = 2, max_age_days: int = 21) -> list:
    if not _remote_preferred() and not (eligibility.work_mode_allowed("hybrid") or eligibility.work_mode_allowed("onsite")):
        return []
    out = []
    for page in range(1, max(1, min(int(pages or 1), 5)) + 1):
        data = fetch_json("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
        jobs = (data or {}).get("data", []) if isinstance(data, dict) else []
        for j in jobs:
            if not j.get("remote") and not (eligibility.work_mode_allowed("hybrid") or eligibility.work_mode_allowed("onsite")):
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
            if not _age_ok(locals().get("j"), locals().get("title"), pub, max_age_days):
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
                remote=_remote_preferred() or bool(j.get("remote")),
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
    """Timezone restriction check driven by config job_search.eligible_timezones (legacy name kept for callers)."""
    return eligibility.timezone_allowed(tz_list)


def himalayas_location_allows_india(locs) -> bool:
    """Location restriction check driven by config job_search.eligible_regions (legacy name kept for callers)."""
    return eligibility.location_list_allowed(locs)


def fetch_himalayas(params: dict | None = None, max_age_days: int = 30) -> list:
    """Query Himalayas search API with safe pagination + cursor feed on /jobs/api.

    - search: ai_training=hide, employment_type=Intern, timezone=<config eligible timezone>, sort=recent
    - limit ALWAYS <= 20; paginate with page=1..N and cursor=nextCursor on /jobs/api (never offset).
    - Inspects locationRestrictions & timezoneRestrictions on EVERY job (config-driven, see eligibility.py).
    - applicationLink preserved VERBATIM; pubDate recorded with pub_date_is_updated=True.
    """
    if not _remote_preferred():
        return []
    base_params = {
        "ai_training": "hide",
        "employment_type": "Intern",
        "timezone": eligibility.primary_timezone(),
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
        # Explicit country/location exclusion filtered via config eligible_regions; timezoneRestrictions are not hard-dropped.
        if not himalayas_location_allows_india(j.get("locationRestrictions")):
            continue
        tz_restrict = j.get("timezoneRestrictions") or []

        # pubDate is Unix epoch of last update -> flag as updated date, track first_seen_at
        pub = parse_iso_date(j.get("pubDate") or j.get("postedAt") or j.get("createdAt"))
        if pub and not _age_ok(locals().get("j"), locals().get("title"), pub, max_age_days):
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

        text = f"{title}. {desc}"[:3500] + (f" | Salary: {salary}" if salary else "") + (f" | Timezone overlap preference: {tz_restrict}" if tz_restrict else "")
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
            remote=_remote_preferred(),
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


# ---------------- WeWorkRemotely (RSS only) ----------------
DEFAULT_WWR_FEEDS = [
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "https://weworkremotely.com/remote-jobs.rss",
]
_WWR_ENTRY_RE = re.compile(r"\b(intern(?:ship)?s?|junior|jr\.?|entry[- ]level|graduate|fresher)\b", re.I)


def fetch_weworkremotely(cfg: dict | list | None = None, max_age_days: int = 21) -> list:
    """WeWorkRemotely RSS poller with WWR attribution links kept verbatim.

    NOTE: category feeds MUST live under /categories/...rss (bare /remote-...rss returns HTTP 500 on WWR).
    """
    from .rss import _items  # reuse sanitized RSS/Atom parser

    if not _remote_preferred():
        return []
    if isinstance(cfg, list):
        urls, entry_only, max_items = cfg, True, 60
    else:
        cfg = cfg or {}
        urls = cfg.get("urls") or DEFAULT_WWR_FEEDS
        entry_only = bool(cfg.get("entry_only", True))
        max_items = int(cfg.get("max_items", 60) or 60)

    out, seen = [], set()
    for feed_url in urls:
        xml = fetch_text(str(feed_url), timeout=30)
        if not xml:
            continue
        taken = 0
        for it in _items(xml):
            if taken >= max_items:
                break
            link = (it.get("link") or "").strip()  # WWR attribution link — keep verbatim (UTMs & all)
            raw_title = (it.get("title") or "").strip()
            if not link or not raw_title or link in seen:
                continue
            if ": " in raw_title:
                company, role = (x.strip() for x in raw_title.split(": ", 1))
            else:
                company, role = "", raw_title
            if excluded_board_title(role):
                continue
            if entry_only and not _WWR_ENTRY_RE.search(role):
                continue
            pub = it.get("date") or ""
            if not _age_ok(locals().get("j"), locals().get("title"), pub, max_age_days):
                continue
            html_desc = it.get("desc") or ""
            desc = strip_html(html_desc)
            if not _geo_allowed(desc[:1800]):
                continue
            # Company URL block in WWR description (<strong>URL:</strong> <a href="...">) preferred
            d = ""
            m = re.search(r"URL:\s*(?:</strong>|</b>)?\s*<a[^>]+href=[\"']([^\"']+)[\"']", html_desc, re.I)
            if m:
                d = _domain_from(m.group(1))
            if not d:
                d = _company_domain("", html_desc, "", desc)
            if d and "weworkremotely" in d:
                d = ""
            seen.add(link)
            taken += 1
            out.append(fresh_lead(
                company=company,
                domain=d,
                source="weworkremotely",
                source_url=link,
                application_link=link,  # attribution link back to WeWorkRemotely
                role=role,
                raw_text=f"{role}. {desc[:3000]} | Source: WeWorkRemotely listing ({link})"[:4000],
                pub_date=pub,
                remote=_remote_preferred(),
                stipend_signal=bool(re.search(r"(?:\$|₹|EUR|USD)\s?\d[\d,]{2,}", desc[:2000], re.I)),
                intern=bool(re.search(r"intern", role, re.I)),
            ))
    return out


# ---------------- HireDoor (India internships, public HTML RSC payload) ----------------
_HIREDOR_TECH_RE = re.compile(
    r"\b(software|sde|engineer(?:ing)?|backend|back-end|frontend|front-end|full\s*stack|fullstack|devops|sre|"
    r"cloud|ai\b|ml\b|machine\s+learning|artificial\s+intelligence|data\s+(?:science|analyst|engineer|analytics)|"
    r"python|node|react|java|typescript|javascript|c\+\+|golang|\bgo\b|cyber|security|qa\b|testing|rag|llm)\b", re.I)


def _extract_hiredoor_items(html: str) -> list[dict]:
    """Extract job objects embedded in Next.js RSC script strings on public /jobs/remote HTML (robots Allow: /)."""
    if not html:
        return []
    unesc = html.replace('\\"', '"').replace("\\n", " ")
    items, seen = [], set()
    decoder = json.JSONDecoder()
    for m in re.finditer(r'\{\s*"id"\s*:\s*"[0-9a-fA-F-]{36}"', unesc):
        try:
            obj, _ = decoder.raw_decode(unesc[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("title") and obj.get("id") and obj["id"] not in seen:
            seen.add(obj["id"])
            items.append(obj)
    return items


def fetch_hiredoor(cfg: dict | None = None, max_age_days: int = 30) -> list:
    """HireDoor (hiredoor.in) remote internships with explicit stipends/apply links.

    Uses public /jobs/remote HTML (allowed by robots.txt; /api/ is Disallow in robots.txt and not used).
    Never treats hiredoor.in / unstop.com / ATS hosts as company domains. Preserves applicationLink verbatim.
    """
    cfg = cfg or {}
    if not _remote_preferred():
        return []
    base = str(cfg.get("base_url") or "https://hiredoor.in").rstrip("/")
    pages = max(1, min(int(cfg.get("pages", 3) or 3), 5))
    internships_only = bool(cfg.get("internships_only", True))
    tech_only = bool(cfg.get("tech_only", True))

    raw, seen_ids = [], set()
    for page in range(1, pages + 1):
        html = fetch_text(f"{base}/jobs/remote", params={"page": page}, timeout=25)
        if not html:
            break
        items = _extract_hiredoor_items(html)
        new_n = 0
        for j in items:
            if j["id"] in seen_ids:
                continue
            seen_ids.add(j["id"])
            raw.append(j)
            new_n += 1
        if not items or new_n == 0:
            break

    out = []
    for j in raw:
        title = str(j.get("title") or "").strip()
        if excluded_board_title(title):
            continue
        if str(j.get("status") or "active").lower() not in ("active", "open", "published"):
            continue
        is_intern = ("intern" in str(j.get("jobType") or "").lower()) or bool(re.search(r"\bintern", title, re.I))
        if internships_only and not is_intern:
            continue
        is_remote = bool(j.get("remote")) or str(j.get("workMode") or "").strip().lower() == "remote"
        if not is_remote and not eligibility.work_mode_allowed(str(j.get("workMode") or "").strip().lower()):
            continue
        india_elig = j.get("indiaEligibility")
        # indiaEligibility is only a gate when config eligible_regions includes India
        if eligibility.india_selected() and (india_elig is False or str(india_elig).strip().lower() in ("false", "ineligible", "no")):
            continue
        if tech_only:
            skills_str = " ".join(str(s) for s in (j.get("skills") or []) if s)
            hay = f"{title} {j.get('category') or ''} {skills_str} {j.get('vertical') or ''}".lower()
            if str(j.get("vertical") or "").lower() != "tech" and not _HIREDOR_TECH_RE.search(hay):
                continue
        loc = str(j.get("location") or "Remote")
        if not _geo_allowed(loc):
            continue
        pub = parse_iso_date(j.get("postedAt") or j.get("createdAt"))
        if pub and not _age_ok(locals().get("j"), locals().get("title"), pub, max_age_days):
            continue

        app_link = str(j.get("applicationLink") or "").strip()  # VERBATIM
        slug = str(j.get("slug") or "").strip()
        listing_url = f"{base}/jobs/{slug}" if slug else app_link
        domain = _domain_from(str(j.get("companyWebsite") or ""))
        if not domain and app_link:
            app_host = normalize_domain(app_link)
            if app_host and app_host != normalize_domain(base):
                domain = _domain_from(app_link) if not _is_board_or_ats(app_link) else ""
        about = str(j.get("companyAbout") or "")
        emails = extract_emails(about)

        salary_text = ""
        pay_min = _positive_number(j.get("payMin"))
        pay_max = _positive_number(j.get("payMax"))
        sal_raw = str(j.get("salary") or "").strip()
        if pay_min > 0 or pay_max > 0:
            cur = str(j.get("payCurrency") or "").strip()
            period = str(j.get("payPeriod") or "").strip()
            salary_text = f"{cur} {pay_min:,.0f}-{pay_max:,.0f} {period}".replace("-0", "").replace("  ", " ").strip()
        elif sal_raw and sal_raw.lower() not in ("not disclosed", "n/a", "na", "0") and re.search(r"\d", sal_raw):
            salary_text = sal_raw

        skills_str = ", ".join(str(s) for s in (j.get("skills") or [])[:8] if s)
        salary_part = f" | Stipend/Salary: {salary_text}" if salary_text else " | Stipend: not disclosed"
        text = (f"{title} at {j.get('company') or ''}. Internship, Remote. Location: {loc}. Skills: {skills_str}.{salary_part}"
                + (f" | About: {strip_html(about)[:600]}" if about else ""))[:4000]
        out.append(fresh_lead(
            company=str(j.get("company") or ""),
            domain=domain,
            source="hiredoor",
            source_url=listing_url,
            application_link=app_link or listing_url,
            role=title,
            raw_text=text,
            pub_date=pub,
            remote=_remote_preferred(),
            contact_email=emails[0] if emails else "",
            candidate_emails=emails[:5],
            stipend_signal=bool(salary_text),
            intern=True if is_intern else False,
            lane="cold",
        ))
    return out


def fetch_boards(cfg: dict, max_age_days: int | None = None, db=None) -> list:
    cfg = cfg or {}
    out = []
    age = max_age_days or 30

    def run(name, fn):
        try:
            leads = fn()
            log.info("board %-14s -> %d leads", name, len(leads))
            out.extend(leads)
        except Exception as e:  # noqa: BLE001
            log.warning("board %s failed: %s (continuing)", name, type(e).__name__)

    if cfg.get("remotive", {}).get("enabled", True):
        rcfg = cfg.get("remotive", {})
        run("remotive", lambda: fetch_remotive(
            rcfg.get("params", {"search": "intern", "limit": 50}), age, db=db,
            url=rcfg.get("url") or "https://remotive.com/api/remote-jobs",
            max_daily_calls=int(rcfg.get("max_daily_calls", 4) or 4),
            min_interval_seconds=float(rcfg.get("min_interval_seconds", 31) if rcfg.get("min_interval_seconds") is not None else 31)))
    if cfg.get("jobicy", {}).get("enabled", True):
        jcfg = cfg.get("jobicy", {})
        run("jobicy", lambda: fetch_jobicy(
            jcfg.get("params", {"count": 50, "tag": "internship"}), min(age, 14), db=db,
            url=jcfg.get("url") or "https://jobicy.com/api/v2/remote-jobs",
            min_interval_minutes=float(jcfg.get("min_interval_minutes", 60) or 60),
            intern_only=bool(jcfg.get("intern_only", True))))
    if cfg.get("remoteok", {}).get("enabled", True):
        rkcfg = cfg.get("remoteok", {})
        run("remoteok", lambda: fetch_remoteok(
            rkcfg.get("tag_filter", ["intern", "stipend"]), age, url=rkcfg.get("url") or "https://remoteok.com/api"))
    if cfg.get("arbeitnow", {}).get("enabled", True):
        run("arbeitnow", lambda: fetch_arbeitnow(cfg.get("arbeitnow", {}).get("pages", 2), age))
    if cfg.get("himalayas", {}).get("enabled", True):
        run("himalayas", lambda: fetch_himalayas(cfg.get("himalayas", {}).get("params"), age))
    if cfg.get("jsearch_sniper", {}).get("enabled", False):
        from . import jsearch as _jsearch
        jcfg = cfg.get("jsearch_sniper", {})
        run("jsearch_sniper", lambda: _jsearch.fetch_jsearch_sniper(jcfg, db=db))
    if cfg.get("themuse", {}).get("enabled", False):
        tmcfg = cfg.get("themuse", {})
        run("themuse", lambda: fetch_themuse(
            age, api_key=tmcfg.get("api_key", ""), pages=int(tmcfg.get("pages", 1) or 1),
            url=tmcfg.get("url") or "https://www.themuse.com/api/public/jobs"))
    if cfg.get("jooble", {}).get("enabled", False):
        jbl = cfg.get("jooble", {})
        run("jooble", lambda: fetch_jooble(
            keywords=jbl.get("keywords", "intern software engineer"),
            location=jbl.get("location", ""), max_age_days=age, db=db,
            api_key=jbl.get("api_key", ""), domain=jbl.get("domain", ""),
            daily_cap=int(jbl.get("daily_cap", _JOOBLE_DAILY_CAP) or _JOOBLE_DAILY_CAP)))
    if cfg.get("weworkremotely", {}).get("enabled", True):
        run("weworkremotely", lambda: fetch_weworkremotely(cfg.get("weworkremotely", {}), min(age, 45)))
    if cfg.get("hiredoor", {}).get("enabled", True):
        run("hiredoor", lambda: fetch_hiredoor(cfg.get("hiredoor", {}), age))
    return out


def fetch_themuse(max_age_days: int = 30, *, api_key: str = "", pages: int = 1,
                  url: str = "https://www.themuse.com/api/public/jobs") -> list:
    """The Muse public jobs API (keyless ~500 req/hr, 3,600/hr with THEMUSE_API_KEY).

    20 jobs/page; api_key is passed ONLY when set. Attribution: jobs keep the Muse landing page URL.
    """
    key = (api_key or os.environ.get("THEMUSE_API_KEY", "") or "").strip()
    pages = max(1, min(int(pages or 1), 3))
    out = []
    for page in range(1, pages + 1):
        params = {"page": page, "descending": "true"}
        if key:
            params["api_key"] = key
        data = fetch_json(url, params=params, timeout=30)
        jobs = (data or {}).get("results", []) if isinstance(data, dict) else []
        if not jobs:
            break
        for j in jobs:
            title = str(j.get("name") or "")
            if excluded_board_title(title):
                continue
            publication = str(j.get("publication_date") or "")
            pub = parse_iso_date(publication)
            if not within_days(pub, max_age_days):
                continue
            company = str(((j.get("company") or {}).get("name")) or "").strip()
            locations = [str(l.get("name") or "") for l in (j.get("locations") or [])]
            loc = ", ".join(l for l in locations if l)
            refs = j.get("refs") or {}
            listing_url = str(refs.get("landing_page") or refs.get("application") or "")
            contents_html = str(j.get("contents") or "")
            desc = strip_html(contents_html)
            is_remote_job = any("remote" in l.lower() for l in locations)
            stack_blob = f"{title} {desc}"
            d = _company_domain("", contents_html, listing_url, desc)
            out.append(fresh_lead(
                company=company, domain=d, source="themuse",
                source_url=listing_url, application_link=listing_url,
                role=title,
                raw_text=f"{title}. {desc} | Location: {loc} | Source: The Muse ({listing_url})"[:4000],
                pub_date=pub, remote=is_remote_job,
                intern=bool(re.search(r"intern", stack_blob, re.I)),
            ))
    return out


_JOOBLE_DAILY_CAP = 100  # free tier: 100 requests/day, counter resets 00:00 UTC


def fetch_jooble(keywords: str = "intern software engineer", location: str = "",
                 max_age_days: int = 30, *, db=None, api_key: str = "", domain: str = "",
                 url_template: str = "https://{domain}/api/{key}", daily_cap: int = _JOOBLE_DAILY_CAP) -> list:
    """Jooble API (keyed; 100 requests/day, counter resets 00:00 UTC). Key lives in the URL path.

    Skips cleanly when JOOBLE_API_KEY is blank. Keywords/location are plain text; no secrets logged.
    """
    key = (api_key or os.environ.get("JOOBLE_API_KEY", "") or "").strip()
    dom = (domain or os.environ.get("JOOBLE_DOMAIN", "") or "").strip()
    if not key:
        return []
    if not dom:
        dom = "in.jooble.org"
    url = url_template.format(domain=dom, key=key)
    daily_key = f"jooble_calls_{datetime.now(timezone.utc).date().isoformat()}"
    if db is not None:
        try:
            used = int(float(db.kv_get(daily_key, "0") or 0))
        except (ValueError, TypeError):
            used = 0
        if used >= max(1, int(daily_cap or _JOOBLE_DAILY_CAP)):
            log.info("jooble daily poll cap reached (%d/%d) — skipping until tomorrow (00:00 UTC)",
                     used, daily_cap)
            return []
        db.kv_incr(daily_key, 1)
    payload = {"keywords": keywords or "intern software engineer", "location": location or "",
               "page": "1", "resultonpage": "30"}
    try:
        r = http.post(url, json=payload, timeout=30,
                      headers={"Content-Type": "application/json"})
    except Exception as e:  # noqa: BLE001
        log.warning("jooble request failed: %s (skipping)", type(e).__name__)
        return []
    if getattr(r, "status_code", 0) != 200:
        log.warning("jooble -> HTTP %s (skipping)", getattr(r, "status_code", "?"))
        return []
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        return []
    jobs = (data or {}).get("jobs", []) if isinstance(data, dict) else []
    out = []
    for j in jobs:
        title = str(j.get("title") or "")
        if excluded_board_title(title):
            continue
        publication = str(j.get("updated") or j.get("publication_date") or "")
        pub = parse_iso_date(publication)
        if pub and not within_days(pub, max_age_days):
            continue
        company = str(j.get("company") or "").strip()
        snippet = strip_html(str(j.get("snippet") or ""))
        listing_url = str(j.get("link") or "")
        loc = str(j.get("location") or "")
        is_remote_job = bool(re.search(r"remote", f"{title} {loc} {snippet}", re.I))
        d = _company_domain("", snippet, listing_url, snippet)
        out.append(fresh_lead(
            company=company, domain=d, source="jooble",
            source_url=listing_url, application_link=listing_url, role=title,
            raw_text=f"{title}. {snippet} | Location: {loc} | Source: Jooble ({listing_url})"[:4000],
            pub_date=pub, remote=is_remote_job,
            intern=bool(re.search(r"intern", title, re.I)),
        ))
    return out
