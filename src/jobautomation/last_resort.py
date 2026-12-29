"""Last-resort providers (Part A waterfall step 8) — ONLY used when their keys are set.

  * FullEnrich v2 — Bearer token, async enrichment (0 credits on miss). LAST resort.
  * Databar      — x-apikey header (NOT Bearer), async task_id + polling. LAST resort.
  * Hirebase     — x-api-key header; one-time 1,000 jobs + 100 company credits.

Every function returns None when the key is blank (never raises, never logs the key).
These run only at the very end of a waterfall — do not call them before Hunter/pattern/verifier steps.
"""
from __future__ import annotations

import logging
import time

from . import http
from . import provider_status

log = logging.getLogger("jobauto.last_resort")

FULLENRICH_V2 = "https://app.fullenrich.com/api/v2/contact/enrich"
DATABAR_SEARCH = "https://api.databar.ai/v1/search"
HIREBASE_JOBS = "https://api.hirebase.io/v1/jobs"

PROVIDER_FULLENRICH = "fullenrich"
PROVIDER_DATABAR = "databar"
PROVIDER_HIREBASE = "hirebase"


def fullenrich_enrich(payload: dict, api_key: str, *, db=None, timeout: int = 60,
                      http_client=http) -> dict | None:
    """FullEnrich v2 async enrichment. Returns None when key blank; dict otherwise."""
    key = (api_key or "").strip()
    if not key:
        return None
    if db is not None:
        ok, why = provider_status.health_check(db, PROVIDER_FULLENRICH)
        if not ok:
            return {"ok": False, "reason": f"skipped:{why}"}
    body = dict(payload or {})
    try:
        r = http_client.post(FULLENRICH_V2,
                             headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                             json=body, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        log.info("fullenrich unreachable: %s", type(e).__name__)
        if db is not None:
            provider_status.note_transient_failure(db, PROVIDER_FULLENRICH, None, str(e))
        return {"ok": False, "reason": "unreachable"}
    code = getattr(r, "status_code", 0) or 0
    if code in (401, 402, 403):
        if db is not None:
            provider_status.note_auth_failure(db, PROVIDER_FULLENRICH, code)
        return {"ok": False, "reason": f"auth_http_{code}"}
    if code == 429:
        if db is not None:
            provider_status.note_quota_failure(db, PROVIDER_FULLENRICH, code, "rate_limited", None)
        return {"ok": False, "reason": "quota_http_429"}
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {}
    return {"ok": code < 300, "status": code, "data": data}


def databar_search(query: dict, api_key: str, *, db=None, timeout: int = 60,
                   http_client=http, max_polls: int = 10, poll_seconds: float = 2.0,
                   sleep_fn=time.sleep) -> dict | None:
    """Databar async search (x-apikey header). Returns None when key blank."""
    key = (api_key or "").strip()
    if not key:
        return None
    if db is not None:
        ok, why = provider_status.health_check(db, PROVIDER_DATABAR)
        if not ok:
            return {"ok": False, "reason": f"skipped:{why}"}
    try:
        r = http_client.post(DATABAR_SEARCH,
                             headers={"x-apikey": key, "Content-Type": "application/json"},
                             json=dict(query or {}), timeout=timeout)
    except Exception as e:  # noqa: BLE001
        log.info("databar unreachable: %s", type(e).__name__)
        if db is not None:
            provider_status.note_transient_failure(db, PROVIDER_DATABAR, None, str(e))
        return {"ok": False, "reason": "unreachable"}
    code = getattr(r, "status_code", 0) or 0
    if code in (401, 402, 403):
        if db is not None:
            provider_status.note_auth_failure(db, PROVIDER_DATABAR, code)
        return {"ok": False, "reason": f"auth_http_{code}"}
    if code == 429:
        if db is not None:
            provider_status.note_quota_failure(db, PROVIDER_DATABAR, code, "rate_limited", None)
        return {"ok": False, "reason": "quota_http_429"}
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {}
    task_id = str((data or {}).get("task_id") or (data or {}).get("id") or "").strip()
    if code in (200, 201, 202) and task_id:
        return {"ok": True, "task_id": task_id, "status": code, "data": data}
    return {"ok": code < 300, "status": code, "data": data}


def hirebase_jobs(api_key: str, *, params: dict | None = None, db=None, timeout: int = 30,
                  http_client=http) -> dict | None:
    """Hirebase jobs listing (x-api-key header). Returns None when key blank."""
    key = (api_key or "").strip()
    if not key:
        return None
    if db is not None:
        ok, why = provider_status.health_check(db, PROVIDER_HIREBASE)
        if not ok:
            return {"ok": False, "reason": f"skipped:{why}"}
    try:
        r = http_client.get(HIREBASE_JOBS, headers={"x-api-key": key}, params=params or {},
                            timeout=timeout)
    except Exception as e:  # noqa: BLE001
        log.info("hirebase unreachable: %s", type(e).__name__)
        if db is not None:
            provider_status.note_transient_failure(db, PROVIDER_HIREBASE, None, str(e))
        return {"ok": False, "reason": "unreachable"}
    code = getattr(r, "status_code", 0) or 0
    if code in (401, 402, 403):
        if db is not None:
            provider_status.note_auth_failure(db, PROVIDER_HIREBASE, code)
        return {"ok": False, "reason": f"auth_http_{code}"}
    if code == 429:
        if db is not None:
            provider_status.note_quota_failure(db, PROVIDER_HIREBASE, code, "rate_limited", None)
        return {"ok": False, "reason": "quota_http_429"}
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {}
    return {"ok": code < 300, "status": code, "data": data}
