"""Shared helpers for sources. Every source must fail soft: log a warning, return []."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from .. import http
from ..models import Lead
from ..textutil import (
    canonical_company_domain, is_unpaid, looks_intern, looks_paid, looks_remote, stack_hits,
)

log = logging.getLogger("jobauto.sources")


def fetch_json(url: str, params: dict | None = None, timeout: int = 30, headers: dict | None = None):
    try:
        r = http.get(url, params=params, timeout=timeout, headers=headers)
        if r.status_code != 200:
            log.warning("GET %s -> HTTP %s (skipping source)", url.split("?")[0], r.status_code)
            return None
        return r.json()
    except Exception as e:  # noqa: BLE001 — sources must never crash the pipeline
        log.warning("GET %s failed: %s (skipping source)", url.split("?")[0], type(e).__name__)
        return None


def fetch_text(url: str, params: dict | None = None, timeout: int = 25, headers: dict | None = None) -> str | None:
    try:
        r = http.get(url, params=params, timeout=timeout, headers=headers)
        if r.status_code != 200:
            log.warning("GET %s -> HTTP %s", url.split("?")[0], r.status_code)
            return None
        return r.text
    except Exception as e:  # noqa: BLE001
        log.warning("GET %s failed: %s", url.split("?")[0], type(e).__name__)
        return None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fresh_lead(**kwargs) -> Lead:
    fields = {k: v for k, v in kwargs.items() if k in Lead.__dataclass_fields__}
    lead = Lead(**fields)
    text = " ".join([lead.raw_text, lead.role, lead.funding_summary])
    lead.remote = bool(kwargs.get("remote", False)) or looks_remote(text)
    lead.stipend_signal = bool(kwargs.get("stipend_signal", False)) or looks_paid(text)
    # Negations-aware unpaid detection ("not unpaid" must never flag unpaid_signal)
    lead.unpaid_signal = bool(kwargs.get("unpaid_signal", False)) or is_unpaid(text)
    lead.intern = bool(kwargs.get("intern", False)) or looks_intern(text)
    lead.stack_hits = list(dict.fromkeys(list(lead.stack_hits or []) + stack_hits(text)))
    lead.domain = lead.domain or ""
    if not lead.company_domain and lead.domain:
        lead.company_domain = canonical_company_domain(lead.domain)
    if not lead.company_domain and lead.domain:
        lead.company_domain = lead.domain
    if not lead.sources and lead.source:
        lead.sources = lead.source
    if not lead.first_seen_at:
        lead.first_seen_at = utc_now_iso()
    if not lead.candidate_emails and lead.contact_email:
        lead.candidate_emails = [lead.contact_email]
    return lead


def parse_iso_date(s) -> str:
    """Parse ISO-8601 or Unix epoch (s/ms) into UTC ISO string. Naive datetimes treated as UTC (never local TZ)."""
    if s is None or s == "":
        return ""
    # datetime instance passed directly
    if isinstance(s, datetime):
        dt = s if s.tzinfo is not None else s.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    s_str = str(s).strip()
    if not s_str:
        return ""
    try:  # epoch seconds or milliseconds
        if s_str.replace(".", "", 1).isdigit():
            v = float(s_str)
            if v > 1e12:
                v /= 1000.0
            if v > 1e9:
                return datetime.fromtimestamp(v, tz=timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return ""
    try:
        dt = datetime.fromisoformat(s_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%a, %d %b %Y %H:%M:%S %Z"):
        try:
            dt = datetime.strptime(s_str, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
        except ValueError:
            continue
    return ""


def within_days(iso_ts: str, days: int) -> bool:
    if not iso_ts:
        return True  # unknown date: don't discard locally, pipeline policy/score handles
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).days <= days
    except ValueError:
        return True
