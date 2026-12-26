"""Credit-aware email enrichment waterfall:

Finding missing emails:
  Hunter Email Finder (1.0 credit incl. built-in verification -> email_verifier='hunter_finder',
  skip ZeroBounce AND Hunter Verifier on verified hits)
  -> Datagma `/v6/findEmail` fallback (verified emails cost +1 local credit; Most Probable/catch-all
     cost 0 and are held at `held_accept_all` when ALLOW_ACCEPT_ALL_SEND=0).

Verifying known / inline / unverified-finder emails:
  ZeroBounce `/v2/validate` (primary standalone verifier; `unknown` costs 0 and is not sendable)
  -> Hunter Email Verifier fallback (0.5 credit, ONLY when ZeroBounce disabled/capped/throttled or
     returned a transient/HTTP error, and free MX check passed)
  -> DNS MX/A fallback (`email_verifier='mx_only'`, sendable ONLY when ALLOW_MX_ONLY_SEND=1).

NEVER calls `/v2/guessformat`. Never spends credits on apply_manual leads.
"""
from __future__ import annotations

import logging
import re
import time

from . import http
from .config import redact_secrets
from .gemini import GeminiClient
from .models import (
    STATUS_DRAFTED, STATUS_ENRICHED, STATUS_HELD_ACCEPT_ALL, STATUS_REJECTED_HARD,
    VERIFY_CATCH_ALL, VERIFY_INVALID, VERIFY_MX_OK, VERIFY_UNKNOWN, VERIFY_VALID,
)
from .textutil import (
    canonical_company_domain, clean_email_address, extract_emails, guess_patterns,
    is_blocked_domain, is_freemail, normalize_domain, strip_html,
)
from .verify import (
    has_mx, is_role_account, normalize_verify_status, parse_bool,
    verify_email, verify_email_detailed,
)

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
            score = 90
        elif scheme_host == "github.com":
            parts = [p for p in sp.path.split("/") if p]
            if len(parts) == 2 and parts[0].lower() not in ("features", "topics", "collections", "marketplace", "login"):
                score = 85
        elif re.search(r"/(api|reference)(/|$)", path_l):
            score = 75
        elif scheme_host == base_host and re.search(r"/blog(/|$)", path_l):
            score = 40
        elif scheme_host == base_host and re.search(r"/careers(/|$)", path_l):
            score = 30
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
                log.warning("Hunter email-finder failed (%s): %s", self._label(slot), redact_secrets(e))
                continue
            if r.status_code in (401, 403):
                self._mark_dead(key)
                log.warning("Hunter auth/credit failed HTTP %s on %s — disabling it and trying backup key",
                            r.status_code, self._label(slot))
                continue
            if r.status_code == 429 or self._is_credit_error(r):
                log.warning("Hunter key %s credits exhausted / rate limited (HTTP %s) — trying backup key",
                            self._label(slot), r.status_code)
                continue
            if r.status_code != 200:
                log.warning("Hunter email-finder HTTP %s on %s", r.status_code, self._label(slot))
                return None
            data = (r.json() or {}).get("data") or {}
            email = (data.get("email") or "").strip().lower()
            if email:
                self.db.hunter_credit_spend(KEY_HUNTER_FINDER, 1, key_slot=slot)
                self.key = key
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
                if val and not is_freemail(domain):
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
                log.warning("Datagma request failed (attempt %d): %s", attempt + 1, redact_secrets(type(e).__name__))
                if attempt < 2:
                    time.sleep(min(1.0 * (2 ** attempt), 4.0))
                    continue
                return None

            if r.status_code in (401, 403):
                self.disabled = True
                log.warning("Datagma auth failed HTTP %s — disabling Datagma for rest of run (no retry). Check DATAGMA_API_KEY.", r.status_code)
                return None
            if r.status_code == 429 or r.status_code >= 500:
                delay = min(float(getattr(r, "headers", {}).get("Retry-After", 0) or 0), 8.0) or min(1.0 * (2 ** attempt), 4.0)
                if attempt < 2:
                    log.info("Datagma HTTP %s — backing off %.1fs", r.status_code, delay)
                    time.sleep(delay)
                    continue
                log.warning("Datagma HTTP %s persisted — giving up for this lead", r.status_code)
                return None
            if r.status_code != 200:
                log.warning("Datagma findEmail HTTP %s — skipping", r.status_code)
                return None

            try:
                body = r.json()
            except Exception:  # noqa: BLE001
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


# ------------------------- Enricher waterfall -------------------------
_KNOWN_PROVIDERS = {"post_inline", "site_inline", "hunter", "datagma", "pattern", "manual"}


class Enricher:
    def __init__(self, settings, db, gemini: GeminiClient | None = None):
        self.settings = settings
        self.db = db
        self.hunter = HunterClient(settings, db)
        self.datagma = DatagmaClient(settings, db)
        self.zerobounce = ZeroBounceClient(settings, db)
        self.prospeo_verify = prospeo_verify_factory(settings)
        self.gemini = gemini or GeminiClient(settings)

    def _verify_with_meta(self, email: str) -> tuple[str, str, str]:
        """Returns (status, detail, email_verifier). Never calls verifiers on bounced/cache-fresh valid emails."""
        if self.db.email_bounced(email):
            return VERIFY_INVALID, "previously bounced address", "none"
        cached = self.db.recent_verified_email(email, getattr(self.settings, "email_verification_cache_days", 30))
        if cached is not None:
            ver_label = cached["email_verifier"] or ("hunter_finder" if cached["email_provider"] == "hunter" else "zerobounce")
            return normalize_verify_status(cached["verify_status"]), "cached recent verification (0 credits)", ver_label
        hv = self.hunter.verify if self.hunter.available else None
        zb = self.zerobounce.validate if self.zerobounce.available else None
        return verify_email_detailed(
            email, self.settings, hunter_verifier=hv, prospeo_verifier=self.prospeo_verify,
            zerobounce_verifier=zb)

    def _verify(self, email: str, use_hunter: bool = True) -> tuple[str, str]:
        st, det, _ = self._verify_with_meta(email)
        return st, det

    @staticmethod
    def _person_priority(p: dict) -> int:
        r = str(p.get("role") or "").lower()
        if any(k in r for k in ("founder", "co-founder", "ceo", "chief executive")):
            return 0
        if any(k in r for k in ("cto", "chief technology", "chief technical")):
            return 1
        if any(k in r for k in ("head", "vp", "engineering", "technical")):
            return 2
        return 3

    def _people_for_lead(self, lead) -> list[dict]:
        people: list[dict] = []
        for dm in (getattr(lead, "decision_makers", None) or []):
            if not isinstance(dm, dict):
                continue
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
        if not people and self.gemini and self.gemini.available and (getattr(lead, "site_text", "") or ""):
            for p in self.gemini.extract_people(lead.site_text):
                role = str(p.get("role") or "unknown").lower()
                site_l = lead.site_text.lower()
                if role == "founder" and not re.search(rf"{re.escape(p['first'])}\s+{re.escape(p['last'])}[^.]{{0,80}}founder", site_l):
                    if not re.search(rf"founder[^.]{{0,60}}{re.escape(p['first'])}\s+{re.escape(p['last'])}", site_l):
                        role = "unknown"
                people.append({"first": p["first"], "last": p["last"], "name": f"{p['first']} {p['last']}",
                               "role": role, "linkedin_url": ""})
        out, seen = [], set()
        for p in people:
            k = (p["first"].lower(), p["last"].lower())
            if k not in seen:
                seen.add(k)
                out.append(p)
        return out[:3]

    def _hunter_finder_status(self, email: str, hit: dict) -> tuple[str, str, str]:
        """Map Hunter Finder built-in verification WITHOUT calling ZB or Hunter Verifier."""
        vs = normalize_verify_status(hit.get("verification_status")) if hit.get("verification_status") else ""
        if vs in (VERIFY_VALID, VERIFY_CATCH_ALL):
            return vs, f"hunter_finder built-in verification:{vs} (1.0 credit total)", "hunter_finder"
        if vs in (VERIFY_INVALID, "spamtrap", "abuse", "do_not_mail"):
            return VERIFY_INVALID, f"hunter_finder built-in status:{vs}", "hunter_finder"
        return "", "hunter_finder status missing/unverified", ""

    def enrich(self, lead):
        """Fill lead.contact_* / verify_* / email_provider / email_verifier / status in place. Returns lead."""
        domain = canonical_company_domain(getattr(lead, "company_domain", "") or "") or normalize_domain(getattr(lead, "domain", "") or "")
        if domain and is_blocked_domain(domain):
            domain = ""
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
        pre_email = (getattr(lead, "contact_email", "") or "").strip().lower()
        if pre_email and clean_email_address(pre_email):
            st, det, verifier = self._verify_with_meta(pre_email)
            prov = lead.email_provider if lead.email_provider in _KNOWN_PROVIDERS else "post_inline"
            role = lead.contact_role or ("generic" if is_role_account(pre_email) else "unknown")
            if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
                _remember_catchall(pre_email, lead.contact_first, lead.contact_last, lead.contact_name, role, prov, verifier, det)
            elif _acceptable(st):
                return self._stamp(lead, pre_email, prov, det, status=st, verifier=verifier, role=role)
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
        if _try_inline(post_emails, "post_inline", False):
            return lead
        if _try_inline(site_emails, "site_inline", False):
            return lead

        # --- 2) Hunter Email Finder (primary finder; 1.0 credit incl. verification) ---
        people = self._people_for_lead(lead)
        if domain and people and self.hunter.available and not self.hunter.finder_cap_reached():
            for person in people[:2]:
                hit = self.hunter.find_email(person["first"], person.get("last", ""), domain,
                                             full_name=person.get("name", ""))
                if not hit:
                    continue
                email = (hit.get("email") or "").strip().lower()
                if not email or email in tried or self.db.email_bounced(email):
                    continue
                tried.add(email)
                pos = (hit.get("position") or "").strip().lower()
                role = person.get("role") or "unknown"
                if role in ("", "unknown", "generic") and pos and pos != "unknown":
                    role = pos
                name = person.get("name") or f"{person['first']} {person.get('last', '')}".strip()
                st, det, verifier = self._hunter_finder_status(email, hit)
                if st:
                    if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
                        _remember_catchall(email, person["first"], person.get("last", ""), name, role, "hunter", verifier, det)
                    elif _acceptable(st):
                        return self._stamp(lead, email, "hunter", det, status=st, verifier=verifier, role=role,
                                           name=name, first=person["first"], last=person.get("last", ""))
                    continue
                # Finder returned email with missing/unverified status -> treat as unverified finder hit
                st, det, verifier = self._verify_with_meta(email)
                if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
                    _remember_catchall(email, person["first"], person.get("last", ""), name, role, "hunter", verifier, det)
                elif _acceptable(st):
                    return self._stamp(lead, email, "hunter", det, status=st, verifier=verifier, role=role,
                                       name=name, first=person["first"], last=person.get("last", ""))

        # --- 3) Datagma fallback strictly behind Hunter ---
        # DATAGMA_FALLBACK_ON_MISS=1: after Hunter miss OR Hunter cap (or Hunter unavailable).
        # DATAGMA_FALLBACK_ON_MISS=0: ONLY after Hunter monthly cap (or Hunter key absent).
        hunter_cap_hit = self.hunter.finder_cap_reached() or not bool(getattr(self.hunter, "key", ""))
        on_miss = bool(getattr(self.settings, "datagma_fallback_on_miss", True))
        if self.datagma.available and domain and (hunter_cap_hit or on_miss):
            for person in people[:2]:
                if not person.get("name") and not person.get("first"):
                    continue
                d = self.datagma.find_email(
                    full_name=person.get("name", ""), domain=domain,
                    company=getattr(lead, "company", "") or "",
                    linkedin_slug=person.get("linkedin_url", "") or "")
                if not d:
                    continue
                email = (d.get("email") or "").strip().lower()
                if not email or not clean_email_address(email) or self.db.email_bounced(email) or email in tried:
                    continue
                tried.add(email)
                pos = (d.get("position") or d.get("title") or "").strip().lower()
                role = person.get("role") or (pos if pos and pos != "unknown" else "unknown")
                name = person.get("name") or f"{d.get('first_name','')} {d.get('last_name','')}".strip()
                dst = d.get("email_verification_status") or VERIFY_UNKNOWN
                if dst == VERIFY_VALID:
                    # Datagma already verified the email (+1 Datagma credit) — do NOT spend ZB/Hunter verify on it
                    return self._stamp(lead, email, "datagma",
                                       f"datagma findEmail verified (+1 credit; raw={d.get('raw_status') or 'ok'})",
                                       status=VERIFY_VALID, verifier="datagma", role=role,
                                       name=name, first=person.get("first") or d.get("first_name", ""),
                                       last=person.get("last") or d.get("last_name", ""))
                if dst == VERIFY_CATCH_ALL:
                    _remember_catchall(email, person.get("first", ""), person.get("last", ""), name, role,
                                       "datagma", "datagma", "datagma catch_all / Most Probable (0 Datagma credits)")
            # loop continues in case one of the people had verified while another was catch-all

        # --- 4) Inline role accounts (info@/careers@/jobs@ etc.) as free last resort ---
        if _try_inline(post_emails, "post_inline", True):
            return lead
        if _try_inline(site_emails, "site_inline", True):
            return lead

        # --- 5) Opt-in Hunter domain search & pattern guessing ---
        if domain and self.hunter.available and getattr(self.settings, "hunter_domain_search", False):
            for hit in self.hunter.domain_search(domain, limit=3):
                email = hit["email"]
                if email in tried or self.db.email_bounced(email):
                    continue
                pos = (hit.get("position") or "").lower()
                if not any(k in pos for k in ("founder", "ceo", "cto", "chief", "head")):
                    continue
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
            p = people[0]
            for cand in guess_patterns(p["first"], p.get("last", ""), domain)[:3]:
                if cand in tried or self.db.email_bounced(cand):
                    continue
                st, det, verifier = self._verify_with_meta(cand)
                if st == VERIFY_CATCH_ALL and not self.settings.allow_accept_all_send:
                    _remember_catchall(cand, p["first"], p.get("last", ""), p.get("name", ""),
                                       p.get("role") or "unknown", "pattern", verifier, det)
                elif _acceptable(st):
                    return self._stamp(lead, cand, "pattern", det, status=st, verifier=verifier,
                                       role=p.get("role") or "unknown", name=p.get("name", p["first"]),
                                       first=p["first"], last=p.get("last", ""))
                tried.add(cand)

        # --- 6) Settle on catch-all candidate if found (held unless ALLOW_ACCEPT_ALL_SEND=1) ---
        if held_candidate is not None:
            h = held_candidate
            lead = self._stamp(lead, h["email"], h["provider"], h["detail"],
                               status=VERIFY_CATCH_ALL, verifier=h["verifier"], role=h["role"],
                               name=h["name"], first=h["first"], last=h["last"])
            if not self.settings.allow_accept_all_send:
                lead.status = STATUS_HELD_ACCEPT_ALL
                lead.last_error = "catch-all (catch_all) email held for manual review (ALLOW_ACCEPT_ALL_SEND=0)"
            else:
                lead.status = STATUS_ENRICHED
            return lead

        if lead.status != STATUS_DRAFTED:
            lead.status = STATUS_REJECTED_HARD
        lead.last_error = lead.last_error or ("no_email_found" if not site_text else "no_deliverable_email_found")
        return lead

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
