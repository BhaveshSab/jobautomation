"""Hacker News via Algolia API: monthly 'Who is hiring?' comments + fresh Show HN launches. No key needed."""
from __future__ import annotations

import logging
import re
import time
import html as htmlmod
from datetime import datetime, timedelta, timezone

from .base import fetch_json, fresh_lead, parse_iso_date, within_days
from ..textutil import extract_emails, normalize_domain, is_blocked_domain, is_freemail

log = logging.getLogger("jobauto.sources.hn")
API = "https://hn.algolia.com/api/v1"


def _strip(t: str) -> str:
    t = htmlmod.unescape(t or "")
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _domain_from_text_or_url(text: str, url: str) -> str:
    d = normalize_domain(url or "")
    if d and not is_blocked_domain(d):
        return d
    m = re.search(r"https?://([A-Za-z0-9.\-]+)", text or "")
    if m:
        d = normalize_domain(m.group(1))
        if d and not is_blocked_domain(d):
            return d
    return ""


def latest_hiring_thread_id(lookback_days: int = 45) -> int | None:
    data = fetch_json(f"{API}/search_by_date",
                      params={"query": "Ask HN: Who is hiring?", "tags": "story", "hitsPerPage": 8})
    if not data:
        return None
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    for hit in data.get("hits", []):
        title = (hit.get("title") or "").lower()
        if "who is hiring" not in title:
            continue
        created = hit.get("created_at_i") or 0
        if created and datetime.fromtimestamp(created, tz=timezone.utc) >= cutoff:
            return int(hit.get("objectID"))
    return None


def fetch_who_is_hiring(lookback_days: int = 45, remote_only: bool = True) -> list:
    tid = latest_hiring_thread_id(lookback_days)
    if not tid:
        log.warning("No recent HN Who-is-hiring thread found")
        return []
    tree = fetch_json(f"{API}/items/{tid}", timeout=60)
    if not isinstance(tree, dict):
        return []
    leads = []
    for child in tree.get("children") or []:
        text = _strip(child.get("text") or "")
        if len(text) < 40:
            continue
        emails = extract_emails(text)
        first_line = text.split(".")[0][:180]
        company = ""
        if "|" in first_line:
            company = first_line.split("|")[0].strip()[:80]
        domain = _domain_from_text_or_url(text, child.get("url") or "")
        if not domain and emails:
            ed = emails[0].split("@")[-1]
            domain = "" if is_freemail(ed) else ed
        lead = fresh_lead(
            company=company or domain or "HN startup",
            domain=domain,
            source="hn-whohiring",
            source_url=f"https://news.ycombinator.com/item?id={child.get('id')}",
            role="HN Who-is-hiring post",
            raw_text=text[:4000],
            contact_email=emails[0] if emails else "",
            pub_date=parse_iso_date(child.get("created_at")),
        )
        leads.append(lead)
    if remote_only:
        leads = [l for l in leads if l.remote or l.contact_email]
    return leads


def fetch_show_hn(min_points: int = 25, lookback_days: int = 3) -> list:
    since = int((datetime.now(timezone.utc) - timedelta(days=lookback_days)).timestamp())
    data = fetch_json(f"{API}/search_by_date", params={
        "tags": "show_hn", "hitsPerPage": 40,
        "numericFilters": f"created_at_i>{since},points>={min_points}",
    })
    if not data:
        return []
    leads = []
    for hit in data.get("hits", []):
        url = hit.get("url") or ""
        domain = normalize_domain(url)
        if not domain or is_blocked_domain(domain):
            continue
        text = f"{hit.get('title','')}. {hit.get('story_text') or ''}"
        leads.append(fresh_lead(
            company=domain.split(".")[0].capitalize(),
            domain=domain,
            source="show-hn",
            source_url=f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
            role="Founding engineer pitch (Show HN launch)",
            raw_text=_strip(text)[:2500],
            funded=True,
            funding_summary=f"Show HN launch, {hit.get('points', 0)} points",
            pub_date=parse_iso_date(hit.get("created_at")),
        ))
    return leads
