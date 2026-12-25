"""Funding & launch RSS feeds -> article fetch -> outbound domain extraction."""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone

from .base import fetch_text, fresh_lead
from ..textutil import is_funding_news, extract_outbound_domain, normalize_domain

log = logging.getLogger("jobauto.sources.rss")
ATOM = "{http://www.w3.org/2005/Atom}"
MAX_ARTICLES_PER_FEED = 15


def _parse_date(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    try:
        return parsedate_to_datetime(s).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).isoformat(timespec="seconds")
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
        out.append({
            "title": (entry.findtext(f"{ATOM}title") or "").strip(),
            "link": link.strip(),
            "desc": (entry.findtext(f"{ATOM}summary") or entry.findtext(f"{ATOM}content") or "").strip(),
            "date": _parse_date(entry.findtext(f"{ATOM}updated") or entry.findtext(f"{ATOM}published") or ""),
        })
    return out


def fetch_rss(feeds: list[dict], lookback_days: int = 3, max_articles: int = MAX_ARTICLES_PER_FEED) -> list:
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    leads = []
    for feed in feeds:
        name, url = feed.get("name", "rss"), feed.get("url")
        xml_text = fetch_text(url, timeout=30) if url else None
        if not xml_text:
            continue
        considered = 0
        for item in _items(xml_text):
            blob = f"{item['title']} {item['desc'][:600]}"
            if not is_funding_news(blob):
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
            company = domain.split(".")[0].capitalize() if domain else item["title"][:60]
            leads.append(fresh_lead(
                company=company,
                domain=domain,
                source=f"rss:{name}",
                source_url=item["link"],
                role="Founding engineer pitch (funded)",
                raw_text=blob[:3000],
                funded=True,
                funding_summary=item["title"][:300],
                pub_date=item["date"],
                remote=False,  # funding news rarely states remote; scoring treats non-remote funding leads via threshold
            ))
    return leads
