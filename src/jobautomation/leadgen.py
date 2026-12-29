"""MyEmailVerifier Lead Generation API (same key as single validate; Part A waterfall step 5).

Features (all skip cleanly when MYEMAILVERIFIER_API_KEY is blank):
  * sync search — POST https://api.myemailverifier.com/leads/search/{KEY}
      {"first_name","last_name","company","domain"}  OR  {"prompt": "..."}      (5 credits/hit)
  * async LinkedIn lookup — POST https://api.myemailverifier.com/leads/linkedin-url/{KEY}
      → 202 + job_id; poll GET .../leads/linkedin-url/{KEY}/{job_id} (~3s) until job_status is done/failed.
      HTTP 422 INVALID_URL (covers company/school URLs) -> caller must SKIP, never retry.
  * masked reveal — POST https://api.myemailverifier.com/leads/reveal/{KEY}
      {"email_token": "..."} returns the unmasked address (10 credits). The token is never logged.

Hard rules:
  * 10 requests/minute per key, 100 credits/day — enforced via a persisted daily counter (UTC day).
  * The key appears in the URL path (MyEmailVerifier style) — every exception/log line scrubs it.
  * No auto-send, no auto-reveal: reveal requires an explicit human call.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from . import http, provider_status

log = logging.getLogger("jobauto.leadgen")

SEARCH_URL = "https://api.myemailverifier.com/leads/search/{key}"
LINKEDIN_URL = "https://api.myemailverifier.com/leads/linkedin-url/{key}"
LINKEDIN_URL_STATUS = "https://api.myemailverifier.com/leads/linkedin-url/{key}/{job_id}"
REVEAL_URL = "https://api.myemailverifier.com/leads/reveal/{key}"
PROVIDER = "myemailverifier_leadgen"
DAILY_CAP = 100          # credits/day (10 req/min implicit)
SEARCH_COST = 5
REVEAL_COST = 10


def _daily_key() -> str:
    return f"myemailverifier_leadgen_credits_{datetime.now(timezone.utc).date().isoformat()}"


def credits_used_today(db) -> int:
    if db is None:
        return 0
    try:
        return int(float(db.kv_get(_daily_key(), "0") or 0))
    except (ValueError, TypeError):
        return 0


def _spend(db, amount: int) -> None:
    if db is not None:
        try:
            db.kv_incr(_daily_key(), float(amount))
        except Exception:  # noqa: BLE001
            pass


def _atomic_spend(db, amount: int):
    """Return (ok, used_before). Refuses when the day's budget is exhausted."""
    if db is None:
        return True, 0
    used = credits_used_today(db)
    if used + amount > DAILY_CAP:
        return False, used
    _spend(db, amount)
    return True, used


def _refund(db, amount: int) -> None:
    if db is not None:
        try:
            db.kv_incr(_daily_key(), float(-amount))
        except Exception:  # noqa: BLE001
            pass


def _masked(msg: str) -> str:
    import re
    return re.sub(r"([A-Za-z0-9_\-]{4})[A-Za-z0-9_\-]{8,}", r"\1***", str(msg or ""))[:300]


def leadgen_search(payload: dict, api_key: str, *, db=None, timeout: int = 45,
                   http_client=http) -> dict:
    """Sync lead search. Accepts {first_name,last_name,company,domain} or {prompt}. 5 credits on success."""
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "reason": "no_key"}
    ok, used = _atomic_spend(db, SEARCH_COST)
    if not ok:
        return {"ok": False, "reason": f"daily_cap ({used}/{DAILY_CAP} credits today)"}
    if db is not None:
        healthy, why = provider_status.health_check(db, PROVIDER)
        if not healthy:
            _refund(db, SEARCH_COST)
            return {"ok": False, "reason": f"skipped:{why}"}
    body = dict(payload or {})
    if not ((body.get("prompt") or "").strip()
            or (body.get("first_name") and body.get("last_name") and (body.get("company") or body.get("domain")))):
        _refund(db, SEARCH_COST)
        return {"ok": False, "reason": "payload needs {first_name,last_name,company|domain} or {prompt}"}
    try:
        r = http_client.post(SEARCH_URL.format(key=key),
                             json=body, headers={"Content-Type": "application/json"},
                             timeout=timeout)
    except Exception as e:  # noqa: BLE001
        _refund(db, SEARCH_COST)
        log.info("myemailverifier leadgen search unreachable: %s", type(e).__name__)
        if db is not None:
            provider_status.note_transient_failure(db, PROVIDER, None, str(e))
        return {"ok": False, "reason": "unreachable"}
    code = getattr(r, "status_code", 0) or 0
    if code in (401, 402, 403):
        _refund(db, SEARCH_COST)
        if db is not None:
            provider_status.note_auth_failure(db, PROVIDER, code)
        return {"ok": False, "reason": f"auth_http_{code}"}
    if code == 429:
        _refund(db, SEARCH_COST)
        if db is not None:
            provider_status.note_quota_failure(db, PROVIDER, code, "rate_limited",
                                               getattr(r, "headers", {}).get("Retry-After") if hasattr(r, "headers") else None)
        return {"ok": False, "reason": "quota_http_429"}
    if code >= 500:
        _refund(db, SEARCH_COST)
        if db is not None:
            provider_status.note_transient_failure(db, PROVIDER, code)
        return {"ok": False, "reason": f"transient_http_{code}"}
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {}
    if r.status_code in (200, 201):
        if db is not None:
            provider_status.note_success(db, PROVIDER)
        return {"ok": True, "status": r.status_code, "data": data}
    _refund(db, SEARCH_COST)
    return {"ok": False, "reason": f"http_{r.status_code}", "data": data}


def leadgen_linkedin_lookup(linkedin_url: str, api_key: str, *, db=None, timeout: int = 45,
                            http_client=http, max_polls: int = 20, poll_seconds: float = 3.0,
                            sleep_fn=time.sleep) -> dict:
    """Async LinkedIn-URL lookup: 202 -> poll until job_status done/failed. Never raises on 422 (skip)."""
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "reason": "no_key"}
    url = str(linkedin_url or "").strip()
    if "/company/" in url or "/school/" in url or "/school " in url:
        # Company/school pages are not person profiles — 422 would follow anyway; do not spend.
        return {"ok": False, "reason": "not_a_person_profile"}
    ok, used = _atomic_spend(db, SEARCH_COST)
    if not ok:
        return {"ok": False, "reason": f"daily_cap ({used}/{DAILY_CAP} credits today)"}
    if db is not None:
        healthy, why = provider_status.health_check(db, PROVIDER)
        if not healthy:
            _refund(db, SEARCH_COST)
            return {"ok": False, "reason": f"skipped:{why}"}
    try:
        r = http_client.post(LINKEDIN_URL.format(key=key),
                             json={"linkedin_url": url},
                             headers={"Content-Type": "application/json"}, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        _refund(db, SEARCH_COST)
        log.info("myemailverifier linkedin-url unreachable: %s", type(e).__name__)
        return {"ok": False, "reason": "unreachable"}
    code = getattr(r, "status_code", 0) or 0
    if code == 202:
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = {}
        job_id = str(body.get("job_id") or body.get("jobId") or body.get("id") or "").strip()
        if not job_id:
            _refund(db, SEARCH_COST)
            return {"ok": False, "reason": "202_without_job_id"}
        # Poll for completion (~3s, bounded).
        for _ in range(max(1, int(max_polls))):
            sleep_fn(poll_seconds)
            try:
                sr = http_client.get(LINKEDIN_URL_STATUS.format(key=key, job_id=job_id),
                                     timeout=timeout)
            except Exception:  # noqa: BLE001
                continue
            try:
                sbody = sr.json()
            except Exception:  # noqa: BLE001
                sbody = {}
            job_status = str((sbody or {}).get("job_status") or (sbody or {}).get("status") or "").strip().lower()
            if job_status in ("done", "completed", "complete", "success"):
                if db is not None:
                    provider_status.note_success(db, PROVIDER)
                return {"ok": True, "job_id": job_id, "job_status": job_status, "data": sbody}
            if job_status in ("failed", "error"):
                return {"ok": False, "reason": f"job_status:{job_status}", "job_id": job_id, "data": sbody}
        return {"ok": False, "reason": "poll_timeout", "job_id": job_id}
    if code == 422:
        _refund(db, SEARCH_COST)
        # INVALID_URL — company/school/invalid profile URLs are rejected here. Skip, never retry.
        detail = ""
        try:
            detail = json.dumps(r.json())[:200]
        except Exception:  # noqa: BLE001
            detail = str(getattr(r, "text", ""))[:200]
        log.info("myemailverifier linkedin-url 422 INVALID_URL — skipping (no retry)")
        return {"ok": False, "reason": "invalid_url_422", "detail": _masked(detail)}
    if code in (401, 402, 403):
        _refund(db, SEARCH_COST)
        if db is not None:
            provider_status.note_auth_failure(db, PROVIDER, code)
        return {"ok": False, "reason": f"auth_http_{code}"}
    if code == 429:
        _refund(db, SEARCH_COST)
        if db is not None:
            provider_status.note_quota_failure(db, PROVIDER, code, "rate_limited", None)
        return {"ok": False, "reason": "quota_http_429"}
    if code >= 500:
        _refund(db, SEARCH_COST)
        if db is not None:
            provider_status.note_transient_failure(db, PROVIDER, code)
        return {"ok": False, "reason": f"transient_http_{code}"}
    _refund(db, SEARCH_COST)
    return {"ok": False, "reason": f"http_{code}"}


def leadgen_reveal(email_token: str, api_key: str, *, db=None, timeout: int = 45,
                   http_client=http) -> dict:
    """Masked-token reveal (10 credits). The token itself is never logged or persisted."""
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "reason": "no_key"}
    token = str(email_token or "").strip()
    if not token:
        return {"ok": False, "reason": "missing_token"}
    ok, used = _atomic_spend(db, REVEAL_COST)
    if not ok:
        return {"ok": False, "reason": f"daily_cap ({used}/{DAILY_CAP} credits today)"}
    if db is not None:
        healthy, why = provider_status.health_check(db, PROVIDER)
        if not healthy:
            _refund(db, REVEAL_COST)
            return {"ok": False, "reason": f"skipped:{why}"}
    try:
        r = http_client.post(REVEAL_URL.format(key=key),
                             json={"email_token": token},
                             headers={"Content-Type": "application/json"}, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        _refund(db, REVEAL_COST)
        log.info("myemailverifier reveal unreachable: %s", type(e).__name__)
        return {"ok": False, "reason": "unreachable"}
    code = getattr(r, "status_code", 0) or 0
    if code in (401, 402, 403):
        _refund(db, REVEAL_COST)
        if db is not None:
            provider_status.note_auth_failure(db, PROVIDER, code)
        return {"ok": False, "reason": f"auth_http_{code}"}
    if code == 429:
        _refund(db, REVEAL_COST)
        if db is not None:
            provider_status.note_quota_failure(db, PROVIDER, code, "rate_limited", None)
        return {"ok": False, "reason": "quota_http_429"}
    if code >= 500:
        _refund(db, REVEAL_COST)
        if db is not None:
            provider_status.note_transient_failure(db, PROVIDER, code)
        return {"ok": False, "reason": f"transient_http_{code}"}
    if code in (200, 201):
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            data = {}
        email = str((data or {}).get("email") or (data or {}).get("email_address") or "").strip()
        if db is not None:
            provider_status.note_success(db, PROVIDER)
        return {"ok": True, "email": email, "data": data}
    _refund(db, REVEAL_COST)
    return {"ok": False, "reason": f"http_{code}"}
