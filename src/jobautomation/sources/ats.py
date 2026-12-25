"""Watchlist ATS boards: Greenhouse, Lever, Ashby public JSON APIs. No auth needed."""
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
        out.append(_mk(name, slug, j.get("absolute_url") or f"https://boards.greenhouse.io/{slug}",
                       title, f"{content} | Location: {loc}",
                       _salary_hints(blob), date, f"ats:greenhouse:{slug}",
                       domain=domain, raw_html=content_html,
                       pub_date_is_updated=not bool(created),
                       application_link=j.get("absolute_url") or ""))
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
        out.append(_mk(name, slug, j.get("jobUrl") or j.get("applyUrl") or f"https://jobs.ashbyhq.com/{slug}",
                       title, f"{desc} | Location: {loc} | Workplace: {workplace}",
                       comp_summary or _salary_hints(blob), date, f"ats:ashby:{slug}",
                       domain=domain, is_remote=is_remote, raw_html=html_d,
                       application_link=j.get("applyUrl") or j.get("jobUrl") or ""))
    return out


_FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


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
