"""yc-oss static API — pulls entire batches (ALL YC startups, not just funded news)."""
from __future__ import annotations

import logging

from .base import fetch_json, fresh_lead
from ..textutil import normalize_domain

log = logging.getLogger("jobauto.sources.yc")
BASE = "https://yc-oss.github.io/api/batches/{batch}.json"


def fetch_yc(batches: list[str]) -> list:
    leads = []
    for batch in batches:
        data = fetch_json(BASE.format(batch=batch), timeout=45)
        if not isinstance(data, list):
            log.warning("YC batch %s unavailable or unexpected shape; skipped", batch)
            continue
        for co in data:
            website = (co.get("website") or "").strip()
            domain = normalize_domain(website)
            if not domain:
                continue
            tags = " ".join(co.get("tags") or []) + " " + (co.get("industry") or "")
            text = " ".join(filter(None, [
                co.get("one_liner", ""), co.get("long_description", "")[:1200], tags]))
            loc = co.get("location", "") or ""
            remote_hint = any(k in text.lower() for k in ("remote", "distributed", "anywhere")) or \
                          any(k in loc.lower() for k in ("remote", "anywhere"))
            leads.append(fresh_lead(
                company=(co.get("name") or "").strip(),
                domain=domain,
                source="yc",
                source_url=f"https://www.ycombinator.com/companies/{co.get('slug', '')}".rstrip("/"),
                role="Founding engineer (internship pitch)",
                raw_text=f"{text} | Batch: {co.get('batch','')} | HQ: {loc} | Team size: {co.get('team_size','?')}",
                funded=True,  # YC-backed implies raised (at least the YC deal)
                funding_summary=f"YC {co.get('batch', '')} batch company",
                remote=remote_hint,
                pub_date="",
            ))
    return leads
