"""Watchlist ATS boards: Greenhouse, Lever, Ashby, Recruitee, SmartRecruiters, Workable public JSON APIs. Keyless."""
from __future__ import annotations

import logging
import re

from .base import fetch_json, fresh_lead, parse_iso_date
from .boards import excluded_board_title
from ..textutil import canonical_company_domain, extract_emails, extract_outbound_domain, is_freemail

log = logging.getLogger("jobauto.sources.ats")
_INTERN_OR_ENTRY = re.compile(r"\b(intern(ship)?|working\s+student|entry[- ]?level|junior|new\s+grad)\b", re.I)
_REMOTE = re.compile(r"\b(remote|anywhere|distributed|worldwide|work\s+from\s+home)\b", re.I)
_SALARY = re.compile(r"(?:\$|₹|rs\.?|inr|€|£)\s?\d[\d,]*(?:\s?[-–]\s?(?:\$|₹|€|£)?\s?\d[\d,]*)?", re.I)


def _salary_hints(blob: str) -> str:
    # .findall() with multi-group regex returns tuples (old code crashed with TypeError on join!)
    return " ".join(m.group(0) for m in _SALARY.finditer(blob))[:200]


def _clean_domain(domain: str) -> str:
    return canonical_company_domain(domain) or (domain or "")


def _mk(company, slug, url, title, desc, salary_hints, date, source,
        domain: str = "", is_remote: bool | None = None, raw_html: str = "",
        pub_date_is_updated: bool = False, application_link: str = ""):
    text = f"{title}. {desc}"[:4000]
    d = _clean_domain(domain) if domain else ""
    if not d and raw_html:
        d = _clean_domain(extract_outbound_domain(raw_html) or "")
    if not d:
        for e in extract_emails(desc):
            ed = e.split("@")[-1]
            if not is_freemail(ed):
                d = _clean_domain(ed)
                break
    remote_val = bool(_REMOTE.search(text)) if is_remote is None else bool(is_remote)
    lead = fresh_lead(
        company=company,
        domain=d,
        source=source,
        source_url=url,
        application_link=application_link or url,
        role=title,
        raw_text=text + (f" | Compensation: {salary_hints}" if salary_hints else ""),
        pub_date=date,
        pub_date_is_updated=pub_date_is_updated,
        remote=remote_val,
        stipend_signal=bool(salary_hints or _SALARY.search(text)),
        intern=bool(_INTERN_OR_ENTRY.search(title)) or bool(_INTERN_OR_ENTRY.search(desc[:400])),
    )
    return lead


def fetch_greenhouse(slug: str, name: str, domain: str = "") -> list:
    data = fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
                      params={"content": "true"}, timeout=30)
    jobs = (data or {}).get("jobs", []) if isinstance(data, dict) else []
    out = []
    for j in jobs:
        title = j.get("title") or ""
        if excluded_board_title(title):
            continue
        content_html = j.get("content") or ""
        content = re.sub(r"<[^>]+>", " ", content_html)
        loc = (j.get("location") or {}).get("name") or ""
        blob = f"{title} {content} {loc}"
        if not _INTERN_OR_ENTRY.search(blob):
            continue
        created = j.get("created_at")
        date = parse_iso_date(created or j.get("updated_at"))
        # Stable job-ID URL so edits (title/location) never look like a brand-new lead.
        jid = str(j.get("id") or "")
        listing = j.get("absolute_url") or (f"https://boards.greenhouse.io/{slug}/jobs/{jid}" if jid else f"https://boards.greenhouse.io/{slug}")
        out.append(_mk(name, slug, listing,
                       title, f"{content} | Location: {loc}",
                       _salary_hints(blob), date, f"ats:greenhouse:{slug}",
                       domain=domain, raw_html=content_html,
                       pub_date_is_updated=not bool(created),
                       application_link=listing))
    return out


def fetch_lever(slug: str, name: str, domain: str = "") -> list:
    data = fetch_json(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}, timeout=30)
    if not isinstance(data, list):
        return []
    out = []
    for j in data:
        title = j.get("text") or ""
        if excluded_board_title(title):
            continue
        html_d = j.get("description") or ""
        desc = j.get("descriptionPlain") or re.sub(r"<[^>]+>", " ", html_d)
        cats = j.get("categories") or {}
        loc = cats.get("location") or ""
        commitment = cats.get("commitment") or ""
        workplace = j.get("workplaceType") or ""
        blob = f"{title} {desc} {loc} {commitment} {workplace}"
        if not _INTERN_OR_ENTRY.search(blob):
            continue
        date = parse_iso_date(j.get("createdAt"))
        is_remote = workplace.lower() == "remote" or bool(_REMOTE.search(blob))
        out.append(_mk(name, slug, j.get("hostedUrl") or f"https://jobs.lever.co/{slug}",
                       title, f"{desc} | Location: {loc} | Commitment: {commitment} | Workplace: {workplace}",
                       _salary_hints(blob), date, f"ats:lever:{slug}",
                       domain=domain, is_remote=is_remote, raw_html=html_d))
    return out


def fetch_ashby(slug: str, name: str, domain: str = "") -> list:
    data = fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                      params={"includeCompensation": "true"}, timeout=30)
    jobs = []
    if isinstance(data, dict):
        jobs = data.get("jobs") or data.get("results") or []
    elif isinstance(data, list):
        jobs = data
    out = []
    for j in jobs:
        title = j.get("title") or ""
        if excluded_board_title(title):
            continue
        html_d = j.get("descriptionHtml") or j.get("description") or ""
        desc = j.get("descriptionPlain") or re.sub(r"<[^>]+>", " ", html_d)
        loc = j.get("locationName") or (j.get("location") if isinstance(j.get("location"), str) else "") or ""
        workplace = str(j.get("workplaceType") or "")
        is_remote = bool(j.get("isRemote")) or "remote" in workplace.lower() or bool(_REMOTE.search(str(loc)))
        comp = j.get("compensation") or {}
        comp_summary = ""
        if isinstance(comp, dict):
            comp_summary = str(comp.get("compensationTierSummary") or comp.get("summary") or "")
        blob = f"{title} {desc} {loc} {workplace} {comp_summary}"
        if not _INTERN_OR_ENTRY.search(blob):
            continue
        date = parse_iso_date(j.get("publishedAt") or j.get("createdAt") or j.get("updatedAt"))
        # Stable job-ID URL: jobs.ashbyhq.com/<slug>/<jobId> (edits keep the same id).
        jid = str(j.get("id") or "")
        job_url = j.get("jobUrl") or (f"https://jobs.ashbyhq.com/{slug}/{jid}" if jid else f"https://jobs.ashbyhq.com/{slug}")
        apply_url = j.get("applyUrl") or job_url
        out.append(_mk(name, slug, job_url,
                       title, f"{desc} | Location: {loc} | Workplace: {workplace}",
                       comp_summary or _salary_hints(blob), date, f"ats:ashby:{slug}",
                       domain=domain, is_remote=is_remote, raw_html=html_d,
                       application_link=apply_url))
    return out


def _date_str(v) -> str:
    return str(v or "").replace(" UTC", "").strip()


def _salary_field(val) -> str:
    if isinstance(val, dict):
        mn, mx, cur = val.get("min"), val.get("max"), val.get("currency") or ""
        if mn or mx:
            try:
                if (mn and float(mn) <= 0) and (mx and float(mx) <= 0):
                    return ""
            except (TypeError, ValueError):
                pass
            return f"{cur} {mn or ''}-{mx or ''}".strip()
        return str(val.get("salary") or "")
    s = str(val or "").strip()
    if s in ("0", "0.0"):
        return ""
    return s


def fetch_recruitee(slug: str, name: str, domain: str = "") -> list:
    """Recruitee public offers endpoint — NOTE: NO trailing slash (/api/offers returns 200, /api/offers/ 404s)."""
    data = fetch_json(f"https://{slug}.recruitee.com/api/offers", timeout=30)
    offers = (data or {}).get("offers", []) if isinstance(data, dict) else []
    out = []
    for j in offers:
        if str(j.get("status") or "published").lower() != "published":
            continue
        title = j.get("title") or ""
        if excluded_board_title(title):
            continue
        emp_code = str(j.get("employment_type_code") or "").lower()
        desc_html = str(j.get("description") or "")
        if isinstance(j.get("requirements"), str) and j["requirements"]:
            desc_html += " " + str(j["requirements"])
        elif isinstance(j.get("requirements"), dict):
            desc_html += " " + " ".join(str(v) for v in j["requirements"].values() if isinstance(v, str))
        desc = re.sub(r"<[^>]+>", " ", desc_html)
        loc = str(j.get("location") or "") + " " + str(j.get("country") or "")
        is_intern = ("intern" in emp_code) or bool(_INTERN_OR_ENTRY.search(title)) or bool(_INTERN_OR_ENTRY.search(desc[:400]))
        if not is_intern:
            continue
        blob = f"{title} {desc[:600]} {loc} {emp_code}"
        is_remote = bool(j.get("remote")) or bool(_REMOTE.search(blob))
        salary = _salary_field(j.get("salary")) or _salary_hints(blob)
        date = parse_iso_date(_date_str(j.get("published_at") or j.get("created_at")))
        job_slug = str(j.get("slug") or "")
        listing = j.get("careers_url") or f"https://{slug}.recruitee.com/o/{job_slug}"
        comp_name = name or j.get("company_name") or slug
        out.append(_mk(comp_name, slug, listing, title, f"{desc} | Location: {loc} | Employment: {emp_code}",
                       salary, date, f"ats:recruitee:{slug}",
                       domain=domain, is_remote=is_remote, raw_html=desc_html,
                       application_link=j.get("careers_apply_url") or listing))
    return out


def fetch_smartrecruiters(slug: str, name: str, domain: str = "", max_details: int = 10) -> list:
    """SmartRecruiters postings API. Slug must be exact company identifier (e.g. BoschGroup, SmartRecruiters).

    List endpoint returns lightweight items; fetch detail only for intern/entry matches (capped at max_details).
    """
    data = fetch_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                      params={"limit": 100}, timeout=30)
    items = (data or {}).get("content", []) if isinstance(data, dict) else []
    out = []
    details_used = 0
    for j in items:
        title = j.get("name") or ""
        if excluded_board_title(title):
            continue
        loc = j.get("location") or {}
        if not isinstance(loc, dict):
            loc = {"country": str(loc)}
        loc_str = " ".join(str(loc.get(k) or "") for k in ("city", "region", "country")).strip()
        remote_flag = bool(loc.get("remote"))
        if not _INTERN_OR_ENTRY.search(title) and not remote_flag:
            continue
        if not _INTERN_OR_ENTRY.search(title):
            continue
        jid = str(j.get("id") or "")
        detail_text = ""
        detail_html = ""
        if jid and details_used < max(0, int(max_details)):
            details_used += 1
            det = fetch_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{jid}", timeout=20)
            if isinstance(det, dict):
                sections = ((det.get("jobAd") or {}).get("sections") or {})
                if isinstance(sections, dict):
                    parts = []
                    for sv in sections.values():
                        if isinstance(sv, dict) and sv.get("text"):
                            parts.append(str(sv["text"]))
                        elif isinstance(sv, str):
                            parts.append(sv)
                    detail_html = "\n".join(parts)
                    detail_text = re.sub(r"<[^>]+>", " ", detail_html)
        blob = f"{title} {detail_text[:800]} {loc_str}"
        if not _INTERN_OR_ENTRY.search(title) and not _INTERN_OR_ENTRY.search(detail_text[:400]):
            continue
        is_remote = remote_flag or bool(_REMOTE.search(blob))
        date = parse_iso_date(j.get("releasedDate") or (j.get("createdOn")))
        url = j.get("ref") or f"https://jobs.smartrecruiters.com/{slug}/{jid}"
        comp_name = name or (j.get("company") or {}).get("name") or slug
        out.append(_mk(comp_name, slug, url, title,
                       f"{detail_text} | Location: {loc_str} | Remote flag: {remote_flag}",
                       _salary_hints(blob), date, f"ats:smartrecruiters:{slug}",
                       domain=domain, is_remote=is_remote, raw_html=detail_html,
                       application_link=url))
    return out


def fetch_workable(slug: str, name: str, domain: str = "") -> list:
    """Workable public widget JSON: GET /api/v1/widget/accounts/{slug}?details=true (1 GET, full descriptions).

    Falls back to POST /api/v3/accounts/{slug}/jobs when widget is unavailable.
    """
    data = fetch_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}",
                      params={"details": "true"}, timeout=30)
    jobs = (data or {}).get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        # v3 fallback (some newer accounts only expose v3)
        try:
            from .. import http
            r = http.post(f"https://apply.workable.com/api/v3/accounts/{slug}/jobs",
                          json={"query": "", "location": [], "department": [], "worktype": [], "remote": []},
                          timeout=30)
            jobs = (r.json() or {}).get("results") or [] if r.status_code == 200 else []
        except Exception:  # noqa: BLE001
            jobs = []
        if not jobs:
            return []
        out = []
        for j in jobs[:100]:
            title = j.get("title") or ""
            if excluded_board_title(title) or not _INTERN_OR_ENTRY.search(title):
                continue
            loc = j.get("location") or {}
            loc_str = " ".join(str(loc.get(k) or "") for k in ("city", "country")) if isinstance(loc, dict) else str(loc)
            is_remote = bool(j.get("remote")) or bool(_REMOTE.search(f"{title} {loc_str}"))
            sc = str(j.get("shortcode") or "")
            url = f"https://apply.workable.com/{slug}/j/{sc}/" if sc else f"https://apply.workable.com/{slug}/"
            out.append(_mk(name or slug, slug, url, title, f"{title} | Location: {loc_str} | Remote: {is_remote}",
                           "", parse_iso_date(j.get("published_on")), f"ats:workable:{slug}",
                           domain=domain, is_remote=is_remote, application_link=url))
        return out

    out = []
    for j in jobs:
        title = j.get("title") or ""
        if excluded_board_title(title):
            continue
        exp = str(j.get("experience") or "").lower()
        if ("senior" in exp or "mid-senior" in exp or "director" in exp or "executive" in exp) and "intern" not in title.lower():
            continue
        desc_html = str(j.get("description") or "")
        desc = re.sub(r"<[^>]+>", " ", desc_html)
        loc_str = " ".join(str(x) for x in (j.get("city"), j.get("country")) if x)
        is_remote = bool(j.get("telecommuting")) or bool(_REMOTE.search(f"{title} {loc_str} {desc[:500]}"))
        if not (_INTERN_OR_ENTRY.search(title) or _INTERN_OR_ENTRY.search(desc[:400])):
            continue
        url = j.get("shortlink") or j.get("url") or f"https://apply.workable.com/j/{j.get('shortcode', '')}"
        blob = f"{title} {desc[:600]} {loc_str} {j.get('employment_type') or ''}"
        out.append(_mk(name or data.get("name") or slug, slug, url, title,
                       f"{desc} | Location: {loc_str} | Type: {j.get('employment_type') or ''} | Telecommuting: {bool(j.get('telecommuting'))}",
                       _salary_hints(blob), parse_iso_date(j.get("published_on") or j.get("created_at")),
                       f"ats:workable:{slug}", domain=domain, is_remote=is_remote, raw_html=desc_html,
                       application_link=j.get("application_url") or url))
    return out


_FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "recruitee": fetch_recruitee,
    "smartrecruiters": fetch_smartrecruiters,
    "workable": fetch_workable,
}


def fetch_watchlist(watchlist: list[dict]) -> list:
    out = []
    seen_pairs: set[tuple[str, str]] = set()
    seen_names: set[str] = set()
    for entry in watchlist or []:
        ats = str(entry.get("ats", "")).strip().lower()
        slug = str(entry.get("slug", "")).strip()
        name = str(entry.get("name") or slug).strip()
        domain = str(entry.get("domain") or "").strip()
        key = (ats, slug.lower())
        if key in seen_pairs or (name and name.lower() in seen_names):
            log.info("watchlist duplicate %s (%s:%s) skipped — one slug per company", name, ats, slug)
            continue
        fn = _FETCHERS.get(ats)
        if not fn or not slug:
            log.warning("watchlist entry %s: unknown ats %r or empty slug — skipped", name, ats)
            continue
        seen_pairs.add(key)
        if name:
            seen_names.add(name.lower())
        try:
            try:
                leads = fn(slug, name, domain)
            except TypeError:
                leads = fn(slug, name)  # compatibility with 2-arg monkeypatched fetchers
            for l in leads:
                if domain and not l.domain:
                    l.domain = _clean_domain(domain)
                    l.company_domain = l.domain
            log.info("watchlist %-10s (%s:%s) -> %d intern/entry leads", name, ats, slug, len(leads))
            out.extend(leads)
        except Exception as e:  # noqa: BLE001
            log.warning("watchlist %s failed: %s (continuing)", name, e)
    return out
