"""yc-oss static API — company directory of YC startups (NOT a dated funding or job feed)."""
from __future__ import annotations

import logging

from .base import fetch_json, fresh_lead
from ..textutil import canonical_company_domain, normalize_domain

log = logging.getLogger("jobauto.sources.yc")
BASE = "https://yc-oss.github.io/api/batches/{batch}.json"
BASE_HIRING = "https://yc-oss.github.io/api/companies/hiring.json"  # ~1.4k YC startups actively hiring

_INACTIVE_STATUSES = {"inactive", "acquired", "public", "closed", "dead"}


def fetch_yc_hiring(limit: int = 250) -> list:
    """yc-oss companies/hiring.json — YC startups flagged as actively hiring right now.

    Same treatment as fetch_yc (directory listing, never a funded signal). Capped by `limit`.
    """
    data = fetch_json(BASE_HIRING, timeout=45)
    if not isinstance(data, list):
        log.warning("yc-oss companies/hiring.json unavailable or unexpected shape; skipped")
        return []
    leads = []
    seen_domains: set[str] = set()
    for co in data[:limit]:
        if not isinstance(co, dict):
            continue
        status = str(co.get("status") or "").strip().lower()
        if status in _INACTIVE_STATUSES:
            continue
        website = str(co.get("website") or "").strip()
        domain = normalize_domain(website)
        if not domain or "." not in domain:
            continue
        cdom = canonical_company_domain(domain) or domain
        if cdom in seen_domains:
            continue
        seen_domains.add(cdom)
        locs = co.get("all_locations")
        loc = ", ".join(str(x) for x in locs if x) if isinstance(locs, list) else str(co.get("location") or "")
        tags = " ".join(str(t) for t in (co.get("tags") or [])) + " " + str(co.get("industry") or "")
        text = " ".join(filter(None, [
            str(co.get("one_liner") or ""), str(co.get("long_description") or "")[:1200], tags]))
        remote_hint = ("remote" in text.lower() or "remote" in loc.lower()
                       or "anywhere" in loc.lower()
                       or str(co.get("work_mode") or "").lower() == "remote")
        batch_label = co.get("batch") or "hiring-now"
        leads.append(fresh_lead(
            company=str(co.get("name") or "").strip(),
            domain=domain,
            source="yc",
            source_url=f"https://www.ycombinator.com/companies/{co.get('slug', '')}".rstrip("/"),
            role="YC company hiring now (cold internship pitch)",
            raw_text=f"{text} | Batch: {batch_label} | HQ: {loc} | Team size: {co.get('team_size', '?')} | isHiring: True (hiring.json)",
            funded=True,  # YC-backed context only — funding_tier stays 0
            funding_summary=f"YC {batch_label} hiring-now listing (not a dated funding announcement)",
            funding_stage="unknown",
            funding_days_ago=None,
            funding_pub_date="",
            funding_tier=0,
            remote=remote_hint,
            pub_date="",
            lane="cold",
        ))
    return leads


def fetch_yc(batches: list[str], active_only: bool = True) -> list:
    leads = []
    seen_domains: set[str] = set()
    for batch in batches:
        data = fetch_json(BASE.format(batch=batch), timeout=45)
        if not isinstance(data, list):
            log.warning("YC batch %s unavailable or unexpected shape; skipped", batch)
            continue
        for co in data:
            if not isinstance(co, dict):
                continue
            status = str(co.get("status") or "").strip().lower()
            if status in _INACTIVE_STATUSES:
                continue
            # Only startups that actually signal hiring interest (explicit False = not hiring)
            is_hiring = co.get("isHiring") if "isHiring" in co else co.get("is_hiring")
            if active_only and is_hiring is False:
                continue

            website = str(co.get("website") or "").strip()
            domain = normalize_domain(website)
            if not domain or "." not in domain:
                continue
            cdom = canonical_company_domain(domain) or domain
            if cdom in seen_domains:
                continue
            seen_domains.add(cdom)

            # Mixed casing / schema drift: all_locations (list) vs legacy location (string)
            locs = co.get("all_locations")
            if isinstance(locs, list):
                loc = ", ".join(str(x) for x in locs if x)
            elif isinstance(locs, str):
                loc = locs
            else:
                loc = str(co.get("location") or "")

            tags = " ".join(str(t) for t in (co.get("tags") or [])) + " " + str(co.get("industry") or "")
            text = " ".join(filter(None, [
                str(co.get("one_liner") or ""), str(co.get("long_description") or "")[:1200], tags,
            ]))
            work_mode_hint = str(co.get("work_mode") or co.get("workMode") or "")
            remote_hint = (
                any(k in text.lower() for k in ("remote-first", "fully remote", "distributed", "work from anywhere", "async-first"))
                or "remote" in loc.lower() or "anywhere" in loc.lower()
                or work_mode_hint.lower() == "remote"
            )
            batch_label = co.get("batch") or batch
            # CRITICAL: YC directory membership is NOT a fresh funding round. Never set pub_date
            # or funding_days_ago from batch name or launched_at (company launch date, not funding).
            leads.append(fresh_lead(
                company=str(co.get("name") or "").strip(),
                domain=domain,
                source="yc",
                source_url=f"https://www.ycombinator.com/companies/{co.get('slug', '')}".rstrip("/"),
                role="Founding engineer (cold internship pitch)",
                raw_text=f"{text} | Batch: {batch_label} | HQ: {loc} | Team size: {co.get('team_size', '?')} | isHiring: {is_hiring}",
                funded=True,  # YC-backed context only — funding_tier stays 0 (no recency points)
                funding_summary=f"YC {batch_label} company directory listing (not a dated funding announcement)",
                funding_stage="unknown",
                funding_days_ago=None,
                funding_pub_date="",
                funding_tier=0,
                remote=remote_hint,
                pub_date="",
                lane="cold",
            ))
    return leads
