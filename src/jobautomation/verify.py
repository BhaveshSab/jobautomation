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


def verifier_order(settings) -> list[str]:
    """Configured verifier waterfall order.

    New Part A spec default: local MX fail-fast happens before this list (see verify_email_detailed);
    then MyEmailVerifier -> QuickEmailVerification -> ZeroBounce -> SalesQL verify -> Reoon -> Verifalia.
    An explicit VERIFIER_WATERFALL_ORDER env var still overrides completely.
    """
    default = ("myemailverifier", "quickemailverification", "zerobounce", "salesql_verify", "reoon", "verifalia")
    raw = getattr(settings, "verifier_waterfall_order", "") or ",".join(default)
    aliases = {"salesql": "salesql_verify", "salesql_verify_email": "salesql_verify", "zb": "zerobounce",
               "qev": "quickemailverification", "quickemail": "quickemailverification",
               "mew": "myemailverifier", "myemail_verifier": "myemailverifier"}
    out: list[str] = []
    for part in str(raw).split(","):
        name = part.strip().lower().replace("-", "_")
        name = aliases.get(name, name)
        if name in default and name not in out:
            out.append(name)
    return out or list(default)


def _note_attempt(sink, provider: str, outcome: str, reason: str = ""):
    if sink is None:
        return
    try:
        sink.append({"provider": provider, "outcome": outcome, "error_code_or_reason": str(reason or "")[:160]})
    except Exception:  # noqa: BLE001
        pass


def _verdict_outcome(st: str) -> str:
    if st == VERIFY_VALID:
        return "accepted"
    if st == VERIFY_CATCH_ALL:
        return "catch_all"
    if st == VERIFY_UNKNOWN:
        return "unknown"
    return "rejected"


def _parse_modern_verdict(res) -> tuple[str, str, str, str]:
    """Normalize a SalesQL/Reoon verifier result -> (status, detail, raw_status, error)."""
    if res is None:
        return VERIFY_UNKNOWN, "", "", ""
    if isinstance(res, str):
        st = normalize_verify_status(res)
        return st, f"{res}", res, ""
    if not isinstance(res, dict):
        return VERIFY_UNKNOWN, "", "", ""
    raw = str(res.get("raw_status") or res.get("status") or res.get("result") or "").strip()
    st = normalize_verify_status(res.get("status") or res.get("email_verification_status") or raw)
    detail = str(res.get("detail") or "")
    error = str(res.get("error") or res.get("reason") or "")
    return st, detail, raw, error


def verify_email_detailed(email: str, settings, *, hunter_verifier=None, prospeo_verifier=None,
                          zerobounce_verifier=None, salesql_verifier=None, reoon_verifier=None,
                          myemail_verifier=None, qev_verifier=None, verifalia_verifier=None,
                          attempt_sink: list | None = None,
                          skip_reasons: dict | None = None) -> tuple[str, str, str]:
    """Returns (verify_status, detail, email_verifier_label).

    Order (strict fail-through, isolated try/except per provider):
      1. syntax + disposable (free)
      2. configured verifier waterfall (default):
         local MX fail-fast -> MyEmailVerifier validate_single -> QuickEmailVerification /v1/verify
         -> ZeroBounce `/v2/validate` -> SalesQL MCP `verify_email` -> Reoon Email Verifier (Power Mode)
         -> Verifalia Standard (Basic Auth).
         `valid`/`safe` stops immediately; definitive bad (invalid/spamtrap/...) stops immediately;
         `catch_all` marks and stops; `unknown`/missing/error falls through to the next verifier.
      3. Legacy tail when all configured verifiers are inconclusive/unavailable:
         free MX/A check -> Hunter Verifier (only when enabled) -> optional Prospeo -> SMTP probe -> `mx_only`.
    """
    email = (email or "").strip().lower()
    if not syntax_ok(email):
        return VERIFY_INVALID, "syntax error", "none"
    if disposable(email):
        return VERIFY_INVALID, "disposable domain", "none"
    # --- Part A local pre-checks: DNS MX fail-fast BEFORE any paid provider call ---
    if getattr(settings, "precheck_mx_fail_fast", True):
        try:
            mx_fast = has_mx(email)
        except Exception:  # noqa: BLE001
            mx_fast = True  # resolver failure must not hard-block; paid verifiers still fall through
        if not mx_fast:
            _note_attempt(attempt_sink, "mx_precheck", "rejected", "no_mx")
            return VERIFY_INVALID, "no MX/A record for domain", "mx_only"
    skip_reasons = skip_reasons or {}

    for provider in verifier_order(settings):
        if provider == "zerobounce":
            if zerobounce_verifier is None:
                reason = skip_reasons.get("zerobounce", "no_key")
                if reason not in ("no_key", ""):
                    _note_attempt(attempt_sink, "zerobounce", "skipped", reason)
                continue
            zb = None
            try:
                zb = zerobounce_verifier(email)
            except Exception as e:  # noqa: BLE001
                log.info("ZeroBounce verifier raised %s — falling through", type(e).__name__)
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
                    if st == VERIFY_UNKNOWN:
                        _note_attempt(attempt_sink, "zerobounce", "unknown", raw_st)
                        continue  # inconclusive -> next verifier
                    _note_attempt(attempt_sink, "zerobounce", _verdict_outcome(st), raw_st)
                    return st, label_detail, "zerobounce"
                # No status in response = transient/unusable -> next verifier
                _note_attempt(attempt_sink, "zerobounce", "error", zb.get("error") or "no_status")
            elif zb:
                mapped = _map_hunter_status(str(zb))
                if mapped:
                    st, label = mapped
                    if st == VERIFY_UNKNOWN:
                        _note_attempt(attempt_sink, "zerobounce", "unknown", label)
                        continue
                    _note_attempt(attempt_sink, "zerobounce", _verdict_outcome(st), label)
                    return st, f"zerobounce:{label}", "zerobounce"
                _note_attempt(attempt_sink, "zerobounce", "error", "unparseable")
            else:
                _note_attempt(attempt_sink, "zerobounce", "error", "no_result")
            continue

        if provider in ("myemailverifier", "quickemailverification", "verifalia"):
            verify_fn = {"myemailverifier": myemail_verifier, "quickemailverification": qev_verifier,
                         "verifalia": verifalia_verifier}[provider]
            if verify_fn is None:
                reason = skip_reasons.get(provider, "no_key")
                if reason not in ("no_key", ""):
                    _note_attempt(attempt_sink, provider, "skipped", reason)
                continue
            try:
                res = verify_fn(email)
            except Exception as e:  # noqa: BLE001
                log.info("%s verifier raised %s — falling through", provider, type(e).__name__)
                res = None
            st, detail, raw, err = _parse_modern_verdict(res)
            if st == VERIFY_VALID:
                _note_attempt(attempt_sink, provider, "accepted", raw or "valid")
                return VERIFY_VALID, detail or f"{provider}:{raw or 'valid'}", provider
            if st == VERIFY_CATCH_ALL:
                _note_attempt(attempt_sink, provider, "catch_all", raw or "catch_all")
                return VERIFY_CATCH_ALL, detail or f"{provider}:{raw or 'catch_all'}", provider
            if st not in (VERIFY_UNKNOWN, "", VERIFY_MX_OK) and st != "role_account":
                _note_attempt(attempt_sink, provider, "rejected", raw or st)
                return st, detail or f"{provider}:{raw or st}", provider
            _note_attempt(attempt_sink, provider, "error" if err else "unknown", err or raw or "unknown")
            continue

        if provider == "salesql_verify":
            if salesql_verifier is None:
                reason = skip_reasons.get("salesql_verify", "no_key")
                if reason not in ("no_key", ""):
                    _note_attempt(attempt_sink, "salesql_verify", "skipped", reason)
                continue
            try:
                res = salesql_verifier(email)
            except Exception as e:  # noqa: BLE001
                log.info("SalesQL verifier raised %s — falling through", type(e).__name__)
                res = None
            st, detail, raw, err = _parse_modern_verdict(res)
            if st == VERIFY_VALID:
                _note_attempt(attempt_sink, "salesql_verify", "accepted", raw or "valid")
                return VERIFY_VALID, detail or f"salesql:{raw or 'valid'}", "salesql"
            if st == VERIFY_CATCH_ALL:
                _note_attempt(attempt_sink, "salesql_verify", "catch_all", raw or "catch_all")
                return VERIFY_CATCH_ALL, detail or f"salesql:{raw or 'catch_all'}", "salesql"
            if st not in (VERIFY_UNKNOWN, "", VERIFY_MX_OK) and st != "role_account":
                _note_attempt(attempt_sink, "salesql_verify", "rejected", raw or st)
                return st, detail or f"salesql:{raw or st}", "salesql"
            if st == "role_account":
                _note_attempt(attempt_sink, "salesql_verify", "rejected", "role_account")
                return VERIFY_INVALID, detail or "salesql:role_account", "salesql"
            _note_attempt(attempt_sink, "salesql_verify", "error" if err else "unknown", err or raw or "unknown")
            continue

        if provider == "reoon":
            if reoon_verifier is None:
                reason = skip_reasons.get("reoon", "no_key")
                if reason not in ("no_key", ""):
                    _note_attempt(attempt_sink, "reoon", "skipped", reason)
                continue
            try:
                res = reoon_verifier(email)
            except Exception as e:  # noqa: BLE001
                log.info("Reoon verifier raised %s — falling through", type(e).__name__)
                res = None
            st, detail, raw, err = _parse_modern_verdict(res)
            if st == VERIFY_VALID:
                _note_attempt(attempt_sink, "reoon", "accepted", raw or "safe")
                return VERIFY_VALID, detail or f"reoon:{raw or 'safe'}", "reoon"
            if st == VERIFY_CATCH_ALL:
                _note_attempt(attempt_sink, "reoon", "catch_all", raw or "catch_all")
                return VERIFY_CATCH_ALL, detail or f"reoon:{raw or 'catch_all'}", "reoon"
            if st not in (VERIFY_UNKNOWN, "", VERIFY_MX_OK):
                _note_attempt(attempt_sink, "reoon", "rejected", raw or st)
                return st, detail or f"reoon:{raw or st}", "reoon"
            _note_attempt(attempt_sink, "reoon", "error" if err else "unknown", err or raw or "unknown")
            continue

    # 2) Legacy tail — free MX check first (0.5 Hunter credit only within cap)
    mx_ok = has_mx(email)
    if not mx_ok:
        _note_attempt(attempt_sink, "mx_only", "rejected", "no_mx")
        return VERIFY_INVALID, "no MX/A record for domain", "mx_only"

    if hunter_verifier is not None and getattr(settings, "hunter_verify", True):
        try:
            mapped = _map_hunter_status(hunter_verifier(email))
        except Exception as e:  # noqa: BLE001
            log.info("Hunter verifier failed: %s", type(e).__name__)
            mapped = None
        if mapped:
            st, label = mapped
            _note_attempt(attempt_sink, "hunter_verifier", _verdict_outcome(st), label)
            return st, f"hunter_verifier:{label}", "hunter_verifier"
        _note_attempt(attempt_sink, "hunter_verifier", "error", "no_result")

    if prospeo_verifier is not None:
        try:
            raw = prospeo_verifier(email)
        except Exception:  # noqa: BLE001
            raw = None
        st = normalize_verify_status(raw)
        m = {"valid": VERIFY_VALID, "catch_all": VERIFY_CATCH_ALL,
             "invalid": VERIFY_INVALID, "unknown": VERIFY_UNKNOWN}
        if st in m:
            _note_attempt(attempt_sink, "prospeo", _verdict_outcome(m[st]), st)
            return m[st], f"prospeo:{st}", "prospeo"

    if getattr(settings, "smtp_probe", False):
        probe = smtp_probe(email)
        if probe is True:
            _note_attempt(attempt_sink, "mx_only", "accepted", "smtp:250")
            return VERIFY_VALID, "smtp:250", "mx_only"
        if probe is False:
            _note_attempt(attempt_sink, "mx_only", "rejected", "smtp:550")
            return VERIFY_INVALID, "smtp:550", "mx_only"
        _note_attempt(attempt_sink, "mx_only", "unknown", "smtp:inconclusive")
        return VERIFY_MX_OK, "mx ok, smtp inconclusive", "mx_only"
    _note_attempt(attempt_sink, "mx_only", "unknown", "mx_only")
    return VERIFY_MX_OK, "mx ok (mx_only, not upstream-verified)", "mx_only"


def verify_email(email: str, settings, hunter_verifier=None, prospeo_verifier=None,
                 zerobounce_verifier=None, salesql_verifier=None, reoon_verifier=None,
                 myemail_verifier=None, qev_verifier=None, verifalia_verifier=None) -> tuple[str, str]:
    """Backward-compatible 2-tuple wrapper around verify_email_detailed."""
    st, detail, _ = verify_email_detailed(
        email, settings, hunter_verifier=hunter_verifier,
        prospeo_verifier=prospeo_verifier, zerobounce_verifier=zerobounce_verifier,
        salesql_verifier=salesql_verifier, reoon_verifier=reoon_verifier,
        myemail_verifier=myemail_verifier, qev_verifier=qev_verifier,
        verifalia_verifier=verifalia_verifier)
    return st, detail


def is_sendable(verify_status: str, settings) -> bool:
    return normalize_verify_status(verify_status) in settings.sendable_verify_statuses
