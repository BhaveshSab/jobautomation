"""Funding & launch RSS feeds -> cold startup leads (site fetch + Gemini happens in pipeline)."""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone

from .base import fetch_text, fresh_lead
from ..textutil import is_funding_news, extract_outbound_domain, canonical_company_domain

log = logging.getLogger("jobauto.sources.rss")
ATOM = "{http://www.w3.org/2005/Atom}"
MAX_ARTICLES_PER_FEED = 15


def _parse_date(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
        except ValueError:
            return ""


def _items(xml_text: str):
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        log.warning("feed XML parse error: %s", e)
        return []
    out = []
    for item in root.iter("item"):  # RSS 2.0
        out.append({
            "title": (item.findtext("title") or "").strip(),
            "link": (item.findtext("link") or "").strip(),
            "desc": (item.findtext("description") or "").strip(),
            "date": _parse_date(item.findtext("pubDate") or ""),
        })
    for entry in root.iter(f"{ATOM}entry"):  # Atom
        link_el = entry.find(f"{ATOM}link")
        link = (link_el.get("href") if link_el is not None else "") or (entry.findtext(f"{ATOM}id") or "")
        # Prefer published over updated when present (avoid bumped old posts)
        date_str = entry.findtext(f"{ATOM}published") or entry.findtext(f"{ATOM}updated") or ""
        out.append({
            "title": (entry.findtext(f"{ATOM}title") or "").strip(),
            "link": (link or "").strip(),
            "desc": (entry.findtext(f"{ATOM}summary") or entry.findtext(f"{ATOM}content") or "").strip(),
            "date": _parse_date(date_str),
        })
    return out


def _is_launch_feed(feed: dict) -> bool:
    kind = str(feed.get("kind") or feed.get("type") or "").lower()
    if kind == "launch":
        return True
    name = str(feed.get("name") or "").lower()
    url = str(feed.get("url") or "").lower()
    return "product hunt" in name or "producthunt.com" in url


def _company_from_headline(title: str, domain: str) -> str:
    m = re.split(
        r"\s+(?:raises?|raised|secures?|secured|bags?|snags?|lands?|closes?|launches?|backed\s+by)\b",
        title, maxsplit=1, flags=re.I)
    cand = m[0].strip(" :-—|")
    if 2 <= len(cand) <= 70 and not cand.lower().startswith(("how ", "why ", "the ", "this ")):
        return cand
    if domain:
        return domain.split(".")[0].capitalize()
    return title[:60]


def _cutoff_from_watermark(watermark: str, fallback_days: int, max_age_days: int) -> datetime:
    now = datetime.now(timezone.utc)
    max_cutoff = now - timedelta(days=max_age_days)
    base_cutoff = now - timedelta(days=min(fallback_days, max_age_days))
    if watermark:
        try:
            dt = datetime.fromisoformat(watermark.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            # Never poll older than MAX age, never use a future watermark blindly
            cutoff = dt if dt <= now + timedelta(hours=1) else base_cutoff
            return max(cutoff, max_cutoff)
        except ValueError:
            pass
    return max(base_cutoff, max_cutoff)


def fetch_rss(feeds: list[dict], lookback_days: int = 7, max_articles: int = MAX_ARTICLES_PER_FEED,
              *, watermarks: dict[str, str] | None = None, max_age_days: int = 90,
              source_ok: dict[str, bool] | None = None) -> list:
    """Fetch funding RSS (funding leads) and launch feeds (cold launch leads).

    Items are NEVER dropped for missing stipend/intern/remote keywords in the snippet —
    they route straight to site fetch + Gemini classification in the pipeline.
    """
    leads = []
    now = datetime.now(timezone.utc)
    for feed in feeds or []:
        name, url = feed.get("name", "rss"), feed.get("url")
        if not url:
            continue
        is_launch = _is_launch_feed(feed)
        source_key = f"launch:{name}" if is_launch else f"rss:{name}"
        wm = (watermarks or {}).get(name, "") or (watermarks or {}).get(source_key, "")
        cutoff = _cutoff_from_watermark(wm, lookback_days, max_age_days)
        ok = True
        try:
            xml_text = fetch_text(url, timeout=30)
            if not xml_text:
                ok = False
                if source_ok is not None:
                    source_ok[source_key] = False
                continue
            considered = 0
            for item in _items(xml_text):
                title, desc = item["title"], item["desc"]
                blob = f"{title} {re.sub(r'<[^>]+>', ' ', desc)[:600]}".strip()
                if not is_launch and not is_funding_news(blob):
                    continue
                if item["date"]:
                    try:
                        if datetime.fromisoformat(item["date"]) < cutoff:
                            continue
                    except ValueError:
                        pass
                considered += 1
                if considered > max_articles:
                    break
                domain = ""
                article = fetch_text(item["link"], timeout=15) if item["link"] else None
                if article:
                    domain = extract_outbound_domain(article, own_domain="") or ""
                if domain:
                    domain = canonical_company_domain(domain) or domain

                company = _company_from_headline(title, domain)
                f_days = None
                if item["date"] and not is_launch:
                    try:
                        f_days = max(0, (now - datetime.fromisoformat(item["date"])).days)
                    except ValueError:
                        f_days = None

                if is_launch:
                    leads.append(fresh_lead(
                        company=company,
                        domain=domain,
                        source=source_key,
                        source_url=item["link"],
                        role="Cold startup pitch (product launch)",
                        raw_text=blob[:3000],
                        funded=False,
                        funding_tier=0,
                        funding_stage="none",
                        funding_days_ago=None,
                        funding_pub_date="",
                        funding_summary=f"{name} product launch — not a funding round",
                        pub_date=item["date"],
                        work_mode="unclear",
                        lane="cold",
                    ))
                else:
                    leads.append(fresh_lead(
                        company=company,
                        domain=domain,
                        source=source_key,
                        source_url=item["link"],
                        role="Cold startup pitch (recently funded startup)",
                        raw_text=blob[:3000],
                        funded=True,
                        funding_stage="unknown",
                        funding_days_ago=f_days,
                        funding_pub_date=item["date"],
                        funding_summary=item["title"][:300],
                        pub_date=item["date"],
                        work_mode="unclear",
                        lane="cold",
                    ))
            if source_ok is not None:
                source_ok[source_key] = ok
        except Exception as e:  # noqa: BLE001
            log.warning("RSS feed %s failed: %s (continuing)", name, e)
            if source_ok is not None:
                source_ok[source_key] = False
    return leads
