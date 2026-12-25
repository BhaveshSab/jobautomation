"""Funding & launch RSS feeds -> cold startup leads (site fetch + Gemini happens in pipeline).

Late-2026 live-verified quirks handled here:
- Product Hunt feeds are ATOM (50 items, <content type="html"> holds tagline + outbound redirect link).
- Invalid Product Hunt category slugs silently fall back to the general feed -> verified by comparing
  item ID overlap against https://www.producthunt.com/feed (skips category when overlap >= 85%).
- producthunt.com product/redirect pages return 403 to non-browser clients -> NEVER scraped for domain.
- Some feeds emit bare '&' in URLs/descriptions -> sanitized + regex item fallback on XML parse failure.
"""
from __future__ import annotations

import html as _html
import logging
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from .base import fetch_text, fresh_lead
from ..textutil import is_funding_news, extract_outbound_domain, canonical_company_domain, is_blocked_domain, normalize_domain

log = logging.getLogger("jobauto.sources.rss")
ATOM = "{http://www.w3.org/2005/Atom}"
MAX_ARTICLES_PER_FEED = 15
PH_BASE_FEED = "https://www.producthunt.com/feed"
PH_FALLBACK_OVERLAP_THRESHOLD = 0.85
_BARE_AMP = re.compile(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)")
_AI_STARTUP_RE = re.compile(r"\b(AI|artificial\s+intelligence|GenAI|LLM)\b", re.I)
_STARTUP_ACT_RE = re.compile(r"\b(startup|founded|co-founder|launches?|unveils?|seed|venture|funding)\b", re.I)
_NOT_FUNDING_NOISE_RE = re.compile(r"\b(layoffs?|hiring\s+freeze|cuts\s+\d+%\s+jobs?|salary\s+negotiation)\b", re.I)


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


def _parse_root(xml_text: str):
    """Parse XML tolerating bare ampersands. Returns root Element or None."""
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError:
        pass
    try:
        return ET.fromstring(_BARE_AMP.sub("&amp;", xml_text or ""))
    except ET.ParseError as e:
        log.warning("feed XML parse error: %s (trying regex item fallback)", e)
        return None


def _cdata_text(block: str, tag: str) -> str:
    m = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", block, re.I | re.S)
    if not m:
        return ""
    raw = m.group(1).strip()
    if raw.startswith("<![CDATA[") and raw.endswith("]]>"):
        raw = raw[9:-3]
    return _html.unescape(raw).strip()


def _items_regex(xml_text: str) -> list[dict]:
    """Fallback parser for malformed RSS/Atom XML."""
    out = []
    for m in re.finditer(r"<item\b[^>]*>(.*?)</item>", xml_text, re.I | re.S):
        blk = m.group(1)
        link = _cdata_text(blk, "link")
        if not link:
            lm = re.search(r"<link[^>]*href=[\"']([^\"']+)[\"']", blk, re.I)
            link = lm.group(1) if lm else ""
        out.append({
            "id": _cdata_text(blk, "guid") or link,
            "title": _cdata_text(blk, "title"),
            "link": link,
            "desc": _cdata_text(blk, "description") or _cdata_text(blk, "content:encoded"),
            "date": _parse_date(_cdata_text(blk, "pubDate") or _cdata_text(blk, "dc:date")),
        })
    for m in re.finditer(r"<entry\b[^>]*>(.*?)</entry>", xml_text, re.I | re.S):
        blk = m.group(1)
        lm = re.search(r"<link[^>]*href=[\"']([^\"']+)[\"']", blk, re.I)
        link = lm.group(1) if lm else _cdata_text(blk, "id")
        out.append({
            "id": _cdata_text(blk, "id") or link,
            "title": _cdata_text(blk, "title"),
            "link": link,
            "desc": _cdata_text(blk, "summary") or _cdata_text(blk, "content"),
            "date": _parse_date(_cdata_text(blk, "published") or _cdata_text(blk, "updated")),
        })
    return out


def _inner_xml(parent, tag: str) -> str:
    """Extract element text whether stored as CDATA/escaped HTML OR as raw child XML tags (preserving hrefs)."""
    el = parent.find(tag) if parent is not None else None
    if el is None:
        return ""
    if not list(el):
        return (el.text or "").strip()
    parts = [el.text or ""]
    for child in list(el):
        parts.append(ET.tostring(child, encoding="unicode", method="xml"))
        parts.append(child.tail or "")
    return "".join(parts).strip()


def _items(xml_text: str) -> list[dict]:
    if not xml_text or not xml_text.strip():
        return []
    head = xml_text.lstrip()[:300].lower()
    if head.startswith("<!doctype html") or head.startswith("<html"):
        log.warning("feed URL returned HTML page instead of RSS/Atom XML — skipped")
        return []
    root = _parse_root(xml_text)
    if root is None:
        return _items_regex(xml_text)
    out = []
    for item in root.iter("item"):  # RSS 2.0
        link = (item.findtext("link") or "").strip()
        desc = _inner_xml(item, "description") or _inner_xml(item, "{http://purl.org/rss/1.0/modules/content/}encoded")
        out.append({
            "id": (item.findtext("guid") or link).strip(),
            "title": (item.findtext("title") or "").strip(),
            "link": link,
            "desc": desc,
            "date": _parse_date(item.findtext("pubDate") or ""),
        })
    for entry in root.iter(f"{ATOM}entry"):  # Atom (Product Hunt uses this)
        link_el = entry.find(f"{ATOM}link")
        link = (link_el.get("href") if link_el is not None else "") or (entry.findtext(f"{ATOM}id") or "")
        # Prefer published over updated when present (avoid bumped old posts)
        date_str = entry.findtext(f"{ATOM}published") or entry.findtext(f"{ATOM}updated") or ""
        desc = _inner_xml(entry, f"{ATOM}summary") or _inner_xml(entry, f"{ATOM}content")
        out.append({
            "id": (entry.findtext(f"{ATOM}id") or link).strip(),
            "title": (entry.findtext(f"{ATOM}title") or "").strip(),
            "link": (link or "").strip(),
            "desc": desc,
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


def _is_ph_feed(feed: dict) -> bool:
    url = str(feed.get("url") or "").lower()
    name = str(feed.get("name") or "").lower()
    return "producthunt.com" in url or ("product hunt" in name and "category" in feed)


def _ph_category_param(feed: dict) -> str:
    if feed.get("category"):
        return str(feed["category"]).strip()
    qs = parse_qs(urlparse(str(feed.get("url") or "")).query)
    return (qs.get("category") or [""])[0].strip()


def _feed_url_for(feed: dict) -> str:
    url = str(feed.get("url") or "").strip()
    cat = _ph_category_param(feed) if _is_ph_feed(feed) else ""
    if cat and url and "category=" not in url.lower():
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}{urlencode({'category': cat})}"
    return url


def _company_from_headline(title: str, domain: str) -> str:
    m = re.split(
        r"\s+(?:raises?|raised|secures?|secured|bags?|snags?|lands?|closes?|launches?|backed\s+by)\b",
        title, maxsplit=1, flags=re.I)
    cand = m[0].strip(" :-—|")
    # Headlines like 'AI startup Acme raises...' -> keep clean company token when obvious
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


def _external_desc_link(desc_html: str) -> str:
    """Extract a non-blocked external link from RSS/Atom description HTML."""
    for h in re.findall(r'href=["\'](https?://[^"\'<>\s]+)["\']', desc_html or "", re.I):
        d = normalize_domain(_html.unescape(h))
        if not d or is_blocked_domain(d) or d.endswith(("imgix.net", "gravatar.com")):
            continue
        return canonical_company_domain(d) or d
    return ""


def fetch_rss(feeds: list[dict], lookback_days: int = 7, max_articles: int = MAX_ARTICLES_PER_FEED,
              *, watermarks: dict[str, str] | None = None, max_age_days: int = 90,
              source_ok: dict[str, bool] | None = None) -> list:
    """Fetch funding RSS (funding leads) and launch feeds (cold launch leads).

    Funding items route straight to site fetch + Gemini classification in the pipeline.
    Product Hunt launches are cold launch leads (funded=False, funding_tier=0) and NEVER scrape 403 PH pages.
    """
    leads = []
    now = datetime.now(timezone.utc)
    xml_cache: dict[str, str | None] = {}

    def _get_xml(u: str) -> str | None:
        if u not in xml_cache:
            xml_cache[u] = fetch_text(u, timeout=30)
        return xml_cache[u]

    _ph_base_ids_cache: list[set[str]] = []

    def _ph_base_ids() -> set[str]:
        if not _ph_base_ids_cache:
            xml = _get_xml(PH_BASE_FEED)
            ids = {it["id"] for it in _items(xml or "") if it.get("id")} if xml else set()
            _ph_base_ids_cache.append(ids)
        return _ph_base_ids_cache[0]

    for feed in feeds or []:
        name = feed.get("name", "rss")
        url = _feed_url_for(feed)
        if not url:
            continue
        is_launch = _is_launch_feed(feed)
        allow_ai_news = bool(feed.get("allow_ai_startup_news", False)) and not is_launch
        source_key = f"launch:{name}" if is_launch else f"rss:{name}"
        wm = (watermarks or {}).get(name, "") or (watermarks or {}).get(source_key, "")
        cutoff = _cutoff_from_watermark(wm, lookback_days, max_age_days)
        ok = True
        try:
            xml_text = _get_xml(url)
            if not xml_text:
                ok = False
                if source_ok is not None:
                    source_ok[source_key] = False
                continue
            items = _items(xml_text)
            # Verify Product Hunt category slug actually filters; invalid slugs silently return fallback feed
            if _is_ph_feed(feed) and _ph_category_param(feed):
                base_ids = _ph_base_ids()
                cur_ids = {it["id"] for it in items if it.get("id")}
                denom = max(1, min(len(cur_ids), len(base_ids))) if base_ids else 0
                overlap = (len(cur_ids & base_ids) / denom) if denom else 0.0
                if not base_ids or overlap >= PH_FALLBACK_OVERLAP_THRESHOLD:
                    log.warning("Product Hunt category %s skipped: feed looks like unfiltered fallback "
                                "(overlap %.0f%%) — invalid or renamed category slug", _ph_category_param(feed), overlap * 100)
                    if source_ok is not None:
                        source_ok[source_key] = False
                    continue

            considered = 0
            for item in items:
                title, desc = item["title"], item["desc"]
                blob = f"{title} {_strip_html_short(desc, 600)}".strip()
                is_funding_item = is_funding_news(blob)
                ai_news_item = False
                if not is_launch and not is_funding_item:
                    if allow_ai_news and _AI_STARTUP_RE.search(blob) and _STARTUP_ACT_RE.search(blob) \
                            and not _NOT_FUNDING_NOISE_RE.search(blob):
                        ai_news_item = True
                    else:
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
                # NEVER scrape blocked hosts (producthunt.com product pages 403, linkedin, etc.)
                link_host = normalize_domain(item["link"]) if item["link"] else ""
                domain = _external_desc_link(desc)
                if not domain and link_host and not is_blocked_domain(link_host):
                    article = fetch_text(item["link"], timeout=15)
                    if article:
                        domain = extract_outbound_domain(article, own_domain="") or ""
                if domain:
                    domain = canonical_company_domain(domain) or domain

                company = _company_from_headline(title, domain) if not is_launch else (title.strip(" :-")[:70] or domain.split(".")[0])
                f_days = None
                if item["date"] and not is_launch and is_funding_item:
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
                        application_link=item["link"],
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
                elif ai_news_item:
                    # AI startup news without explicit funding: cold startup pitch only, NEVER funding recency points
                    leads.append(fresh_lead(
                        company=company,
                        domain=domain,
                        source=source_key,
                        source_url=item["link"],
                        role="Cold startup pitch (AI startup news — no confirmed round in headline)",
                        raw_text=blob[:3000],
                        funded=False,
                        funding_tier=0,
                        funding_stage="none",
                        funding_days_ago=None,
                        funding_pub_date="",
                        funding_summary=f"{name} AI/startup news — treated as non-funded cold signal",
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
            log.warning("RSS feed %s failed: %s (continuing)", name, type(e).__name__)
            if source_ok is not None:
                source_ok[source_key] = False
    return leads


def _strip_html_short(html_desc: str, limit: int) -> str:
    txt = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html_desc or "")
    txt = _html.unescape(re.sub(r"<[^>]+>", " ", txt))
    return re.sub(r"\s+", " ", txt).strip()[:limit]
