"""Provider circuit breakers backed by the SQLite `provider_status` table.

Rules implemented (from the Part A spec):
  * 401 / 402 / 403           -> provider disabled immediately (one clear log line);
                                 cooldown_until support (Snov.io stays paused until 2027-01-01).
  * 429 / daily-quota errors  -> cooldown_until = next UTC midnight (honors Retry-After when present).
  * 504 / connection/read     -> 1-2 exponential-backoff retries at the call site, then a short
    timeouts                   consecutive-failure cooldown (threshold 3) for this provider only.
  * Health persists across runs in `provider_status`.
  * Zero secrets in logs: last_error is mask-scrubbed by the caller (http.mask_url) before storage.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

log = logging.getLogger("jobauto.provider_status")

# Keep this import light — db is only needed when a Database is passed in.
AUTH_CODES = {401, 402, 403}
QUOTA_CODES = {429}
TRANSIENT_CODES = {500, 502, 503, 504}
TRANSIENT_THRESHOLD = 3          # consecutive transient failures before a short cooldown
TRANSIENT_COOLDOWN_MINUTES = 15


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str) -> datetime | None:
    v = str(value or "").strip()
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def next_utc_midnight_iso() -> str:
    now = _now()
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.isoformat(timespec="seconds")


def health_check(db, provider: str) -> tuple[bool, str]:
    """Return (healthy, reason). Unhealthy providers must not be called."""
    if db is None:
        return True, ""
    try:
        row = db.provider_status_get(provider)
    except Exception:  # noqa: BLE001 — a broken ledger must not brick the pipeline
        return True, ""
    state = str(row.get("state") or "ok")
    if state == "disabled":
        return False, f"disabled (HTTP {row.get('last_status_code') or 'n/a'}: {row.get('last_error') or 'auth/quota'})"
    until = _parse_iso(str(row.get("cooldown_until") or ""))
    if until and until > _now():
        if state == "cooldown":
            return False, f"cooldown until {until.isoformat(timespec='minutes')}Z"
        return False, f"paused until {until.isoformat(timespec='minutes')}Z"
    return True, ""


def is_healthy(db, provider: str) -> bool:
    return health_check(db, provider)[0]


def note_success(db, provider: str) -> None:
    if db is None:
        return
    try:
        db.provider_status_set(provider, state="ok", cooldown_until="",
                               consecutive_failures=0, last_error="")
    except Exception:  # noqa: BLE001
        pass


def note_auth_failure(db, provider: str, status_code: int | None, error: str = "") -> None:
    """401/402/403: disable the provider outright until a human resets it."""
    msg = f"auth HTTP {status_code}: {error}".strip()[:280]
    log.warning("provider %s disabled — %s", provider, msg)
    if db is not None:
        try:
            db.provider_status_set(provider, state="disabled", cooldown_until="",
                                   consecutive_failures=0, last_status_code=status_code,
                                   last_error=msg)
        except Exception:  # noqa: BLE001
            pass


def note_quota_failure(db, provider: str, status_code: int | None, error: str = "",
                       retry_after: str | None = None) -> None:
    """429/daily quota: cooldown until next UTC midnight (or Retry-After, whichever applies)."""
    cooldown = next_utc_midnight_iso()
    if retry_after:
        ra = str(retry_after).strip()
        try:
            secs = float(ra)
            if secs > 0:
                cooldown = (_now() + timedelta(seconds=min(secs, 86400 * 2))).isoformat(timespec="seconds")
        except ValueError:
            parsed = _parse_iso(ra)  # some providers send HTTP-date, rarely ISO — accept ISO only
            if parsed and parsed > _now():
                cooldown = parsed.isoformat(timespec="seconds")
    msg = f"quota HTTP {status_code}: {error}".strip()[:280]
    log.info("provider %s cooled down until %s — %s", provider, cooldown, msg)
    if db is not None:
        try:
            db.provider_status_set(provider, state="cooldown", cooldown_until=cooldown,
                                   consecutive_failures=0, last_status_code=status_code,
                                   last_error=msg)
        except Exception:  # noqa: BLE001
            pass


def note_transient_failure(db, provider: str, status_code: int | None = None, error: str = "") -> int:
    """504/timeout/conn: bump consecutive failures; cool down this provider briefly at threshold."""
    if db is None:
        return 1
    try:
        row = db.provider_status_get(provider)
        failures = int(row.get("consecutive_failures") or 0) + 1
        msg = f"transient HTTP {status_code or 'conn'}: {error}".strip()[:280]
        if failures >= TRANSIENT_THRESHOLD:
            until = (_now() + timedelta(minutes=TRANSIENT_COOLDOWN_MINUTES)).isoformat(timespec="seconds")
            log.warning("provider %s short cooldown (%d consecutive transient failures) until %s",
                        provider, failures, until)
            db.provider_status_set(provider, state="cooldown", cooldown_until=until,
                                   consecutive_failures=failures, last_status_code=status_code,
                                   last_error=msg)
        else:
            db.provider_status_set(provider, state="ok", consecutive_failures=failures,
                                   last_status_code=status_code, last_error=msg)
        return failures
    except Exception:  # noqa: BLE001
        return 1


def backoff_seconds(attempt: int, base: float = 1.0, cap: float = 8.0) -> float:
    """Exponential backoff for the 1-2 retries on transient errors (never longer than `cap`)."""
    return min(cap, base * (2 ** max(0, attempt)))


def classify_http_error(status_code: int | None) -> str:
    if status_code in AUTH_CODES:
        return "auth"
    if status_code in QUOTA_CODES:
        return "quota"
    if status_code in TRANSIENT_CODES:
        return "transient"
    return "other"
