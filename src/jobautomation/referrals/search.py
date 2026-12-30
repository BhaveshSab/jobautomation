"""LinkedIn people-search passes for the referral finder.

Browser-touching parts are isolated behind an injected `fetcher(url) -> list[card]`
so the discovery orchestration is fully unit-testable offline (synthetic fixtures
for 60 profiles across 3 pages; no live LinkedIn in tests).

Card shape: {name, url, headline, current_line, degree, slug}
"""
from __future__ import annotations

import json
import logging
import re
from urllib.parse import quote, urlencode

from . import ranking
from .env import ReferralConfig

log = logging.getLogger("jobauto.referrals.search")

# network filter JSON array LinkedIn expects (URL-encoded): F=1st, S=2nd, O=3rd+
NETWORK_FIRST = ["F"]
NETWORK_SECOND = ["S"]

_PEC_RES = [
    re.compile(r"\bPEC\b"),
    re.compile(r"punjab\s+engineering\s+college", re.I),
    re.compile(r"pec\s+(university|chandigarh)", re.I),
    re.compile(r"pec\s*[,\-|]?\s*chandigarh", re.I),
]

_DEGREE_RX = re.compile(r"(?:·|•|-)\s*(1st|2nd|3rd)(?:\+|\b)", re.I)
_CARD_TEXT_WS = re.compile(r"\s+")


def build_search_url(base: str, keywords: str, network: list[str], page: int = 1) -> str:
    params = {
        "keywords": keywords,
        "network": json.dumps(list(network)),
        "origin": "GLOBAL_SEARCH_HEADER",
    }
    if int(page or 1) > 1:
        params["page"] = str(int(page))
    return f"{base}/search/results/people/?{urlencode(params, quote_via=quote)}"


def company_token(company_name: str) -> str:
    """Distinctive lowercase token used for client-side company-match checks."""
    name = _CARD_TEXT_WS.sub(" ", (company_name or "").strip())
    tokens = [t for t in re.split(r"[\s,.|/\-]+", name.lower()) if len(t) >= 4]
    generic = {"technologies", "technology", "solutions", "services", "systems", "software",
               "private", "limited", "global", "india", "corp", "corporation", "company"}
    for t in tokens:
        if t not in generic:
            return t
    return (name.lower().split(" ")[0] if name else "")[:40]


def card_company_match(card: dict, token: str) -> bool:
    if not token:
        return True
    blob = f"{card.get('headline', '')} {card.get('current_line', '')}".lower()
    return token.lower() in blob


def is_pec_card(card: dict) -> bool:
    blob = f"{card.get('headline', '')} {card.get('current_line', '')}"
    return any(rx.search(blob) for rx in _PEC_RES)


def parse_degree(text: str) -> str:
    m = _DEGREE_RX.search(text or "")
    if not m:
        return ""
    g = m.group(1).lower()
    return {"1st": "1st", "2nd": "2nd", "3rd": "3rd"}.get(g, g)


# ---------- browser extraction (kept as data so tests can bypass) ----------

CARDS_JS = r"""
(() => {
  const sels = ['li.reusable-search__result-container',
                'div.entity-result',
                'li[data-chameleon-result-urn]',
                'div[data-view-name="search-entity-result"]'];
  let cards = [];
  for (const s of sels) {
    cards = Array.from(document.querySelectorAll(s));
    if (cards.length) break;
  }
  const out = [];
  for (const c of cards) {
    const a = c.querySelector('a[href*="/in/"]');
    if (!a) continue;
    const url = (a.getAttribute('href') || '').split('?')[0];
    if (!/\/in\/[A-Za-z0-9\-_%]+/.test(url)) continue;
    const nameEl = c.querySelector('.entity-result__title-text a span[aria-hidden="true"]')
                || c.querySelector('.entity-result__title-text a')
                || a.querySelector('span[aria-hidden="true"]')
                || a;
    const headlineEl = c.querySelector('.entity-result__primary-subtitle');
    const subEl = c.querySelector('.entity-result__secondary-subtitle');
    const badgeEl = c.querySelector('.entity-result__badge-text, .dist-value');
    const full = (c.innerText || '').replace(/\s+/g, ' ');
    out.push({
      name: (nameEl ? nameEl.textContent : '').replace(/\s+/g, ' ').trim(),
      url: url,
      headline: (headlineEl ? headlineEl.textContent : '').replace(/\s+/g, ' ').trim(),
      current_line: (subEl ? subEl.textContent : '').replace(/\s+/g, ' ').trim(),
      degree: (badgeEl ? badgeEl.textContent : '').replace(/\s+/g, ' ').trim(),
      card_text: full.slice(0, 500),
    });
  }
  // de-dupe inside the page by URL
  const seen = new Set();
  return out.filter(x => (seen.has(x.url) ? false : (seen.add(x.url), true)));
})()
"""


def normalize_card(card: dict) -> dict:
    out = dict(card or {})
    out["name"] = _CARD_TEXT_WS.sub(" ", str(out.get("name") or "")).strip()
    out["url"] = str(out.get("url") or "").split("?")[0].rstrip("/")
    out["slug"] = ranking.slug_of(out["url"])
    out["headline"] = _CARD_TEXT_WS.sub(" ", str(out.get("headline") or "")).strip()
    out["current_line"] = _CARD_TEXT_WS.sub(" ", str(out.get("current_line") or "")).strip()
    degree_src = str(out.get("degree") or "") or str(out.get("card_text") or "")
    out["degree"] = parse_degree(degree_src) or parse_degree(f"- {degree_src}")
    out.pop("card_text", None)
    return out


def _keyword_tokens(company_name: str) -> str:
    tok = company_token(company_name)
    return tok or (company_name or "").strip()


def pec_search_url(cfg: ReferralConfig, company_name: str, page: int) -> str:
    return build_search_url(cfg.linkedin_base_url, f"{_keyword_tokens(company_name)} PEC",
                            NETWORK_SECOND, page)


def other_search_url(cfg: ReferralConfig, company_name: str, page: int) -> str:
    return build_search_url(cfg.linkedin_base_url, _keyword_tokens(company_name),
                            NETWORK_SECOND, page)


def pass0_search_url(cfg: ReferralConfig, company_name: str, page: int) -> str:
    return build_search_url(cfg.linkedin_base_url, _keyword_tokens(company_name),
                            NETWORK_FIRST, page)
