"""LOCAL pre-checks before ANY paid verification/finder call (Part A step 1 & 2).

Everything here costs 0 credits and is safe to run on untrusted input:
  1. extract public emails already published in the job description / site pages / security.txt
     / GitHub public commits (bounded at 10 hits; treated as untrusted hints, never as verified truth)
  2. syntax + typo-squatting + disposable-domain block (regex-level)
  3. local DNS MX fail-fast (mdns/resolver, no network beyond DNS)
  4. regex@ handling to build the pattern candidates the verifier waterfall then tests

`local_precheck(email)` returns (ok, reason) — use before any paid call.
"""
from __future__ import annotations

import logging
import re
import socket

import dns.resolver
import dns.exception

from . import verify
from .textutil import extract_emails, strip_html

log = logging.getLogger("jobauto.preflight")

# Bounded inputs: never more than this many bytes are scanned/considered.
MAX_TEXT_SCAN = 2500
MAX_PUBLIC_EMAILS = 10
SCAN_PATHS = ("", "/about", "/security.txt", "/.well-known/security.txt", "/careers")

# Well-known typo-squatting of popular freemail domains (never deliverable, always a typo).
TYPO_DOMAINS = {
    "gamil.com", "gmial.com", "gmai.com", "gmal.com", "gmail.co", "gmail.con", "gnail.com",
    "ghotmail.com", "hotmial.com", "hotmai.com", "yahooo.com", "yaho.com", "yhaoo.com",
    "outlok.com", "outllook.com", "iclod.com", "icloud.co", "protonmial.com", "protonmal.com",
}


def typo_domain(email_or_domain: str) -> bool:
    s = str(email_or_domain or "").strip().lower()
    domain = s.split("@")[-1] if "@" in s else s
    return domain in TYPO_DOMAINS


def _dedupe(items: list[str], limit: int) -> list[str]:
    out, seen = [], set()
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
        if len(out) >= limit:
            break
    return out


def extract_public_emails(text: str, *, limit: int = MAX_PUBLIC_EMAILS, html: bool = True) -> list[str]:
    """Pull up to `limit` emails from a JD / about page / security.txt body. Untrusted hints."""
    raw = (text or "")[:MAX_TEXT_SCAN]
    if html or "<" in raw:
        raw = strip_html(raw)[:MAX_TEXT_SCAN]
    found = extract_emails(raw)
    return _dedupe([e.lower() for e in found], limit)


def extract_github_commit_emails(commits, *, limit: int = MAX_PUBLIC_EMAILS) -> list[str]:
    """Bounded extraction from a GitHub commits list (REST payloads). Untrusted hints.

    Accepts either raw commit dicts (GitHub REST) or plain emails; ignores noreply/bots.
    """
    emails: list[str] = []
    for c in (commits or [])[:50]:
        cand = ""
        if isinstance(c, dict):
            commit = c.get("commit") or {}
            author = commit.get("author") or {}
            committer = commit.get("committer") or {}
            cand = str(author.get("email") or committer.get("email") or c.get("email") or "")
        else:
            cand = str(c or "")
        cand = cand.strip().lower()
        if "noreply" in cand or "users.noreply" in cand or cand.endswith("@github.com"):
            continue
        if cand and not cand.startswith(("bot@", "dependabot@")):
            emails.append(cand)
        if len(emails) >= limit * 2:
            break
    return _dedupe([e for e in emails if verify.syntax_ok(e)], limit)


def fetch_public_email_signals(base_url: str, *, timeout: int = 8, http_client=None,
                               paths=SCAN_PATHS, limit: int = MAX_PUBLIC_EMAILS) -> list[str]:
    """Bounded crawl of the company's OWN published pages (never general web). 0 credits.

    Fails soft on every error. Returns deduped emails. `http_client` defaults to jobautomation.http.
    """
    if not base_url or not str(base_url).startswith(("http://", "https://")):
        return []
    client = http_client
    if client is None:
        from . import http as _http
        client = _http
    base = str(base_url).rstrip("/")
    found: list[str] = []
    for i, path in enumerate(paths):
        if i >= 5:
            break
        try:
            r = client.get(f"{base}{path}", timeout=timeout,
                           headers={"Accept": "text/html,text/plain,*/*;q=0.8"})
        except Exception:  # noqa: BLE001
            continue
        code = getattr(r, "status_code", 0) or 0
        text = getattr(r, "text", "") or ""
        if code == 200 and 80 < len(text) < 1_500_000:
            found.extend(extract_public_emails(text, limit=limit, html=True))
        if len(found) >= limit:
            break
    return _dedupe(found, limit)


def local_precheck(email: str, *, check_mx: bool = True, timeout: float = 6.0) -> tuple[bool, str]:
    """Full local gate before any paid call: syntax/typo/disposable/MX. Returns (ok, reason)."""
    email = (email or "").strip().lower()
    if not verify.syntax_ok(email):
        return False, "syntax error"
    if verify.disposable(email):
        return False, "disposable domain"
    if typo_domain(email):
        return False, "typo-squatting domain"
    if is_disposable_like(email):
        return False, "role/disposable pattern"
    if check_mx:
        domain = email.rsplit("@", 1)[-1]
        try:
            resolver = dns.resolver.Resolver(configure=True)
            resolver.lifetime = timeout
            resolver.timeout = timeout
            resolver.resolve(domain, "MX")
        except (dns.exception.DNSException, socket.error, UnicodeError):
            try:
                resolver = dns.resolver.Resolver(configure=True)
                resolver.lifetime = timeout
                resolver.timeout = timeout
                resolver.resolve(domain, "A")
            except (dns.exception.DNSException, socket.error, UnicodeError):
                return False, "no MX/A record for domain"
    return True, ""


def is_disposable_like(email: str) -> bool:
    local = (email or "").split("@")[0].lower()
    if re.search(r"^(no-?reply|do-?not-?reply|postmaster|mailer-daemon|bounce)\b", local):
        return True
    return False


def typo_candidates(email: str) -> list[str]:
    """Return likely-intended corrections for known typo domains (informational only)."""
    domain = (email or "").rsplit("@", 1)[-1].lower() if "@" in (email or "") else ""
    fixed = {
        "gamil.com": "gmail.com", "gmial.com": "gmail.com", "gmai.com": "gmail.com",
        "gmal.com": "gmail.com", "gmail.co": "gmail.com", "gmail.con": "gmail.com",
        "hotmial.com": "hotmail.com", "hotmai.com": "hotmail.com",
        "outlok.com": "outlook.com", "outllook.com": "outlook.com",
    }
    fix = fixed.get(domain)
    if fix and "@" in email:
        return [email.rsplit("@", 1)[0] + "@" + fix]
    return []
