"""ATS slug discovery for Ashby / Greenhouse (and Lever) public job boards.

Why: the ATS watcher already polls keyless public JSON feeds, so the only bottleneck is
finding new startup slugs. This module runs the Google search operators periodically
(Google Programmable Search when GOOGLE_CSE_API_KEY + GOOGLE_CSE_CX are set, Brave Search
when BRAVE_SEARCH_API_KEY is set, else a Bing HTML fallback), validates every candidate
slug against the public ATS JSON feed (zero API credits), and stores new slugs in SQLite
(`ats_discovered`) so the next collect_all() run polls them automatically.

Slugs are also harvested for free from Gmail job-alert links (Greenhouse / Ashby URLs).
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from . import eligibility, http
from .company_search import parse_bing_results

log = logging.getLogger("jobauto.ats_discovery")


def default_queries() -> list[str]:
    """ATS search operators built from config job_search (eligible_regions + preferred_work_modes).
    Default config ('india' + 'remote') yields '("India" OR "Remote")' — no hardcoded region/mode."""
    loc = eligibility.region_query_terms()
    mode = eligibility.primary_mode_word()
    return [
        f'site:jobs.ashbyhq.com ("software engineer intern" OR "backend intern" OR "AI intern") ({loc})',
        f'site:job-boards.greenhouse.io ("intern") ("Node" OR "NestJS" OR "FastAPI" OR "RAG") ({loc})',
        f'site:boards.greenhouse.io ("software engineer intern" OR "backend intern") ({loc})',
        f'site:jobs.ashbyhq.com ("full stack intern" OR "frontend intern" OR "founding engineer intern") {mode}',
    ]


DEFAULT_QUERIES = default_queries()

_ASHBY_RE = re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9][A-Za-z0-9_-]{1,60})", re.I)
_GREENHOUSE_RE = re.compile(
    r"(?:job-boards|boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([A-Za-z0-9][A-Za-z0-9_-]{1,60})", re.I)
_GREENHOUSE_QUERY_RE = re.compile(r"greenhouse\.io/[^\s\"'<>]*[?&](?:for|board)=([A-Za-z0-9][A-Za-z0-9_-]{1,60})", re.I)
_LEVER_RE = re.compile(r"jobs\.lever\.co/([A-Za-z0-9][A-Za-z0-9_-]{1,60})", re.I)

# Slugs that are not company boards (paths / embed helpers / marketing pages)
_SLUG_BLOCKLIST = {
    "embed", "job_board", "jobs", "job", "api", "v1", "boards", "search", "index",
    "static", "assets", "images", "favicon.ico", "robots.txt", "sitemap.xml",
    "about", "pricing", "login", "signup", "careers", "blog", "docs", "help",
}

_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}


def _clean_slug(raw: str) -> str:
    s = (raw or "").strip().strip("/").split("?")[0].split("#")[0]
    s = s.lower() if s.isupper() else s
    if not s or s.lower() in _SLUG_BLOCKLIST or len(s) < 2:
        return ""
    if s.lower().endswith((".js", ".css", ".png", ".jpg", ".svg", ".ico")):
        return ""
    return s


def extract_ats_slug(url: str) -> tuple[str, str] | None:
    """Return (ats, slug) parsed from an Ashby/Greenhouse/Lever job or board URL, else None."""
    u = (url or "").strip()
    if not u or not u.lower().startswith("http"):
        return None
    try:
        host = (urlparse(u).netloc or "").lower()
    except Exception:  # noqa: BLE001
        return None
    if "ashbyhq.com" in host:
        m = _ASHBY_RE.search(u)
        if m:
            slug = _clean_slug(m.group(1))
            if slug:
                return "ashby", slug
    if "greenhouse.io" in host:
        m = _GREENHOUSE_RE.search(u) or _GREENHOUSE_QUERY_RE.search(u)
        if m:
            slug = _clean_slug(m.group(1))
            if slug:
                return "greenhouse", slug
    if "lever.co" in host:
        m = _LEVER_RE.search(u)
        if m:
            slug = _clean_slug(m.group(1))
            if slug:
                return "lever", slug
    return None


def extract_ats_slugs(text: str) -> set[tuple[str, str]]:
    """Extract every (ats, slug) pair found anywhere in a text/HTML blob."""
    out: set[tuple[str, str]] = set()
    blob = text or ""
    for ats, rx in (("ashby", _ASHBY_RE), ("greenhouse", _GREENHOUSE_RE), ("greenhouse", _GREENHOUSE_QUERY_RE),
                    ("lever", _LEVER_RE)):
        for m in rx.finditer(blob):
            slug = _clean_slug(m.group(1))
            if slug:
                out.add((ats, slug))
    return out


def _decode_bing_href(href: str) -> str:
    try:
        u = (parse_qs(urlparse(href).query).get("u") or [""])[0]
        if u.startswith("a1"):
            import base64
            s = u[2:] + "=" * (-len(u[2:]) % 4)
            return base64.urlsafe_b64decode(s).decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        pass
    return ""


def web_search(query: str, settings=None, max_results: int = 20) -> list[dict]:
    """Run one web search query. Returns [{'url','title','snippet'}].

    Prefers Google Programmable Search (exact Google operators) when configured, then
    Brave Search API, then Bing HTML scraping as a best-effort keyless fallback.
    """
    results: list[dict] = []
    key = getattr(settings, "google_cse_api_key", "") if settings is not None else ""
    cx = getattr(settings, "google_cse_cx", "") if settings is not None else ""
    if key and cx:
        try:
            r = http.get("https://www.googleapis.com/customsearch/v1",
                         params={"key": key, "cx": cx, "q": query, "num": min(10, max_results)}, timeout=20)
            if r.status_code == 200:
                for it in (r.json() or {}).get("items") or []:
                    results.append({"url": it.get("link") or "", "title": it.get("title") or "",
                                    "snippet": it.get("snippet") or ""})
                return results
            log.info("Google CSE HTTP %s", r.status_code)
        except Exception as e:  # noqa: BLE001
            log.info("Google CSE failed: %s", type(e).__name__)
    bkey = getattr(settings, "brave_search_api_key", "") if settings is not None else ""
    if bkey:
        try:
            r = http.get("https://api.search.brave.com/res/v1/web/search",
                         params={"q": query, "count": min(20, max_results)},
                         headers={"X-Subscription-Token": bkey, "Accept": "application/json"}, timeout=20)
            if r.status_code == 200:
                for it in ((r.json() or {}).get("web") or {}).get("results") or []:
                    results.append({"url": it.get("url") or "", "title": it.get("title") or "",
                                    "snippet": it.get("description") or ""})
                return results
            log.info("Brave Search HTTP %s", r.status_code)
        except Exception as e:  # noqa: BLE001
            log.info("Brave Search failed: %s", type(e).__name__)
    # Keyless Bing HTML fallback (site: operators may be partially ignored by Bing, so we
    # also scan raw HTML for direct ATS URLs).
    try:
        r = http.get("https://www.bing.com/search",
                     params={"q": query, "setlang": "en", "count": min(30, max_results)},
                     headers=_HEADERS, timeout=20)
        if r.status_code == 200:
            for res in parse_bing_results(r.text or ""):
                results.append({"url": res.get("url") or "", "title": res.get("title") or "",
                                "snippet": res.get("snippet") or ""})
            for href in re.findall(r'href=["\']([^"\']+)["\']', r.text or "", re.I):
                target = _decode_bing_href(href) or (href if href.startswith("http") else "")
                if target and ("ashbyhq.com" in target or "greenhouse.io" in target or "lever.co" in target):
                    results.append({"url": target, "title": "", "snippet": ""})
    except Exception as e:  # noqa: BLE001
        log.info("Bing slug search failed: %s", type(e).__name__)
    return results


def validate_slug(ats: str, slug: str, timeout: int = 15) -> tuple[bool, str]:
    """Check the public ATS JSON feed for this slug. Returns (ok, company_name_or_empty)."""
    ats = (ats or "").lower()
    try:
        if ats == "greenhouse":
            r = http.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=timeout)
            if r.status_code != 200:
                return False, ""
            jobs = (r.json() or {}).get("jobs") or []
            return bool(jobs), ""
        if ats == "ashby":
            r = http.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                         params={"includeCompensation": "true"}, timeout=timeout)
            if r.status_code != 200:
                return False, ""
            data = r.json() or {}
            jobs = data.get("jobs") if isinstance(data, dict) else data
            return bool(jobs), ""
        if ats == "lever":
            r = http.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}, timeout=timeout)
            if r.status_code != 200:
                return False, ""
            return bool(r.json()), ""
    except Exception:  # noqa: BLE001
        return False, ""
    return False, ""


def discover_slugs(settings, queries: list[str] | None = None, *, max_per_query: int = 10,
                   max_new: int = 20, existing: set[tuple[str, str]] | None = None,
                   validate: bool = True) -> list[dict]:
    """Search for new Ashby/Greenhouse slugs. Returns validated new slug dicts."""
    existing = existing or set()
    queries = queries or DEFAULT_QUERIES
    found: dict[tuple[str, str], dict] = {}
    for q in queries:
        if len(found) >= max_new:
            break
        try:
            results = web_search(q, settings, max_results=max_per_query * 2)
        except Exception as e:  # noqa: BLE001
            log.info("slug query failed: %s", type(e).__name__)
            continue
        count = 0
        for res in results:
            if count >= max_per_query:
                break
            pairs = set()
            p = extract_ats_slug(res.get("url", ""))
            if p:
                pairs.add(p)
            pairs |= extract_ats_slugs((res.get("title") or "") + " " + (res.get("snippet") or ""))
            for ats, slug in pairs:
                if ats not in ("ashby", "greenhouse"):
                    continue
                key = (ats, slug.lower())
                if key in existing or key in found:
                    continue
                found[key] = {"ats": ats, "slug": slug, "company": "",
                              "source": f"search:{q[:80]}"}
                count += 1
                if len(found) >= max_new:
                    break
        time.sleep(0.3)
    out: list[dict] = []
    for key, item in found.items():
        ok = True
        if validate:
            ok, company = validate_slug(item["ats"], item["slug"])
            if company:
                item["company"] = company
        if ok:
            item["company"] = item.get("company") or item["slug"]
            out.append(item)
        else:
            log.info("slug candidate %s:%s failed feed validation — skipped", item["ats"], item["slug"])
    return out


def should_run(db, interval_hours: int = 24) -> bool:
    if db is None:
        return True
    last = db.kv_get("ats_discovery:last_run", "")
    if not last:
        return True
    try:
        dt = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() >= max(1, interval_hours) * 3600
    except Exception:  # noqa: BLE001
        return True


def discover_and_store(settings, db, cfg: dict | None = None) -> dict:
    """Run periodic ATS slug discovery and persist new slugs to SQLite (ats_discovered)."""
    cfg = cfg or {}
    stats = {"queries": 0, "found": 0, "new": 0, "slugs": []}
    if db is None:
        return stats
    queries = [str(q) for q in (cfg.get("queries") or DEFAULT_QUERIES) if q]
    max_per_query = max(1, int(cfg.get("max_per_query", 10) or 10))
    max_new = max(1, int(cfg.get("max_new_per_run", 20) or 20))
    existing = db.known_ats_pairs()
    # include slugs already listed in watchlist.yaml so we don't rediscover them
    try:
        from .sources import _load_yaml
        wl = _load_yaml("watchlist.yaml").get("watchlist", []) or []
        for e in wl:
            if e.get("ats") and e.get("slug"):
                existing.add((str(e["ats"]).lower(), str(e["slug"]).lower()))
    except Exception:  # noqa: BLE001
        pass
    discovered = discover_slugs(settings, queries, max_per_query=max_per_query, max_new=max_new,
                                existing=existing, validate=bool(cfg.get("validate", True)))
    stats["queries"] = len(queries)
    stats["found"] = len(discovered)
    for d in discovered:
        if db.upsert_discovered_ats(d["ats"], d["slug"], company=d.get("company", ""),
                                    domain=d.get("domain", ""), source=d.get("source", "")):
            stats["new"] += 1
            stats["slugs"].append(f"{d['ats']}:{d['slug']}")
    db.kv_set("ats_discovery:last_run", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    log.info("ATS slug discovery: %d queries -> %d validated, %d new", stats["queries"], stats["found"], stats["new"])
    return stats


def harvest_slugs_from_urls(urls, db, source: str = "gmail-alert") -> int:
    """Free slug discovery: persist any Ashby/Greenhouse slug found in alert/application links."""
    if db is None:
        return 0
    added = 0
    for u in urls or []:
        p = extract_ats_slug(str(u or ""))
        if p and db.upsert_discovered_ats(p[0], p[1], source=source):
            added += 1
            log.info("harvested ATS slug from alert link: %s:%s", p[0], p[1])
    return added
