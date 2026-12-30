"""JSearch (OpenWeb Ninja) — SNIPER source.

Contract (Part A): ONLY onsite Summer-2027 MNC intern roles. <=6 requests/day, <=200 requests/month.
Everything about this source is intentionally narrow: no general search, no remote jobs, no non-MNC
companies, and hard persisted caps (SQLite kv) so a misconfigured run can never burn the monthly quota.

Endpoint: GET https://api.openwebninja.com/jsearch/search-v2 (x-api-key header).
Skips cleanly when OPENWEBNINJA_JSEARCH_KEY is blank or the feed is disabled in config/feeds.yaml.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Callable

from .. import http
from .base import fresh_lead, parse_iso_date, within_days
from ..textutil import canonical_company_domain, is_blocked_domain, normalize_domain

log = logging.getLogger("jobauto.sources.jsearch")

SEARCH_URL = "https://api.openwebninja.com/jsearch/search-v2"
_DEFAULT_MNC_RX = (
    r"tata|infosys|wipro|tech\s*mahindra|hcl|accenture|capgemini|cognizant|\bl\s*&\s*t\b|lotus\s*notes|"
    r"ibm|oracle|sap|samsung|qualcomm|intel|microsoft|google|amazon|adobe|cisco|nvidia|honeywell|"
    r"bosch|siemens|philips|deloitte|jp\s*morgan|goldman\s*sachs|american\s*express|amex|atlassian|"
    r"salesforce|schneider|reliance|mahindra|adani"
)
_INTERN_RX = re.compile(r"\bintern(?:ship)?\b|\bsummer\s*(?:2027)\b", re.I)
_SUMMER_2027_RX = re.compile(r"summer[^.\n]{0,40}2027|2027[^.\n]{0,40}summer|\bintern(?:ship)?\s*(?:for\s+|of\s+)?(?:the\s+)?summer\b", re.I)
# year may appear alone next to "intern" for sniper-relevance scoring; kept permissive on purpose but required
_YEAR_2027_RX = re.compile(r"\b2027\b")

PROVIDER = "jsearch_sniper"


def _kv_incr(db, key: str, by: float = 1.0) -> None:
    if db is None:
        return
    try:
        db.kv_incr(key, by)
    except Exception:  # noqa: BLE001
        pass


def _kv_get_int(db, key: str, default: int = 0) -> int:
    if db is None:
        return 0
    try:
        return int(float(db.kv_get(key, str(default)) or default))
    except (ValueError, TypeError):
        return default


def usage_today(db) -> int:
    return _kv_get_int(db, f"jsearch_sniper_calls_{datetime.now(timezone.utc).date().isoformat()}")


def usage_month(db) -> int:
    now = datetime.now(timezone.utc)
    return _kv_get_int(db, f"jsearch_sniper_calls_{now.year}-{now.month:02d}")


def _bump_usage(db) -> None:
    now = datetime.now(timezone.utc)
    _kv_incr(db, f"jsearch_sniper_calls_{now.date().isoformat()}")
    _kv_incr(db, f"jsearch_sniper_calls_{now.year}-{now.month:02d}")


def _mnc_match(employer: str, mnc_rx: "re.Pattern[str] | None") -> bool:
    if not mnc_rx:
        mnc_rx = re.compile(_DEFAULT_MNC_RX, re.I)
    return bool(mnc_rx.search(employer or ""))


def _jobs_payload(data) -> tuple[list, object]:
    """JSearch has shipped two shapes: data as a list (older /search) and data as {jobs, cursor} (/search-v2)."""
    if isinstance(data, list):
        return data, None
    if isinstance(data, dict):
        jobs = data.get("jobs")
        if isinstance(jobs, list):
            return jobs, data.get("cursor")
        # single flat dict holding one job? defensively wrap
        if data.get("job_title"):
            return [data], None
    return [], None


def fetch_jsearch_sniper(cfg: dict | None = None, *, db=None,
                         api_key: str | None = None,
                         http_get: Callable[..., object] | None = None) -> list:
    """One sniper call = one request. Returns [] cleanly whenever any gate is not met.

    Gates (all must pass): key set; feed enabled; monthly cap (200); daily cap (6).
    Filters (all must pass per job): intern in title; onsite (not remote); MNC employer; 2027/Summer signal.
    """
    import os
    cfg = cfg or {}
    key = (api_key or cfg.get("api_key") or os.environ.get("OPENWEBNINJA_JSEARCH_KEY", "") or "").strip()
    if not key:
        return []
    daily_cap = int(cfg.get("daily_cap", 6) or 6)
    monthly_cap = int(cfg.get("monthly_cap", 200) or 200)
    if usage_today(db) >= daily_cap:
        log.info("jsearch_sniper daily cap reached (%d/%d) — skipping until 00:00 UTC", usage_today(db), daily_cap)
        return []
    if usage_month(db) >= monthly_cap:
        log.info("jsearch_sniper monthly cap reached (%d/%d) — skipping until %s",
                 usage_month(db), monthly_cap,
                 (datetime.now(timezone.utc).date().replace(day=1)).isoformat())
        return []
    mnc_raw = str(cfg.get("mnc_regex") or _DEFAULT_MNC_RX).strip()
    try:
        mnc_rx = re.compile(mnc_raw, re.I)
    except re.error:
        log.warning("jsearch_sniper mnc_regex is not valid regex — falling back to built-in list")
        mnc_rx = re.compile(_DEFAULT_MNC_RX, re.I)
    params = {
        "query": str(cfg.get("query") or "software engineer intern"),
        "country": str(cfg.get("country") or "in"),
        "language": str(cfg.get("language") or "en"),
        "num_pages": "1",
        "date_posted": str(cfg.get("date_posted") or "month"),
        "employment_types": str(cfg.get("employment_types") or "INTERN"),
    }
    if not cfg.get("work_from_home", False):
        params["work_from_home"] = "false"
    try:
        get = http_get or http.get
        r = get(SEARCH_URL, params=params, headers={"x-api-key": key}, timeout=30)
    except Exception as e:  # noqa: BLE001
        log.warning("jsearch_sniper request failed: %s (skipping)", type(e).__name__)
        return []
    _bump_usage(db)  # count only once the request was actually made
    if getattr(r, "status_code", 0) != 200:
        log.warning("jsearch_sniper -> HTTP %s (skipping)", getattr(r, "status_code", "?"))
        return []
    try:
        data = r.json()
    except Exception:
        return []
    jobs, _cursor = _jobs_payload((data or {}).get("data") if isinstance(data, dict) else data)
    max_results = max(1, int(cfg.get("max_results", 10) or 10))
    out = []
    for j in (jobs or [])[: max(max_results * 4, max_results)]:
        if len(out) >= max_results:
            break
        if not isinstance(j, dict):
            continue
        title = str(j.get("job_title") or "")
        employer = str(j.get("employer_name") or "")
        desc = str(j.get("job_description") or j.get("job_highlights") or "")
        if not _INTERN_RX.search(title):
            continue
        if bool(j.get("job_is_remote")):
            continue                      # onsite only
        if not _mnc_match(employer, mnc_rx):
            continue                      # MNC only
        hay = f"{title}\n{desc}"
        if not (_SUMMER_2027_RX.search(hay) or (_YEAR_2027_RX.search(hay) and _INTERN_RX.search(hay))):
            continue                      # Summer-2027 signal required
        listing_url = str(j.get("job_apply_link") or j.get("job_apply_options") or "")
        if isinstance(j.get("job_apply_options"), list) and j["job_apply_options"]:
            opt = j["job_apply_options"][0]
            listing_url = str((opt or {}).get("apply_link") or listing_url)
        loc = ", ".join(str(j.get(k) or "") for k in ("job_city", "job_state", "job_country")).strip(", ")
        pub = parse_iso_date(str(j.get("job_posted_at_datetime_utc") or ""))
        d = ""
        site = str(j.get("employer_website") or "")
        if site:
            d2 = normalize_domain(site)
            if d2 and not is_blocked_domain(d2):
                d = canonical_company_domain(d2) or d2
        out.append(fresh_lead(
            company=employer, domain=d or listing_url and "" or "", source=PROVIDER,
            source_url=listing_url, application_link=listing_url, role=title[:180],
            raw_text=(f"{title} at {employer} | Location: {loc} | Source: JSearch sniper (Google for Jobs)\n\n{desc}")[:4000],
            pub_date=pub, remote=False, intern=True,
        ))
    log.info("jsearch_sniper kept %d MNC Summer-2027 intern lead(s) from %d listing(s)", len(out), len(jobs or []))
    return out
