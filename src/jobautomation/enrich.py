"""Email waterfall: direct extract -> site scrape -> pattern guess -> Hunter (credit-aware) -> Prospeo (optional)."""
from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

from . import http
from .gemini import GeminiClient
from .textutil import extract_emails, guess_patterns, normalize_domain, strip_html
from .verify import verify_email, is_role_account

log = logging.getLogger("jobauto.enrich")
KEY_HUNTER_FINDER = "finder"
KEY_HUNTER_VERIFY = "verify"


def fetch_site_text(domain_or_url: str, settings, max_pages: int = 4) -> str:
    """Fetch homepage (+ /about|team|careers|contact) as text. Uses Jina Reader when configured."""
    domain = normalize_domain(domain_or_url)
    if not domain:
        return ""
    jina = getattr(settings, "jina_api_key", "")
    paths = ["", "/about", "/team", "/contact", "/careers"][:max_pages]
    chunks = []
    for path in paths:
        target = f"https://{domain}{path}"
        try:
            if jina:
                r = http.get(f"https://r.jina.ai/{target}",
                             headers={"Authorization": f"Bearer {jina}", "X-Return-Format": "text"}, timeout=30)
                if r.status_code == 200 and len(r.text) > 100:
                    chunks.append(r.text[:4000])
                    continue
            else:
                r = http.get(target, timeout=18)
                if r.status_code == 200 and len(r.text) > 200:
                    chunks.append(strip_html(r.text)[:4000])
        except Exception as e:  # noqa: BLE001
            log.info("fetch %s failed: %s", target, e)
    return "\n\n".join(chunks)[:12000]


class HunterClient:
    BASE = "https://api.hunter.io/v2"

    def __init__(self, settings, db):
        self.key = settings.hunter_api_key
        self.settings = settings
        self.db = db

    @property
    def available(self) -> bool:
        return bool(self.key)

    def _credits_left(self, kind: str, cap: int) -> bool:
        return self.db.hunter_credits_used_this_month(kind) < cap

    def find_email(self, first: str, last: str, domain: str) -> dict | None:
        if not self.available or not first or not domain:
            return None
        if not self._credits_left(KEY_HUNTER_FINDER, self.settings.hunter_monthly_cap):
            log.info("Hunter finder monthly cap reached (%d) — not spending", self.settings.hunter_monthly_cap)
            return None
        try:
            r = http.get(f"{self.BASE}/email-finder", params={
                "domain": domain, "first_name": first, "last_name": last or "",
                "api_key": self.key,
            }, timeout=20)
            data = (r.json() or {}).get("data") or {}
            email = (data.get("email") or "").strip().lower()
            if email:
                self.db.hunter_credit_spend(KEY_HUNTER_FINDER, 1)
                return {"email": email, "score": data.get("score"), "position": data.get("position")}
            log.info("Hunter found no email for %s %s @ %s (no credit charged)", first, last, domain)
            return None
        except Exception as e:  # noqa: BLE001
            log.warning("Hunter email-finder failed: %s", e)
            return None

    def domain_search(self, domain: str, limit: int = 5) -> list[dict]:
        if not self.available or not getattr(self.settings, "hunter_domain_search", False):
            return []
        if not self._credits_left(KEY_HUNTER_FINDER, self.settings.hunter_monthly_cap):
            return []
        try:
            r = http.get(f"{self.BASE}/domain-search", params={
                "domain": domain, "limit": limit, "type": "personal", "api_key": self.key,
            }, timeout=20)
            emails = ((r.json() or {}).get("data") or {}).get("emails") or []
            out = []
            for e in emails:
                if e.get("value"):
                    self.db.hunter_credit_spend(KEY_HUNTER_FINDER, 1)
                    out.append({"email": str(e["value"]).lower(),
                                "first": e.get("first_name", ""), "last": e.get("last_name", ""),
                                "position": e.get("position", ""), "seniority": e.get("seniority", "")})
            return out
        except Exception as e:  # noqa: BLE001
            log.warning("Hunter domain-search failed: %s", e)
            return []

    def verify(self, email: str) -> str | None:
        """0.5-credit verification; ledger counts whole verifies and caps them."""
        if not self.available or not getattr(self.settings, "hunter_verify", True):
            return None
        if not self._credits_left(KEY_HUNTER_VERIFY, self.settings.hunter_verify_monthly_cap):
            log.info("Hunter verify monthly cap reached — skipping paid verify, MX-only from here")
            return None
        try:
            r = http.get(f"{self.BASE}/email-verifier", params={
                "email": email, "api_key": self.key,
            }, timeout=20)
            status = str(((r.json() or {}).get("data") or {}).get("status", "")).lower()
            if status:
                self.db.hunter_credit_spend(KEY_HUNTER_VERIFY, 1)
                return status
            return None
        except Exception as e:  # noqa: BLE001
            log.warning("Hunter verify failed: %s", e)
            return None


def prospeo_verify_factory(settings):
    """Experimental Prospeo adapter. Disabled without PROSPEO_API_KEY. Endpoint configurable."""
    if not getattr(settings, "prospeo_api_key", ""):
        return None

    def _verify(email: str) -> str | None:
        try:
            r = http.post(settings.prospeo_verify_url,
                          json={"email": email},
                          headers={"X-KEY": settings.prospeo_api_key, "Content-Type": "application/json"},
                          timeout=15)
            if r.status_code != 200:
                log.info("Prospeo verify HTTP %s", r.status_code)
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
                    return cur.lower()
            return None
        except Exception as e:  # noqa: BLE001
            log.info("Prospeo verify failed: %s", e)
            return None

    return _verify


class Enricher:
    def __init__(self, settings, db):
        self.settings = settings
        self.db = db
        self.hunter = HunterClient(settings, db)
        self.prospeo_verify = prospeo_verify_factory(settings)
        self.gemini = GeminiClient(settings)

    def _verify(self, email: str):
        return verify_email(email, self.settings,
                            hunter_verifier=self.hunter.verify if self.hunter.available else None,
                            prospeo_verifier=self.prospeo_verify)

    def enrich(self, lead) -> object:
        """Fill lead.contact_* and lead.verify_* in place. Returns the lead."""
        if lead.contact_email:
            self._stamp(lead, lead.contact_email, "from source text")
            return lead

        domain = lead.domain or normalize_domain(lead.source_url)
        if not domain or domain.endswith(("linkedin.com", "wellfound.com")):
            lead.last_error = "no_company_domain"
            return lead

        # --- Step 1: site text (free) ---
        site_text = fetch_site_text(domain, self.settings)
        if site_text:
            lead.raw_text = (lead.raw_text + "\n\n--- site ---\n" + site_text)[:16000]
            emails = extract_emails(site_text)
            # prefer personal-looking over role accounts
            personal = [e for e in emails if not is_role_account(e)]
            for e in (personal + [e for e in emails if e not in personal]):
                status, detail = self._verify(e)
                if status in ("valid", "accept_all", "mx_ok"):
                    self._stamp(lead, e, f"site:{detail}", cached=(status, detail))
                    return lead
            # --- Step 2: founder names via Gemini (free) ---
            people = self.gemini.extract_people(site_text) if self.gemini.available else []
            if people:
                lead.contact_first = people[0]["first"]
                lead.contact_last = people[0]["last"]
                lead.contact_name = f"{people[0]['first']} {people[0]['last']}"
                lead.contact_role = people[0]["role"]
                for cand in guess_patterns(people[0]["first"], people[0]["last"], domain):
                    status, detail = self._verify(cand)
                    if status in ("valid", "accept_all", "mx_ok"):
                        self._stamp(lead, cand, f"pattern:{detail}", cached=(status, detail))
                        return lead
            # --- Step 3: Hunter finder (paid credits, capped) ---
            if people:
                hit = self.hunter.find_email(people[0]["first"], people[0]["last"], domain)
                if hit:
                    status, detail = self._verify(hit["email"])
                    lead.contact_name = f"{people[0]['first']} {people[0]['last']}"
                    lead.contact_role = people[0]["role"] or (hit.get("position") or "founder")
                    self._stamp(lead, hit["email"], f"hunter-finder:{detail}", cached=(status, detail))
                    return lead
            # --- Step 4: Hunter domain search (opt-in) ---
            for hit in self.hunter.domain_search(domain, limit=5):
                pos = (hit.get("position") or "").lower()
                if any(k in pos for k in ("founder", "cto", "chief", "head")):
                    status, detail = self._verify(hit["email"])
                    lead.contact_name = f"{hit.get('first','')} {hit.get('last','')}".strip()
                    lead.contact_first, lead.contact_last = hit.get("first", ""), hit.get("last", "")
                    lead.contact_role = hit.get("position") or "founder"
                    self._stamp(lead, hit["email"], f"hunter-domain:{detail}", cached=(status, detail))
                    return lead
        lead.last_error = lead.last_error or "no_email_found"
        return lead

    def _stamp(self, lead, email: str, detail: str, cached=None):
        if not lead.contact_first and " " in (lead.contact_name or ""):
            parts = lead.contact_name.split()
            lead.contact_first, lead.contact_last = parts[0], parts[-1]
        if not lead.contact_role:
            lead.contact_role = "founder"
        if cached is not None:
            status, vdetail = cached
        else:
            status, vdetail = self._verify(email)
        lead.contact_email = email
        lead.verify_status = status
        lead.verify_detail = f"{detail} -> {vdetail}"
        lead.status = "verified" if status in ("valid", "accept_all") else "enriched"
