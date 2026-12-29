"""Credit-aware email enrichment waterfall:

Finding missing emails:
  Hunter Email Finder (1.0 credit incl. built-in verification -> email_verifier='hunter_finder',
  skip ZeroBounce AND Hunter Verifier on verified hits)
  -> Datagma `/v6/findEmail` fallback (verified emails cost +1 local credit; Most Probable/catch-all
     cost 0 and are held at `held_accept_all` when ALLOW_ACCEPT_ALL_SEND=0)
  -> Snov.io fallback (optional: SNOV_CLIENT_ID + SNOV_CLIENT_SECRET; OAuth Bearer token cached ~3500s,
     async v2 start -> poll result, 60 req/min, SNOV_DAILY_CAP per IST day)
  -> Tomba.io fallback (optional: TOMBA_API_KEY + TOMBA_SECRET_KEY; X-Tomba-Key/X-Tomba-Secret headers,
     >=180s timeout, 429 Retry-After, api_key_expired circuit breaker, TOMBA_DAILY_CAP per IST day).
  The waterfall stops once the company reaches MAX_CONTACTS_PER_COMPANY (1-2) verified named contacts:
  downstream backup finders are never called once reached; role mailboxes and catch-all/unverified
  guesses are never counted or accepted as verified contacts.

Verifying known / inline / unverified-finder emails:
  ZeroBounce `/v2/validate` (primary standalone verifier; `unknown` costs 0 and is not sendable)
  -> Hunter Email Verifier fallback (0.5 credit, ONLY when ZeroBounce disabled/capped/throttled or
     returned a transient/HTTP error, and free MX check passed)
  -> DNS MX/A fallback (`email_verifier='mx_only'`, sendable ONLY when ALLOW_MX_ONLY_SEND=1).

NEVER calls `/v2/guessformat`. Never spends credits on apply_manual leads.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time

from . import http
from . import verifier_providers
from .config import redact_secrets
from .gemini import GeminiClient
from .models import (
    STATUS_DRAFTED, STATUS_ENRICHED, STATUS_HELD_ACCEPT_ALL, STATUS_REJECTED_HARD,
    VERIFY_CATCH_ALL, VERIFY_INVALID, VERIFY_MX_OK, VERIFY_UNKNOWN, VERIFY_VALID,
)
from .textutil import (
    canonical_company_domain, clean_email_address, decode_cloudflare_emails, email_domain, extract_emails,
    guess_patterns, is_blocked_domain, is_freemail, normalize_domain, strip_html,
)
from .verify import (
    has_mx, is_role_account, normalize_verify_status, parse_bool,
    verify_email, verify_email_detailed,
)
from .draft_rules import is_hr_inbox, is_hr_role

log = logging.getLogger("jobauto.enrich")
KEY_HUNTER_FINDER = "finder"
KEY_HUNTER_VERIFY = "verify"


# ------------------------- site fetch -------------------------
def _pick_technical_page_url(homepage_html: str, base_url: str) -> str:
    """Find ONE technical/product link from homepage HTML (or markdown): /docs, /changelog, GitHub repo, /api, /blog, /careers.

    Priority: /docs > /changelog > github repo > /api > /blog > /careers. Skips our own portfolio/GitHub links.
    """
    if not homepage_html:
        return ""
    from urllib.parse import urljoin, urlsplit, urlunsplit
    base_host = (urlsplit(base_url).hostname or "").lower().lstrip("www.")
    candidates: list[tuple[int, str]] = []
    raw_links = re.findall(r'href=["\']([^"\']+)["\']', homepage_html, flags=re.I)
    raw_links += re.findall(r'\]\((https?://[^)\s]+)\)', homepage_html)
    for raw in raw_links:
        u = urljoin(base_url.rstrip("/") + "/", raw.strip())
        sp = urlsplit(u)
        scheme_host = (sp.hostname or "").lower().lstrip("www.")
        if not scheme_host or scheme_host == "bhaveshsabnani.tech" or (scheme_host == "github.com" and "bhaveshsab" in sp.path.lower()):
            continue
        clean = urlunsplit((sp.scheme or "https", sp.netloc, sp.path.rstrip("/"), "", ""))
        if not clean:
            continue
        path_l = sp.path.lower().rstrip("/")
        score = 0
        if re.search(r"/(docs|documentation)(/|$)", path_l):
            score = 100
        elif re.search(r"/changelog(/|$)", path_l):
            score = 95
        elif re.search(r"/(engineering|research)(/|$)", path_l):
            score = 90
        elif scheme_host == "github.com":
            parts = [p for p in sp.path.split("/") if p]
            if len(parts) == 2 and parts[0].lower() not in ("features", "topics", "collections", "marketplace", "login"):
                score = 85
            elif len(parts) >= 4 and parts[2].lower() in ("issues", "pull", "releases", "blob"):
                score = 80
        elif re.search(r"/(api|reference)(/|$)", path_l):
            score = 75
        elif scheme_host == base_host and re.search(r"/blog(/|$)", path_l):
            score = 60
        if score and all(c[1] != clean for c in candidates):
            candidates.append((score, clean))
    if not candidates:
        return ""
    candidates.sort(key=lambda x: -x[0])
    return candidates[0][1]


def fetch_site_text_detailed(domain_or_url: str, settings, max_pages: int | None = None) -> tuple[str, dict]:
    """Fetch homepage (+ about/team/careers) text + mailto/inline emails (direct HTTP then Jina fallback)."""
    raw = (domain_or_url or "").strip()
    if not raw:
        return "", {"ok": False, "transient": False, "homepage_ok": False, "pages_fetched": 0, "emails": []}
    domain = normalize_domain(raw)
    base_url = raw if raw.startswith(("http://", "https://")) else f"https://{domain}"
    if not domain or "." not in domain:
        return "", {"ok": False, "transient": False, "homepage_ok": False, "pages_fetched": 0, "emails": []}

    if max_pages is None:
        max_pages = max(1, int(getattr(settings, "max_site_pages", 3) or 3))
    paths = ["", "/about", "/team", "/careers", "/contact"][:max(1, min(max_pages, 5))]
    chunks: list[str] = []
    emails: list[str] = []
    transient_failures = 0
    hard_failures = 0
    homepage_ok = False
    pages_fetched = 0
    tech_url = ""
    tech_snippet = ""
    jina_key = getattr(settings, "jina_api_key", "")

    def _add_html(raw_html: str):
        nonlocal homepage_ok, pages_fetched
        raw_html = decode_cloudflare_emails(raw_html or "")
        for m in re.findall(r'mailto:([^"\'<>\s?]+)', raw_html or "", re.I):
            e = clean_email_address(m)
            if e and e not in emails:
                emails.append(e)
        for e in extract_emails(raw_html or "")[:10]:
            if e not in emails:
                emails.append(e)
        txt = strip_html(raw_html or "")
        if txt:
            chunks.append(txt[:4000])
        pages_fetched += 1

    for path in paths:
        target = f"{base_url.rstrip('/')}{path}"
        got_this = False
        try:
            r = http.get(target, timeout=12, headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
            if r.status_code == 200 and len(r.text or "") > 80:
                if path == "" and not tech_url:
                    tech_url = _pick_technical_page_url(r.text, base_url)
                _add_html(r.text)
                if path == "":
                    homepage_ok = True
                got_this = True
            elif r.status_code in (408, 429) or r.status_code >= 500:
                transient_failures += 1
            else:
                hard_failures += 1
        except Exception as e:  # noqa: BLE001
            transient_failures += 1
            log.info("fetch %s failed: %s", target, type(e).__name__)

        if not got_this and (jina_key or path == ""):
            try:
                headers = {"X-Return-Format": "text"}
                if jina_key:
                    headers["Authorization"] = f"Bearer {jina_key}"
                jr = http.get(f"https://r.jina.ai/{target}", headers=headers, timeout=12)
                if jr.status_code == 200 and len(jr.text or "") > 100:
                    if path == "" and not tech_url:
                        tech_url = _pick_technical_page_url(jr.text, base_url)
                    chunks.append(jr.text[:4000])
                    for e in extract_emails(jr.text)[:10]:
                        if e not in emails:
                            emails.append(e)
                    if path == "":
                        homepage_ok = True
                    pages_fetched += 1
            except Exception as e:  # noqa: BLE001
                log.info("jina fetch failed for %s: %s", target, type(e).__name__)

    # Fetch ONE technical/product page (docs / changelog / GitHub repo / API / blog / careers) for real personalization.
    if tech_url:
        got_tech = False
        try:
            tr = http.get(tech_url, timeout=12, headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
            if tr.status_code == 200 and len(tr.text or "") > 80:
                raw_txt = tr.text if "<html" not in tr.text[:500].lower() else strip_html(tr.text)
                if tech_url.lower().startswith("https://github.com/") and not tech_url.endswith(".md"):
                    # GitHub repo HTML contains nav noise; strip_html output is still informative, trimmed cleanly
                    pass
                tech_snippet = re.sub(r"\s+", " ", raw_txt or "").strip()[:2400]
                got_tech = bool(tech_snippet)
        except Exception as e:  # noqa: BLE001
            log.info("technical page fetch failed %s: %s", tech_url, type(e).__name__)
        if not got_tech:
            try:
                headers = {"X-Return-Format": "text"}
                if jina_key:
                    headers["Authorization"] = f"Bearer {jina_key}"
                jr = http.get(f"https://r.jina.ai/{tech_url}", headers=headers, timeout=15)
                if jr.status_code == 200 and len(jr.text or "") > 80:
                    tech_snippet = jr.text.strip()[:2400]
            except Exception as e:  # noqa: BLE001
                log.info("jina technical page fetch failed %s: %s", tech_url, type(e).__name__)

    text = "\n\n".join(chunks)[:12000]
    if tech_snippet:
        text += f"\n\nTechnical page ({tech_url}):\n{tech_snippet}"
    text = text[:16000]
    ok = bool(text.strip())
    transient = (not ok) and transient_failures > 0 and hard_failures == 0
    return text, {
        "ok": ok, "transient": transient, "homepage_ok": homepage_ok,
        "pages_fetched": pages_fetched, "emails": emails[:15],
        "tech_url": tech_url if tech_snippet else "", "tech_snippet": tech_snippet,
    }


def fetch_site_text(domain_or_url: str, settings, max_pages: int = 4) -> str:
    text, _ = fetch_site_text_detailed(domain_or_url, settings, max_pages=max_pages)
    return text


_CAREERS_PATHS = ("/careers", "/careers/", "/jobs", "/join-us", "/join", "/work-with-us", "/hiring",
                  "/open-roles", "/company/careers")
_CAREERS_HINT_RE = re.compile(
    r"how\s+to\s+apply|apply\s+for\s+this\s+role|subject\s+line|email\s+us|send\s+your\s+(?:cv|resume)|"
    r"apply\s+now|we'?re\s+hiring|open\s+roles?", re.I)


def fetch_careers_page_text(domain: str, settings, *, role_hint: str = "", max_chars: int = 8000) -> str:
    """Fetch a company's careers/jobs page text (Cloudflare-obfuscated emails decoded).

    A pasted job post often omits the page's "How to apply" block (the apply button is a mailto/link), so the
    apply email, required subject line, requested attachments and screening questions never reach the pipeline.
    Returns the first careers-like page that carries application instructions, or "".
    """
    d = normalize_domain(domain or "")
    if not d or "." not in d:
        return ""
    base = f"https://{d}"
    role_toks = [w for w in re.findall(r"[a-z]{4,}", (role_hint or "").lower())
                 if w not in {"intern", "internship", "remote", "full", "time", "with", "software", "junior"}]
    jina_key = getattr(settings, "jina_api_key", "")
    for path in _CAREERS_PATHS:
        target = f"{base}{path}"
        text = ""
        try:
            r = http.get(target, timeout=12, headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
            if r.status_code == 200 and len(r.text or "") > 200:
                text = strip_html(r.text)
        except Exception as e:  # noqa: BLE001
            log.info("careers fetch %s failed: %s", target, type(e).__name__)
        if len(text) < 200:
            try:
                headers = {"X-Return-Format": "text"}
                if jina_key:
                    headers["Authorization"] = f"Bearer {jina_key}"
                jr = http.get(f"https://r.jina.ai/{target}", headers=headers, timeout=12)
                if jr.status_code == 200 and len(jr.text or "") > 200:
                    text = jr.text
            except Exception as e:  # noqa: BLE001
                log.info("careers jina fetch %s failed: %s", target, type(e).__name__)
        if len(text) < 200:
            continue
        low = text.lower()
        relevant = bool(_CAREERS_HINT_RE.search(text))
        if not relevant and role_toks:
            relevant = sum(1 for t in role_toks if t in low) >= 2 and "apply" in low
        if relevant:
            return text[:max_chars]
    return ""


# ------------------------- Hunter -------------------------
class HunterClient:
    """Hunter.io client with up to 3 API keys (HUNTER_API_KEY, HUNTER_API_KEY2, HUNTER_API_KEY3).

    Each key has its own monthly quota (HUNTER_MONTHLY_CAP finder credits / HUNTER_VERIFY_MONTHLY_CAP verify credits).
    When key 1's credits finish (or it returns 401/403/429), requests fall over to backup key 2, then key 3.
    """
    BASE = "https://api.hunter.io/v2"

    def __init__(self, settings, db):
        pool_fn = getattr(settings, "hunter_key_pool", None)
        if callable(pool_fn):
            keys = list(pool_fn())
        else:
            keys = [k for k in (getattr(settings, "hunter_api_key", ""),
                                getattr(settings, "hunter_api_key2", ""),
                                getattr(settings, "hunter_api_key3", "")) if k]
        self.keys = list(dict.fromkeys(k for k in keys if k))
        self.key = self.keys[0] if self.keys else getattr(settings, "hunter_api_key", "")
        self.settings = settings
        self.db = db
        self.disabled = False
        self._disabled_keys: set[str] = set()
        self.last_error = ""

    def skip_reason(self) -> str:
        if not self.keys:
            return "no_key"
        if not self.available:
            return "disabled"
        if self.finder_cap_reached():
            return "monthly_cap"
        return ""

    def _slot(self, key: str) -> int:
        try:
            return self.keys.index(key) + 1
        except ValueError:
            return 1

    @staticmethod
    def _label(slot: int) -> str:
        return f"key#{slot}"

    def _key_usable(self, key: str) -> bool:
        return bool(key) and key not in self._disabled_keys

    def _candidates(self, kind: str, cap: float, cost: float = 1.0) -> list[tuple[int, str]]:
        """Keys in order that are usable and still under their own monthly credit cap."""
        out: list[tuple[int, str]] = []
        for k in self.keys:
            if not self._key_usable(k):
                continue
            slot = self._slot(k)
            used = float(self.db.hunter_credits_used_this_month(kind, key_slot=slot))
            if used + float(cost) <= float(cap) + 1e-9:
                out.append((slot, k))
        return out

    def _mark_dead(self, key: str):
        self._disabled_keys.add(key)
        self.disabled = not any(self._key_usable(k) for k in self.keys)

    @property
    def available(self) -> bool:
        return any(self._key_usable(k) for k in self.keys)

    def finder_cap_reached(self) -> bool:
        return not self._candidates(KEY_HUNTER_FINDER, int(self.settings.hunter_monthly_cap), 1.0)

    def _credits_left(self, kind: str, cap: float, cost: float = 1.0) -> bool:
        return bool(self._candidates(kind, cap, cost))

    def _is_credit_error(self, r) -> bool:
        if r.status_code in (402, 403):
            return True
        if r.status_code == 429:
            return True
        try:
            body = str(getattr(r, "text", "") or "").lower()
        except Exception:  # noqa: BLE001
            body = ""
        return r.status_code in (400, 401) and any(w in body for w in ("credit", "quota", "limit", "exhaust", "plan"))

    def find_email(self, first: str, last: str, domain: str, full_name: str = "") -> dict | None:
        """Hunter Email Finder — 1.0 credit, ALREADY returns verification.status (no Verifier call)."""
        domain = normalize_domain(domain)
        self.last_error = ""
        if not self.available or not domain:
            return None
        first = (first or "").strip()
        last = (last or "").strip()
        full_name = (full_name or f"{first} {last}".strip()).strip()
        if not first and not full_name:
            return None
        cap = int(self.settings.hunter_monthly_cap)
        cands = self._candidates(KEY_HUNTER_FINDER, cap, 1.0)
        if not cands:
            log.info("Hunter finder monthly cap reached on all configured keys (%d each) — not spending", cap)
            return None
        base_params = {"domain": domain}
        if first and last:
            base_params.update({"first_name": first, "last_name": last})
        else:
            base_params["full_name"] = full_name
        for slot, key in cands:
            params = dict(base_params, api_key=key)
            try:
                r = http.get(f"{self.BASE}/email-finder", params=params, timeout=20)
            except Exception as e:  # noqa: BLE001
                self.last_error = "timeout" if "timeout" in type(e).__name__.lower() else type(e).__name__
                log.warning("Hunter email-finder failed (%s): %s", self._label(slot), redact_secrets(e))
                continue
            if r.status_code in (401, 403):
                self._mark_dead(key)
                self.last_error = f"http_{r.status_code}"
                log.warning("Hunter auth/credit failed HTTP %s on %s — disabling it and trying backup key",
                            r.status_code, self._label(slot))
                continue
            if r.status_code == 429 or self._is_credit_error(r):
                self.last_error = "http_429" if r.status_code == 429 else "credits_exhausted"
                log.warning("Hunter key %s credits exhausted / rate limited (HTTP %s) — trying backup key",
                            self._label(slot), r.status_code)
                continue
            if r.status_code != 200:
                self.last_error = f"http_{r.status_code}"
                log.warning("Hunter email-finder HTTP %s on %s", r.status_code, self._label(slot))
                return None
            data = (r.json() or {}).get("data") or {}
            email = (data.get("email") or "").strip().lower()
            if email:
                self.db.hunter_credit_spend(KEY_HUNTER_FINDER, 1, key_slot=slot)
                self.key = key
                self.last_error = ""
                ver = normalize_verify_status((data.get("verification") or {}).get("status"))
                pos = str(data.get("position") or "").strip()
                return {"email": email, "score": data.get("score"), "position": pos,
                        "verification_status": ver or None}
            log.info("Hunter found no email for %s @ %s on %s (no credit charged)",
                     full_name, domain, self._label(slot))
            return None
        return None

    def domain_search(self, domain: str, limit: int = 5) -> list[dict]:
        domain = normalize_domain(domain)
        if not self.available or not domain or not getattr(self.settings, "hunter_domain_search", False):
            return []
        cap = int(self.settings.hunter_monthly_cap)
        cands = self._candidates(KEY_HUNTER_FINDER, cap, 1.0)
        if not cands:
            return []
        for slot, key in cands:
            used = float(self.db.hunter_credits_used_this_month(KEY_HUNTER_FINDER, key_slot=slot))
            remaining = int(cap - used)
            if remaining <= 0:
                continue
            lim = min(max(1, int(limit or 1)), remaining)
            try:
                r = http.get(f"{self.BASE}/domain-search", params={
                    "domain": domain, "limit": lim, "type": "personal", "api_key": key,
                }, timeout=20)
            except Exception as e:  # noqa: BLE001
                log.warning("Hunter domain-search failed (%s): %s", self._label(slot), redact_secrets(e))
                continue
            if r.status_code in (401, 403):
                self._mark_dead(key)
                log.warning("Hunter domain-search auth failed on %s — trying backup key", self._label(slot))
                continue
            if r.status_code == 429 or self._is_credit_error(r):
                log.warning("Hunter domain-search key %s exhausted/rate limited — trying backup key", self._label(slot))
                continue
            if r.status_code != 200:
                return []
            emails = ((r.json() or {}).get("data") or {}).get("emails") or []
            out = []
            for e in emails[:lim]:
                val = (e.get("value") or "").strip().lower()
                # Domain-search must return an address on THIS company's domain (providers sometimes
                # emit placeholder/example results like johndeo@domain.com)
                same_domain = (canonical_company_domain(email_domain(val)) == canonical_company_domain(domain))
                if val and not is_freemail(domain) and same_domain:
                    self.db.hunter_credit_spend(KEY_HUNTER_FINDER, 1, key_slot=slot)
                    out.append({"email": val,
                                "first": e.get("first_name") or "", "last": e.get("last_name") or "",
                                "position": e.get("position") or "", "seniority": e.get("seniority") or "",
                                "verification_status": normalize_verify_status(
                                    (e.get("verification") or {}).get("status")) or None})
            if out:
                self.key = key
            return out
        return []

    def verify(self, email: str) -> str | None:
        """0.5-credit Hunter Email Verifier fallback (only used when ZeroBounce unavailable/errors)."""
        if not self.available or not getattr(self.settings, "hunter_verify", True):
            return None
        cands = self._candidates(KEY_HUNTER_VERIFY, float(self.settings.hunter_verify_monthly_cap), 0.5)
        if not cands:
            log.info("Hunter verify monthly cap reached on all keys — skipping Hunter Verifier")
            return None
        for slot, key in cands:
            try:
                r = http.get(f"{self.BASE}/email-verifier", params={
                    "email": email, "api_key": key,
                }, timeout=20)
            except Exception as e:  # noqa: BLE001
                log.warning("Hunter verify failed (%s): %s", self._label(slot), redact_secrets(e))
                continue
            if r.status_code in (401, 403):
                self._mark_dead(key)
                log.warning("Hunter verify auth failed HTTP %s on %s — trying backup key", r.status_code, self._label(slot))
                continue
            if r.status_code == 429 or self._is_credit_error(r):
                log.warning("Hunter verify key %s exhausted/rate limited — trying backup key", self._label(slot))
                continue
            if r.status_code != 200:
                return None
            status = str(((r.json() or {}).get("data") or {}).get("status", "")).lower().strip()
            if status:
                self.db.hunter_credit_spend(KEY_HUNTER_VERIFY, 0.5, key_slot=slot)
                self.key = key
                return normalize_verify_status(status)
            return None
        return None


# ------------------------- Datagma -------------------------
def _iter_dicts(node, depth: int = 0):
    """Breadth/depth walk of small JSON response dicts (bounded) for defensive field extraction."""
    if depth > 4:
        return
    if isinstance(node, dict):
        yield node
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from _iter_dicts(v, depth + 1)
    elif isinstance(node, list):
        for item in node[:20]:
            if isinstance(item, (dict, list)):
                yield from _iter_dicts(item, depth + 1)


class DatagmaClient:
    """Datagma `/v6/findEmail` secondary email finder — strictly behind Hunter Email Finder."""

    FIND_URL = "https://gateway.datagma.net/api/ingress/v6/findEmail"
    # Live-verified 2026-12-26: legacy /v1/getCredit returns HTTP 404 {"code":5,"message":"Not Found"};
    # account/credit balance now lives on GET /v1/mine?apiId=... -> {"currentCredit": "99", ...}.
    # Datagma apiIds can legitimately be short (8 chars) — never validate by length.
    CREDIT_URL = "https://gateway.datagma.net/api/ingress/v1/mine"

    def __init__(self, settings, db):
        self.key = getattr(settings, "datagma_api_key", "") or ""
        self.settings = settings
        self.db = db
        self.disabled = False
        self.cap = int(getattr(settings, "datagma_monthly_cap", 90) or 90)
        self.last_error = ""

    def skip_reason(self) -> str:
        if not self.key:
            return "no_key"
        if self.disabled:
            return "disabled"
        if self.cap_reached():
            return "monthly_cap"
        return ""

    @property
    def available(self) -> bool:
        return bool(self.key) and not self.disabled and not self.cap_reached()

    def cap_reached(self) -> bool:
        return self.db.datagma_credits_used_this_month() >= self.cap

    def find_email(self, full_name: str = "", domain: str = "", *, first_name: str = "",
                  last_name: str = "", company: str = "", linkedin_slug: str = "") -> dict | None:
        """GET /v6/findEmail. Returns normalized dict or None; NEVER logs apiId or full request URL.

        Credit ledger (`datagma_YYYY-MM`): +1 ONLY for verified emails; 0 for Most Probable / catch-all,
        empty/miss results, and HTTP errors.
        """
        if not self.available:
            return None
        self.last_error = ""
        first_name, last_name = (first_name or "").strip(), (last_name or "").strip()
        name = (full_name or f"{first_name} {last_name}".strip()).strip()
        if not name and not linkedin_slug:
            return None
        target_company = (domain or "").strip() or (company or "").strip()
        if target_company and domain:
            target_company = normalize_domain(target_company) or target_company
        if not target_company and not linkedin_slug:
            return None

        params = {
            "apiId": self.key,
            "fullName": name,
            "company": target_company,
            "findEmailV2Step": 3,
            "findEmailV2Country": "General",
        }
        if linkedin_slug:
            params["linkedInSlug"] = linkedin_slug

        for attempt in range(3):
            try:
                r = http.get(self.FIND_URL, params=params, timeout=25)
            except Exception as e:  # noqa: BLE001
                self.last_error = "timeout" if "timeout" in type(e).__name__.lower() else type(e).__name__
                log.warning("Datagma request failed (attempt %d): %s", attempt + 1, redact_secrets(type(e).__name__))
                if attempt < 2:
                    time.sleep(min(1.0 * (2 ** attempt), 4.0))
                    continue
                return None

            if r.status_code in (401, 403):
                self.disabled = True
                self.last_error = f"http_{r.status_code}"
                log.warning("Datagma auth failed HTTP %s — disabling Datagma for rest of run (no retry). Check DATAGMA_API_KEY.", r.status_code)
                return None
            if r.status_code == 429 or r.status_code >= 500:
                self.last_error = "http_429" if r.status_code == 429 else f"http_{r.status_code}"
                delay = min(float(getattr(r, "headers", {}).get("Retry-After", 0) or 0), 8.0) or min(1.0 * (2 ** attempt), 4.0)
                if attempt < 2:
                    log.info("Datagma HTTP %s — backing off %.1fs", r.status_code, delay)
                    time.sleep(delay)
                    continue
                log.warning("Datagma HTTP %s persisted — giving up for this lead", r.status_code)
                return None
            if r.status_code != 200:
                self.last_error = f"http_{r.status_code}"
                log.warning("Datagma findEmail HTTP %s — skipping", r.status_code)
                return None

            try:
                body = r.json()
            except Exception:  # noqa: BLE001
                self.last_error = "malformed_json"
                return None
            parsed = self._parse_find_body(body)
            if not parsed or not parsed.get("email"):
                return None  # 0 credit increment on miss

            st = parsed["email_verification_status"]
            if st == VERIFY_VALID:
                if self.db.datagma_credits_used_this_month() < self.cap:
                    self.db.datagma_credit_spend(1)
                parsed["credit_charged"] = 1
            else:
                parsed["credit_charged"] = 0  # catch-all / Most Probable -> 0 local credits
            return parsed
        return None

    @staticmethod
    def _parse_find_body(body) -> dict | None:
        """Defensive parser for ingressGetEmailV2Response (`email`, `status`, `cachAll`, `mxfound`, `smtpCheck`)
        plus nested envelopes (`data`/`result`/`emails`) and legacy status wording."""
        dicts = list(_iter_dicts(body)) or []
        raw_email = ""
        position = ""
        first_name = last_name = title = ""
        raw_status = ""
        catch_flag = False
        most_probable = False
        mxfound = None
        smtp_check = None

        email_keys = ("email", "workEmail", "work_email", "emailAddress", "email_address", "verifiedEmail")
        status_keys = ("status", "emailStatus", "email_status", "verificationStatus", "verification_status", "resultType")

        for d in dicts:
            if not raw_email:
                for k in email_keys:
                    v = d.get(k)
                    if isinstance(v, str) and v.strip():
                        raw_email = v.strip().lower()
                        break
                # Also handle bare {"emails": ["a@b.co"]} lists
                if not raw_email and isinstance(d.get("emails"), list):
                    for item in d["emails"]:
                        if isinstance(item, str) and "@" in item:
                            raw_email = item.strip().lower()
                            break
                        if isinstance(item, dict) and isinstance(item.get("email"), str):
                            raw_email = item["email"].strip().lower()
                            break
            if not raw_status:
                for k in status_keys:
                    v = d.get(k)
                    if isinstance(v, str) and v.strip():
                        raw_status = v.strip()
                        break
                ver = d.get("verification")
                if not raw_status and isinstance(ver, dict) and isinstance(ver.get("status"), str):
                    raw_status = ver["status"].strip()
            for ck in ("cachAll", "catchAll", "catch_all", "catchall", "isCatchAll", "accept_all"):
                if parse_bool(d.get(ck)) is True:
                    catch_flag = True
            for mk in ("mxfound", "mxFound", "mx_found"):
                if mk in d and mxfound is None:
                    mxfound = parse_bool(d.get(mk))
            for sk in ("smtpCheck", "smtp_check", "smtpVerified"):
                if sk in d and smtp_check is None:
                    smtp_check = parse_bool(d.get(sk))
            if not position and d.get("position"):
                position = str(d.get("position"))
            if not title and d.get("title"):
                title = str(d.get("title"))
            if not first_name and d.get("first_name"):
                first_name = str(d.get("first_name"))
            if not last_name and d.get("last_name"):
                last_name = str(d.get("last_name"))

        email = clean_email_address(raw_email) if raw_email else ""
        sl = raw_status.lower()
        if "most probable" in sl or "most_probable" in sl or "mostprobable" in sl:
            most_probable = True

        is_catch = bool(most_probable or catch_flag or "catch" in sl or "accept_all" in sl or "acceptall" in sl)
        is_verified = False
        if not is_catch and sl:
            if sl in ("verified", "valid", "deliverable", "safe", "email output", "ok", "verified email"):
                is_verified = True
            elif "verified" in sl and "unverified" not in sl and "not verified" not in sl:
                is_verified = True
        if not is_catch and not is_verified and smtp_check is True and mxfound is not False and sl in ("", "ok"):
            is_verified = True

        if not email or mxfound is False:
            return None
        if is_verified:
            norm = VERIFY_VALID
        elif is_catch:
            norm = VERIFY_CATCH_ALL
        else:
            # Unknown/unverified status with an email string — never treat as sendable, never charge local cap
            return None
        return {
            "email": email, "status": norm, "email_verification_status": norm,
            "raw_status": raw_status, "most_probable": most_probable, "catch_all": is_catch,
            "mxfound": mxfound, "position": position, "title": title,
            "first_name": first_name, "last_name": last_name, "credit_charged": 0,
        }

    def get_credit(self):
        """GET /v1/mine?apiId=... -> numeric remaining credits (currentCredit) or None. Never logs apiId."""
        if not self.key or self.disabled:
            return None
        try:
            r = http.get(self.CREDIT_URL, params={"apiId": self.key}, timeout=15)
        except Exception as e:  # noqa: BLE001
            log.info("Datagma /v1/mine balance check failed: %s", type(e).__name__)
            return None
        if r.status_code in (401, 403):
            self.disabled = True
            log.warning("Datagma /v1/mine HTTP %s — invalid or unauthorized DATAGMA_API_KEY (disabled).", r.status_code)
            return None
        if r.status_code != 200:
            log.info("Datagma /v1/mine HTTP %s", r.status_code)
            return None
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = (getattr(r, "text", "") or "").strip()
        if isinstance(body, (int, float)):
            return body
        if isinstance(body, str):
            try:
                return float(body) if "." in body else int(body)
            except ValueError:
                return None
        for d in _iter_dicts(body):
            for k in ("currentCredit", "current_credit", "credits", "credit", "balance", "remainingCredit", "remainingCredits"):
                if k in d and d[k] is not None:
                    try:
                        val = float(str(d[k]).strip())
                        return int(val) if val.is_integer() else val
                    except (ValueError, TypeError):
                        continue
        return None

    credit_balance = get_credit


# ------------------------- ZeroBounce -------------------------
def _parse_zb_credits(body) -> int | float | None:
    if not isinstance(body, dict) or "Credits" not in body:
        return None
    try:
        val = float(body["Credits"])
        return int(val) if val.is_integer() else val
    except (TypeError, ValueError):
        return None


class ZeroBounceClient:
    """ZeroBounce `/v2/validate` primary verifier. POST form body ONLY (api_key NEVER in URL)."""

    def __init__(self, settings, db):
        self.key = getattr(settings, "zerobounce_api_key", "") or ""
        self.settings = settings
        self.db = db
        self.base = (getattr(settings, "zerobounce_base_url", "") or "https://api.zerobounce.net").strip().rstrip("/")
        self.cap = int(getattr(settings, "zerobounce_monthly_cap", 95) or 95)
        self.disabled = False
        self.throttled = False

    @property
    def headers(self) -> dict:
        return {"Content-Type": "application/x-www-form-urlencoded"}

    @property
    def available(self) -> bool:
        return bool(self.key) and not self.disabled and not self.throttled and not self.cap_reached()

    def cap_reached(self) -> bool:
        return self.db.zerobounce_credits_used_this_month() >= self.cap

    def validate(self, email: str) -> dict | None:
        """POST /v2/validate. Returns dict with normalized status, or None to trigger Hunter Verifier fallback.

        Credits: +1 for every non-`unknown` response; 0 for `unknown` or HTTP/transport errors.
        """
        email = (email or "").strip().lower()
        if not self.available or "@" not in email:
            return None

        for attempt in range(2):
            try:
                r = http.post(
                    f"{self.base}/v2/validate",
                    data={
                        "api_key": self.key, "email": email, "timeout": 15,
                        "activity_data": "false", "verify_plus": "false",
                    },
                    headers=self.headers,
                    timeout=25,
                )
            except Exception as e:  # noqa: BLE001
                log.warning("ZeroBounce validate request failed: %s", redact_secrets(type(e).__name__))
                return None

            if r.status_code in (401, 403):
                self.disabled = True
                log.warning("ZeroBounce auth HTTP %s — disabling ZeroBounce for rest of run (no retry).", r.status_code)
                return None
            if r.status_code == 429:
                delay = min(3.0, float(getattr(r, "headers", {}).get("Retry-After", 1.5) or 1.5))
                log.info("ZeroBounce HTTP 429 — backoff %.1fs", delay)
                time.sleep(delay)
                if attempt == 0:
                    continue
                self.throttled = True  # stop hitting ZeroBounce for the rest of this run
                log.warning("ZeroBounce throttled repeatedly (429) — pausing ZeroBounce for rest of run")
                return None
            if r.status_code != 200:
                # 400/404/405/500/520/524 etc.: log sanitized status only and fall back to Hunter Verifier cleanly
                log.warning("ZeroBounce validate HTTP %s — falling back to Hunter Verifier if available", r.status_code)
                return None

            try:
                body = r.json()
            except Exception:  # noqa: BLE001
                return None
            if not isinstance(body, dict):
                return None

            err_txt = str(body.get("error") or body.get("message") or "").lower()
            raw_st = str(body.get("status") or "").strip().lower()
            credits_val = _parse_zb_credits(body)
            if (credits_val is not None and credits_val == -1) or "invalid api key" in err_txt or raw_st in ("invalid_api_key", "api_key_invalid"):
                self.disabled = True
                log.warning("ZeroBounce invalid API key reported by /v2/validate — disabling immediately (no retry).")
                return None

            if not raw_st:
                return None  # unconfigured/malformed status -> Hunter fallback, 0 credits

            sub = body.get("sub_status")
            if isinstance(sub, list):
                sub = ", ".join(str(s) for s in sub if s)
            sub_status = str(sub or "")
            catchall_flag = parse_bool(body.get("catchall_domain")) is True
            mx_flag = parse_bool(body.get("mx_found")) if "mx_found" in body else None
            role_based = "role_based" in sub_status

            # Credit accounting: +1 for every non-'unknown' response, 0 for 'unknown'
            charged = 0
            if raw_st != "unknown":
                self.db.zerobounce_credit_spend(1)
                charged = 1

            if raw_st == "unknown":
                norm = VERIFY_UNKNOWN
            elif raw_st == "catch-all" or raw_st == "catch_all" or catchall_flag:
                norm = VERIFY_CATCH_ALL
            elif raw_st == "valid":
                norm = VERIFY_VALID
            elif raw_st in ("invalid", "spamtrap", "abuse", "do_not_mail"):
                norm = raw_st
            else:
                norm = normalize_verify_status(raw_st)

            if norm in ("invalid", "spamtrap", "abuse", "do_not_mail") and sub_status:
                log.info("ZeroBounce %s for domain mailbox (%s)", norm, sub_status)

            return {
                "status": norm, "email_verification_status": norm, "raw_status": raw_st,
                "sub_status": sub_status, "catchall_domain": catchall_flag,
                "mx_found": mx_flag, "role_based": role_based,
                "email_verifier": "zerobounce", "credit_charged": charged,
            }
        return None

    def get_credits(self):
        """POST /v2/getcredits. `{"Credits": -1}` (or HTTP 401/403) disables immediately WITHOUT retry."""
        if not self.key or self.disabled:
            return None
        try:
            r = http.post(f"{self.base}/v2/getcredits", data={"api_key": self.key},
                          headers=self.headers, timeout=15)
        except Exception as e:  # noqa: BLE001
            log.info("ZeroBounce getcredits failed: %s", type(e).__name__)
            return None
        if r.status_code in (401, 403):
            self.disabled = True
            log.warning("ZeroBounce getcredits HTTP %s — invalid API key (ZeroBounce disabled).", r.status_code)
            return -1
        if r.status_code != 200:
            log.info("ZeroBounce getcredits HTTP %s", r.status_code)
            return None
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            return None
        credits = _parse_zb_credits(body)
        if credits == -1:
            self.disabled = True
            log.warning("ZeroBounce getcredits returned Credits=-1 (INVALID API KEY) — ZeroBounce disabled immediately.")
        return credits

    credit_balance = get_credits


def prospeo_verify_factory(settings):
    """Optional Prospeo adapter — completely unused unless PROSPEO_API_KEY is set."""
    if not getattr(settings, "prospeo_api_key", ""):
        return None

    def _verify(email: str) -> str | None:
        try:
            r = http.post(settings.prospeo_verify_url,
                          json={"email": email},
                          headers={"X-KEY": settings.prospeo_api_key, "Content-Type": "application/json"},
                          timeout=15)
            if r.status_code != 200:
                return None
            data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            for key_path in (("data", "status"), ("status",), ("result",), ("data", "result")):
                cur = data
                ok = True
                for k in key_path:
                    if isinstance(cur, dict) and k in cur:
                        cur = cur[k]
                    else:
                        ok = False
                        break
                if ok and isinstance(cur, str):
                    return normalize_verify_status(cur)
            return None
        except Exception as e:  # noqa: BLE001
            log.info("Prospeo verify failed: %s", type(e).__name__)
            return None

    return _verify


# ------------------------- Snov.io (fallback finder #1) -------------------------
class SnovClient:
    """Snov.io fallback email finder (OAuth client_credentials + async v2 start -> poll result).

    Enabled only when BOTH SNOV_CLIENT_ID and SNOV_CLIENT_SECRET are set. Daily cap SNOV_DAILY_CAP
    (IST date rollover). Bearer token cached in memory ~3500s (expires in 3600s) and refreshed on
    expiry or HTTP 401. Requests are paced to <= 60/min. Secrets are never logged.
    """
    BASE = "https://api.snov.io"
    TOKEN_URL = "https://api.snov.io/v1/oauth/access_token"
    START_NAME = "https://api.snov.io/v2/emails-by-domain-by-name/start"
    RESULT_NAME = "https://api.snov.io/v2/emails-by-domain-by-name/result"
    START_PROSPECTS = "https://api.snov.io/v2/domain-search/prospects/start"
    RESULT_PROSPECTS = "https://api.snov.io/v2/domain-search/prospects/result/{task_hash}"
    START_DOMAIN_EMAILS = "https://api.snov.io/v2/domain-search/domain-emails/start"
    RESULT_DOMAIN_EMAILS = "https://api.snov.io/v2/domain-search/domain-emails/result/{task_hash}"
    TOKEN_TTL_SECONDS = 3500
    MIN_REQUEST_INTERVAL = 1.0  # 60 requests per minute

    def __init__(self, settings, db):
        self.client_id = getattr(settings, "snov_client_id", "") or ""
        self.client_secret = getattr(settings, "snov_client_secret", "") or ""
        self.settings = settings
        self.db = db
        self.disabled = False
        self.cap = max(0, int(getattr(settings, "snov_daily_cap", 5) if getattr(settings, "snov_daily_cap", 5) is not None else 5))
        self.poll_attempts = max(1, int(getattr(settings, "snov_poll_attempts", 8) or 8))
        self.poll_interval = float(getattr(settings, "snov_poll_interval_seconds", 1.5) or 1.5)
        self._token = ""
        self._token_expires_at = 0.0
        self._last_request_at = 0.0
        self.last_error = ""

    def skip_reason(self) -> str:
        if not (self.client_id and self.client_secret):
            return "no_key"
        if self.disabled:
            return "disabled"
        if self.cap_reached():
            return "daily_cap"
        return ""

    @property
    def available(self) -> bool:
        return bool(self.client_id and self.client_secret) and not self.disabled and not self.cap_reached()

    def cap_reached(self) -> bool:
        return self.db.snov_daily_used() >= self.cap

    def _pace(self):
        """Respect 60 req/min: at most one request per second."""
        now = time.monotonic()
        if self._last_request_at:
            wait = self.MIN_REQUEST_INTERVAL - (now - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
        self._last_request_at = time.monotonic()

    @staticmethod
    def _retry_after(r, default: float = 2.0) -> float:
        try:
            val = float(getattr(r, "headers", {}).get("Retry-After", default) or default)
        except (TypeError, ValueError):
            val = default
        return max(0.0, min(val, 15.0))

    def _get_token(self, force_refresh: bool = False) -> str:
        """POST /v1/oauth/access_token. Cached in memory ~3500s; refreshed on expiry or 401."""
        now = time.monotonic()
        if not force_refresh and self._token and now < self._token_expires_at:
            return self._token
        self._pace()
        try:
            r = http.post(self.TOKEN_URL, json={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }, timeout=25)
        except Exception as e:  # noqa: BLE001
            log.warning("Snov.io token request failed: %s", redact_secrets(type(e).__name__))
            return ""
        if r.status_code in (400, 401, 403):
            self.disabled = True
            log.warning("Snov.io OAuth failed HTTP %s — disabling Snov.io for rest of run. Check SNOV_CLIENT_ID / SNOV_CLIENT_SECRET.",
                        r.status_code)
            return ""
        if r.status_code != 200:
            log.warning("Snov.io OAuth HTTP %s", r.status_code)
            return ""
        try:
            body = r.json() or {}
        except Exception:  # noqa: BLE001
            return ""
        token = ""
        ttl = self.TOKEN_TTL_SECONDS
        if isinstance(body, dict):
            token = str(body.get("access_token") or (body.get("data") or {}).get("access_token") or "").strip()
            try:
                exp = int(body.get("expires_in") or (body.get("data") or {}).get("expires_in") or 3600)
                ttl = max(60, min(self.TOKEN_TTL_SECONDS, exp - 100))
            except (TypeError, ValueError):
                ttl = self.TOKEN_TTL_SECONDS
        if not token:
            return ""
        self._token = token
        self._token_expires_at = time.monotonic() + ttl
        return token

    def _request(self, method: str, url: str, *, params: dict | None = None, json_body: dict | None = None):
        """Authenticated request with one forced token refresh on HTTP 401. Returns response or None."""
        for attempt in range(2):
            token = self._get_token(force_refresh=(attempt > 0))
            if not token:
                return None
            self._pace()
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"}
            try:
                if method == "POST":
                    r = http.post(url, json=json_body or {}, headers=headers, timeout=30)
                else:
                    r = http.get(url, params=params or None, headers=headers, timeout=30)
            except Exception as e:  # noqa: BLE001
                self.last_error = "timeout" if "timeout" in type(e).__name__.lower() else type(e).__name__
                log.warning("Snov.io request failed (%s): %s", url.rsplit("/", 1)[-1], redact_secrets(type(e).__name__))
                return None
            if r.status_code == 401 and attempt == 0:
                log.info("Snov.io HTTP 401 — refreshing access token")
                self._token = ""
                self._token_expires_at = 0.0
                continue
            if r.status_code in (401, 403):
                self.disabled = True
                self.last_error = f"http_{r.status_code}"
                log.warning("Snov.io auth failed HTTP %s — disabling Snov.io for rest of run.", r.status_code)
                return None
            return r
        return None

    @staticmethod
    def _find_key(node, keys: tuple[str, ...], depth: int = 0) -> str:
        if depth > 4 or node is None:
            return ""
        if isinstance(node, dict):
            for k in keys:
                v = node.get(k)
                if isinstance(v, (str, int)) and str(v).strip():
                    return str(v).strip()
            for v in node.values():
                if isinstance(v, dict):
                    got = SnovClient._find_key(v, keys, depth + 1)
                    if got:
                        return got
        return ""

    @classmethod
    def _extract_items(cls, body) -> list[dict]:
        """Collect every email-bearing dict (or bare email string) from any Snov response envelope."""
        out: list[dict] = []
        seen: set[str] = set()

        def email_of(d: dict) -> str:
            for k in ("email", "value", "address", "emailAddress", "email_address"):
                v = d.get(k)
                if isinstance(v, str) and "@" in v and "." in v.split("@")[-1]:
                    return v.strip().lower()
            return ""

        def walk(node, depth: int = 0):
            if depth > 6 or node is None:
                return
            if isinstance(node, dict):
                em = email_of(node)
                if em:
                    if em not in seen:
                        seen.add(em)
                        out.append(node)
                    return
                # Snov name+domain results: {"people": "Ada Lovelace", "result": [{"email": ...}]}
                people_name = node.get("people") if isinstance(node.get("people"), str) else ""
                if people_name and isinstance(node.get("result"), list):
                    for child in node["result"]:
                        if isinstance(child, dict):
                            child.setdefault("people", people_name)
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        walk(v, depth + 1)
            elif isinstance(node, list):
                for it in node:
                    if isinstance(it, str) and "@" in it and "." in it.split("@")[-1]:
                        em = it.strip().lower()
                        if em not in seen:
                            seen.add(em)
                            out.append({"email": em})
                    elif isinstance(it, (dict, list)):
                        walk(it, depth + 1)

        walk(body)
        return out

    @staticmethod
    def _normalize_item(item: dict) -> dict:
        def pick(*keys: str) -> str:
            for k in keys:
                v = item.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
            return ""

        email = pick("email", "value", "address", "emailAddress", "email_address").lower()
        first = pick("first_name", "firstName", "first")
        last = pick("last_name", "lastName", "last")
        name = pick("full_name", "fullName", "name", "people")
        if not name and (first or last):
            name = f"{first} {last}".strip()
        if not first and name:
            first = name.split()[0]
        if not last and len(name.split()) > 1:
            last = name.split()[-1]
        pos = pick("position", "title", "role", "job_title")
        ver = item.get("verification")
        raw_st = ""
        if isinstance(ver, dict):
            raw_st = str(ver.get("status") or "")
        if not raw_st:
            # Snov name+domain results use smtp_status; domain-emails items have no status at all
            raw_st = pick("smtp_status", "status", "verification_status", "verificationStatus", "email_status")
        reason = pick("unknown_status_reason", "unknownStatusReason", "reason").lower()
        st = VERIFY_UNKNOWN
        if raw_st:
            sl = raw_st.lower().replace("-", "_").replace(" ", "_")
            if "catch" in sl or "catchall" in reason or "accept_all" in sl or "acceptall" in sl or "probable" in sl:
                st = VERIFY_CATCH_ALL
            elif "unverified" in sl or "not_verified" in sl or "not_found" in sl:
                st = VERIFY_UNKNOWN
            elif "invalid" in sl or "bounce" in sl or "spamtrap" in sl:
                st = VERIFY_INVALID
            elif "verified" in sl or sl in ("valid", "deliverable", "safe"):
                st = VERIFY_VALID
            else:
                st = VERIFY_UNKNOWN
        if item.get("is_valid_format") is False or item.get("is_disposable") is True or item.get("is_gibberish") is True:
            st = VERIFY_INVALID
        return {"email": email, "first": first, "last": last, "name": name,
                "position": pos, "verification_status": st or None}

    def _start_and_poll(self, start_url: str, result_url: str, payload: dict, *, result_mode: str = "query",
                        raw_body: bool = False):
        """POST start -> task_hash -> GET result until completed.

        Returns raw email item dicts (or the final response body when raw_body=True).
        Empty list/None on error/empty. 'not_enough_credits' disables Snov.io for the rest of the run.
        """
        empty = None if raw_body else []
        self.last_error = ""

        def _no_credits():
            self.disabled = True
            self.last_error = "not_enough_credits"
            log.warning("Snov.io reports not_enough_credits — disabling Snov.io for the rest of this run")

        r = self._request("POST", start_url, json_body=payload)
        if r is None:
            return empty
        if r.status_code == 429:
            delay = self._retry_after(r)
            log.info("Snov.io HTTP 429 on start — backing off %.1fs once", delay)
            time.sleep(delay)
            r = self._request("POST", start_url, json_body=payload)
            if r is None:
                return empty
        if r.status_code != 200:
            self.last_error = f"http_{r.status_code}"
            log.warning("Snov.io start HTTP %s — skipping lookup", r.status_code)
            return empty
        try:
            body = r.json() or {}
        except Exception:  # noqa: BLE001
            self.last_error = "malformed_json"
            return empty
        if self._find_key(body, ("status", "state")).lower() in ("not_enough_credits", "no_credits", "insufficient_credits"):
            _no_credits()
            return empty
        task_hash = self._find_key(body, ("task_hash", "taskHash", "hash", "task_id", "taskId"))
        if not task_hash:
            # Some responses return results inline (no async task)
            return body if raw_body else self._extract_items(body)
        items: list[dict] = []
        last_body = body
        for attempt in range(self.poll_attempts):
            if attempt:
                time.sleep(self.poll_interval)
            if result_mode == "path":
                rr = self._request("GET", result_url.format(task_hash=task_hash))
            else:
                rr = self._request("GET", result_url, params={"task_hash": task_hash})
            if rr is None:
                return last_body if raw_body else items
            if rr.status_code == 429:
                delay = self._retry_after(rr)
                log.info("Snov.io HTTP 429 on result poll — backing off %.1fs", delay)
                time.sleep(delay)
                continue
            if rr.status_code != 200:
                log.warning("Snov.io result poll HTTP %s", rr.status_code)
                return last_body if raw_body else items
            try:
                rbody = rr.json() or {}
            except Exception:  # noqa: BLE001
                return last_body if raw_body else items
            last_body = rbody
            items = self._extract_items(rbody)
            status = self._find_key(rbody, ("status", "state")).lower()
            if status in ("not_enough_credits", "no_credits", "insufficient_credits"):
                _no_credits()
                return empty
            if status in ("failed", "error", "canceled", "cancelled"):
                return empty
            if items or status in ("completed", "complete", "finished", "done", "success", "successed"):
                return rbody if raw_body else items
        return last_body if raw_body else items

    @staticmethod
    def _find_list(node, keys: tuple[str, ...], depth: int = 0):
        if depth > 4 or node is None:
            return None
        if isinstance(node, dict):
            for k in keys:
                v = node.get(k)
                if isinstance(v, list):
                    return v
            for v in node.values():
                if isinstance(v, dict):
                    got = SnovClient._find_list(v, keys, depth + 1)
                    if got is not None:
                        return got
        return None

    def _spend_lookup(self):
        if self.db.snov_daily_used() < self.cap:
            self.db.snov_daily_spend(1)

    def find_by_name(self, first: str, last: str, domain: str) -> list[dict]:
        """POST /v2/emails-by-domain-by-name/start (body: rows[]) -> poll GET .../result?task_hash=..."""
        domain = normalize_domain(domain)
        if not self.available or not domain:
            return []
        first, last = (first or "").strip(), (last or "").strip()
        if not first:
            return []
        row = {"first_name": first, "domain": domain}
        if last:
            row["last_name"] = last
        payload = {"rows": [row]}
        raw = self._start_and_poll(self.START_NAME, self.RESULT_NAME, payload, result_mode="query")
        hits = [self._normalize_item(it) for it in raw]
        hits = [h for h in hits if h["email"]]
        if any(h["verification_status"] != VERIFY_INVALID for h in hits):
            self._spend_lookup()
        return hits

    def _prospects_search(self, domain: str, limit: int) -> list[dict]:
        """Prospects search: domain-search/prospects/start -> result/{task_hash} -> per-prospect search-emails."""
        body = self._start_and_poll(self.START_PROSPECTS, self.RESULT_PROSPECTS,
                                    {"domain": domain}, result_mode="path", raw_body=True)
        prospects = self._find_list(body, ("data", "prospects", "result", "items")) or []
        out: list[dict] = []
        for p in prospects[:max(1, int(limit or 1))]:
            if not isinstance(p, dict):
                continue
            start_url = str(p.get("search_emails_start") or "").strip()
            if "/search-emails/start/" not in start_url:
                continue
            result_url = start_url.split("/search-emails/start/")[0] + "/search-emails/result/{task_hash}"
            for it in self._start_and_poll(start_url, result_url, {}, result_mode="path") or []:
                if isinstance(it, dict):
                    it = dict(it)
                    it.setdefault("first_name", p.get("first_name") or "")
                    it.setdefault("last_name", p.get("last_name") or "")
                    it.setdefault("position", p.get("position") or "")
                    out.append(it)
            if len(out) >= limit:
                break
        return out

    def domain_search(self, domain: str, limit: int = 5) -> list[dict]:
        """Domain email search (unverified emails) — ONLY used when no name is known yet.

        Tries domain-emails/start + result/{task_hash} first (returns emails directly); falls back to
        domain-search/prospects/start + per-prospect search-emails when no emails come back.
        """
        domain = normalize_domain(domain)
        if not self.available or not domain:
            return []
        lim = max(1, int(limit or 1))
        body = self._start_and_poll(self.START_DOMAIN_EMAILS, self.RESULT_DOMAIN_EMAILS,
                                    {"domain": domain}, result_mode="path", raw_body=True)
        items = self._extract_items(body or {})
        if not items:
            items = self._prospects_search(domain, lim)
        hits = [self._normalize_item(it) for it in items]
        hits = [h for h in hits if h["email"]][:lim]
        if any(h["verification_status"] != VERIFY_INVALID for h in hits):
            self._spend_lookup()
        return hits


# ------------------------- Tomba.io (fallback finder #2) -------------------------
class TombaClient:
    """Tomba.io fallback email finder. Auth via X-Tomba-Key / X-Tomba-Secret headers (never in URL).

    Enabled only when BOTH TOMBA_API_KEY and TOMBA_SECRET_KEY are set. Daily cap TOMBA_DAILY_CAP
    (IST date rollover). HTTP timeout clamped to >= 180s. Honors 429 Retry-After; an HTTP 400 with
    errors.type == 'api_key_expired' logs a rotation warning (https://app.tomba.io/api) and disables
    Tomba for the rest of the run (no retry).
    """
    BASE = "https://api.tomba.io/v1"
    ROTATE_URL = "https://app.tomba.io/api"

    def __init__(self, settings, db):
        self.key = getattr(settings, "tomba_api_key", "") or ""
        self.secret = getattr(settings, "tomba_secret_key", "") or ""
        self.settings = settings
        self.db = db
        self.disabled = False
        # Run-level breaker for persistent HTTP 429 (rate limit is not a dead key: disabled stays False)
        self.rate_limited = False
        self._rate_limit_giveups = 0
        self.cap = max(0, int(getattr(settings, "tomba_daily_cap", 2) if getattr(settings, "tomba_daily_cap", 2) is not None else 2))
        self.timeout = max(180, int(getattr(settings, "tomba_timeout_seconds", 180) or 180))
        try:
            self.min_interval = max(0.0, float(getattr(settings, "tomba_min_interval_seconds", 2.0) or 0.0))
        except (TypeError, ValueError):
            self.min_interval = 2.0
        self._last_call = 0.0
        self.last_error = ""

    def _breaker_active(self) -> bool:
        try:
            if self.db is not None and self.db.tomba_breaker_active():
                return True
        except Exception:  # noqa: BLE001
            pass
        return self.rate_limited

    def _trip_breaker(self, reason: str = "http_429"):
        self.rate_limited = True
        self.last_error = reason
        try:
            if self.db is not None:
                self.db.tomba_breaker_trip(reason)
        except Exception:  # noqa: BLE001
            pass

    def skip_reason(self) -> str:
        if not (self.key and self.secret):
            return "no_key"
        if self.disabled:
            return "disabled"
        if self._breaker_active():
            return "daily_breaker"
        if self.cap_reached():
            return "daily_cap"
        return ""

    @property
    def headers(self) -> dict:
        return {"X-Tomba-Key": self.key, "X-Tomba-Secret": self.secret, "Accept": "application/json"}

    @property
    def available(self) -> bool:
        return (bool(self.key and self.secret) and not self.disabled
                and not self._breaker_active() and not self.cap_reached())

    def cap_reached(self) -> bool:
        return self.db.tomba_daily_used() >= self.cap

    @staticmethod
    def _valid_domain(domain: str) -> bool:
        d = normalize_domain(domain or "")
        if not d or "." not in d or d.startswith("-") or d.endswith("-"):
            return False
        if is_blocked_domain(d) or is_freemail(d):
            return False
        return True

    def _pace(self):
        now = time.monotonic()
        if self._last_call and self.min_interval > 0:
            wait = self.min_interval - (now - self._last_call)
            if wait > 0:
                time.sleep(wait)
        self._last_call = time.monotonic()

    @staticmethod
    def _retry_after(r, default: float = 5.0) -> float:
        try:
            val = float(getattr(r, "headers", {}).get("Retry-After", default) or default)
        except (TypeError, ValueError):
            val = default
        return max(0.0, min(val, 60.0))

    @staticmethod
    def _is_expired_key(r) -> bool:
        if r.status_code != 400:
            return False
        body = None
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = None
        if isinstance(body, dict):
            errs = body.get("errors")
            if isinstance(errs, list):
                for e in errs:
                    if isinstance(e, dict) and str(e.get("type") or "").strip().lower() == "api_key_expired":
                        return True
            if isinstance(errs, dict) and str(errs.get("type") or "").strip().lower() == "api_key_expired":
                return True
            if "api_key_expired" in str(body).lower():
                return True
        return "api_key_expired" in str(getattr(r, "text", "") or "").lower()

    def _get(self, path: str, params: dict):
        """GET with daily 429/cap breaker + api_key_expired circuit breaker. Returns response or None.

        After the first 429 the breaker trips for the rest of the IST day (persisted in SQLite),
        so later leads/runs skip Tomba without any HTTP call until tomorrow.
        """
        if self._breaker_active():
            self.last_error = "daily_breaker"
            return None
        url = f"{self.BASE}/{path.lstrip('/')}"
        self.last_error = ""
        for attempt in range(1):
            self._pace()
            try:
                r = http.get(url, params=params, headers=self.headers, timeout=self.timeout)
            except Exception as e:  # noqa: BLE001
                self.last_error = "timeout" if "timeout" in type(e).__name__.lower() else type(e).__name__
                log.warning("Tomba request failed (%s): %s", path, redact_secrets(type(e).__name__))
                return None
            if r.status_code == 429:
                self._trip_breaker("http_429")
                log.warning("Tomba HTTP 429 on %s — daily circuit breaker OPEN; Tomba skipped until next IST day", path)
                return None
            if self._is_expired_key(r):
                self.disabled = True
                self.last_error = "api_key_expired"
                log.warning("Tomba API key EXPIRED (errors.type=api_key_expired) — rotate it at %s ; Tomba disabled for the rest of this run (no retry).",
                            self.ROTATE_URL)
                return None
            if r.status_code in (401, 403):
                self.disabled = True
                self.last_error = f"http_{r.status_code}"
                log.warning("Tomba auth failed HTTP %s — check TOMBA_API_KEY / TOMBA_SECRET_KEY (rotate at %s); Tomba disabled for the rest of this run.",
                            r.status_code, self.ROTATE_URL)
                return None
            if r.status_code != 200:
                self.last_error = f"http_{r.status_code}"
                log.warning("Tomba %s HTTP %s — skipping", path, r.status_code)
                return None
            return r
        return None

    @staticmethod
    def _normalize_data(data: dict) -> dict:
        def pick(*keys: str) -> str:
            for k in keys:
                v = data.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
            return ""

        email = pick("email", "value", "address").lower()
        first = pick("first_name", "firstName", "first")
        last = pick("last_name", "lastName", "last")
        name = pick("full_name", "fullName", "name")
        if not name and (first or last):
            name = f"{first} {last}".strip()
        if not first and name:
            first = name.split()[0]
        if not last and len(name.split()) > 1:
            last = name.split()[-1]
        pos = pick("position", "title", "role", "job_title")
        ver = data.get("verification")
        raw_st = ""
        if isinstance(ver, dict):
            raw_st = str(ver.get("status") or "")
        if not raw_st:
            raw_st = pick("status", "verification_status", "verificationStatus")
        st = VERIFY_UNKNOWN
        if raw_st:
            sl = raw_st.lower().replace("-", "_").replace(" ", "_")
            if sl in ("valid", "verified", "deliverable", "safe"):
                st = VERIFY_VALID
            elif "catch" in sl or "accept_all" in sl or "acceptall" in sl:
                st = VERIFY_CATCH_ALL
            elif "invalid" in sl or "bounce" in sl or "spamtrap" in sl or "disposable" in sl:
                st = VERIFY_INVALID
            else:
                st = VERIFY_UNKNOWN
        if data.get("accept_all") is True:
            st = VERIFY_CATCH_ALL  # catch-all domain -> never treated as a verified contact
        return {"email": email, "first": first, "last": last, "name": name,
                "position": pos, "score": data.get("score"),
                "generic": str(data.get("type") or "").strip().lower() == "generic",
                "verification_status": st or None}

    def _spend_lookup(self):
        if self.db.tomba_daily_used() < self.cap:
            self.db.tomba_daily_spend(1)
        if self.cap_reached():
            self._trip_breaker("daily_cap")
            log.warning("Tomba daily cap reached — Tomba skipped until next IST day")

    def find_email(self, first: str, last: str, domain: str) -> dict | None:
        """GET /v1/email-finder?domain=&first_name=&last_name="""
        domain = normalize_domain(domain)
        if not self.available or not self._valid_domain(domain):
            return None
        first, last = (first or "").strip(), (last or "").strip()
        if not first and not last:
            return None
        params = {"domain": domain}
        if first:
            params["first_name"] = first
        if last:
            params["last_name"] = last
        r = self._get("email-finder", params)
        if r is None:
            return None
        try:
            body = r.json() or {}
        except Exception:  # noqa: BLE001
            return None
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            return None
        hit = self._normalize_data(data)
        if not hit["email"]:
            return None
        # Tomba charges only when an address is returned with a status other than unknown
        if hit.get("verification_status") != VERIFY_UNKNOWN:
            self._spend_lookup()
        return hit

    def domain_search(self, domain: str, limit: int = 5) -> list[dict]:
        """GET /v1/domain-search — ONLY used when no named founder exists."""
        domain = normalize_domain(domain)
        if not self.available or not self._valid_domain(domain):
            return []
        lim = max(1, int(limit or 1))
        r = self._get("domain-search", {"domain": domain, "limit": lim})
        if r is None:
            return []
        try:
            body = r.json() or {}
        except Exception:  # noqa: BLE001
            return []
        data = body.get("data") if isinstance(body, dict) else None
        emails = data.get("emails") if isinstance(data, dict) else None
        if not isinstance(emails, list):
            return []
        hits = [self._normalize_data(e) for e in emails if isinstance(e, dict)]
        hits = [h for h in hits if h["email"]][:lim]
        if hits:
            self._spend_lookup()
        return hits


# ------------------------- Reoon Email Verifier (fallback verifier #3) -------------------------
def map_reoon_status(raw: str, *, mx_accepts_mail=None, is_role: bool = False,
                     is_catch_all: bool = False, score=None, mode: str = "power") -> tuple[str, str]:
    """Map a Reoon status to our normalized verify status + detail (no secrets).

    safe -> valid; invalid/disabled/disposable/inbox_full/spamtrap or mx_accepts_mail=false -> reject;
    catch_all -> catch_all; role_account -> skipped for named contacts (rejected); unknown -> inconclusive.
    """
    r = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    _mode = mode if mode in ("quick", "power") else "power"
    suffix = f" ({_mode}, score={score})" if score is not None else f" ({_mode})"
    if mx_accepts_mail is False:
        return VERIFY_INVALID, f"reoon:{r or 'unknown'} mx_accepts_mail=false{suffix}"
    if r == "role_account" or is_role:
        return VERIFY_INVALID, f"reoon:role_account (skipped for named contact){suffix}"
    if r == "safe":
        return VERIFY_VALID, f"reoon:safe{suffix}"
    if r == "catch_all" or is_catch_all:
        return VERIFY_CATCH_ALL, f"reoon:catch_all{suffix}"
    if r in ("invalid", "disabled", "disposable", "inbox_full", "spamtrap"):
        return VERIFY_INVALID, f"reoon:{r}{suffix}"
    if r == "unknown" or not r:
        return VERIFY_UNKNOWN, f"reoon:{r or 'unknown'}{suffix}"
    return VERIFY_UNKNOWN, f"reoon:{r}{suffix}"


class ReoonClient:
    """Reoon Email Verifier fallback. Mode from REOON_MODE (default 'power'; 'quick' available).

    GET https://emailverifier.reoon.com/api/v1/verify?email=&key=&mode=power|quick
    - timeout clamped to >= 90s (Power Mode can exceed 1 minute); max 5 concurrent requests.
    - daily cap REOON_DAILY_CAP per IST day; credit charged ONLY when status != 'unknown'.
    - balance check once per run: remaining_daily_credits + remaining_instant_credits; both 0 -> skip Reoon.
    - `key=` is redacted in logs/attempts (never logged, never returned in detail).
    """

    BASE = "https://emailverifier.reoon.com/api/v1"
    VERIFY_URL = f"{BASE}/verify"
    BALANCE_URL = f"{BASE}/check-account-balance/"

    def __init__(self, settings, db):
        self.key = getattr(settings, "reoon_api_key", "") or ""
        self.settings = settings
        self.db = db
        mode = str(getattr(settings, "reoon_mode", "power") or "power").strip().lower()
        self.mode = mode if mode in ("quick", "power") else "power"
        cap = getattr(settings, "reoon_daily_cap", 20)
        self.cap = max(0, int(cap if cap is not None else 20))
        self.timeout = max(90, int(getattr(settings, "reoon_timeout_seconds", 120) or 120))
        conc = max(1, min(5, int(getattr(settings, "reoon_concurrency", 5) or 5)))
        self._sem = threading.BoundedSemaphore(conc)
        self.disabled = False
        self.disabled_reason = ""
        self.last_error = ""
        self._balance_checked = False
        self.balance: dict | None = None

    @property
    def available(self) -> bool:
        return bool(self.key) and not self.disabled and not self.cap_reached()

    def cap_reached(self) -> bool:
        return self.db.reoon_daily_used() >= self.cap

    def skip_reason(self) -> str:
        if not self.key:
            return "no_key"
        if self.disabled:
            return self.disabled_reason or "disabled"
        if self.cap_reached():
            return "daily_cap"
        return ""

    def check_balance(self, force: bool = False) -> dict | None:
        """GET check-account-balance (key in query, never logged). Disables Reoon when both balances are 0."""
        if not self.key or (self.disabled and self.disabled_reason == "invalid_key"):
            return self.balance
        if self._balance_checked and not force:
            return self.balance
        self._balance_checked = True
        try:
            r = http.get(self.BALANCE_URL, params={"key": self.key}, timeout=20)
        except Exception as e:  # noqa: BLE001
            log.info("Reoon balance check failed: %s", type(e).__name__)
            return None
        if r.status_code in (401, 403):
            self.disabled = True
            self.disabled_reason = f"http_{r.status_code}"
            log.warning("Reoon balance check auth failed HTTP %s — disabling Reoon for rest of run (check REOON_API_KEY).", r.status_code)
            return None
        if r.status_code != 200:
            log.info("Reoon balance check HTTP %s", r.status_code)
            return None
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            return None
        bal: dict = {}
        for d in _iter_dicts(body):
            for k in ("remaining_daily_credits", "remaining_instant_credits", "status", "api_status"):
                if k in d and k not in bal:
                    val = d.get(k)
                    if k.endswith("credits"):
                        try:
                            val = int(float(val))
                        except (TypeError, ValueError):
                            continue
                    bal[k] = val
        if bal:
            self.balance = bal
        daily = bal.get("remaining_daily_credits")
        instant = bal.get("remaining_instant_credits")
        if daily is not None and instant is not None and daily <= 0 and instant <= 0:
            self.disabled = True
            self.disabled_reason = "balance_zero"
            log.warning("Reoon balance is 0 (remaining_daily_credits=0, remaining_instant_credits=0) — skipping Reoon for rest of run")
        return self.balance

    def verify(self, email: str) -> dict:
        """Verify one email in Power Mode. Returns {status, raw_status, detail, error, credit_charged}."""
        email = (email or "").strip().lower()
        out = {"status": VERIFY_UNKNOWN, "raw_status": "", "detail": "", "error": "", "credit_charged": 0}
        self.last_error = ""
        if not self.key:
            out["error"] = "no_key"
            self.last_error = "no_key"
            return out
        if self.disabled:
            out["error"] = self.disabled_reason or "disabled"
            self.last_error = out["error"]
            return out
        if self.cap_reached():
            out["error"] = "daily_cap"
            self.last_error = "daily_cap"
            return out
        if not self._balance_checked:
            self.check_balance()
            if self.disabled:
                out["error"] = self.disabled_reason or "disabled"
                self.last_error = out["error"]
                return out
        params = {"email": email, "key": self.key, "mode": self.mode}
        try:
            with self._sem:
                r = http.get(self.VERIFY_URL, params=params, timeout=self.timeout)
        except Exception as e:  # noqa: BLE001
            err = "timeout" if "timeout" in type(e).__name__.lower() else type(e).__name__
            self.last_error = err
            out["error"] = err
            log.warning("Reoon verify failed: %s", redact_secrets(type(e).__name__))
            return out
        if r.status_code in (401, 403, 402):
            self.disabled = True
            self.disabled_reason = f"http_{r.status_code}"
            self.last_error = self.disabled_reason
            out["error"] = self.disabled_reason
            log.warning("Reoon auth/credit failed HTTP %s — disabling Reoon for rest of run (check REOON_API_KEY).", r.status_code)
            return out
        if r.status_code == 429:
            self.last_error = "http_429"
            out["error"] = "http_429"
            log.info("Reoon HTTP 429 — skipping for this lead (no retry)")
            return out
        if r.status_code != 200:
            self.last_error = f"http_{r.status_code}"
            out["error"] = self.last_error
            log.warning("Reoon verify HTTP %s — skipping for this lead", r.status_code)
            return out
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            self.last_error = "malformed_json"
            out["error"] = "malformed_json"
            return out
        if not isinstance(body, dict):
            self.last_error = "malformed_json"
            out["error"] = "malformed_json"
            return out
        api_status = str(body.get("api_status") or "").strip().lower()
        if api_status in ("error", "failed"):
            msg = redact_secrets(str(body.get("message") or body.get("error") or "api_error"))
            low = msg.lower()
            if "key" in low or "auth" in low or "unauthor" in low:
                self.disabled = True
                self.disabled_reason = "invalid_key"
                self.last_error = "invalid_key"
                out["error"] = "invalid_key"
                log.warning("Reoon reports an invalid API key — disabling Reoon for rest of run.")
            else:
                self.last_error = msg[:80]
                out["error"] = msg[:80]
            return out
        raw = str(body.get("status") or "").strip().lower()
        if not raw:
            self.last_error = "empty_status"
            out["error"] = "empty_status"
            return out
        mx_ok = parse_bool(body.get("mx_accepts_mail")) if "mx_accepts_mail" in body else None
        is_role = parse_bool(body.get("is_role_account")) is True
        is_catch = parse_bool(body.get("is_catch_all")) is True
        mapped, detail = map_reoon_status(raw, mx_accepts_mail=mx_ok, is_role=is_role,
                                          is_catch_all=is_catch, score=body.get("overall_score"),
                                          mode=self.mode)
        out.update({"status": mapped, "raw_status": raw, "detail": detail, "error": ""})
        if raw != "unknown":
            if self.db.reoon_daily_used() < self.cap:
                self.db.reoon_daily_spend(1)
            out["credit_charged"] = 1
        return out


# ------------------------- SalesQL MCP (fallback finder #5 + fallback verifier #2) -------------------------
def _map_salesql_status(raw: str) -> str:
    s = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not s:
        return VERIFY_UNKNOWN
    if s in ("valid", "verified", "deliverable", "safe", "ok", "good"):
        return VERIFY_VALID
    if "catch" in s or "accept_all" in s or "acceptall" in s:
        return VERIFY_CATCH_ALL
    if any(k in s for k in ("invalid", "bounce", "undeliverable", "disposable", "spam", "bad", "rejected", "not_valid")):
        return VERIFY_INVALID
    return VERIFY_UNKNOWN


def _salesql_title_priority(title: str) -> int:
    """SalesQL ranking: CTO/Tech Co-founder -> VP/Head Eng -> Founding/Eng Manager -> CEO/Founder -> Tech Recruiter -> COO/Ops."""
    t = (title or "").lower()
    rules = (
        (0, ("cto", "chief technology", "chief technical", "technical co-founder", "technical cofounder", "technical founder")),
        (1, ("vp", "vice president", "head of engineering", "head of eng", "head of technology", "head of tech")),
        (2, ("founding engineer", "engineering manager", "eng manager", "lead engineer", "engineering lead")),
        (3, ("ceo", "chief executive", "founder", "co-founder", "cofounder")),
        (4, ("tech recruiter", "technical recruiter", "recruiter", "talent", "human resources",
             "hr manager", "hr executive", "hr lead", "hr business", "people ops", "people operations")),
        (5, ("coo", "chief operating", "operations", "ops")),
    )
    for prio, keys in rules:
        if any(k in t for k in keys):
            return prio
    return 6


class SalesQLMCPClient:
    """SalesQL official MCP server client (Streamable HTTP, JSON-RPC 2.0, Bearer auth).

    - `initialize` + `tools/list` once per run; tool argument names come from each tool's `inputSchema`.
    - `get_account_status` once per run (free) -> logs plan/credits; disables enrichment / verification
      independently when that pool's balance is 0.
    - Run-level circuit breaker on 401/403/402, missing MCP scope, api_key_expired, balance<=0, hard 429.
    - Per-lead skip on transient 5xx / timeout / 404 / 451 / NOT_FOUND.
    - 10 req/min pacing + 429 Retry-After backoff (free tier resets 00:00 UTC / 05:30 IST).
    - Bearer key is never logged or stored in attempts (redacted).
    """

    PROTOCOL_VERSION = "2025-03-26"
    MIN_REQUEST_INTERVAL = 6.0  # 10 requests/minute on Free
    SCOPES = ("account:read", "search:read", "enrich:emails", "enrich:phones", "verify:verify")

    def __init__(self, settings, db):
        self.url = (getattr(settings, "salesql_mcp_url", "") or "https://mcp.salesql.com/mcp").strip()
        self.keys = []
        for k in (getattr(settings, "salesql_mcp_key", ""), getattr(settings, "salesql_backup_mcp_key", "")):
            k = (k or "").strip()
            if k and k not in self.keys:
                self.keys.append(k)
        self._key_idx = 0
        self.key = self.keys[0] if self.keys else ""
        self.settings = settings
        self.db = db
        self.disabled = False              # run-level circuit breaker
        self.breaker_reason = ""
        self.enrichment_disabled = False   # independent balance-0 flags
        self.verification_disabled = False
        cap = getattr(settings, "salesql_daily_cap", 5)
        self.cap = max(0, int(cap if cap is not None else 5))
        vcap = getattr(settings, "salesql_verify_daily_cap", 10)
        self.verify_cap = max(0, int(vcap if vcap is not None else 10))
        self._initialized = False
        self._session_id = ""
        self._tools: dict[str, dict] = {}
        self._status_loaded = False
        self.account: dict = {}
        self._next_id = 0
        self._last_request_at = 0.0
        self.last_error = ""

    # ---- availability ----
    def cap_reached(self) -> bool:
        return self.db.salesql_daily_used() >= self.cap

    def verify_cap_reached(self) -> bool:
        return self.db.salesql_verify_daily_used() >= self.verify_cap

    @property
    def available(self) -> bool:
        return bool(self.key) and not self.disabled and not self.enrichment_disabled and not self.cap_reached()

    @property
    def verify_available(self) -> bool:
        return bool(self.key) and not self.disabled and not self.verification_disabled and not self.verify_cap_reached()

    def skip_reason(self) -> str:
        if not self.key:
            return "no_key"
        if self.disabled:
            return f"circuit_open:{self.breaker_reason}" if self.breaker_reason else "circuit_open"
        if self.enrichment_disabled:
            return "balance_zero"
        if self.cap_reached():
            return "daily_cap"
        return ""

    def verify_skip_reason(self) -> str:
        if not self.key:
            return "no_key"
        if self.disabled:
            return f"circuit_open:{self.breaker_reason}" if self.breaker_reason else "circuit_open"
        if self.verification_disabled:
            return "balance_zero"
        if self.verify_cap_reached():
            return "daily_cap"
        return ""

    def _switch_key(self, reason: str) -> bool:
        """Rotate to the backup SalesQL MCP key (if any) after auth/credits/scope failure."""
        if len(self.keys) <= 1 or self._key_idx + 1 >= len(self.keys):
            return False
        self._key_idx += 1
        self.key = self.keys[self._key_idx]
        self.disabled = False
        self.breaker_reason = ""
        self.enrichment_disabled = False
        self.verification_disabled = False
        self._initialized = False
        self._session_id = ""
        self._tools = {}
        self._status_loaded = False
        self.account = {}
        self.last_error = ""
        log.warning("SalesQL MCP switching to backup key #%d after %s", self._key_idx + 1, reason)
        return True

    def _breaker(self, reason: str):
        if self._switch_key(reason):
            return
        self.disabled = True
        self.breaker_reason = reason
        self.last_error = reason
        log.warning("SalesQL MCP circuit breaker OPEN (%s) — SalesQL disabled for rest of run.", reason)

    # ---- HTTP / JSON-RPC plumbing ----
    def _headers(self) -> dict:
        h = {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    def _pace(self):
        now = time.monotonic()
        if self._last_request_at:
            wait = self.MIN_REQUEST_INTERVAL - (now - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
        self._last_request_at = time.monotonic()

    @staticmethod
    def _retry_after(r, default: float = 10.0) -> float:
        try:
            val = float(getattr(r, "headers", {}).get("Retry-After", default) or default)
        except (TypeError, ValueError):
            val = default
        return max(0.0, min(val, 60.0))

    @staticmethod
    def _body_text(r) -> str:
        txt = str(getattr(r, "text", "") or "")
        try:
            j = r.json()
            if j:
                txt += " " + json.dumps(j, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass
        return txt

    @classmethod
    def _missing_scope(cls, text: str) -> str:
        low = (text or "").lower()
        m = re.search(r"lacks a required scope[^a-z0-9:]*([a-z][a-z0-9_]*:[a-z0-9_]+)", low)
        if m:
            return m.group(1)
        for sc in cls.SCOPES:
            if sc in low:
                return sc
        return "unknown"

    def _disable_credits(self, tool: str = ""):
        if self._switch_key("insufficient_credits"):
            return
        t = (tool or "").lower()
        if t.startswith("verify"):
            self.verification_disabled = True
            log.warning("SalesQL MCP verification credits exhausted — disabling SalesQL verification for rest of run.")
        elif t.startswith("enrich") or t in ("search_people", "search_organizations", "lookup", "get_account_status"):
            self.enrichment_disabled = True
            log.warning("SalesQL MCP enrichment credits exhausted — disabling SalesQL enrichment for rest of run.")
        else:
            self.enrichment_disabled = True
            self.verification_disabled = True
            log.warning("SalesQL MCP reports insufficient credits — disabling SalesQL for rest of run.")

    def _classify_error(self, message: str, code: str = "", tool: str = "") -> str:
        low = (message or "").lower()
        if "lacks a required scope" in low or ("scope" in low and ("lacks" in low or "missing" in low)):
            scope = self._missing_scope(message)
            self._breaker(f"missing_scope:{scope}")
            return f"missing_scope:{scope}"
        if "api_key_expired" in low or ("key" in low and "expired" in low):
            self._breaker("api_key_expired")
            return "api_key_expired"
        if "insufficient credits" in low or "no credits" in low or "credit balance" in low or "credits exhausted" in low or "out of credits" in low:
            self._disable_credits(tool)
            return "insufficient_credits"
        if "unauthorized" in low or "invalid api key" in low or "invalid token" in low or "authentication" in low:
            self._breaker("http_401")
            return "http_401"
        if "not found" in low or "no results" in low or "no match" in low or "no_matches" in low:
            return "not_found"
        if code:
            return f"error:{code}"
        return f"error:{(message or 'tool_error')[:80]}"

    @staticmethod
    def _parse_body(r) -> list:
        ctype = str((getattr(r, "headers", {}) or {}).get("content-type", "") or "").lower()
        text = str(getattr(r, "text", "") or "")
        stripped = text.lstrip()
        if "text/event-stream" in ctype or stripped.startswith(("event:", "data:")):
            msgs = []
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if not payload or payload == "[DONE]":
                        continue
                    try:
                        msgs.append(json.loads(payload))
                    except Exception:  # noqa: BLE001
                        continue
            return msgs
        if stripped:
            try:
                body = json.loads(stripped)
            except Exception:  # noqa: BLE001
                try:
                    body = r.json()
                except Exception:
                    return []
        else:
            try:
                body = r.json()
            except Exception:
                return []
        if isinstance(body, list):
            return body
        return [body] if body is not None else []

    def _rpc(self, method: str, params: dict | None = None, *, notification: bool = False):
        """Send one JSON-RPC message. Returns (result_dict_or_None, error_str)."""
        if self.disabled:
            return None, f"circuit_open:{self.breaker_reason}" if self.breaker_reason else "circuit_open"
        for attempt in range(2):
            self._pace()
            msg: dict = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                msg["params"] = params
            if not notification:
                self._next_id += 1
                msg["id"] = self._next_id
            try:
                r = http.post(self.url, json=msg, headers=self._headers(), timeout=45)
            except Exception as e:  # noqa: BLE001
                err = "timeout" if "timeout" in type(e).__name__.lower() else type(e).__name__
                self.last_error = err
                log.warning("SalesQL MCP %s request failed: %s", method, redact_secrets(type(e).__name__))
                return None, err
            hdrs = getattr(r, "headers", {}) or {}
            sid = hdrs.get("mcp-session-id") or hdrs.get("Mcp-Session-Id")
            if sid:
                self._session_id = str(sid)
            if r.status_code == 429:
                delay = self._retry_after(r)
                if attempt == 0:
                    log.info("SalesQL MCP HTTP 429 on %s — backing off %.1fs (10 req/min free tier)", method, delay)
                    time.sleep(delay)
                    continue
                self._breaker("hard_429")
                return None, "http_429"
            if r.status_code in (400, 401, 402, 403):
                text = self._body_text(r)
                low = text.lower()
                if "lacks a required scope" in low or ("scope" in low and "lacks" in low):
                    scope = self._missing_scope(text)
                    self._breaker(f"missing_scope:{scope}")
                    return None, f"missing_scope:{scope}"
                if "api_key_expired" in low:
                    self._breaker("api_key_expired")
                    return None, "api_key_expired"
                if "insufficient credits" in low or "no credits" in low or "credit balance" in low:
                    self._disable_credits(params.get("name") if isinstance(params, dict) else "")
                    return None, "insufficient_credits"
                if r.status_code in (401, 402, 403):
                    self._breaker(f"http_{r.status_code}")
                    return None, f"http_{r.status_code}"
                self.last_error = "http_400"
                log.warning("SalesQL MCP %s HTTP 400 — skipping for this lead", method)
                return None, "http_400"
            if r.status_code == 404 and method != "initialize" and attempt == 0 and self._session_id:
                log.info("SalesQL MCP session expired (HTTP 404) — re-initializing once")
                self._initialized = False
                self._session_id = ""
                self._ensure_session()
                continue
            if r.status_code in (404, 408, 451, 499) or r.status_code >= 500:
                self.last_error = f"http_{r.status_code}"
                log.warning("SalesQL MCP %s HTTP %s — skipping for this lead", method, r.status_code)
                return None, self.last_error
            if r.status_code not in (200, 202, 204):
                self.last_error = f"http_{r.status_code}"
                log.warning("SalesQL MCP %s HTTP %s — skipping for this lead", method, r.status_code)
                return None, self.last_error
            if notification:
                return {}, ""
            msgs = self._parse_body(r)
            resp = None
            for m in msgs:
                if isinstance(m, dict) and (m.get("result") is not None or m.get("error") is not None):
                    resp = m
                    if m.get("id") == msg.get("id"):
                        break
            if resp is None:
                self.last_error = "malformed_json"
                return None, "malformed_json"
            if resp.get("error"):
                err_obj = resp["error"]
                if isinstance(err_obj, dict):
                    msg_txt = str(err_obj.get("message") or "")
                    code = str(err_obj.get("code") or "")
                else:
                    msg_txt, code = str(err_obj), ""
                tool = params.get("name") if isinstance(params, dict) else ""
                return None, self._classify_error(msg_txt, code, tool or "")
            result = resp.get("result")
            return (result if isinstance(result, dict) else {"value": result}), ""
        return None, "http_429"

    # ---- MCP handshake / tools ----
    def _ensure_session(self) -> bool:
        if self._initialized:
            return True
        if self.disabled:
            return False
        init, err = self._rpc("initialize", {
            "protocolVersion": self.PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "jobautomation", "version": "1.0"},
        })
        if err or init is None:
            self.last_error = err or "init_failed"
            log.warning("SalesQL MCP initialize failed: %s", redact_secrets(err or "init_failed"))
            return False
        # notifications/initialized (no id; failures ignored)
        try:
            self._rpc("notifications/initialized", None, notification=True)
        except Exception:  # noqa: BLE001
            pass
        tools_res, err = self._rpc("tools/list", {})
        if err:
            self.last_error = err
            log.warning("SalesQL MCP tools/list failed: %s", redact_secrets(err))
            return False
        tools = (tools_res or {}).get("tools") if isinstance(tools_res, dict) else None
        self._tools = {}
        for t in tools or []:
            if isinstance(t, dict) and t.get("name"):
                self._tools[str(t["name"])] = t
        self._initialized = True
        self._load_account_status()
        return True

    def ensure_ready(self) -> bool:
        return self._ensure_session()

    @staticmethod
    def _content_text(result: dict) -> str:
        parts = []
        for c in (result.get("content") or []) if isinstance(result, dict) else []:
            if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
                parts.append(str(c["text"]))
        return "\n".join(parts)

    @classmethod
    def _tool_payload(cls, result) -> tuple[object, str]:
        """Extract structured payload from a tools/call result -> (payload, error_text)."""
        if not isinstance(result, dict):
            return None, ""
        if result.get("isError") is True:
            return None, cls._content_text(result) or str(result.get("error") or "tool_error")
        sc = result.get("structuredContent")
        if isinstance(sc, (dict, list)):
            return sc, ""
        txt = cls._content_text(result)
        if txt:
            try:
                return json.loads(txt), ""
            except Exception:  # noqa: BLE001
                return {"text": txt}, ""
        if isinstance(result.get("content"), list):
            return {"content": result["content"]}, ""
        return result, ""

    def _call_tool_raw(self, name: str, args: dict):
        result, err = self._rpc("tools/call", {"name": name, "arguments": args})
        if err:
            return None, err
        payload, err_text = self._tool_payload(result)
        if err_text:
            return None, self._classify_error(err_text, "", tool=name)
        return payload, ""

    PARAM_ALIASES = {
        "enrich_person": {"name": "full_name", "domain": "organization_domain",
                         "companydomain": "organization_domain", "company": "organization_name",
                         "organization": "organization_name"},
        "search_organizations": {"company": "name", "names": "name", "query": "name",
                                "companyname": "name"},
        "search_people": {"company": "organization_name", "organization": "organization_name"},
    }

    @staticmethod
    def _norm_key(k) -> str:
        return str(k).lower().replace("_", "")

    def _tool_args(self, name: str, wanted: dict) -> dict:
        """Build tool arguments from the live inputSchema.

        The real SalesQL MCP schema wraps every tool argument in a top-level `params` object
        (required=["params"]) and uses names like `organization_domain` / `organization_uuids`.
        Older/flat test schemas are still supported unchanged.
        """
        schema = (self._tools.get(name) or {}).get("inputSchema") or {}
        props = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(props, dict) or not props:
            return {k: v for k, v in wanted.items() if v not in (None, "", [], {})}
        aliases = self.PARAM_ALIASES.get(name, {})
        # Nested `params` wrapper (current SalesQL MCP schema)
        params_schema = props.get("params")
        if isinstance(params_schema, dict) and isinstance(params_schema.get("properties"), dict):
            inner = params_schema["properties"]
            norm = {self._norm_key(k): k for k in inner}
            out: dict = {}
            for k, v in wanted.items():
                if v in (None, "", [], {}):
                    continue
                nk = aliases.get(self._norm_key(k), self._norm_key(k))
                actual = inner_key = norm.get(nk)
                if not actual:
                    actual = k if k in inner else None
                if actual and actual not in out:
                    out[actual] = v
            return {"params": out}
        # Flat schema fallback
        norm = {self._norm_key(k): k for k in props}
        out = {}
        for k, v in wanted.items():
            if v in (None, "", [], {}):
                continue
            nk = aliases.get(self._norm_key(k), self._norm_key(k))
            actual = norm.get(nk) or (k if k in props else None)
            if actual and actual not in out:
                out[actual] = v
        return out

    def call_tool(self, name: str, arguments: dict | None = None):
        """Call an MCP tool. Returns (payload, error_str); enforces breaker/session/args."""
        if self.disabled:
            return None, f"circuit_open:{self.breaker_reason}" if self.breaker_reason else "circuit_open"
        if not self._initialized and not self._ensure_session():
            return None, self.last_error or "init_failed"
        args = self._tool_args(name, arguments or {})
        payload, err = self._call_tool_raw(name, args)
        if err:
            self.last_error = err
        return payload, err

    # ---- account status (free, once per run) ----
    def _load_account_status(self):
        if self._status_loaded:
            return
        self._status_loaded = True
        if "get_account_status" not in self._tools:
            return
        payload, err = self._call_tool_raw("get_account_status", {})
        if err or payload is None:
            log.info("SalesQL MCP get_account_status unavailable: %s", redact_secrets(err or "no_payload"))
            return
        info: dict = {}
        for d in _iter_dicts(payload):
            for k in ("plan", "plan_name", "subscription", "tier", "enrichment_credits", "enrich_credits",
                      "enrichment_credit_balance", "enrichment_balance", "enrichment_credits_remaining",
                      "credits", "verification_credits", "verify_credits", "verification_balance",
                      "verification_credits_remaining", "verifier_credits", "daily_limit", "monthly_limit",
                      "enrichment_limit", "verification_limit", "enrichment_credits_limit", "verification_credits_limit"):
                if k in d and k not in info:
                    info[k] = d.get(k)
        self.account = info
        log.info("SalesQL MCP account status: plan=%s enrichment_credits=%s verification_credits=%s",
                 info.get("plan") or info.get("plan_name") or info.get("subscription") or info.get("tier") or "unknown",
                 self._first(info, ("enrichment_credits", "enrich_credits", "enrichment_credit_balance", "enrichment_balance", "enrichment_credits_remaining", "credits")),
                 self._first(info, ("verification_credits", "verify_credits", "verification_balance", "verification_credits_remaining", "verifier_credits")))
        enr = self._num(self._first(info, ("enrichment_credits", "enrich_credits", "enrichment_credit_balance", "enrichment_balance", "enrichment_credits_remaining")))
        ver = self._num(self._first(info, ("verification_credits", "verify_credits", "verification_balance", "verification_credits_remaining", "verifier_credits")))
        if enr is not None and enr <= 0:
            self.enrichment_disabled = True
            log.warning("SalesQL MCP enrichment balance is 0 — enrichment disabled for rest of run (verification unaffected).")
        if ver is not None and ver <= 0:
            self.verification_disabled = True
            log.warning("SalesQL MCP verification balance is 0 — verification disabled for rest of run (enrichment unaffected).")

    @staticmethod
    def _first(d: dict, keys: tuple[str, ...]):
        for k in keys:
            if k in d and d[k] is not None:
                return d[k]
        return None

    @staticmethod
    def _num(v):
        try:
            return float(str(v).strip())
        except (TypeError, ValueError):
            return None

    def get_account_status(self) -> dict:
        if not self._initialized:
            self._ensure_session()
        return self.account

    # ---- tool wrappers ----
    def search_organizations(self, domain: str, company: str = ""):
        q = company or domain
        return self.call_tool("search_organizations", {
            "name": [q] if q else [], "company_domain": domain, "company_name": q,
            "query": q, "limit": 5, "page_size": 20,
        })

    def search_people(self, domain: str, company: str = "", organization: str = "",
                      organization_uuids: list[str] | None = None,
                      full_names: list[str] | None = None):
        return self.call_tool("search_people", {
            "company_domain": domain, "organization_name": organization or company or domain,
            "organization_uuids": list(organization_uuids) if organization_uuids else None,
            "full_names": list(full_names) if full_names else None,
            "limit": 10, "page_size": 20,
        })

    def enrich_person(self, *, linkedin_url: str = "", name: str = "", first_name: str = "",
                      last_name: str = "", domain: str = "", company: str = ""):
        wanted = {
            "linkedin_url": linkedin_url, "name": name, "full_name": name,
            "first_name": first_name, "last_name": last_name,
            "domain": domain, "company_domain": domain, "company": company or domain,
        }
        return self.call_tool("enrich_person", wanted)

    def verify_email(self, email: str) -> dict:
        """SalesQL MCP `verify_email` (1 verification credit from the separate pool)."""
        out = {"status": VERIFY_UNKNOWN, "raw_status": "", "detail": "", "error": "", "credit_charged": 0}
        email = (email or "").strip().lower()
        if not email:
            out["error"] = "empty_email"
            return out
        if not self.verify_available:
            out["error"] = self.verify_skip_reason() or "unavailable"
            return out
        if not self._initialized and not self.ensure_ready():
            out["error"] = self.last_error or self.breaker_reason or "init_failed"
            return out
        if not self.verify_available:
            # get_account_status may have disabled verification independently (balance 0) or tripped the breaker
            out["error"] = self.verify_skip_reason() or "unavailable"
            return out
        payload, err = self.call_tool("verify_email", {"email": email})
        if err:
            out["error"] = err
            return out
        if payload is None:
            out["error"] = "empty_result"
            return out
        if self.db.salesql_verify_daily_used() < self.verify_cap:
            self.db.salesql_verify_daily_spend(1)
            out["credit_charged"] = 1
        raw = ""
        valid_flag = None
        for d in _iter_dicts(payload):
            for k in ("status", "result", "verification_status", "email_status", "state", "verdict"):
                v = d.get(k)
                if isinstance(v, str) and v.strip():
                    raw = v.strip().lower()
                    break
            if raw:
                break
            if valid_flag is None and isinstance(d.get("valid"), bool):
                valid_flag = d.get("valid")
            if valid_flag is None and isinstance(d.get("is_valid"), bool):
                valid_flag = d.get("is_valid")
        if not raw and valid_flag is not None:
            raw = "valid" if valid_flag else "invalid"
        mapped = _map_salesql_status(raw)
        detail = f"salesql:{raw or 'unknown'}"
        if mapped == VERIFY_VALID:
            detail = f"salesql:{raw} (valid)"
        out.update({"status": mapped, "raw_status": raw, "detail": detail})
        return out

    # ---- payload parsers ----
    @staticmethod
    def pick_organization(payload) -> str:
        """Extract an organization name/id hint from search_organizations payload."""
        if not payload:
            return ""
        for d in _iter_dicts(payload):
            for k in ("uuid", "organization_uuid", "name", "organization_name", "company_name", "organization", "company", "id"):
                v = d.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        return ""

    @staticmethod
    def pick_organization_match(payload, domain: str = "", company: str = "") -> dict:
        """Pick the best matching organization result -> {'uuid': ..., 'name': ...}."""
        best = None
        want_domain = normalize_domain(domain or "")
        want_name = (company or "").strip().lower()
        for d in _iter_dicts(payload or {}):
            uuid = str(d.get("uuid") or d.get("organization_uuid") or d.get("id") or "").strip()
            name = str(d.get("name") or d.get("organization_name") or d.get("company_name") or "").strip()
            wd = str(d.get("website_domain") or d.get("domain") or "").strip()
            if not uuid and not name:
                continue
            score = 0
            if want_domain and wd and normalize_domain(wd) == want_domain:
                score += 10
            if want_name and name and name.lower() == want_name:
                score += 5
            if best is None or score > best[0]:
                best = (score, uuid, name)
        if not best:
            return {"uuid": "", "name": ""}
        return {"uuid": best[1], "name": best[2]}

    @staticmethod
    def parse_people(payload) -> list[dict]:
        """Extract people dicts ({name, linkedin_url, title, email}) from search_people payload."""
        out: list[dict] = []
        if not payload:
            return out

        def _cand(d: dict) -> dict | None:
            name = str(d.get("name") or d.get("full_name") or d.get("fullName") or
                       f"{d.get('first_name', '')} {d.get('last_name', '')}".strip()).strip()
            li = str(d.get("linkedin_url") or d.get("linkedinUrl") or d.get("linkedin") or
                     d.get("profile_url") or d.get("profileUrl") or "").strip()
            title = str(d.get("title") or d.get("position") or d.get("headline") or
                        d.get("job_title") or d.get("role") or "").strip()
            email = str(d.get("email") or d.get("work_email") or d.get("obfuscated_email") or
                        d.get("email_obfuscated") or "").strip().lower()
            if "@" not in email or "*" in email:
                email = ""
            if not name and not li:
                return None
            if not (li or title or email or d.get("first_name") or d.get("last_name")):
                return None
            return {"name": name, "linkedin_url": li, "title": title, "email": email}

        for d in _iter_dicts(payload):
            c = _cand(d)
            if c:
                out.append(c)
        # dedupe by linkedin_url or lowercase name
        seen, uniq = set(), []
        for c in out:
            key = (c["linkedin_url"].lower().split("?")[0].rstrip("/")) or c["name"].lower()
            if not key or key in seen:
                continue
            seen.add(key)
            uniq.append(c)
        return uniq

    @staticmethod
    def parse_enriched_person(payload, cand: dict | None = None) -> dict | None:
        """Extract a normalized finder hit from enrich_person payload (email + verification status)."""
        cand = cand or {}
        if not payload:
            return None
        email = raw_status = linkedin_url = name = title = ""
        for d in _iter_dicts(payload):
            if not email:
                for k in ("email", "work_email", "email_address", "professional_email", "value"):
                    v = d.get(k)
                    if isinstance(v, str) and "@" in v and "." in v.split("@")[-1] and "*" not in v:
                        email = v.strip().lower()
                        break
            if not raw_status:
                for k in ("email_status", "status", "verification_status", "email_verification_status"):
                    v = d.get(k)
                    if isinstance(v, str) and v.strip():
                        raw_status = v.strip().lower()
                        break
                if not raw_status:
                    ver = d.get("verification")
                    if isinstance(ver, dict):
                        v = ver.get("status") or ver.get("result")
                        if isinstance(v, str) and v.strip():
                            raw_status = v.strip().lower()
            if not linkedin_url:
                for k in ("linkedin_url", "linkedinUrl", "linkedin", "profile_url"):
                    v = d.get(k)
                    if isinstance(v, str) and "linkedin.com" in v.lower():
                        linkedin_url = v.strip()
                        break
            if not name:
                for k in ("full_name", "fullName", "name"):
                    v = d.get(k)
                    if isinstance(v, str) and v.strip():
                        name = v.strip()
                        break
            if not title:
                for k in ("title", "position", "headline", "job_title"):
                    v = d.get(k)
                    if isinstance(v, str) and v.strip():
                        title = v.strip()
                        break
        if not email:
            return None
        nm = name or str(cand.get("name") or "")
        parts = nm.split()
        vs = _map_salesql_status(raw_status)
        return {
            "email": email,
            "first": parts[0] if parts else "",
            "last": parts[-1] if len(parts) > 1 else "",
            "name": nm,
            "position": title or str(cand.get("title") or ""),
            "role": (title or str(cand.get("title") or "")).lower() or "unknown",
            "linkedin_url": linkedin_url or str(cand.get("linkedin_url") or ""),
            "verification_status": vs or None,
        }


# ------------------------- Enricher waterfall -------------------------
_KNOWN_PROVIDERS = {"post_inline", "site_inline", "hunter", "datagma", "snov", "tomba", "salesql", "pattern", "manual"}


def _leadgen_extract_email(data) -> str:
    """Pull the first directly usable (unmasked, non-token) email out of a leadgen search payload."""
    if not isinstance(data, dict):
        return ""

    def _walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                lk = str(k).lower()
                if lk in ("email", "email_address", "work_email") and isinstance(v, str):
                    v = v.strip().lower()
                    if "@" in v and "*" not in v and "token" not in lk:
                        return v
                found = _walk(v)
                if found:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = _walk(item)
                if found:
                    return found
        return ""

    return _walk(data)


class Enricher:
    def __init__(self, settings, db, gemini: GeminiClient | None = None):
        self.settings = settings
        self.db = db
        self.hunter = HunterClient(settings, db)
        self.datagma = DatagmaClient(settings, db)
        self.snov = SnovClient(settings, db)
        self.tomba = TombaClient(settings, db)
        self.salesql = SalesQLMCPClient(settings, db)
        self.reoon = ReoonClient(settings, db)
        self.zerobounce = ZeroBounceClient(settings, db)
        self.prospeo_verify = prospeo_verify_factory(settings)
        self.gemini = gemini or GeminiClient(settings)
        self._finder_attempts: list[dict] = []
        self._verifier_attempts: list[dict] = []

    # ---- audit trail helpers: [{provider, outcome, error_code_or_reason}] ----
    def _note_finder(self, provider: str, outcome: str, reason: str = ""):
        """Record/merge one finder-provider attempt (one entry per provider per lead; never downgrade accepted)."""
        entries = self._finder_attempts
        reason_s = str(reason or "")[:160]
        for e in entries:
            if e.get("provider") == provider:
                if e.get("outcome") in ("accepted", "cache_hit"):
                    return
                e["outcome"] = outcome
                e["error_code_or_reason"] = reason_s
                return
        entries.append({"provider": provider, "outcome": outcome, "error_code_or_reason": reason_s})

    def _note_verifier(self, provider: str, outcome: str, reason: str = ""):
        self._verifier_attempts.append({"provider": provider, "outcome": outcome,
                                        "error_code_or_reason": str(reason or "")[:160]})

    def _zb_skip_reason(self) -> str:
        zb = self.zerobounce
        if not zb.key:
            return "no_key"
        if zb.disabled:
            return "disabled"
        if zb.throttled:
            return "throttled_429"
        if zb.cap_reached():
            return "monthly_cap"
        return "unavailable"

    def _verify_with_meta(self, email: str) -> tuple[str, str, str]:
        """Returns (status, detail, email_verifier). SQLite cache first; strict fail-through verifier waterfall."""
        if self.db.email_bounced(email):
            self._note_verifier("none", "rejected", "previously_bounced")
            return VERIFY_INVALID, "previously bounced address", "none"
        cached = self.db.recent_verified_email(email, getattr(self.settings, "email_verification_cache_days", 30))
        if cached is not None:
            ver_label = cached["email_verifier"] or ("hunter_finder" if cached["email_provider"] == "hunter" else "zerobounce")
            self._note_verifier(ver_label, "cache_hit", "recent_verification_cache")
            return normalize_verify_status(cached["verify_status"]), "cached recent verification (0 credits)", ver_label
        skip_reasons: dict[str, str] = {}
        zb = self.zerobounce.validate if self.zerobounce.available else None
        if zb is None:
            skip_reasons["zerobounce"] = self._zb_skip_reason()
        sq = self.salesql.verify_email if self.salesql.verify_available else None
        if sq is None:
            skip_reasons["salesql_verify"] = self.salesql.verify_skip_reason()
        rn = self.reoon.verify if self.reoon.available else None
        if rn is None:
            skip_reasons["reoon"] = self.reoon.skip_reason()
        hv = self.hunter.verify if self.hunter.available else None
        # Part A providers: MyEmailVerifier / QuickEmailVerification / Verifalia (skip cleanly when blank)
        mew_key = getattr(self.settings, "myemailverifier_api_key", "") or ""
        qev_key = getattr(self.settings, "quickemailverification_api_key", "") or ""
        ver_user = getattr(self.settings, "verifalia_user", "") or ""
        ver_pass = getattr(self.settings, "verifalia_pass", "") or ""
        mew = (lambda e: verifier_providers.myemailverifier_verify(e, mew_key, db=self.db)) if mew_key else None
        if mew is None:
            skip_reasons["myemailverifier"] = "no_key"
        qev = (lambda e: verifier_providers.quickemailverification_verify(e, qev_key, db=self.db)) if qev_key else None
        if qev is None:
            skip_reasons["quickemailverification"] = "no_key"
        verl = (lambda e: verifier_providers.verifalia_verify(e, ver_user, ver_pass, db=self.db)) if (ver_user and ver_pass) else None
        if verl is None:
            skip_reasons["verifalia"] = "no_key"
        return verify_email_detailed(
            email, self.settings, hunter_verifier=hv, prospeo_verifier=self.prospeo_verify,
            zerobounce_verifier=zb, salesql_verifier=sq, reoon_verifier=rn,
            myemail_verifier=mew, qev_verifier=qev, verifalia_verifier=verl,
            attempt_sink=self._verifier_attempts, skip_reasons=skip_reasons)

    def _verify(self, email: str, use_hunter: bool = True) -> tuple[str, str]:
        st, det, _ = self._verify_with_meta(email)
        return st, det

    def _verify_pattern_guess(self, email: str) -> tuple[str, str, str]:
        """Verify a guessed address DIRECTLY with Reoon, then Hunter verifier.

        Uses zero finder credits and does NOT call ZeroBounce/SalesQL. Returns (status, detail, verifier)."""
        rn = self.reoon
        if rn.available:
            res = rn.verify(email) or {}
            st = normalize_verify_status(res.get("status") or "")
            raw = str(res.get("raw_status") or st or "unknown")
            if st in (VERIFY_VALID, VERIFY_CATCH_ALL, VERIFY_INVALID):
                self._note_verifier("reoon",
                                    "accepted" if st == VERIFY_VALID else
                                    ("catch_all" if st == VERIFY_CATCH_ALL else "rejected"), raw)
                return st, str(res.get("detail") or f"reoon:{raw}"), "reoon"
            self._note_verifier("reoon", "error" if res.get("error") else "unknown",
                                str(res.get("error") or raw))
        hv = self.hunter.verify if (self.hunter.available and getattr(self.settings, "hunter_verify", True)) else None
        if hv is not None:
            try:
                raw = hv(email)
            except Exception:  # noqa: BLE001
                raw = None
            st = normalize_verify_status(raw) if raw else ""
            if st and st != VERIFY_UNKNOWN:
                self._note_verifier("hunter_verifier",
                                    "accepted" if st == VERIFY_VALID else
                                    ("catch_all" if st == VERIFY_CATCH_ALL else "rejected"), st)
                return st, f"hunter_verifier:{st}", "hunter_verifier"
            self._note_verifier("hunter_verifier", "error" if raw is None else "unknown",
                                "no_result" if raw is None else st)
        return VERIFY_UNKNOWN, "pattern guess: no Reoon/Hunter verifier available", "none"

    @staticmethod
    def _person_priority(p: dict) -> int:
        r = str(p.get("role") or "").lower()
        if any(k in r for k in ("founder", "co-founder", "ceo", "chief executive")):
            return 0
        if any(k in r for k in ("cto", "chief technology", "chief technical")):
            return 1
        if any(k in r for k in ("head", "vp", "engineering", "technical")):
            return 2
        if is_hr_role(r):
            return 3          # HR / recruiter / talent: searched as the 2nd contact (and fallback)
        return 4

    def _people_for_lead(self, lead) -> list[dict]:
        people: list[dict] = []
        for dm in (getattr(lead, "decision_makers", None) or []):
            if not isinstance(dm, dict):
                continue
            if str(dm.get("email") or "").strip():
                continue      # email already known (e.g. an extra HR contact recorded inline) — nothing to find
            name = str(dm.get("name") or "").strip()
            first = str(dm.get("first") or (name.split()[0] if name else "")).strip()
            last = str(dm.get("last") or (name.split()[-1] if len(name.split()) > 1 else "")).strip()
            if not first:
                continue
            people.append({"first": first, "last": last, "name": name or f"{first} {last}".strip(),
                           "role": str(dm.get("role") or "unknown").strip().lower() or "unknown",
                           "linkedin_url": str(dm.get("linkedin_url") or "")})
        people.sort(key=self._person_priority)
        if not people and getattr(lead, "contact_first", "") and getattr(lead, "domain", ""):
            people.append({
                "first": lead.contact_first, "last": getattr(lead, "contact_last", "") or "",
                "name": lead.contact_name or lead.contact_first,
                "role": lead.contact_role or "unknown", "linkedin_url": "",
            })
        extractor = getattr(self.gemini, "extract_people", None)
        can_extract = bool(extractor) and bool(getattr(self.gemini, "available", False))
        if not people and can_extract and (getattr(lead, "site_text", "") or ""):
            for p in extractor(lead.site_text):
                role = str(p.get("role") or "unknown").lower()
                site_l = lead.site_text.lower()
                if role == "founder" and not re.search(rf"{re.escape(p['first'])}\s+{re.escape(p['last'])}[^.]{{0,80}}founder", site_l):
                    if not re.search(rf"founder[^.]{{0,60}}{re.escape(p['first'])}\s+{re.escape(p['last'])}", site_l):
                        role = "unknown"
                people.append({"first": p["first"], "last": p["last"], "name": f"{p['first']} {p['last']}",
                               "role": role, "linkedin_url": ""})
        # Also look for an HR / recruiter / talent contact on the company site: it becomes the 2nd
        # recipient (own draft) when a founder/CTO email is found, or the fallback when theirs isn't.
        if (people and can_extract and (getattr(lead, "site_text", "") or "")
                and not any(is_hr_role(p.get("role", "")) for p in people)):
            try:
                for p in extractor(lead.site_text):
                    role = str(p.get("role") or "unknown").lower()
                    if is_hr_role(role):
                        people.append({"first": p["first"], "last": p["last"], "name": f"{p['first']} {p['last']}",
                                       "role": role, "linkedin_url": ""})
                        break
            except Exception:  # noqa: BLE001
                pass
        out, seen = [], set()
        for p in people:
            k = (p["first"].lower(), p["last"].lower())
            if k not in seen:
                seen.add(k)
                out.append(p)
        # Search order: top decision-maker -> HR/recruiter contact -> remaining execs/others, so the
        # 2nd contact slot goes to HR whenever an HR email exists.
        hr = [p for p in out if is_hr_role(p.get("role", ""))]
        if hr and len(out) > 1:
            rest = [p for p in out if p not in hr]
            out = rest[:1] + hr[:1] + rest[1:] + hr[1:]
        return out[:4]

    def _hunter_finder_status(self, email: str, hit: dict) -> tuple[str, str, str]:
        """Map Hunter Finder built-in verification WITHOUT calling ZB or Hunter Verifier."""
        vs = normalize_verify_status(hit.get("verification_status")) if hit.get("verification_status") else ""
        if vs in (VERIFY_VALID, VERIFY_CATCH_ALL):
            return vs, f"hunter_finder built-in verification:{vs} (1.0 credit total)", "hunter_finder"
        if vs in (VERIFY_INVALID, "spamtrap", "abuse", "do_not_mail"):
            return VERIFY_INVALID, f"hunter_finder built-in status:{vs}", "hunter_finder"
        return "", "hunter_finder status missing/unverified", ""

    def enrich(self, lead):
        """Public entry point: resets per-lead audit trails and persists finder/verifier attempts on the lead."""
        self._finder_attempts = []
        self._verifier_attempts = []
        try:
            return self._enrich_impl(lead)
        finally:
            try:
                lead.finder_attempts = list(self._finder_attempts)
                lead.verifier_attempts = list(self._verifier_attempts)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _max_contacts_for(lead, settings) -> int:
        """MAX_CONTACTS_PER_COMPANY, but only 1 on the linkedin_post lane."""
        base = max(1, int(getattr(settings, "max_contacts_per_company", 2) or 2))
        src = str(getattr(lead, "source", "") or "").strip().lower()
        if src in ("linkedin", "wellfound", "paste") or str(getattr(lead, "lane", "") or "").lower() == "paste":
            return 1
        return base

    def _enrich_impl(self, lead):
        """Fill lead.contact_* / verify_* / email_provider / email_verifier / status in place. Returns lead."""
        domain = canonical_company_domain(getattr(lead, "company_domain", "") or "") or normalize_domain(getattr(lead, "domain", "") or "")
        if domain and is_blocked_domain(domain):
            domain = ""
        # Funding-news articles rarely link to the startup's own site (only share buttons / data sites).
        # Recover the official domain before running the finder waterfall, otherwise every finder
        # gets an empty domain and the lead dies with `no_email_found`.
        company_name = str(getattr(lead, "company", "") or "").strip()
        placeholder_company = company_name.lower() in ("", "unknown company", "unknown", "hn startup", "n/a")
        if (not domain and getattr(self.settings, "resolve_company_domain", True)
                and not placeholder_company):
            from .company_search import resolve_company_domain
            ctx = " ".join([str(getattr(lead, "funding_summary", "") or ""),
                            (getattr(lead, "raw_text", "") or "")[:240]])
            resolved = resolve_company_domain(
                company_name, context=ctx,
                article_url=getattr(lead, "source_url", "") or "",
                gemini=self.gemini,
            )
            if resolved:
                domain = canonical_company_domain(resolved) or resolved
                lead.domain = domain
                lead.company_domain = domain
                lead.site_fetched = False
                lead.site_text = ""
                try:
                    drafted = self.db.find_leads_by_domain(
                        domain, statuses=("drafted", "pending_approval", "approved", "sent", "gmail_draft"), limit=5)
                    if drafted:
                        lead.status = STATUS_REJECTED_HARD
                        lead.last_error = f"duplicate company domain already drafted ({domain})"
                        return lead
                except Exception:  # noqa: BLE001
                    pass
        lead.company_domain = domain or lead.company_domain

        tried: set[str] = set()
        held_candidate: dict | None = None

        def _acceptable(status: str) -> bool:
            return status in self.settings.sendable_verify_statuses

        def _remember_catchall(email, first, last, name, role, provider, verifier, detail):
            nonlocal held_candidate
            if held_candidate is None and clean_email_address(email) and not self.db.email_bounced(email):
                held_candidate = {"email": email, "first": first, "last": last, "name": name,
                                  "role": role or "unknown", "provider": provider,
                                  "verifier": verifier, "detail": detail}

        # --- 0) Pre-supplied contact email ---
        # Target model is 2 people per company: when a primary email is found inline/site and
        # MAX_CONTACTS_PER_COMPANY > 1, keep going into the finder waterfall to collect the 2nd
        # verified named contact (it is stored as an extra contact on the lead).
        want_second = self._max_contacts_for(lead, self.settings) > 1
        primary_from_inline = False
        pre_email = (getattr(lead, "contact_email", "") or "").strip().lower()
        published_apply = ""
        try:
            from .jobpost import application_instructions
            _ai = application_instructions(getattr(lead, "raw_text", "") or "") or {}
            if _ai.get("is_email_apply") or _ai.get("apply_email"):
                published_apply = str(_ai.get("apply_email") or "").strip().lower()
        except Exception:  # noqa: BLE001
            published_apply = ""
        if pre_email and clean_email_address(pre_email):
            st, det, verifier = self._verify_with_meta(pre_email)
            prov = lead.email_provider if lead.email_provider in _KNOWN_PROVIDERS else "post_inline"
            role = lead.contact_role or ("generic" if is_role_account(pre_email) else "unknown")
            # A role mailbox explicitly published in the posting ("email your application to info@x.com") is the
            # intended recipient; role-account rejection only guards against guessed generic addresses.
            role_only_reject = st == VERIFY_INVALID and (
                "role_account" in (det or "").lower() or "role_based" in (det or "").lower())
            if (pre_email == published_apply and (role_only_reject or st == VERIFY_UNKNOWN)
                    and not self.db.email_bounced(pre_email) and has_mx(pre_email)):
                det = f"{det or 'unverified'}; published apply address in the posting (accepted)"
                st = VERIFY_VALID
            if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
                _remember_catchall(pre_email, lead.contact_first, lead.contact_last, lead.contact_name, role, prov, verifier, det)
            elif _acceptable(st):
                self._stamp(lead, pre_email, prov, det, status=st, verifier=verifier, role=role)
                primary_from_inline = True
                if not want_second:
                    return lead
            tried.add(pre_email)

        # Site text: reuse pipeline's already-fetched text; fetch only if pipeline didn't
        site_text = getattr(lead, "site_text", "") or ""
        if not getattr(lead, "site_fetched", False) and domain:
            site_text, meta = fetch_site_text_detailed(domain, self.settings)
            lead.site_text = site_text
            lead.site_fetched = True
            for e in meta.get("emails", []):
                if e not in (lead.candidate_emails or []):
                    lead.candidate_emails = list(lead.candidate_emails or []) + [e]
        if site_text and site_text[:200] not in (lead.raw_text or ""):
            lead.raw_text = ((lead.raw_text or "") + "\n\n--- site ---\n" + site_text)[:16000]

        post_emails = list(dict.fromkeys(
            [e for e in (list(getattr(lead, "candidate_emails", None) or []) + extract_emails((lead.raw_text or "").split("--- site ---")[0]))
             if e and e != pre_email]))
        site_emails = [e for e in extract_emails(site_text) if e not in post_emails]

        def _try_inline(emails_list: list[str], provider: str, only_role: bool | None) -> bool:
            max_verify = max(1, int(getattr(self.settings, "max_inline_emails_to_verify", 3) or 3))
            checked = 0
            for e in emails_list:
                if e in tried or not clean_email_address(e) or self.db.email_bounced(e):
                    continue
                is_r = is_role_account(e)
                if only_role is True and not is_r:
                    continue
                if only_role is False and is_r:
                    continue
                if checked >= max_verify:
                    break
                checked += 1
                tried.add(e)
                st, det, verifier = self._verify_with_meta(e)
                role = "generic" if (is_r or "role_based" in det) else "unknown"
                for dm in (lead.decision_makers or []):
                    if isinstance(dm, dict) and str(dm.get("email") or "").lower() == e:
                        role = dm.get("role") or role
                if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
                    _remember_catchall(e, "", "", "", role, provider, verifier, det)
                    continue
                if _acceptable(st):
                    self._stamp(lead, e, provider, det, status=st, verifier=verifier, role=role)
                    return True
            return False

        # --- 1) Inline personal emails (verified by ZeroBounce -> Hunter Verifier -> MX) ---
        if not primary_from_inline:
            if _try_inline(post_emails, "post_inline", False):
                primary_from_inline = True
                if not want_second:
                    return lead
            elif _try_inline(site_emails, "site_inline", False):
                primary_from_inline = True
                if not want_second:
                    return lead

        # --- 2) Finder waterfall (strict fail-through; every provider isolated in try/except) ---
        # Hunter -> Datagma -> Snov.io -> Tomba.io -> SalesQL MCP (FINDER_WATERFALL_ORDER overridable).
        # Walk ALL providers until MAX_CONTACTS_PER_COMPANY (1 on linkedin_post) verified named contacts are
        # collected OR every provider has been attempted. Missing key/cap/breaker/network/timeout/malformed
        # JSON/HTTP 4xx-5xx/empty or role-only result jumps straight to the next provider.
        people = self._people_for_lead(lead)
        max_contacts = self._max_contacts_for(lead, self.settings)
        existing_named = self.db.count_verified_named_contacts(domain, exclude_lead_id=getattr(lead, "id", None)) if domain else 0
        if primary_from_inline:
            existing_named += 1  # primary inline contact already covers one of the company's slots
        post_lead = (str(getattr(lead, "source", "") or "").strip().lower() in ("linkedin", "paste", "wellfound")
                     or str(getattr(lead, "lane", "") or "").strip().lower() == "paste")
        if post_lead:
            # A user-supplied post always gets its own recipient lookup (poster first, then any company member)
            # even when another lead at the same company already has a contact on file.
            existing_named = 0
        found_named: list[str] = []

        def _named_reached() -> bool:
            return existing_named + len(found_named) >= max_contacts

        dispatch = {
            "hunter": self._hunter_fallback,
            "datagma": self._datagma_fallback,
            "snov": self._snov_fallback,
            "tomba": self._tomba_fallback,
            "salesql": self._salesql_fallback,
        }
        if domain and not _named_reached():
            for provider in getattr(self.settings, "finder_order", ["hunter", "datagma", "snov", "tomba", "salesql"]):
                if _named_reached():
                    break
                fn = dispatch.get(provider)
                if fn is None:
                    continue
                try:
                    fn(lead, domain, people, tried, found_named, existing_named, max_contacts, _remember_catchall)
                except Exception as e:  # noqa: BLE001
                    self._note_finder(provider, "error", type(e).__name__)
                    log.warning("Finder provider %s raised %s — failing through to next provider",
                                provider, redact_secrets(type(e).__name__))

        # A finder produced an acceptable verified contact -> stop before role-account last resort / pattern guessing.
        # ONE verified email is enough to mail — the lead is never discarded for lacking a 2nd contact.
        # When a 2nd contact is allowed and not yet found, also record a published HR/recruiter mailbox.
        if (lead.contact_email or "").strip() and lead.verify_status in self.settings.sendable_verify_statuses:
            if not want_second or _named_reached():
                return lead
            self._record_inline_hr_contact(lead, post_emails, site_emails, tried, found_named)
            return lead

        # --- 3b) Post leads (LinkedIn / pasted job posts) with no inline email ---
        # The poster/author lookup (people=[poster]) may miss (recruiter reposting, freelancer, nickname).
        # Before falling back to generic role mailboxes, search the company domain for ANY member:
        # Snov / Tomba / SalesQL domain search only run when the people list is empty.
        still_missing = not ((lead.contact_email or "").strip()
                             and lead.verify_status in self.settings.sendable_verify_statuses)
        if post_lead and domain and people and still_missing and not _named_reached():
            any_people: list[dict] = []
            for provider in getattr(self.settings, "finder_order", ["snov", "tomba", "salesql"]):
                if provider not in ("snov", "tomba", "salesql"):
                    continue
                if _named_reached():
                    break
                fn = dispatch.get(provider)
                if fn is None:
                    continue
                try:
                    fn(lead, domain, any_people, tried, found_named, existing_named, max_contacts, _remember_catchall)
                except Exception as e:  # noqa: BLE001
                    log.warning("Finder provider %s (domain-search pass) raised %s",
                                provider, redact_secrets(type(e).__name__))
            if (lead.contact_email or "").strip() and lead.verify_status in self.settings.sendable_verify_statuses:
                if want_second and not _named_reached():
                    self._record_inline_hr_contact(lead, post_emails, site_emails, tried, found_named)
                return lead

        # --- 4) Inline role accounts (info@/careers@/jobs@ etc.) as free last resort ---
        if _try_inline(post_emails, "post_inline", True):
            return lead
        if _try_inline(site_emails, "site_inline", True):
            return lead

        # --- 5) Opt-in Hunter domain search & pattern guessing ---
        if domain and self.hunter.available and getattr(self.settings, "hunter_domain_search", False):
            hits = self.hunter.domain_search(domain, limit=5)
            # Prefer founders/execs, then HR/recruiter mailboxes, then any sendable-verified named personal
            # address (other role mailboxes and catch-alls are still excluded below).
            hits.sort(key=lambda h: (0 if any(k in (h.get("position") or "").lower()
                                              for k in ("founder", "ceo", "cto", "chief", "head"))
                                     else (2 if is_hr_inbox(h.get("email") or "") else 1)))
            for hit in hits:
                email = hit["email"]
                if email in tried or self.db.email_bounced(email) or (
                        is_role_account(email) and not is_hr_inbox(email)):
                    continue
                pos = (hit.get("position") or "").lower()
                st, det, verifier = self._hunter_finder_status(email, hit)
                if not st:
                    st, det, verifier = self._verify_with_meta(email)
                if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
                    _remember_catchall(email, hit.get("first", ""), hit.get("last", ""),
                                       f"{hit.get('first','')} {hit.get('last','')}".strip(),
                                       pos or "unknown", "hunter", verifier, det)
                elif _acceptable(st):
                    return self._stamp(lead, email, "hunter", det, status=st, verifier=verifier,
                                       role=pos or "unknown",
                                       name=f"{hit.get('first','')} {hit.get('last','')}".strip(),
                                       first=hit.get("first", ""), last=hit.get("last", ""))
                tried.add(email)

        if domain and people and getattr(self.settings, "pattern_guess_verify", False):
            # Pattern + Verify: zero finder credits. Generate the 3 standard patterns
            # (first@, first.last@, f.last@), verify directly with Reoon -> Hunter verifier.
            pattern_attempted = False
            pattern_catch_all = False
            for p in people[:4]:
                if _named_reached():
                    break
                first = p.get("first") or (p.get("name") or "").split(" ")[0]
                if not first:
                    continue
                for cand in guess_patterns(first, p.get("last", ""), domain)[:3]:
                    if cand in tried or self.db.email_bounced(cand):
                        continue
                    pattern_attempted = True
                    tried.add(cand)
                    st, det, verifier = self._verify_pattern_guess(cand)
                    if st == VERIFY_CATCH_ALL:
                        _remember_catchall(cand, first, p.get("last", ""), p.get("name", ""),
                                           p.get("role") or "unknown", "pattern", verifier,
                                           f"found_catch_all: {det}")
                        self._note_finder("pattern", "catch_all", "found_catch_all")
                        pattern_catch_all = True
                        break  # catch-all domain: skip remaining pattern guesses
                    if _acceptable(st):
                        self._note_finder("pattern", "accepted", "1_contact(s)")
                        return self._stamp(lead, cand, "pattern", det, status=st, verifier=verifier,
                                           role=p.get("role") or "unknown", name=p.get("name", first),
                                           first=first, last=p.get("last", ""))
                if pattern_catch_all:
                    break
            if pattern_attempted and not pattern_catch_all and not any(
                    a.get("provider") == "pattern" for a in self._finder_attempts):
                self._note_finder("pattern", "miss", "no_email")

        # --- 5b) MyEmailVerifier Lead Gen (same key; 5 credits/search; masked reveal is a human action) ---
        if domain and people and getattr(self.settings, "myemailverifier_api_key", "") and not _named_reached():
            self._leadgen_fallback(lead, domain, people, tried, found_named, existing_named,
                                   max_contacts, _remember_catchall)
            if (lead.contact_email or "").strip() and lead.verify_status in self.settings.sendable_verify_statuses:
                if not want_second or _named_reached():
                    return lead
                self._record_inline_hr_contact(lead, post_emails, site_emails, tried, found_named)
                return lead

        # --- 5c) FullEnrich / Databar (LAST resort, opt-in, at most one contact) ---
        if domain and people and not _named_reached() and (
                getattr(self.settings, "fullenrich_api_key", "") or getattr(self.settings, "databar_api_key", "")):
            self._last_resort_fallback(lead, domain, people, tried, found_named, existing_named,
                                       max_contacts, _remember_catchall)
            if (lead.contact_email or "").strip() and lead.verify_status in self.settings.sendable_verify_statuses:
                if not want_second or _named_reached():
                    return lead
                self._record_inline_hr_contact(lead, post_emails, site_emails, tried, found_named)
                return lead

        # --- 6) Settle on catch-all candidate if found (held unless ALLOW_ACCEPT_ALL_SEND=1) ---
        if held_candidate is not None:
            h = held_candidate
            lead = self._stamp(lead, h["email"], h["provider"], h["detail"],
                               status=VERIFY_CATCH_ALL, verifier=h["verifier"], role=h["role"],
                               name=h["name"], first=h["first"], last=h["last"])
            if not self.settings.allow_accept_all_send:
                lead.status = STATUS_HELD_ACCEPT_ALL
                if h.get("provider") == "pattern":
                    lead.last_error = ("found_catch_all: catch-all domain; pattern guesses skipped "
                                       "(ALLOW_ACCEPT_ALL_SEND=0)")
                else:
                    lead.last_error = "catch-all (catch_all) email held for manual review (ALLOW_ACCEPT_ALL_SEND=0)"
            else:
                lead.status = STATUS_ENRICHED
            return lead

        if lead.status != STATUS_DRAFTED:
            lead.status = STATUS_REJECTED_HARD
        lead.last_error = lead.last_error or ("no_email_found" if not site_text else "no_deliverable_email_found")
        return lead

    def _record_inline_hr_contact(self, lead, post_emails: list[str], site_emails: list[str],
                                  tried: set[str], found_named: list[str]) -> bool:
        """Record a published HR/recruiter mailbox (hr@, careers@, jobs@, talent@, recruiting@, ...) as an
        extra contact when a primary founder/exec email already exists. Returns True when recorded."""
        primary = (getattr(lead, "contact_email", "") or "").strip().lower()
        if not primary:
            return False
        candidates = [(e, "post_inline") for e in (post_emails or [])] + \
                     [(e, "site_inline") for e in (site_emails or [])]
        for e, provider in candidates:
            em = (e or "").strip().lower()
            if not em or em == primary or em in tried or not clean_email_address(em):
                continue
            if not is_hr_inbox(em) or self.db.email_bounced(em):
                continue
            tried.add(em)
            st, det, verifier = self._verify_with_meta(em)
            if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
                continue
            if st not in self.settings.sendable_verify_statuses:
                continue
            self._record_extra_contact(lead, em, "", "", "", "hr", provider, verifier, st)
            found_named.append(em)
            return True
        return False

    def _record_extra_contact(self, lead, email: str, name: str, first: str, last: str,
                              role: str, provider: str, verifier: str, status: str,
                              linkedin_url: str = ""):
        """Persist an additional verified named contact (beyond lead.contact_email) on the lead."""
        dms = list(getattr(lead, "decision_makers", None) or [])
        for dm in dms:
            if isinstance(dm, dict) and str(dm.get("email") or "").lower() == email:
                return
        dms.append({"name": name or f"{first} {last}".strip(), "role": role or "unknown",
                    "first": first, "last": last, "email": email,
                    "email_provider": provider, "email_verifier": verifier,
                    "verify_status": status, "verified": True,
                    "linkedin_url": linkedin_url or ""})
        lead.decision_makers = dms

    def _accept_finder_hit(self, lead, hit: dict, provider: str, tried: set[str],
                           found_named: list[str], remember_catchall) -> bool:
        """Accept one finder hit ONLY when it is a verified named contact.

        Skips generic role mailboxes, bounced addresses, accept_all/catch_all (unless
        ALLOW_ACCEPT_ALL_SEND=1), invalid and unverified guesses. Returns True when accepted.
        Hit may override the built-in detail/verifier label via `detail`/`verifier_label`.
        """
        email = (hit.get("email") or "").strip().lower()
        if not email or not clean_email_address(email) or email in tried or self.db.email_bounced(email):
            return False
        tried.add(email)
        # Generic role mailboxes are never named decision-makers — EXCEPT HR/recruiter mailboxes
        # (hr@ / careers@ / jobs@ / talent@ / recruiting@), which are accepted as an HR contact.
        hr_mailbox = is_hr_inbox(email) and hit.get("generic") is not True
        if (is_role_account(email) and not hr_mailbox) or hit.get("generic") is True:
            return False
        first = "" if hr_mailbox else str(hit.get("first") or "").strip()
        last = "" if hr_mailbox else str(hit.get("last") or "").strip()
        name = "" if hr_mailbox else str(hit.get("name") or f"{first} {last}".strip()).strip()
        if not first and name:
            first = name.split()[0]
        if not last and len(name.split()) > 1:
            last = name.split()[-1]
        pos = str(hit.get("position") or hit.get("title") or "").strip()
        role = "hr" if hr_mailbox else str(hit.get("role") or "").strip().lower()
        if not hr_mailbox and role in ("", "unknown", "generic") and pos and pos.lower() != "unknown":
            role = pos.lower()
        role = role or "unknown"
        v_label = str(hit.get("verifier_label") or provider).strip() or provider
        v_detail = str(hit.get("detail") or "").strip()
        vs = normalize_verify_status(hit.get("verification_status")) if hit.get("verification_status") else ""
        if vs == VERIFY_VALID:
            st, det, verifier = VERIFY_VALID, (v_detail or f"{provider} finder built-in verification:valid (1 credit)"), v_label
        elif vs == VERIFY_CATCH_ALL:
            if self.settings.allow_accept_all_send:
                st, det, verifier = VERIFY_CATCH_ALL, (v_detail or f"{provider} finder built-in status:catch_all"), v_label
            else:
                remember_catchall(email, first, last, name, role, provider, v_label,
                                  v_detail or f"{provider} finder status:catch_all (NOT verified)")
                return False
        elif vs in (VERIFY_INVALID, "spamtrap", "abuse", "do_not_mail"):
            return False
        else:
            # Missing/unverified status -> verify with the verifier waterfall (cache -> ZB -> SalesQL -> Reoon -> MX)
            st, det, verifier = self._verify_with_meta(email)
            if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
                remember_catchall(email, first, last, name, role, provider, verifier, det)
                return False
            if st not in self.settings.sendable_verify_statuses:
                return False
        found_named.append(email)
        linkedin_url = str(hit.get("linkedin_url") or "")
        if not (getattr(lead, "contact_email", "") or "").strip() or \
                getattr(lead, "verify_status", "") not in self.settings.sendable_verify_statuses:
            self._stamp(lead, email, provider, det, status=st, verifier=verifier, role=role,
                        name=name, first=first, last=last)
        else:
            self._record_extra_contact(lead, email, name, first, last, role, provider, verifier, st,
                                       linkedin_url=linkedin_url)
        return True

    def _hunter_fallback(self, lead, domain: str, people: list[dict], tried: set[str],
                         found_named: list[str], existing_named: int, max_contacts: int,
                         remember_catchall) -> None:
        """Hunter Email Finder (1.0 credit incl. built-in verification; 3-key fallback inside the client)."""
        def _reached() -> bool:
            return existing_named + len(found_named) >= max_contacts

        if _reached():
            return
        hc = self.hunter
        if not hc.available:
            reason = hc.skip_reason() or "unavailable"
            if reason != "no_key":
                self._note_finder("hunter", "skipped", reason)
            return
        if hc.finder_cap_reached():
            self._note_finder("hunter", "skipped", "monthly_cap")
            return
        if not people:
            self._note_finder("hunter", "skipped", "no_people")
            return
        hits = 0
        last_err = ""
        for person in people[:4]:
            if _reached() or not hc.available or hc.finder_cap_reached():
                break
            first = person.get("first") or (person.get("name") or "").split(" ")[0]
            if not first and not person.get("name"):
                continue
            hit = hc.find_email(first, person.get("last", ""), domain, full_name=person.get("name", ""))
            if not hit:
                if hc.last_error:
                    last_err = hc.last_error
                continue
            email = (hit.get("email") or "").strip().lower()
            if not email or email in tried or self.db.email_bounced(email):
                continue
            pos = (hit.get("position") or "").strip().lower()
            role = person.get("role") or "unknown"
            if role in ("", "unknown", "generic") and pos and pos != "unknown":
                role = pos
            name = person.get("name") or f"{first} {person.get('last', '')}".strip()
            vs = normalize_verify_status(hit.get("verification_status")) if hit.get("verification_status") else ""
            st, det, verifier = self._hunter_finder_status(email, hit)
            if vs in (VERIFY_INVALID, "spamtrap", "abuse", "do_not_mail"):
                tried.add(email)
                continue
            h = {"email": email, "first": person.get("first") or first, "last": person.get("last", ""),
                 "name": name, "position": hit.get("position") or "", "role": role,
                 "verification_status": vs or None, "verifier_label": verifier or None,
                 "detail": det or None, "linkedin_url": person.get("linkedin_url", "")}
            if self._accept_finder_hit(lead, h, "hunter", tried, found_named, remember_catchall):
                hits += 1
        if hits:
            self._note_finder("hunter", "accepted", f"{hits}_contact(s)")
        elif last_err:
            self._note_finder("hunter", "error", last_err)
        else:
            self._note_finder("hunter", "miss", "no_email")

    def _last_resort_fallback(self, lead, domain: str, people: list[dict], tried: set[str],
                              found_named: list[str], existing_named: int, max_contacts: int,
                              remember_catchall, *, max_polls: int = 4, poll_seconds: float = 2.0) -> None:
        """FullEnrich / Databar — opt-in LAST resort (called only after Hunter/SalesQL/pattern/leadgen failed).

        FullEnrich: POST bulk enrich (work_emails only; 1 credit per found email, 0 on miss) -> async poll.
        Databar:    POST waterfall run (needs DATABAR_WATERFALL_ID + DATABAR_ENRICHMENT_IDS) -> async poll.
        Both skip cleanly when their keys/config are blank. At most ONE contact is enriched per lead.
        Masked/catch-all results go through the same verifier + ALLOW_ACCEPT_ALL_SEND rules as any finder."""
        def _reached() -> bool:
            return existing_named + len(found_named) >= max_contacts

        if _reached():
            return
        from . import last_resort as _lr
        company = str(getattr(lead, "company", "") or "")
        for person in people[:1]:
            if _reached():
                break
            first = person.get("first") or (person.get("name") or "").split(" ")[0]
            last = person.get("last", "") or ""
            name = person.get("name") or f"{first} {last}".strip()
            if not first or not last:
                continue
            hits = 0
            # --- FullEnrich (Bearer) ---
            fe_key = (getattr(self.settings, "fullenrich_api_key", "") or "").strip()
            if fe_key:
                try:
                    res = _lr.fullenrich_enrich(
                        [{"first_name": first, "last_name": last, "domain": domain,
                          "company_name": company, "linkedin_url": person.get("linkedin_url", "")}],
                        fe_key, db=self.db, name=f"jobautomation {name}"[:80])
                except Exception as e:  # noqa: BLE001
                    res = {"ok": False, "reason": type(e).__name__}
                eid = str((res or {}).get("enrichment_id") or "")
                fe_data = (res or {}).get("data") or {}
                for _ in range(max(0, int(max_polls))) if (res or {}).get("ok") and eid else []:
                    import time as _t
                    _t.sleep(poll_seconds)
                    poll = _lr.fullenrich_result(eid, fe_key, db=self.db) or {}
                    if not poll.get("ok"):
                        continue
                    fe_data = poll.get("data") or {}
                    status = str((fe_data or {}).get("status") or "").strip().lower()
                    if status in ("finished", "completed", "done"):
                        break
                email = _leadgen_extract_email(fe_data)
                if email:
                    h = {"email": email, "first": first, "last": last, "name": name,
                         "position": person.get("role") or "", "role": person.get("role") or "unknown",
                         "linkedin_url": person.get("linkedin_url", "")}
                    if self._accept_finder_hit(lead, h, "fullenrich", tried, found_named, remember_catchall):
                        hits += 1
                else:
                    self._note_finder("fullenrich", "miss", str((res or {}).get("reason") or "no_email")[:60])
            # --- Databar (x-apikey; waterfall id + enrichment ids required) ---
            if hits or _reached():
                continue
            db_key = (getattr(self.settings, "databar_api_key", "") or "").strip()
            wf_id = (getattr(self.settings, "databar_waterfall_id", "") or "").strip()
            enr_raw = (getattr(self.settings, "databar_enrichment_ids", "") or "").strip()
            enr_ids = [int(x) for x in enr_raw.split(",") if x.strip().isdigit()]
            verifier_raw = (getattr(self.settings, "databar_email_verifier", "") or "").strip()
            if db_key and wf_id and enr_ids:
                run = _lr.databar_waterfall_run(wf_id, {"full_name": name, "company": company},
                                                enr_ids, db_key,
                                                email_verifier=(int(verifier_raw) if verifier_raw.isdigit() else None),
                                                db=self.db) or {}
                task_id = str(run.get("task_id") or "")
                db_data: dict = run.get("data") or {}
                for _ in range(max(0, int(max_polls))) if run.get("ok") and task_id else []:
                    import time as _t
                    _t.sleep(poll_seconds)
                    poll = _lr.databar_task(task_id, db_key, db=self.db) or {}
                    db_data = poll.get("data") or db_data
                    if str(poll.get("status") or "").lower() in ("completed", "partially_completed", "failed"):
                        break
                email = _leadgen_extract_email(db_data)
                if email:
                    h = {"email": email, "first": first, "last": last, "name": name,
                         "position": person.get("role") or "", "role": person.get("role") or "unknown",
                         "linkedin_url": person.get("linkedin_url", "")}
                    if self._accept_finder_hit(lead, h, "databar", tried, found_named, remember_catchall):
                        hits += 1
                else:
                    self._note_finder("databar", "miss", str(run.get("reason") or "no_email")[:60])
            if hits:
                self._note_finder("last_resort", "accepted", f"{hits}_contact(s)")

    def _leadgen_fallback(self, lead, domain: str, people: list[dict], tried: set[str],
                          found_named: list[str], existing_named: int, max_contacts: int,
                          remember_catchall) -> None:
        """MyEmailVerifier Lead Gen (sync search, 5 credits/hit, shared daily budget with the verifier waterfall).

        Runs only when MYEMAILVERIFIER_API_KEY is set and standard finders + pattern+verifier already failed.
        Masked tokens are NEVER auto-revealed (reveal is a deliberate 10-credit human action)."""
        def _reached() -> bool:
            return existing_named + len(found_named) >= max_contacts

        if _reached():
            return
        key = (getattr(self.settings, "myemailverifier_api_key", "") or "").strip()
        if not key:
            return
        from . import leadgen as _leadgen
        company = str(getattr(lead, "company", "") or "")
        hits = 0
        for person in people[:2]:  # bound the spend: at most 2 searches per lead
            if _reached():
                break
            first = person.get("first") or (person.get("name") or "").split(" ")[0]
            if not first:
                continue
            payload = {"first_name": first, "last_name": person.get("last", "") or "-",
                       "company": company, "domain": domain}
            try:
                res = _leadgen.leadgen_search(payload, key, db=self.db)
            except Exception as e:  # noqa: BLE001
                self._note_finder("leadgen", "error", type(e).__name__)
                return
            if not res.get("ok"):
                self._note_finder("leadgen", "skipped", str(res.get("reason") or "miss")[:60])
                continue
            email = _leadgen_extract_email(res.get("data"))
            if not email:
                self._note_finder("leadgen", "miss", "no_direct_email")
                continue
            h = {"email": email, "first": first, "last": person.get("last", ""),
                 "name": person.get("name") or f"{first} {person.get('last', '')}".strip(),
                 "position": person.get("role") or "", "role": person.get("role") or "unknown",
                 "linkedin_url": person.get("linkedin_url", "")}
            if self._accept_finder_hit(lead, h, "myemailverifier_leadgen", tried, found_named, remember_catchall):
                hits += 1
        if hits:
            self._note_finder("leadgen", "accepted", f"{hits}_contact(s)")

    def _datagma_fallback(self, lead, domain: str, people: list[dict], tried: set[str],
                          found_named: list[str], existing_named: int, max_contacts: int,
                          remember_catchall) -> None:
        """Datagma `/v6/findEmail` behind Hunter (respects DATAGMA_FALLBACK_ON_MISS policy)."""
        def _reached() -> bool:
            return existing_named + len(found_named) >= max_contacts

        if _reached():
            return
        dm = self.datagma
        if not dm.available:
            reason = dm.skip_reason() or "unavailable"
            if reason != "no_key":
                self._note_finder("datagma", "skipped", reason)
            return
        # DATAGMA_FALLBACK_ON_MISS=1: after Hunter miss OR Hunter cap (or Hunter unavailable).
        # DATAGMA_FALLBACK_ON_MISS=0: ONLY after Hunter monthly cap (or Hunter key absent).
        hunter_cap_hit = self.hunter.finder_cap_reached() or not bool(getattr(self.hunter, "key", ""))
        on_miss = bool(getattr(self.settings, "datagma_fallback_on_miss", True))
        if not (hunter_cap_hit or on_miss):
            self._note_finder("datagma", "skipped", "disabled_on_miss_policy")
            return
        if not people:
            self._note_finder("datagma", "skipped", "no_people")
            return
        hits = 0
        last_err = ""
        for person in people[:4]:
            if _reached() or not dm.available:
                break
            if not person.get("name") and not person.get("first"):
                continue
            d = dm.find_email(
                full_name=person.get("name", ""), domain=domain,
                company=getattr(lead, "company", "") or "",
                linkedin_slug=person.get("linkedin_url", "") or "")
            if not d:
                if dm.last_error:
                    last_err = dm.last_error
                continue
            email = (d.get("email") or "").strip().lower()
            if not email or not clean_email_address(email) or self.db.email_bounced(email) or email in tried:
                continue
            pos = (d.get("position") or d.get("title") or "").strip().lower()
            role = person.get("role") or (pos if pos and pos != "unknown" else "unknown")
            name = person.get("name") or f"{d.get('first_name', '')} {d.get('last_name', '')}".strip()
            dst = d.get("email_verification_status") or VERIFY_UNKNOWN
            detail = (f"datagma findEmail verified (+1 credit; raw={d.get('raw_status') or 'ok'})"
                      if dst == VERIFY_VALID else "datagma catch_all / Most Probable (0 Datagma credits)")
            h = {"email": email, "first": person.get("first") or d.get("first_name", ""),
                 "last": person.get("last") or d.get("last_name", ""), "name": name,
                 "position": d.get("position") or d.get("title") or "", "role": role,
                 "verification_status": dst, "verifier_label": "datagma", "detail": detail,
                 "linkedin_url": person.get("linkedin_url", "")}
            if self._accept_finder_hit(lead, h, "datagma", tried, found_named, remember_catchall):
                hits += 1
        if hits:
            self._note_finder("datagma", "accepted", f"{hits}_contact(s)")
        elif last_err:
            self._note_finder("datagma", "error", last_err)
        else:
            self._note_finder("datagma", "miss", "no_email")

    def _snov_fallback(self, lead, domain: str, people: list[dict], tried: set[str],
                       found_named: list[str], existing_named: int, max_contacts: int,
                       remember_catchall) -> None:
        """Snov.io: name+domain async lookup when people are known; domain prospect search only when not."""
        def _reached() -> bool:
            return existing_named + len(found_named) >= max_contacts

        if _reached():
            return
        sn = self.snov
        if not sn.available:
            reason = sn.skip_reason() or "unavailable"
            if reason != "no_key":
                self._note_finder("snov", "skipped", reason)
            return
        hits = 0
        last_err = ""
        saw_hits = False
        if people:
            for person in people[:4]:
                if _reached() or not sn.available:
                    break
                first = person.get("first") or (person.get("name") or "").split(" ")[0]
                if not first:
                    continue
                found = sn.find_by_name(first, person.get("last", ""), domain) or []
                if not found and sn.last_error:
                    last_err = sn.last_error
                for hit in found:
                    if _reached():
                        break
                    saw_hits = True
                    if not hit.get("role"):
                        hit["role"] = person.get("role") or "unknown"
                    if not hit.get("position") and person.get("role"):
                        hit["position"] = person.get("role")
                    if not hit.get("name"):
                        hit["name"] = person.get("name") or f"{first} {person.get('last', '')}".strip()
                    if not hit.get("linkedin_url"):
                        hit["linkedin_url"] = person.get("linkedin_url", "")
                    if self._accept_finder_hit(lead, hit, "snov", tried, found_named, remember_catchall):
                        hits += 1
        else:
            # Domain prospect/email search is ONLY used when no name is known yet
            found = sn.domain_search(domain, limit=max(1, max_contacts)) or []
            if not found and sn.last_error:
                last_err = sn.last_error
            for hit in found:
                if _reached():
                    break
                saw_hits = True
                if self._accept_finder_hit(lead, hit, "snov", tried, found_named, remember_catchall):
                    hits += 1
        if hits:
            self._note_finder("snov", "accepted", f"{hits}_contact(s)")
        elif last_err:
            self._note_finder("snov", "error", last_err)
        elif sn.disabled:
            self._note_finder("snov", "error", sn.last_error or "disabled")
        elif saw_hits:
            self._note_finder("snov", "rejected", "role_or_unverified_or_invalid")
        else:
            self._note_finder("snov", "miss", "no_email")

    def _tomba_fallback(self, lead, domain: str, people: list[dict], tried: set[str],
                        found_named: list[str], existing_named: int, max_contacts: int,
                        remember_catchall) -> None:
        """Tomba.io: email-finder for known people; Domain Search ONLY when no named founder exists."""
        def _reached() -> bool:
            return existing_named + len(found_named) >= max_contacts

        if _reached():
            return
        tb = self.tomba
        if not tb.available:
            reason = tb.skip_reason() or "unavailable"
            if reason != "no_key":
                self._note_finder("tomba", "skipped", reason)
            return
        hits = 0
        last_err = ""
        saw_hits = False
        if people:
            for person in people[:4]:
                if _reached() or not tb.available:
                    break
                first = person.get("first") or (person.get("name") or "").split(" ")[0]
                if not first:
                    continue
                hit = tb.find_email(first, person.get("last", ""), domain)
                if not hit:
                    if tb.last_error:
                        last_err = tb.last_error
                    continue
                saw_hits = True
                if not hit.get("role"):
                    hit["role"] = person.get("role") or "unknown"
                if not hit.get("position") and person.get("role"):
                    hit["position"] = person.get("role")
                if not hit.get("name"):
                    hit["name"] = person.get("name") or f"{first} {person.get('last', '')}".strip()
                if not hit.get("linkedin_url"):
                    hit["linkedin_url"] = person.get("linkedin_url", "")
                if self._accept_finder_hit(lead, hit, "tomba", tried, found_named, remember_catchall):
                    hits += 1
        else:
            # Domain Search fallback ONLY when no named founder exists
            found = tb.domain_search(domain, limit=max(1, max_contacts)) or []
            if not found and tb.last_error:
                last_err = tb.last_error
            for hit in found:
                if _reached():
                    break
                saw_hits = True
                if self._accept_finder_hit(lead, hit, "tomba", tried, found_named, remember_catchall):
                    hits += 1
        if hits:
            self._note_finder("tomba", "accepted", f"{hits}_contact(s)")
        elif last_err:
            self._note_finder("tomba", "error", last_err)
        elif tb.disabled:
            self._note_finder("tomba", "error", tb.last_error or "disabled")
        elif saw_hits:
            self._note_finder("tomba", "rejected", "role_or_unverified_or_invalid")
        else:
            self._note_finder("tomba", "miss", "no_email")

    @staticmethod
    def _salesql_candidates(known_people: list[dict], payload_people: list[dict]) -> list[dict]:
        """Merge known people with free search_people results and rank by SalesQL title priority."""
        merged: dict[str, dict] = {}

        def _key(c: dict) -> str:
            li = str(c.get("linkedin_url") or "").lower().split("?")[0].rstrip("/")
            return li or str(c.get("name") or "").lower()

        for p in known_people or []:
            name = str(p.get("name") or f"{p.get('first', '')} {p.get('last', '')}".strip()).strip()
            if not name and not p.get("linkedin_url"):
                continue
            c = {"name": name, "linkedin_url": str(p.get("linkedin_url") or ""),
                 "title": str(p.get("role") or ""), "email": ""}
            merged[_key(c)] = c
        for p in payload_people or []:
            if not p.get("name") and not p.get("linkedin_url"):
                continue
            c = dict(p)
            k = _key(c)
            match = merged.get(k)
            if not match and c.get("name"):
                for vv in merged.values():
                    if vv.get("name") and vv["name"].lower() == c["name"].lower():
                        match = vv
                        break
            if match is not None:
                if c.get("linkedin_url"):
                    match["linkedin_url"] = c["linkedin_url"]
                if c.get("title"):
                    match["title"] = c["title"]
                if c.get("email"):
                    match["email"] = c["email"]
                if c.get("name") and not match.get("name"):
                    match["name"] = c["name"]
            else:
                merged[k] = c
        cands = list(merged.values())
        cands.sort(key=lambda c: (_salesql_title_priority(c.get("title") or ""), 0 if c.get("linkedin_url") else 1))
        return [c for c in cands if c.get("name") or c.get("linkedin_url")]

    def _salesql_fallback(self, lead, domain: str, people: list[dict], tried: set[str],
                          found_named: list[str], existing_named: int, max_contacts: int,
                          remember_catchall) -> None:
        """SalesQL MCP finder: free search_organizations -> search_people -> SQLite cache -> enrich_person."""
        def _reached() -> bool:
            return existing_named + len(found_named) >= max_contacts

        if _reached():
            return
        sq = self.salesql
        if not sq.available:
            reason = sq.skip_reason() or "unavailable"
            if reason != "no_key":
                self._note_finder("salesql", "skipped", reason)
            return
        try:
            if not sq.ensure_ready():
                self._note_finder("salesql", "error", sq.last_error or sq.breaker_reason or "init_failed")
                return
            if not sq.available:
                # get_account_status may have disabled enrichment independently (balance 0) or tripped the breaker
                if sq.disabled:
                    self._note_finder("salesql", "error", sq.breaker_reason or sq.skip_reason() or "circuit_open")
                else:
                    self._note_finder("salesql", "skipped", sq.skip_reason() or "balance_zero")
                return
            company = getattr(lead, "company", "") or ""
            # Free calls (0 credits): search_organizations -> search_people (obfuscated emails + linkedin_url)
            org_payload, org_err = sq.search_organizations(domain, company)
            if org_err:
                self._note_finder("salesql", "error", org_err)
                return
            org_match = sq.pick_organization_match(org_payload, domain, company)
            org_hint = org_match.get("name") or sq.pick_organization(org_payload)
            org_uuids = [org_match["uuid"]] if org_match.get("uuid") else None
            people_payload, pp_err = sq.search_people(domain, company, org_hint,
                                                       organization_uuids=org_uuids)
            if pp_err:
                self._note_finder("salesql", "error", pp_err)
                return
            cands = self._salesql_candidates(people, sq.parse_people(people_payload))
            if not cands:
                self._note_finder("salesql", "miss", "no_people")
                return
            hits = 0
            saw_hits = False
            last_err = ""
            enrich_calls = 0
            max_enrich = max(2, max_contacts * 2)
            for cand in cands:
                if _reached() or not sq.available or enrich_calls >= max_enrich:
                    break
                # SQLite cache check BEFORE spending any credit (by linkedin_url or name+domain)
                cached = self.db.cache_lookup_person(
                    linkedin_url=cand.get("linkedin_url", ""), name=cand.get("name", ""), domain=domain,
                    max_age_days=getattr(self.settings, "email_verification_cache_days", 30))
                if cached and cached.get("email"):
                    c_name = cached.get("name") or cand.get("name") or ""
                    c_parts = c_name.split()
                    hit = {
                        "email": cached["email"], "first": c_parts[0] if c_parts else "",
                        "last": c_parts[-1] if len(c_parts) > 1 else "", "name": c_name,
                        "position": cand.get("title") or cached.get("role") or "",
                        "role": cand.get("title") or cached.get("role") or "unknown",
                        "linkedin_url": cand.get("linkedin_url") or cached.get("linkedin_url") or "",
                        "verification_status": "valid", "cached": True,
                        "verifier_label": cached.get("email_verifier") or "salesql",
                        "detail": "salesql cache hit (0 credits)",
                    }
                    if self._accept_finder_hit(lead, hit, "salesql", tried, found_named, remember_catchall):
                        hits += 1
                        self._note_finder("salesql", "cache_hit", "cached_verified")
                        continue
                enrich_calls += 1
                name = cand.get("name") or ""
                parts = name.split()
                # Prefer linkedin_url (single call per person — never bulk; bulk <=10 on Free)
                payload, err = sq.enrich_person(
                    linkedin_url=cand.get("linkedin_url", ""), name=name,
                    first_name=parts[0] if parts else "", last_name=parts[-1] if len(parts) > 1 else "",
                    domain=domain, company=company)
                if err:
                    last_err = err
                    if err.startswith(("http_5", "timeout", "http_404", "http_451", "http_499", "http_400", "not_found", "malformed")):
                        continue  # per-lead skip on transient error
                    break  # breaker / scope / credits -> stop SalesQL for this lead
                hit = sq.parse_enriched_person(payload, cand)
                if not hit or not hit.get("email"):
                    continue
                saw_hits = True
                email = hit["email"]
                # 1 credit ONLY when an email is returned (no match = 0)
                if self.db.salesql_daily_used() < sq.cap:
                    self.db.salesql_daily_spend(1)
                if is_role_account(email) or hit.get("generic"):
                    continue
                if self._accept_finder_hit(lead, hit, "salesql", tried, found_named, remember_catchall):
                    hits += 1
            if hits:
                self._note_finder("salesql", "accepted", f"{hits}_contact(s)")
            elif last_err:
                self._note_finder("salesql", "error", last_err)
            elif saw_hits:
                self._note_finder("salesql", "rejected", "role_or_unverified_or_invalid")
            else:
                self._note_finder("salesql", "miss", "no_email")
        except Exception as e:  # noqa: BLE001
            self._note_finder("salesql", "error", type(e).__name__)
            log.warning("SalesQL finder failed: %s", redact_secrets(type(e).__name__))

    def _stamp(self, lead, email: str, provider: str = "site_inline", detail: str = "",
               *, status: str | None = None, verifier: str = "", role: str = "",
               name: str = "", first: str = "", last: str = ""):
        if provider not in _KNOWN_PROVIDERS:
            provider = getattr(lead, "email_provider", "") or "manual"
        email = (email or "").strip().lower()
        if status is None:
            status, vd, vlab = self._verify_with_meta(email)
            detail = f"{detail} -> {vd}".strip(" -") if detail else vd
            verifier = verifier or vlab

        st = normalize_verify_status(status)
        lead.contact_email = email
        if first:
            lead.contact_first = first
        if last:
            lead.contact_last = last
        if name:
            lead.contact_name = name
        if not lead.contact_first and " " in (lead.contact_name or ""):
            parts = lead.contact_name.split()
            lead.contact_first, lead.contact_last = parts[0], parts[-1]

        if is_role_account(email) or "role_based" in (detail or ""):
            lead.contact_role = "generic"
        else:
            chosen_role = role or lead.contact_role or "unknown"
            if chosen_role in ("", "generic"):
                chosen_role = "unknown"
            lead.contact_role = chosen_role

        lead.verify_status = st
        lead.email_verification_status = st
        lead.email_provider = provider
        lead.email_verifier = verifier or ("hunter_finder" if provider == "hunter" else "none")
        lead.verify_detail = (detail or st)[:240]
        from .db import utcnow
        lead.verified_at = utcnow()
        if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
            lead.status = STATUS_HELD_ACCEPT_ALL
        else:
            lead.status = STATUS_ENRICHED
        lead.last_error = ""
        return lead
