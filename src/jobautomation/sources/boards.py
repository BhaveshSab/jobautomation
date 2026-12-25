"""Remote job boards: Remotive, Jobicy, RemoteOK, Arbeitnow, Himalayas. All free, keyless (except optional Himalayas key)."""
from __future__ import annotations

import logging
import os
import re

from .base import fetch_json, fresh_lead, parse_iso_date, within_days
from ..textutil import normalize_domain, is_blocked_domain

log = logging.getLogger("jobauto.sources.boards")


def _domain_from(url: str) -> str:
    d = normalize_domain(url)
    return "" if is_blocked_domain(d) else d


def fetch_remotive(params: dict, max_age_days: int = 21) -> list:
    data = fetch_json("https://remotive.com/api/remote-jobs", params=params)
    jobs = (data or {}).get("jobs", []) if isinstance(data, dict) else []
    out = []
    for j in jobs:
        pub = parse_iso_date(j.get("publication_date"))
        if not within_days(pub, max_age_days):
            continue
        desc = re.sub(r"<[^>]+>", " ", j.get("description") or "")
        loc = (j.get("candidate_required_location") or "")
        text = f"{j.get('title','')}. {desc}"[:4000]
        site = (j.get("company_url") or j.get("url") or "")
        d = _domain_from(site) or _domain_from(j.get("url") or "")
        out.append(fresh_lead(
            company=j.get("company_name") or "",
            domain=d,
            source="remotive",
            source_url=j.get("url") or "",
            role=j.get("title") or "",
            raw_text=f"{text} | Location: {loc}",
            pub_date=pub,
            remote=True,  # remotive is a remote-only board
            intern=True if re.search(r"intern", (j.get("title") or ""), re.I) else False,
        ))
    return out


def fetch_jobicy(params: dict, max_age_days: int = 14) -> list:
    data = fetch_json("https://jobicy.com/api/v2/remote-jobs", params=params)
    jobs = (data or {}).get("jobs", []) if isinstance(data, dict) else []
    out = []
    for j in jobs:
        pub = parse_iso_date(j.get("pubDate") or j.get("jobPubDate"))
        if not within_days(pub, max_age_days):
            continue
        desc = re.sub(r"<[^>]+>", " ", j.get("jobDescription") or j.get("jobExcerpt") or "")
        salary = str(j.get("annualSalaryMin") or j.get("salary") or "")
        text = f"{j.get('jobTitle','')}. {desc}"[:4000]
        out.append(fresh_lead(
            company=j.get("companyName") or "",
            domain=_domain_from(j.get("companyUrl") or "") or _domain_from(j.get("url") or ""),
            source="jobicy",
            source_url=j.get("url") or "",
            role=j.get("jobTitle") or "",
            raw_text=f"{text} | Geo: {j.get('jobGeo','')} | Salary: {salary}",
            pub_date=pub,
            remote=True,
            stipend_signal=bool(salary.strip("0$ ").strip()),
        ))
    return out


def fetch_remoteok(tag_filter: list[str], max_age_days: int = 21) -> list:
    data = fetch_json("https://remoteok.com/api", timeout=30)
    if not isinstance(data, list):
        return []
    tags = {t.lower() for t in tag_filter}
    out = []
    for j in data:
        if not isinstance(j, dict) or j.get("legal"):  # skip the legal notice element
            continue
        job_tags = {str(t).lower() for t in (j.get("tags") or [])}
        title = (j.get("position") or j.get("role") or "")
        haystack = title + " " + " ".join(job_tags)
        if not any(t in haystack.lower() for t in tags):
            continue
        pub = parse_iso_date(j.get("date"))
        if not within_days(pub, max_age_days):
            continue
        salary_min = j.get("salary_min") or 0
        desc = re.sub(r"<[^>]+>", " ", j.get("description") or "")
        out.append(fresh_lead(
            company=j.get("company") or "",
            domain=_domain_from(j.get("url") or ""),
            source="remoteok",
            source_url=j.get("url") or j.get("apply_url") or "",
            role=title,
            raw_text=f"{title}. {desc} | Tags: {' '.join(job_tags)}"[:4000],
            pub_date=pub,
            remote=True,
            stipend_signal=bool(salary_min) or ("stipend" in haystack.lower()),
        ))
    return out


def fetch_arbeitnow(pages: int = 2, max_age_days: int = 21) -> list:
    out = []
    for page in range(1, pages + 1):
        data = fetch_json("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
        jobs = (data or {}).get("data", []) if isinstance(data, dict) else []
        for j in jobs:
            if not j.get("remote"):
                continue
            title = j.get("title") or ""
            desc = re.sub(r"<[^>]+>", " ", j.get("description") or "")
            hay = f"{title} {' '.join(j.get('tags') or [])} {desc[:400]}".lower()
            if not any(k in hay for k in ("intern", "working student", "junior", "entry", "stipend")):
                continue
            pub = parse_iso_date(j.get("created_at"))
            if not within_days(pub, max_age_days):
                continue
            out.append(fresh_lead(
                company=j.get("company_name") or "",
                domain=_domain_from(j.get("url") or ""),
                source="arbeitnow",
                source_url=j.get("url") or "",
                role=title,
                raw_text=f"{title}. {desc}"[:4000],
                pub_date=pub,
                remote=True,
            ))
    return out


def fetch_himalayas(params: dict, max_age_days: int = 30) -> list:
    key = os.environ.get("HIMALAYAS_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else None
    data = fetch_json("https://himalayas.app/jobs/api/search", params=params, headers=headers, timeout=30)
    jobs = []
    if isinstance(data, dict):
        jobs = data.get("jobs") or data.get("data") or data.get("results") or []
    elif isinstance(data, list):
        jobs = data
    if not jobs and not key:
        log.info("Himalayas: no HIMALAYAS_API_KEY set and keyless call returned nothing — skipping (add free key to .env to enable)")
    out = []
    for j in jobs:
        if not isinstance(j, dict):
            continue
        title = j.get("title") or j.get("jobTitle") or ""
        company = j.get("companyName") or j.get("company") or ""
        url = j.get("url") or j.get("applyUrl") or j.get("jobUrl") or ""
        desc = str(j.get("description") or j.get("excerpt") or "")
        desc = re.sub(r"<[^>]+>", " ", desc)
        pub = parse_iso_date(j.get("pubDate") or j.get("postedAt") or j.get("createdAt"))
        if not within_days(pub, max_age_days):
            continue
        salary = str(j.get("salary") or j.get("salaryRange") or "")
        text = f"{title}. {desc}"[:4000]
        out.append(fresh_lead(
            company=str(company),
            domain=_domain_from(j.get("companyUrl") or j.get("companyWebsite") or url),
            source="himalayas",
            source_url=url,
            role=str(title),
            raw_text=f"{text} | Salary: {salary}",
            pub_date=pub,
            remote=True,
            stipend_signal=bool(re.search(r"\d", salary)),
        ))
    return out


def fetch_boards(cfg: dict, max_age_days: int | None = None) -> list:
    out = []
    age = max_age_days or 21

    def run(name, fn):
        try:
            leads = fn()
            log.info("board %-10s -> %d leads", name, len(leads))
            out.extend(leads)
        except Exception as e:  # noqa: BLE001
            log.warning("board %s failed: %s (continuing)", name, e)

    if cfg.get("remotive", {}).get("enabled", True):
        run("remotive", lambda: fetch_remotive(cfg.get("remotive", {}).get("params", {"search": "intern", "limit": 50}), age))
    if cfg.get("jobicy", {}).get("enabled", True):
        run("jobicy", lambda: fetch_jobicy(cfg.get("jobicy", {}).get("params", {"count": 50, "tag": "internship"}), min(age, 14)))
    if cfg.get("remoteok", {}).get("enabled", True):
        run("remoteok", lambda: fetch_remoteok(cfg.get("remoteok", {}).get("tag_filter", ["intern", "stipend"]), age))
    if cfg.get("arbeitnow", {}).get("enabled", True):
        run("arbeitnow", lambda: fetch_arbeitnow(cfg.get("arbeitnow", {}).get("pages", 2), age))
    if cfg.get("himalayas", {}).get("enabled", True):
        run("himalayas", lambda: fetch_himalayas(cfg.get("himalayas", {}).get("params", {"employment_type": "Intern", "worldwide": "true", "limit": 50}), age))
    return out
