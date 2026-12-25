"""Hacker News via Algolia API: 'Who is hiring?' top-level comments + Show HN launch leads. Keyless."""
from __future__ import annotations

import html as htmlmod
import logging
import re
from datetime import datetime, timedelta, timezone

from .base import fetch_json, fresh_lead, parse_iso_date
from ..textutil import canonical_company_domain, extract_emails, is_blocked_domain, is_freemail, normalize_domain

log = logging.getLogger("jobauto.sources.hn")
API = "https://hn.algolia.com/api/v1"


def _strip(t: str) -> str:
    t = htmlmod.unescape(t or "")
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _domain_from_text_or_url(text: str, url: str = "") -> str:
    d = normalize_domain(url or "")
    if d and not is_blocked_domain(d):
        return canonical_company_domain(d) or d
    for m in re.finditer(r"https?://([A-Za-z0-9.\-]+)", text or ""):
        cand = normalize_domain(m.group(1))
        if cand and not is_blocked_domain(cand):
            return canonical_company_domain(cand) or cand
    return ""


def _parse_pipe_header(text: str) -> tuple[str, str]:
    first_seg = re.split(r"[\n.]", text, maxsplit=1)[0]
    if "|" in first_seg:
        parts = [p.strip() for p in first_seg.split("|") if p.strip()]
        company = parts[0][:80] if parts else ""
        role = parts[1][:120] if len(parts) >= 2 else ""
        return company, role
    return "", ""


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


def fetch_who_is_hiring(lookback_days: int = 45, remote_only: bool = True, max_age_days: int | None = None) -> list:
    tid = latest_hiring_thread_id(max(lookback_days, 45))
    if not tid:
        log.warning("No recent HN Who-is-hiring thread found")
        return []
    tree = fetch_json(f"{API}/items/{tid}", timeout=60)
    if not isinstance(tree, dict):
        return []
    max_age = max_age_days if max_age_days is not None else lookback_days
    leads = []
    seen_domains = set()
    for child in tree.get("children") or []:
        # STRICT: only top-level comments belonging directly to the story, never nested replies
        pid = child.get("parent_id")
        if pid is not None and int(pid) != int(tid):
            continue
        if child.get("children") and not child.get("text"):
            continue
        if child.get("type") and child.get("type") != "comment":
            continue
        text = _strip(child.get("text") or "")
        if len(text) < 40:
            continue
        pub = parse_iso_date(child.get("created_at"))
        # Per-comment age gate (a thread can be 40d old with fresh comments from yesterday, and vice versa)
        if pub and (datetime.now(timezone.utc) - datetime.fromisoformat(pub)).days > max_age:
            continue
        emails = extract_emails(text)
        company, role = _parse_pipe_header(text)
        domain = _domain_from_text_or_url(text, child.get("url") or "")
        if not domain and emails:
            ed = emails[0].split("@")[-1]
            domain = "" if is_freemail(ed) else canonical_company_domain(ed)
        if domain and domain in seen_domains:
            continue
        if domain:
            seen_domains.add(domain)
        lead = fresh_lead(
            company=company or domain or "HN startup",
            domain=domain,
            source="hn-whohiring",
            source_url=f"https://news.ycombinator.com/item?id={child.get('id')}",
            role=role or "Engineer (HN Who is hiring)",
            raw_text=text[:4000],
            contact_email=emails[0] if emails else "",
            candidate_emails=emails[:5],
            pub_date=pub,
            lane="cold",
        )
        leads.append(lead)
    if remote_only:
        leads = [l for l in leads if l.remote]
    return leads


def fetch_show_hn(min_points: int = 25, lookback_days: int = 3, watermark: str = "") -> list:
    since = int((datetime.now(timezone.utc) - timedelta(days=lookback_days)).timestamp())
    wm_dt = None
    if watermark:
        try:
            wm_dt = datetime.fromisoformat(watermark.replace("Z", "+00:00"))
            if wm_dt.tzinfo is None:
                wm_dt = wm_dt.replace(tzinfo=timezone.utc)
            since = max(since, int(wm_dt.timestamp()))
        except ValueError:
            pass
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
        text = f"{hit.get('title', '')}. {hit.get('story_text') or ''}"
        # Show HN is a PRODUCT LAUNCH, not funding. Route to cold outreach exempt from
        # snippet pay/remote gates until the site text is fetched; funding_tier = 0.
        leads.append(fresh_lead(
            company=domain.split(".")[0].capitalize(),
            domain=canonical_company_domain(domain) or domain,
            source="show-hn",
            source_url=f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
            role="Cold startup pitch (Show HN product launch)",
            raw_text=_strip(text)[:2500],
            funded=False,
            funding_tier=0,
            funding_stage="none",
            funding_days_ago=None,
            funding_summary=f"Show HN launch ({hit.get('points', 0)} points) — product launch, not funding",
            pub_date=parse_iso_date(hit.get("created_at")),
            work_mode="unclear",
            lane="cold",
        ))
    return leads
