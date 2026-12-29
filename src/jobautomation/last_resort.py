"""Last-resort providers (Part A waterfall step 8) — ONLY used when their keys are set.

  * FullEnrich v2 — Bearer token; bulk enrich POST /contact/enrich/bulk (work_emails only, 1 credit found / 0 miss).
       Poll GET /contact/enrich/bulk/{id}. LAST resort.
  * Databar      — x-apikey header (NOT Bearer); waterfall run POST /v1/waterfalls/{id}/run -> task_id ->
       poll GET /v1/tasks/{task_id}. Requires DATABAR_WATERFALL_ID + DATABAR_ENRICHMENT_IDS. LAST resort.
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

FULLENRICH_V2 = "https://app.fullenrich.com/api/v2/contact/enrich/bulk"
HIREBASE_JOBS = "https://api.hirebase.io/v1/jobs"

PROVIDER_FULLENRICH = "fullenrich"
PROVIDER_DATABAR = "databar"
PROVIDER_HIREBASE = "hirebase"


def fullenrich_enrich(contacts: list[dict], api_key: str, *, db=None, timeout: int = 60,
                      http_client=http, name: str = "jobautomation last-resort") -> dict | None:
    """FullEnrich v2 bulk enrichment (POST /contact/enrich/bulk).

    Each contact: {first_name, last_name, domain|company_name, linkedin_url?}; work_emails only (1 credit
    per found work email, 0 on miss). Returns {"ok", "enrichment_id"?, ...}; None when the key is blank.
    Results arrive async — poll fullenrich_result(enrichment_id) or provide your own webhook."""
    key = (api_key or "").strip()
    if not key:
        return None
    if db is not None:
        ok, why = provider_status.health_check(db, PROVIDER_FULLENRICH)
        if not ok:
            return {"ok": False, "reason": f"skipped:{why}"}
    data_rows = []
    for c in (contacts or [])[:10]:
        row = {k: str(c.get(k, "") or "") for k in ("first_name", "last_name", "domain", "company_name", "linkedin_url")}
        row = {k: v for k, v in row.items() if v}
        if not (row.get("first_name") and row.get("last_name") and (row.get("domain") or row.get("company_name") or row.get("linkedin_url"))):
            continue
        row["enrich_fields"] = ["contact.work_emails"]
        data_rows.append(row)
    if not data_rows:
        return {"ok": False, "reason": "no_valid_contacts"}
    body = {"name": str(name or "jobautomation")[:80], "data": data_rows}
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
    enrichment_id = str((data or {}).get("id") or (data or {}).get("enrichment_id") or "").strip()
    if code in (200, 201, 202):
        if db is not None:
            provider_status.note_success(db, PROVIDER_FULLENRICH)
        return {"ok": True, "status": code, "enrichment_id": enrichment_id, "data": data}
    return {"ok": False, "status": code, "reason": f"http_{code}", "data": data}


def fullenrich_result(enrichment_id: str, api_key: str, *, db=None, timeout: int = 30,
                      http_client=http) -> dict | None:
    """Poll a FullEnrich bulk enrichment (GET /contact/enrich/bulk/{id}). None when key blank."""
    key = (api_key or "").strip()
    if not key:
        return None
    eid = str(enrichment_id or "").strip()
    if not eid:
        return {"ok": False, "reason": "missing_enrichment_id"}
    try:
        r = http_client.get(f"{FULLENRICH_V2}/{eid}",
                            headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        log.info("fullenrich result unreachable: %s", type(e).__name__)
        return {"ok": False, "reason": "unreachable"}
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {}
    return {"ok": getattr(r, "status_code", 0) in (200,), "status": getattr(r, "status_code", 0), "data": data}


def databar_waterfall_run(waterfall_id: str, params: dict, enrichments: list[int], api_key: str, *,
                          email_verifier: int | None = None, db=None, timeout: int = 60,
                          http_client=http) -> dict | None:
    """Databar waterfall run (POST /v1/waterfalls/{id}/run, x-apikey header). Returns None when key blank.

    The waterfall identifier and the enrichment IDs are workspace-specific — set them via
    DATABAR_WATERFALL_ID / DATABAR_ENRICHMENT_IDS. Async: returns {"ok", "task_id"}; poll databar_task()."""
    key = (api_key or "").strip()
    if not key:
        return None
    wid = str(waterfall_id or "").strip()
    enr = [int(e) for e in (enrichments or []) if str(e).strip().isdigit()]
    if not wid or not enr:
        return {"ok": False, "reason": "config_needs_DATABAR_WATERFALL_ID_and_ENRICHMENT_IDS"}
    if db is not None:
        ok, why = provider_status.health_check(db, PROVIDER_DATABAR)
        if not ok:
            return {"ok": False, "reason": f"skipped:{why}"}
    body: dict = {"params": dict(params or {}), "enrichments": enr}
    if email_verifier is not None:
        body["email_verifier"] = int(email_verifier)
    try:
        r = http_client.post(f"https://api.databar.ai/v1/waterfalls/{wid}/run",
                             headers={"x-apikey": key, "Content-Type": "application/json"},
                             json=body, timeout=timeout)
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
    if code in (406, 429):
        if db is not None and code == 429:
            provider_status.note_quota_failure(db, PROVIDER_DATABAR, code, "rate_limited", None)
        return {"ok": False, "reason": f"quota_http_{code}"}
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {}
    task_id = str((data or {}).get("task_id") or "").strip()
    if code in (200, 201, 202) and task_id:
        if db is not None:
            provider_status.note_success(db, PROVIDER_DATABAR)
        return {"ok": True, "task_id": task_id, "status": code, "data": data}
    return {"ok": code < 300, "status": code, "data": data}


def databar_task(task_id: str, api_key: str, *, db=None, timeout: int = 30,
                 http_client=http) -> dict | None:
    """Poll a Databar waterfall/enrichment task (GET /v1/tasks/{task_id}). None when key blank."""
    key = (api_key or "").strip()
    if not key:
        return None
    tid = str(task_id or "").strip()
    if not tid:
        return {"ok": False, "reason": "missing_task_id"}
    try:
        r = http_client.get(f"https://api.databar.ai/v1/tasks/{tid}",
                            headers={"x-apikey": key}, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        log.info("databar task unreachable: %s", type(e).__name__)
        return {"ok": False, "reason": "unreachable"}
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {}
    status = str((data or {}).get("status") or "").strip().lower()
    return {"ok": getattr(r, "status_code", 0) in (200,), "status": status, "data": data}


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
