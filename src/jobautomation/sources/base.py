"""Shared helpers for sources. Every source must fail soft: log a warning, return []."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from .. import http
from ..models import Lead
from ..textutil import stack_hits, looks_remote, looks_paid, is_unpaid, looks_intern

log = logging.getLogger("jobauto.sources")


def fetch_json(url: str, params: dict | None = None, timeout: int = 30, headers: dict | None = None):
    try:
        r = http.get(url, params=params, timeout=timeout, headers=headers)
        if r.status_code != 200:
            log.warning("GET %s -> HTTP %s (skipping source)", url, r.status_code)
            return None
        return r.json()
    except Exception as e:  # noqa: BLE001 — sources must never crash the pipeline
        log.warning("GET %s failed: %s (skipping source)", url, e)
        return None


def fetch_text(url: str, params: dict | None = None, timeout: int = 25, headers: dict | None = None) -> str | None:
    try:
        r = http.get(url, params=params, timeout=timeout, headers=headers)
        if r.status_code != 200:
            log.warning("GET %s -> HTTP %s", url, r.status_code)
            return None
        return r.text
    except Exception as e:  # noqa: BLE001
        log.warning("GET %s failed: %s", url, e)
        return None


def fresh_lead(**kwargs) -> Lead:
    lead = Lead(**kwargs)
    text = " ".join([lead.raw_text, lead.role, lead.funding_summary])
    lead.remote = bool(kwargs.get("remote", False)) or looks_remote(text)
    lead.stipend_signal = bool(kwargs.get("stipend_signal", False)) or looks_paid(text)
    lead.unpaid_signal = bool(kwargs.get("unpaid_signal", False)) or is_unpaid(text)
    lead.intern = bool(kwargs.get("intern", False)) or looks_intern(text)
    lead.stack_hits = list(dict.fromkeys(lead.stack_hits + stack_hits(text)))
    return lead


def parse_iso_date(s) -> str:
    if not s:
        return ""
    s = str(s).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).astimezone(timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError):
            continue
    try:  # last resort: epoch seconds/ms
        v = float(s)
        if v > 1e12:
            v /= 1000.0
        return datetime.fromtimestamp(v, tz=timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OSError):
        return s


def within_days(iso_ts: str, days: int) -> bool:
    if not iso_ts:
        return True  # unknown date: don't discard, score will handle
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).days <= days
    except ValueError:
        return True
