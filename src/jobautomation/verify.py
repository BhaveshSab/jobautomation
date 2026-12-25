"""Email verification chain: ZeroBounce primary -> Hunter Verifier fallback -> free MX/A fallback.

Hunter Email Finder hits (with built-in verification) NEVER enter this chain — Enricher uses their
built-in `verification.status` directly (`email_verifier='hunter_finder'`, 1.0 credit total).
"""
from __future__ import annotations

import logging
import re
import smtplib
import socket

import dns.resolver
import dns.exception

from .models import VERIFY_INVALID, VERIFY_MX_OK, VERIFY_UNKNOWN, VERIFY_VALID, VERIFY_CATCH_ALL

log = logging.getLogger("jobauto.verify")

SYNTAX_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "temp-mail.org",
    "throwaway.email", "yopmail.com", "getnada.com", "dispostable.com", "sharklasers.com",
    "trashmail.com", "fakeinbox.com", "maildrop.cc", "mintemail.com", "mohmal.com",
}
ROLE_ACCOUNTS = {
    "info", "hello", "contact", "sales", "support", "admin", "team", "jobs", "job",
    "careers", "career", "hr", "recruiting", "recruitment", "apply", "office", "hi",
    "enquiries", "inquiries", "inquiry", "enquiry", "marketing", "general", "help",
    "helpdesk", "feedback", "press", "media", "partners", "partnerships", "community",
    "talent", "people", "work", "hiring", "founders",
}


def parse_bool(value) -> bool | None:
    """Defensive bool parser: ZeroBounce returns mx_found as string 'true'/'false'."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("true", "1", "yes"):
        return True
    if s in ("false", "0", "no", ""):
        return False
    return None


def is_role_account(email: str) -> bool:
    local = (email or "").split("@")[0].lower().split("+")[0]
    return local in ROLE_ACCOUNTS


def normalize_verify_status(status: str | None) -> str:
    s = (status or "").strip().lower().replace("-", "_").replace(" ", "_")
    if s in ("catch_all", "catchall", "acceptall", "accept_all"):
        return VERIFY_CATCH_ALL
    if s in ("deliverable", "verified"):
        return VERIFY_VALID
    if s in (VERIFY_VALID, VERIFY_INVALID, VERIFY_MX_OK, VERIFY_UNKNOWN):
        return s
    return s or VERIFY_UNKNOWN


def syntax_ok(email: str) -> bool:
    return bool(SYNTAX_RE.match((email or "").strip())) and len(email) <= 254


def disposable(email_or_domain: str) -> bool:
    s = (email_or_domain or "").strip().lower()
    domain = s.split("@")[-1] if "@" in s else s
    return domain in DISPOSABLE_DOMAINS


def mx_records(domain: str, timeout: float = 6.0) -> list[str]:
    try:
        resolver = dns.resolver.Resolver(configure=True)
        resolver.lifetime = timeout
        resolver.timeout = timeout
        answers = resolver.resolve(domain, "MX")
        return [str(r.exchange).rstrip(".") for r in answers]
    except (dns.exception.DNSException, socket.error, UnicodeError) as e:
        log.info("MX lookup failed for %s: %s", domain, e)
        return []


def has_mx(email: str) -> bool:
    domain = (email or "").split("@")[-1]
    if not domain:
        return False
    if mx_records(domain):
        return True
    try:
        resolver = dns.resolver.Resolver(configure=True)
        resolver.lifetime = 6.0
        resolver.timeout = 6.0
        resolver.resolve(domain, "A")
        return True
    except (dns.exception.DNSException, socket.error, UnicodeError):
        return False


def smtp_probe(email: str, timeout: float = 8.0) -> bool | None:
    domain = email.split("@")[-1]
    mx = mx_records(domain, timeout=timeout)
    if not mx:
        return False
    try:
        with smtplib.SMTP(timeout=timeout) as smtp:
            smtp.connect(mx[0], 25)
            smtp.ehlo_or_helo_if_needed()
            smtp.mail("probe@jobautomation.local")
            code, _ = smtp.rcpt("<%s>" % email)
            smtp.quit()
            if code in (250, 251):
                return True
            if code in (550, 551, 553, 554):
                return False
            return None
    except Exception as e:  # noqa: BLE001
        log.info("SMTP probe inconclusive: %s", type(e).__name__)
        return None


def _map_hunter_status(status: str | None) -> tuple[str, str] | None:
    st = normalize_verify_status(status)
    m = {
        "valid": VERIFY_VALID, "catch_all": VERIFY_CATCH_ALL, "invalid": VERIFY_INVALID,
        "disposable": VERIFY_INVALID, "unknown": VERIFY_UNKNOWN,
        "spamtrap": VERIFY_INVALID, "abuse": VERIFY_INVALID, "do_not_mail": VERIFY_INVALID,
    }
    if st in m:
        return m[st], st
    if st:
        return VERIFY_UNKNOWN, st
    return None


def verify_email_detailed(email: str, settings, *, hunter_verifier=None, prospeo_verifier=None,
                          zerobounce_verifier=None) -> tuple[str, str, str]:
    """Returns (verify_status, detail, email_verifier_label).

    Order:
      1. syntax + disposable (free)
      2. ZeroBounce `/v2/validate` (primary standalone verifier, when callable returns a result)
      3. Hunter Verifier ONLY when ZeroBounce is unavailable/capped/disabled or returned a transient error
         (free MX/A checked before spending 0.5 Hunter credit)
      4. Optional Prospeo (only if configured) -> SMTP probe (opt-in) -> MX-only fallback (`mx_only`).
    """
    email = (email or "").strip().lower()
    if not syntax_ok(email):
        return VERIFY_INVALID, "syntax error", "none"
    if disposable(email):
        return VERIFY_INVALID, "disposable domain", "none"

    # 1) ZeroBounce primary standalone verifier
    if zerobounce_verifier is not None:
        try:
            zb = zerobounce_verifier(email)
        except Exception as e:  # noqa: BLE001
            log.info("ZeroBounce verifier raised %s — falling back", type(e).__name__)
            zb = None
        if isinstance(zb, dict):
            raw_st = str(zb.get("status") or zb.get("email_verification_status") or "").strip()
            mx_flag = parse_bool(zb.get("mx_found")) if "mx_found" in zb else None
            sub = str(zb.get("sub_status") or "").strip()
            role_based = bool(zb.get("role_based")) or "role_based" in sub
            if raw_st:
                st = normalize_verify_status(raw_st)
                if mx_flag is False and st != VERIFY_CATCH_ALL:
                    st = VERIFY_INVALID
                if st == VERIFY_VALID and mx_flag is False:
                    st = VERIFY_INVALID
                # spamtrap/abuse/do_not_mail are preserved in email_verification_status, never sendable
                label_detail = f"zerobounce:{raw_st}" + (f" (sub_status={sub})" if sub else "")
                if role_based:
                    label_detail += " role_based"
                return st, label_detail, "zerobounce"
            # No status in response = transient/unusable -> fall back to Hunter Verifier
        elif zb:
            mapped = _map_hunter_status(str(zb))
            if mapped:
                st, label = mapped
                return st, f"zerobounce:{label}", "zerobounce"

    # 2) Hunter Verifier fallback — MX checked free first (0.5 credit only within cap)
    mx_ok = has_mx(email)
    if not mx_ok:
        return VERIFY_INVALID, "no MX/A record for domain", "mx_only"

    if hunter_verifier is not None and getattr(settings, "hunter_verify", True):
        try:
            mapped = _map_hunter_status(hunter_verifier(email))
        except Exception as e:  # noqa: BLE001
            log.info("Hunter verifier failed: %s", type(e).__name__)
            mapped = None
        if mapped:
            st, label = mapped
            return st, f"hunter_verifier:{label}", "hunter_verifier"

    if prospeo_verifier is not None:
        raw = prospeo_verifier(email)
        st = normalize_verify_status(raw)
        m = {"valid": VERIFY_VALID, "catch_all": VERIFY_CATCH_ALL,
             "invalid": VERIFY_INVALID, "unknown": VERIFY_UNKNOWN}
        if st in m:
            return m[st], f"prospeo:{st}", "prospeo"

    if getattr(settings, "smtp_probe", False):
        probe = smtp_probe(email)
        if probe is True:
            return VERIFY_VALID, "smtp:250", "mx_only"
        if probe is False:
            return VERIFY_INVALID, "smtp:550", "mx_only"
        return VERIFY_MX_OK, "mx ok, smtp inconclusive", "mx_only"
    return VERIFY_MX_OK, "mx ok (mx_only, not upstream-verified)", "mx_only"


def verify_email(email: str, settings, hunter_verifier=None, prospeo_verifier=None,
                 zerobounce_verifier=None) -> tuple[str, str]:
    """Backward-compatible 2-tuple wrapper around verify_email_detailed."""
    st, detail, _ = verify_email_detailed(
        email, settings, hunter_verifier=hunter_verifier,
        prospeo_verifier=prospeo_verifier, zerobounce_verifier=zerobounce_verifier)
    return st, detail


def is_sendable(verify_status: str, settings) -> bool:
    return normalize_verify_status(verify_status) in settings.sendable_verify_statuses
