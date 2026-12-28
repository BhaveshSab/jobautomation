"""Resolve a startup's official website domain from its company name (funding-news fallback).

Funding RSS articles (Entrackr, Inc42, YourStory, EU-Startups, ...) rarely link to the startup's
own site: their outbound links are share buttons and data-provider pages. Without a domain none of
the email finders (Hunter / Datagma / Snov / Tomba / SalesQL) can run, so those leads die with
`no_email_found` even when the company is a strong target. This module asks Gemini for likely
official domains, supplements with strictly filtered Bing results, and verifies each candidate by
actually fetching the homepage and checking that the company name appears there.
"""
from __future__ import annotations

import base64
import html as _html
import logging
import re
from urllib.parse import parse_qs, urlparse

from . import http
from .textutil import canonical_company_domain, is_blocked_domain, normalize_domain

log = logging.getLogger("jobauto.company_search")

_BING_URL = "https://www.bing.com/search"
_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}
_JUNK_HOSTS = {
    "bing.com", "microsoft.com", "thekredible.com", "tracxn.com", "pitchbook.com",
    "cbinsights.com", "owler.com", "zoominfo.com", "apollo.io", "rocketreach.co",
    "lusha.co", "signalhire.com", "zaubacorp.com", "tofler.in", "instafinancials.com",
    "g2.com", "capterra.com", "justdial.com", "ambitionbox.com", "glassdoor.co.in",
    "wikipedia.org", "wikidata.org", "reddit.com", "quora.com", "pinterest.com",
    "threads.net", "whatsapp.com", "wa.me", "t.me", "telegram.me", "telegram.org",
    "ampproject.org", "gstatic.com", "googleusercontent.com", "googletagmanager.com",
    "doubleclick.net", "publive.online", "publive.com", "apple.com", "play.google.com",
    "ndtv.com", "thehindu.com", "hindustantimes.com", "timesofindia.indiatimes.com",
    "business-standard.com", "livemint.com", "vccircle.com", "forbesindia.com",
    "moneycontrol.com", "inc.com", "fastcompany.com", "venturebeat.com", "axios.com",
    "zhihu.com", "baidu.com", "gov.in", "nic.in",
}
_STOPWORDS = {
    "the", "of", "and", "for", "in", "a", "an", "to", "by", "with", "startup",
    "ai", "inc", "ltd", "private", "limited", "company", "raises", "raised",
}
_PARKED_RE = re.compile(
    r"(domain\s+is\s+for\s+sale|buy\s+this\s+domain|sedo\s+parking|"
    r"godaddy\s+parking|this\s+domain\s+may\s+be\s+for\s+sale)", re.I)


def _is_junk(domain: str) -> bool:
    d = normalize_domain(domain)
    if not d or is_blocked_domain(d):
        return True
    root = canonical_company_domain(d)
    return any(root == x or root.endswith("." + x) for x in _JUNK_HOSTS)


def _strip_tags(s: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", " ", s or "")).strip()


def _decode_bing_href(href: str) -> str:
    """Decode Bing's /ck/a redirect (`u=a1<base64url>`) into the target URL when available."""
    try:
        u = (parse_qs(urlparse(_html.unescape(href)).query).get("u") or [""])[0]
        if u.startswith("a1"):
            s = u[2:]
            s += "=" * (-len(s) % 4)
            return base64.urlsafe_b64decode(s).decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        pass
    return ""


def parse_bing_results(page: str) -> list[dict]:
    """Extract (title, url, domain, snippet) from Bing's organic result blocks."""
    out: list[dict] = []
    for chunk in re.split(r'<li class="b_algo"', page or "")[1:]:
        h2 = re.search(r"<h2[^>]*>(.*?)</h2>", chunk, re.S | re.I)
        title = _strip_tags(h2.group(1)) if h2 else ""
        hrefs = re.findall(r'href=["\']([^"\']+)["\']', h2.group(1), re.I) if h2 else []
        target = ""
        cite = re.search(r"<cite[^>]*>(.*?)</cite>", chunk, re.S | re.I)
        if cite:
            m = re.match(r"\s*(https?://[^\s›>/]+)", _strip_tags(cite.group(1)), re.I)
            if m:
                target = m.group(1)
        if not target:
            for h in hrefs:
                target = _decode_bing_href(h)
                if target:
                    break
        if not target:
            for h in hrefs:
                if h.startswith("http") and "bing.com" not in h:
                    target = h
                    break
        dom = canonical_company_domain(target) if target else ""
        if not dom or _is_junk(dom):
            continue
        p = re.search(r"<p[^>]*>(.*?)</p>", chunk, re.S | re.I)
        snippet = _strip_tags(p.group(1))[:300] if p else ""
        out.append({"title": title, "url": target, "domain": dom, "snippet": snippet})
    return out


def _company_tokens(company: str) -> list[str]:
    words = re.findall(r"[a-z0-9]{2,}", (company or "").lower())
    return [w for w in words if w not in _STOPWORDS]


def _verify_site(domain: str, tokens: list[str], timeout: int = 8) -> bool:
    """Check the homepage resolves and mentions the company name (avoids parked/unrelated domains)."""
    for scheme in ("https", "http"):
        try:
            r = http.get(f"{scheme}://{domain}", timeout=timeout, headers=_HEADERS)
        except Exception:  # noqa: BLE001
            continue
        if r.status_code != 200 or len(r.text or "") < 200:
            continue
        body = _strip_tags(r.text[:120000]).lower()
        if _PARKED_RE.search(body):
            continue
        if not tokens:
            return True
        toks = [t for t in tokens if len(t) >= 4]
        if not toks:
            return True
        d_low = domain.lower()
        in_domain = [t for t in toks if t in d_low]
        in_page = [t for t in toks if t in body]
        if not in_page:
            return False
        if len(toks) == 1:
            return toks[0] in d_low
        # Multi-word company: the DOMAIN must carry the compact name (heliostechlabs.com) or at least 2 distinct
        # name tokens, so a same-first-word business in another industry (heliosindia.com shoe care for
        # "Helios Tech Labs") is rejected even if its page happens to contain "tech"/"labs".
        compact = "".join(tokens)
        return (len(compact) >= 6 and compact in d_low) or len(set(in_domain)) >= 2
    return False


def _gemini_candidates(company: str, context: str, gemini) -> list[str]:
    if gemini is None:
        return []
    prompt = (
        "You identify official company websites. Given the company name and a short news description, "
        "list up to 3 likely official website domains for THIS exact company. Only include domains you "
        "are reasonably confident belong to this exact company (not a similarly named business in "
        "another industry). Return bare domains without https:// or paths. Return STRICT JSON: "
        '{"domains": ["example.com", ...]}. If unsure, return {"domains": []}.\n'
        f"Company: {company}\nDescription: {(context or '')[:450]}"
    )
    try:
        out = gemini.generate_json(prompt, temperature=0.1, max_output_tokens=120, task="high")
    except Exception as e:  # noqa: BLE001
        log.info("company domain Gemini lookup failed for %r: %s", company[:50], type(e).__name__)
        return []
    doms = (out or {}).get("domains") or []
    if isinstance(doms, str):
        doms = [doms]
    return [str(d) for d in doms if isinstance(d, (str, int, float))]


_GENERIC_NEWS_WORDS = {
    "raised", "raises", "funding", "million", "billion", "crore", "round", "led", "investors",
    "capital", "ventures", "series", "startup", "backed", "company", "launches", "reports",
    "valuation", "deals", "participation", "existing", "rounds", "fund", "seed", "equity",
}


def _direct_candidates(company: str, tokens: list[str]) -> list[str]:
    """Slug candidates built from the company name itself (e.g. "Helios Tech Labs" -> heliostechlabs.com/.in/...)."""
    if not tokens:
        return []
    compact = "".join(tokens)
    slugs = [compact]
    if len(tokens) >= 2:
        slugs.append("".join(tokens[:2]))
        core = [t for t in tokens if t not in ("tech", "technologies", "technology", "labs", "solutions",
                                               "systems", "software", "services", "group", "india")]
        if core and len(core) < len(tokens):
            slugs.append("".join(core))
    out: list[str] = []
    for slug in dict.fromkeys(slugs):
        if not (3 <= len(slug) <= 30):
            continue
        for tld in (".com", ".in", ".co.in", ".io", ".ai"):
            out.append(slug + tld)
    return out


def _bing_candidates(company: str, context: str, tokens: list[str]) -> list[str]:
    """Bing is a secondary fallback; rank by company-name + product-context overlap."""
    ctx_words = list(dict.fromkeys(
        w.lower() for w in re.findall(r"[A-Za-z0-9]{4,}", (context or "")[:400])
        if w.lower() not in _STOPWORDS and w.lower() not in tokens
        and w.lower() not in _GENERIC_NEWS_WORDS))[:18]
    queries = [f"{company} {' '.join(ctx_words[:3])} official website".strip(),
               f"{company} official website"]
    all_results: list[dict] = []
    for q in queries:
        try:
            r = http.get(_BING_URL, params={"q": q, "setlang": "en", "count": 15},
                         timeout=15, headers=_HEADERS)
            if r.status_code != 200:
                continue
            all_results.extend(parse_bing_results(r.text or ""))
        except Exception as e:  # noqa: BLE001
            log.info("company domain Bing lookup failed for %r: %s", company[:50], type(e).__name__)
    scored: list[tuple] = []
    seen: set[str] = set()
    for idx, res in enumerate(all_results):
        dom = res["domain"]
        if dom in seen:
            continue
        seen.add(dom)
        blob = (res["title"] + " " + res["snippet"]).lower()
        named = (any(len(t) >= 4 and t in dom.lower() for t in tokens)
                 or any(len(t) >= 4 and t in blob for t in tokens))
        if not named:
            continue
        overlap = sum(1 for w in ctx_words if w in blob or w in dom)
        dom_tok = sum(1 for t in tokens if len(t) >= 4 and t in dom.lower())
        scored.append((overlap, dom_tok, -idx, dom))
    scored.sort(reverse=True)
    return [x[3] for x in scored]


def resolve_company_domain(company: str, *, context: str = "", article_url: str = "",
                           gemini=None, max_checks: int = 8, timeout: int = 18) -> str:
    """Best-effort official website domain for a company name. Returns '' when unsure."""
    company = (company or "").strip()
    tokens = _company_tokens(company)
    if len(company) < 2 or len(company) > 80 or not tokens:
        return ""
    article_host = canonical_company_domain(article_url) if article_url else ""

    seen: set[str] = set()
    candidates: list[str] = []

    def _add(raw: str):
        d = normalize_domain(raw)
        if "/" in d or "?" in d or "@" in d:
            d = ""
        d = canonical_company_domain(d) or d
        if not d or d in seen or _is_junk(d) or (article_host and d == article_host):
            return
        seen.add(d)
        candidates.append(d)

    # 1) Direct slug guesses from the company name (most reliable: heliostechlabs.com for "Helios Tech Labs")
    for raw in _direct_candidates(company, tokens):
        _add(raw)
    # 2) LLM-suggested domains
    for raw in _gemini_candidates(company, context, gemini):
        _add(raw)
    # 3) Bing supplements when the above are incomplete or stale.
    for raw in _bing_candidates(company, context, tokens):
        _add(raw)

    for d in candidates[:max_checks]:
        if _verify_site(d, tokens, timeout=timeout):
            log.info("resolved company domain %r -> %s", company[:50], d)
            return d
    return ""
