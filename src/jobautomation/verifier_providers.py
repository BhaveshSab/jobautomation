"""Third-party email VERIFICATION providers (Part A waterfall steps 2, 3, 5).

Every provider here:
  * skips cleanly (returns None + reason "no_key") when its API key is blank — never raises;
  * NEVER puts the raw key in logs, exceptions, DB rows or tracebacks (query-auth is masked by
    http.mask_url; path-auth URLs go through masked_request()/masked_log());
  * persists breaker state in the SQLite `provider_status` table (401/402/403 -> disabled,
    429/daily-cap -> cooldown until next UTC midnight or Retry-After, transient -> bounded retries);
  * counts credits ONLY on non-error verdicts.

Providers:
  step 2: MyEmailVerifier  — GET https://api.myemailverifier.com/api/validate_single.php?apikey=...&email=...
          (fallback client.myemailverifier.com/verifier/validate_single/{email}/{KEY});
          getcredits helper: https://client.myemailverifier.com/verifier/getcredits/{KEY}
  step 3: QuickEmailVerification — GET https://api.quickemailverification.com/v1/verify
  step 5: Verifalia v2.7 — Basic Auth, STANDARD plan only (1 credit; never High=2 / Extreme=4).
"""
from __future__ import annotations

import base64
import logging
import re

from .models import VERIFY_CATCH_ALL, VERIFY_INVALID, VERIFY_MX_OK, VERIFY_UNKNOWN, VERIFY_VALID
from . import http, provider_status

log = logging.getLogger("jobauto.verify_providers")

MYEMAILVERIFIER_VALIDATE = "https://api.myemailverifier.com/api/validate_single.php"
MYEMAILVERIFIER_VALIDATE_PATH = "https://client.myemailverifier.com/verifier/validate_single/{email}/{key}"
MYEMAILVERIFIER_CREDITS_PATH = "https://client.myemailverifier.com/verifier/getcredits/{key}"
QUICKEMAILVERIFICATION = "https://api.quickemailverification.com/v1/verify"
VERIFALIA_BASE = "https://api.verifalia.com/v2.7/"

_TOKEN_RE = re.compile(r"([A-Za-z0-9_\-]{4})[A-Za-z0-9_\-]{8,}")


def masked_log(msg: str, *args) -> None:
    """Log a pre-formatted message with token-like substrings scrubbed (never include raw keys)."""
    try:
        text = msg % args if args else msg
    except TypeError:
        text = str(msg)
    log.info("%s", _TOKEN_RE.sub(r"\1***", str(text)))


def _empty(reason: str) -> dict:
    return {"status": VERIFY_UNKNOWN, "detail": reason, "raw_status": "", "error": reason, "credit": False}


def _mask_text(s: str) -> str:
    return _TOKEN_RE.sub(r"\1***", str(s or ""))[:240]


def _map_myemailverifier(body) -> dict:
    """Tolerant mapping of MyEmailVerifier validate_single.php payloads."""
    if not isinstance(body, dict):
        return _empty("bad_response")
    raw = str(body.get("status") or body.get("result") or body.get("verdict") or "").strip()
    sub = str(body.get("sub_status") or body.get("subStatus") or "").strip()
    low = raw.lower().replace(" ", "_").replace("-", "_")
    detail = f"myemailverifier:{raw or 'unknown'}" + (f" ({sub})" if sub else "")
    if low in ("valid", "deliverable", "ok", "safe", "success"):
        return {"status": VERIFY_VALID, "detail": detail, "raw_status": raw, "error": "", "credit": True}
    if low in ("invalid", "undeliverable", "bad", "failed", "error", "do_not_mail", "spamtrap", "abuse", "disabled"):
        return {"status": VERIFY_INVALID, "detail": detail, "raw_status": raw, "error": "", "credit": True}
    if low in ("accept_all", "acceptall", "catchall", "catch_all", "role_accept_all"):
        return {"status": VERIFY_CATCH_ALL, "detail": detail, "raw_status": raw, "error": "", "credit": True}
    if low == "disposable":
        return {"status": VERIFY_INVALID, "detail": detail + " (disposable)", "raw_status": raw, "error": "", "credit": True}
    if low in ("unknown", "", "greylisted", "catch_all_unknown", "pending"):
        return {"status": VERIFY_UNKNOWN, "detail": detail or "myemailverifier:unknown",
                "raw_status": raw, "error": "", "credit": False}
    return {"status": VERIFY_UNKNOWN, "detail": detail, "raw_status": raw, "error": "", "credit": False}


def myemailverifier_verify(email: str, api_key: str, *, db=None, timeout: int = 30,
                           http_client=http) -> dict | None:
    """MyEmailVerifier single validate (step 2 of the waterfall). None = provider not configured."""
    key = (api_key or "").strip()
    if not key:
        return None
    provider = "myemailverifier"
    if db is not None:
        ok, why = provider_status.health_check(db, provider)
        if not ok:
            log.info("myemailverifier skipped — %s", why)
            return _empty(f"skipped:{why}")
    try:
        r = http_client.get(MYEMAILVERIFIER_VALIDATE,
                            params={"apikey": key, "email": email}, timeout=timeout)
    except Exception:  # noqa: BLE001 — try documented path-auth fallback before giving up
        log.info("myemailverifier query-auth failed — trying path-auth fallback")
        r = None
        try:
            r = http_client.get(MYEMAILVERIFIER_VALIDATE_PATH.format(email=email, key=key),
                                timeout=timeout)
        except Exception as e2:  # noqa: BLE001
            masked_log("myemailverifier unreachable: %s", type(e2).__name__)
            if db is not None:
                provider_status.note_transient_failure(db, provider, None, str(e2))
            return _empty("unreachable")
    code = getattr(r, "status_code", 0) or 0
    if code in (401, 402, 403):
        if db is not None:
            provider_status.note_auth_failure(db, provider, code)
        return _empty(f"auth_http_{code}")
    if code == 429:
        retry_after = None
        try:
            retry_after = r.headers.get("Retry-After")
        except Exception:  # noqa: BLE001
            retry_after = None
        if db is not None:
            provider_status.note_quota_failure(db, provider, code, "rate_limited", retry_after)
        return _empty("quota_http_429")
    if code >= 500 or code == 504:
        if db is not None:
            provider_status.note_transient_failure(db, provider, code)
        return _empty(f"transient_http_{code}")
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = None
    out = _map_myemailverifier(body)
    if out["status"] == VERIFY_UNKNOWN and out.get("error"):
        return out
    if db is not None:
        provider_status.note_success(db, provider)
    out["body"] = body if isinstance(body, dict) else {}
    return out


def myemailverifier_get_credits(api_key: str, *, http_client=http, timeout: int = 20) -> dict:
    """Balance/credit helper (free; never mutates credits)."""
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "reason": "no_key"}
    try:
        r = http_client.get(MYEMAILVERIFIER_CREDITS_PATH.format(key=key), timeout=timeout)
    except Exception as e:  # noqa: BLE001
        masked_log("myemailverifier getcredits failed: %s", type(e).__name__)
        return {"ok": False, "reason": "unreachable"}
    code = getattr(r, "status_code", 0) or 0
    if code != 200:
        return {"ok": False, "reason": f"http_{code}"}
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = {}
    credits = None
    if isinstance(body, dict):
        for k in ("credits", "credit", "available_credits", "balance", "remaining"):
            if k in body:
                credits = body[k]
                break
    return {"ok": True, "credits": credits, "raw": body if isinstance(body, dict) else {}}


def _parse_qev_bool(v) -> bool | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("true", "1", "yes", "y"):
        return True
    if s in ("false", "0", "no", "n", ""):
        return False
    return None


def quickemailverification_verify(email: str, api_key: str, *, sandbox: bool = False, db=None,
                                  timeout: int = 30, http_client=http) -> dict | None:
    """QuickEmailVerification single validate (step 3). `sandbox=True` hits the free sandbox instead."""
    key = (api_key or "").strip()
    if not key:
        return None
    provider = "quickemailverification"
    if db is not None:
        ok, why = provider_status.health_check(db, provider)
        if not ok:
            log.info("quickemailverification skipped — %s", why)
            return _empty(f"skipped:{why}")
    params = {"api_key": key, "email": email, "timeout": 25}
    if sandbox:
        params["sandbox"] = "true"
    try:
        r = http_client.get(QUICKEMAILVERIFICATION, params=params, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        masked_log("quickemailverification unreachable: %s", type(e).__name__)
        if db is not None:
            provider_status.note_transient_failure(db, provider, None, str(e))
        return _empty("unreachable")
    code = getattr(r, "status_code", 0) or 0
    if code in (401, 402, 403):
        if db is not None:
            provider_status.note_auth_failure(db, provider, code)
        return _empty(f"auth_http_{code}")
    if code == 429:
        retry_after = None
        try:
            retry_after = r.headers.get("Retry-After")
        except Exception:  # noqa: BLE001
            retry_after = None
        if db is not None:
            provider_status.note_quota_failure(db, provider, code, "rate_limited", retry_after)
        return _empty("quota_http_429")
    if code >= 500 or code == 504:
        if db is not None:
            provider_status.note_transient_failure(db, provider, code)
        return _empty(f"transient_http_{code}")
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return _empty("bad_response")
    safe = _parse_qev_bool(body.get("safe_to_send"))
    disposable = _parse_qev_bool(body.get("disposable"))
    accept_all = _parse_qev_bool(body.get("accept_all"))
    raw = str(body.get("result") or body.get("status") or "").strip()
    verdict_label = raw or ("safe" if safe else ("unsafe" if safe is False else "unknown"))
    detail = f"quickemailverification:{verdict_label}"
    if disposable is True:
        out = {"status": VERIFY_INVALID, "detail": detail + " (disposable)", "raw_status": raw, "error": "", "credit": True}
    elif accept_all is True:
        out = {"status": VERIFY_CATCH_ALL, "detail": detail + " (accept_all)", "raw_status": raw, "error": "", "credit": True}
    elif safe is True:
        out = {"status": VERIFY_VALID, "detail": detail, "raw_status": raw, "error": "", "credit": True}
    elif safe is False:
        out = {"status": VERIFY_INVALID, "detail": detail, "raw_status": raw, "error": "", "credit": True}
    else:
        out = {"status": VERIFY_UNKNOWN, "detail": detail, "raw_status": raw, "error": "", "credit": False}
    if db is not None:
        provider_status.note_success(db, provider)
    out["body"] = body
    return out


def verifalia_verify(email: str, user: str, password: str, *, db=None, timeout: int = 30,
                     http_client=http, quality: str = "Standard") -> dict | None:
    """Verifalia v2.7 single email validation. STANDARD plan ONLY (1 credit) — never High (2) or Extreme (4)."""
    u, p = (user or "").strip(), (password or "").strip()
    if not u or not p:
        return None
    if str(quality).lower() != "standard":
        # Hard guard: caller bug would burn 2-4 credits per validation.
        log.warning("verifalia: non-Standard quality %r refused (spec: Standard only, 1 credit)", quality)
        return _empty("refused_non_standard_quality")
    provider = "verifalia"
    if db is not None:
        ok, why = provider_status.health_check(db, provider)
        if not ok:
            log.info("verifalia skipped — %s", why)
            return _empty(f"skipped:{why}")
    token = base64.b64encode(f"{u}:{p}".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json",
               "Accept": "application/json"}
    body = {"inputData": {"emails": [email]}, "quality": "Standard"}
    try:
        r = http_client.post(VERIFALIA_BASE + "email-validations", headers=headers, json=body,
                             timeout=timeout)
    except Exception as e:  # noqa: BLE001
        masked_log("verifalia unreachable: %s", type(e).__name__)
        if db is not None:
            provider_status.note_transient_failure(db, provider, None, str(e))
        return _empty("unreachable")
    code = getattr(r, "status_code", 0) or 0
    if code in (401, 402, 403):
        if db is not None:
            provider_status.note_auth_failure(db, provider, code)
        return _empty(f"auth_http_{code}")
    if code == 429:
        retry_after = None
        try:
            retry_after = r.headers.get("Retry-After")
        except Exception:  # noqa: BLE001
            retry_after = None
        if db is not None:
            provider_status.note_quota_failure(db, provider, code, "rate_limited", retry_after)
        return _empty("quota_http_429")
    if code >= 500 or code == 504:
        if db is not None:
            provider_status.note_transient_failure(db, provider, code)
        return _empty(f"transient_http_{code}")
    try:
        body_json = r.json()
    except Exception:  # noqa: BLE001
        body_json = None
    # Verifalia v2.7 wraps results under entries/status depending on async mode; parse tolerantly.
    status = VERIFY_UNKNOWN
    raw = ""
    entries = []
    if isinstance(body_json, dict):
        entries = body_json.get("entries") or body_json.get("email-validations") or body_json.get("validations") or []
        if isinstance(entries, list) and entries:
            verdict = str((entries[0] or {}).get("emailValidation", {}).get("classification")
                          or (entries[0] or {}).get("classification")
                          or (entries[0] or {}).get("status") or "").strip()
            raw = verdict
            low = verdict.lower()
            if low == "deliverable":
                status = VERIFY_VALID
            elif low in ("undeliverable", "invalid"):
                status = VERIFY_INVALID
            elif low in ("risky", "catch-all", "catch_all"):
                status = VERIFY_CATCH_ALL
            elif low == "unknown":
                status = VERIFY_UNKNOWN
        else:
            status_raw = str(body_json.get("status") or body_json.get("state") or "").lower()
            if status_raw in ("inqueue", "in_progress", "processing"):
                # Async mode: never burn a second call automatically — fall through the waterfall.
                return {"status": VERIFY_UNKNOWN, "detail": "verifalia:async_pending",
                        "raw_status": status_raw, "error": "", "credit": False}
    credit = status in (VERIFY_VALID, VERIFY_INVALID, VERIFY_CATCH_ALL)
    if db is not None:
        provider_status.note_success(db, provider)
    return {"status": status, "detail": f"verifalia:{raw or status}", "raw_status": raw,
            "error": "", "credit": credit}
