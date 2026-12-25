"""Mandatory email verification chain. Nothing reaches the send path unless it passes."""
from __future__ import annotations

import logging
import re
import smtplib
import socket

import dns.resolver
import dns.exception

from .models import VERIFY_INVALID, VERIFY_MX_OK, VERIFY_UNKNOWN, VERIFY_VALID, VERIFY_ACCEPT_ALL

log = logging.getLogger("jobauto.verify")

SYNTAX_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "temp-mail.org",
    "throwaway.email", "yopmail.com", "getnada.com", "dispostable.com", "sharklasers.com",
    "trashmail.com", "fakeinbox.com", "maildrop.cc", "mintemail.com", "mohmal.com",
}
ROLE_ACCOUNTS = {"info", "hello", "contact", "sales", "support", "admin", "team", "jobs",
                 "careers", "hr", "recruiting", "recruitment", "apply", "office", "hi"}


def is_role_account(email: str) -> bool:
    local = (email or "").split("@")[0].lower()
    return local in ROLE_ACCOUNTS


def syntax_ok(email: str) -> bool:
    return bool(SYNTAX_RE.match((email or "").strip())) and len(email) <= 254


def disposable(email: str) -> bool:
    domain = (email or "").split("@")[-1].lower()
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
    # Some domains have no MX but route via A record (implicit MX)
    try:
        resolver = dns.resolver.Resolver(configure=True)
        resolver.lifetime = 6.0
        resolver.resolve(domain, "A")
        return True
    except dns.exception.DNSException:
        return False


def smtp_probe(email: str, timeout: float = 8.0) -> bool | None:
    """RCPT probe. Returns True/False if the server answered definitively, None if inconclusive/blocked."""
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
    except Exception as e:  # noqa: BLE001 — port 25 blocked, greylisting, etc.
        log.info("SMTP probe inconclusive for %s: %s", email, e)
        return None


def verify_email(email: str, settings, hunter_verifier=None, prospeo_verifier=None) -> tuple[str, str]:
    """Returns (status, detail). Order: syntax -> disposable -> Hunter (if enabled+credits) -> Prospeo -> MX (+optional SMTP)."""
    email = (email or "").strip().lower()
    if not syntax_ok(email):
        return VERIFY_INVALID, "syntax error"
    domain = email.split("@")[-1]
    if disposable(domain):
        return VERIFY_INVALID, "disposable domain"

    # 1) Hunter verifier (0.5 credit)
    if hunter_verifier is not None and getattr(settings, "hunter_verify", True):
        status = hunter_verifier(email)
        if status:
            m = {"valid": VERIFY_VALID, "accept_all": VERIFY_ACCEPT_ALL, "webmail": VERIFY_VALID,
                 "invalid": VERIFY_INVALID, "disposable": VERIFY_INVALID}
            if status in m:
                return m[status], f"hunter:{status}"
            return VERIFY_UNKNOWN, f"hunter:{status}"

    # 2) Prospeo verifier (experimental, only if configured)
    if prospeo_verifier is not None:
        status = prospeo_verifier(email)
        if status:
            m = {"valid": VERIFY_VALID, "catch_all": VERIFY_ACCEPT_ALL, "accept_all": VERIFY_ACCEPT_ALL,
                 "invalid": VERIFY_INVALID, "unknown": VERIFY_UNKNOWN}
            if status in m:
                return m[status], f"prospeo:{status}"

    # 3) MX (+ optional SMTP probe)
    if not has_mx(email):
        return VERIFY_INVALID, "no MX/A record for domain"
    if getattr(settings, "smtp_probe", False):
        probe = smtp_probe(email)
        if probe is True:
            return VERIFY_VALID, "smtp:250"
        if probe is False:
            return VERIFY_INVALID, "smtp:550"
        return VERIFY_MX_OK, "mx ok, smtp inconclusive"
    return VERIFY_MX_OK, "mx ok (not SMTP-verified)"
