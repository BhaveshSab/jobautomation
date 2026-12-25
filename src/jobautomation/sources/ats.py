"""Watchlist ATS boards: Greenhouse, Lever, Ashby public JSON APIs. No auth needed."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from .base import fetch_json, fresh_lead, parse_iso_date
from ..textutil import normalize_domain, is_blocked_domain

log = logging.getLogger("jobauto.sources.ats")
_INTERN_OR_ENTRY = re.compile(r"\b(intern(ship)?|working\s+student|entry[- ]?level|junior|new\s+grad)\b", re.I)
_REMOTE = re.compile(r"\b(remote|anywhere|distributed|worldwide|work\s+from\s+home)\b", re.I)
_SALARY = re.compile(r"(\$|₹|rs\.?|inr|€|£)\s?\d[\d,]*(\s?[-–]\s?(\$|₹|€|£)?\s?\d[\d,]*)?", re.I)


def _board_domain(slug: str) -> str:
    # slug != domain, but company domain is unknown here; domain enrichment happens later from job URL host or manual config
    return ""


def _mk(company, slug, url, title, desc, salary_hints, date, source):
    text = f"{title}. {desc}"[:4000]
    return fresh_lead(
        company=company,
        domain="",  # ATS pages don't expose the company domain reliably; enrichment uses job URL host fallback
        source=source,
        source_url=url,
        role=title,
        raw_text=text + (f" | Compensation: {salary_hints}" if salary_hints else ""),
        pub_date=date,
        remote=bool(_REMOTE.search(text)),
        stipend_signal=bool(_SALARY.search(text)),
        intern=bool(_INTERN_OR_ENTRY.search(title)) or bool(_INTERN_OR_ENTRY.search(desc[:400])),
    )


def fetch_greenhouse(slug: str, name: str) -> list:
    data = fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
                      params={"content": "true"}, timeout=30)
    jobs = (data or {}).get("jobs", []) if isinstance(data, dict) else []
    out = []
    for j in jobs:
        title = j.get("title") or ""
        content = re.sub(r"<[^>]+>", " ", j.get("content") or "")
        loc = (j.get("location") or {}).get("name") or ""
        blob = f"{title} {content} {loc}"
        if not _INTERN_OR_ENTRY.search(blob):
            continue
        out.append(_mk(name, slug, j.get("absolute_url") or f"https://boards.greenhouse.io/{slug}",
                       title, f"{content} | Location: {loc}",
                       " ".join(_SALARY.findall(blob)[:2]) if _SALARY.search(blob) else "",
                       parse_iso_date(j.get("updated_at")), f"ats:greenhouse:{slug}"))
    return out


def fetch_lever(slug: str, name: str) -> list:
    data = fetch_json(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}, timeout=30)
    if not isinstance(data, list):
        return []
    out = []
    for j in data:
        title = j.get("text") or ""
        desc = j.get("descriptionPlain") or re.sub(r"<[^>]+>", " ", j.get("description") or "")
        cats = j.get("categories") or {}
        loc = cats.get("location") or ""
        commitment = cats.get("commitment") or ""
        workplace = j.get("workplaceType") or ""
        blob = f"{title} {desc} {loc} {commitment} {workplace}"
        if not _INTERN_OR_ENTRY.search(blob):
            continue
        created = j.get("createdAt")
        date = parse_iso_date(created)
        out.append(_mk(name, slug, j.get("hostedUrl") or f"https://jobs.lever.co/{slug}",
                       title, f"{desc} | Location: {loc} | Commitment: {commitment} | Workplace: {workplace}",
                       "", date, f"ats:lever:{slug}"))
    return out


def fetch_ashby(slug: str, name: str) -> list:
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
        desc = j.get("descriptionPlain") or re.sub(r"<[^>]+>", " ", j.get("descriptionHtml") or j.get("description") or "")
        loc = j.get("locationName") or j.get("location") or ""
        workplace = str(j.get("workplaceType") or "")
        is_remote = bool(j.get("isRemote")) or "remote" in workplace.lower() or _REMOTE.search(str(loc))
        comp = j.get("compensation") or {}
        comp_summary = ""
        if isinstance(comp, dict):
            comp_summary = str(comp.get("compensationTierSummary") or comp.get("summary") or "")
        blob = f"{title} {desc} {loc} {workplace} {comp_summary}"
        if not _INTERN_OR_ENTRY.search(blob):
            continue
        lead = _mk(name, slug, j.get("jobUrl") or j.get("applyUrl") or f"https://jobs.ashbyhq.com/{slug}",
                   title, f"{desc} | Location: {loc} | Workplace: {workplace}",
                   comp_summary, parse_iso_date(j.get("publishedAt") or j.get("updatedAt")),
                   f"ats:ashby:{slug}")
        if is_remote:
            lead.remote = True
        if comp_summary:
            lead.stipend_signal = True
        out.append(lead)
    return out


_FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


def fetch_watchlist(watchlist: list[dict]) -> list:
    out = []
    for entry in watchlist:
        ats = str(entry.get("ats", "")).lower()
        slug = str(entry.get("slug", "")).strip()
        name = entry.get("name") or slug
        fn = _FETCHERS.get(ats)
        if not fn or not slug:
            log.warning("watchlist entry %s: unknown ats %r or empty slug — skipped", name, ats)
            continue
        try:
            leads = fn(slug, name)
            log.info("watchlist %-10s (%s) -> %d intern/entry leads", name, ats, len(leads))
            out.extend(leads)
        except Exception as e:  # noqa: BLE001
            log.warning("watchlist %s failed: %s (continuing)", name, e)
    return out
