"""apply_manual track: JSearch (RapidAPI) and Gmail job-alert digests.

CRITICAL ISOLATION:
- NEVER returned to the cold-outreach pipeline.
- Stored ONLY in the `manual_jobs` SQLite table for manual applying.
- Spend ZERO Hunter / Datagma / ZeroBounce credits and are NEVER cold-emailed.
"""
from __future__ import annotations

import base64
import logging
import os
import re
from pathlib import Path

from .. import http

log = logging.getLogger("jobauto.sources.manual")


def collect_jsearch(settings) -> list[dict]:
    key = getattr(settings, "jsearch_api_key", "") or ""
    if not key:
        return []
    rows: list[dict] = []
    try:
        r = http.get(
            "https://jsearch.p.rapidapi.com/search",
            params={"query": "software engineer internship remote in India", "page": "1", "num_pages": "1",
                    "country": "in", "date_posted": "month"},
            headers={"X-RapidAPI-Key": key, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"},
            timeout=25,
        )
        if r.status_code != 200:
            log.warning("JSearch HTTP %s (manual-apply track skipped)", r.status_code)
            return []
        jobs = (r.json() or {}).get("data") or []
    except Exception as e:  # noqa: BLE001
        log.warning("JSearch failed: %s", type(e).__name__)
        return []

    for j in jobs[:30]:
        if not isinstance(j, dict):
            continue
        jid = str(j.get("job_id") or "")
        if not jid:
            continue
        apply_link = str(j.get("job_apply_link") or j.get("job_google_link") or "")  # verbatim
        desc = re.sub(r"<[^>]+>", " ", str(j.get("job_description") or ""))
        rows.append({
            "dedupe_key": f"jsearch:{jid}",
            "title": str(j.get("job_title") or ""),
            "company": str(j.get("employer_name") or ""),
            "source": "jsearch",
            "source_url": str(j.get("job_google_link") or apply_link),
            "application_link": apply_link,
            "raw_text": f"{j.get('job_title', '')} at {j.get('employer_name', '')}. {desc[:1800]}".strip(),
            "pub_date": str(j.get("job_posted_at_datetime_utc") or ""),
        })
    return rows


def collect_gmail_digests(settings) -> list[dict]:
    """Read job-alert digest emails from Gmail (read-only) into manual_jobs candidates. Optional."""
    tok_path = Path(os.path.expanduser(getattr(settings, "gmail_token", "") or ""))
    if not tok_path.exists():
        return []
    rows: list[dict] = []
    try:
        import requests
        from .. import gmail
        token = gmail._access_token(settings)
        headers = {"Authorization": f"Bearer {token}"}
        q = 'from:(jobs-listings@linkedin.com OR jobalerts-noreply@linkedin.com OR alerts@indeed.com OR wellfound.com) newer_than:10d'
        r = requests.get(f"{gmail.API}/messages", headers=headers,
                         params={"q": q, "maxResults": 10}, timeout=20)
        if r.status_code != 200:
            log.info("Gmail digest list HTTP %s — skipped", r.status_code)
            return []
        for m in (r.json() or {}).get("messages") or []:
            mid = m.get("id")
            if not mid:
                continue
            mr = requests.get(f"{gmail.API}/messages/{mid}",
                              headers=headers, params={"format": "full"}, timeout=20)
            if mr.status_code != 200:
                continue
            msg = mr.json() or {}
            snippet = str(msg.get("snippet") or "")[:600]
            payload = msg.get("payload") or {}
            subj = ""
            for h in payload.get("headers") or []:
                if str(h.get("name", "")).lower() == "subject":
                    subj = str(h.get("value") or "")[:200]
            links = re.findall(r"https?://[^\s\"'<>]+", _extract_bodies(payload))
            apply_link = next((u for u in links if "unsubscribe" not in u.lower()), "")
            rows.append({
                "dedupe_key": f"gmail-digest:{mid}",
                "title": subj or "Job alert digest",
                "company": "",
                "source": "gmail-digest",
                "source_url": f"https://mail.google.com/mail/u/0/#inbox/{mid}",
                "application_link": apply_link,
                "raw_text": f"{subj}\n{snippet}",
                "pub_date": "",
            })
    except SystemExit as e:
        log.info("Gmail digest skipped: %s", e)
    except Exception as e:  # noqa: BLE001
        log.info("Gmail digest collection failed: %s", type(e).__name__)
    return rows


def _extract_bodies(payload: dict) -> str:
    out = []
    body = payload.get("body") or {}
    data = body.get("data")
    if data:
        try:
            out.append(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="ignore"))
        except Exception:  # noqa: BLE001
            pass
    for part in payload.get("parts") or []:
        out.append(_extract_bodies(part))
    return "\n".join(out)


def run_manual_track(settings, db) -> dict:
    """Persist apply_manual jobs into manual_jobs ONLY. Returns counts. Never touches cold leads."""
    counts = {"jsearch": 0, "gmail_digest": 0}
    try:
        for r in collect_jsearch(settings):
            if db.insert_manual_job(**r):
                counts["jsearch"] += 1
    except Exception as e:  # noqa: BLE001
        log.warning("manual track JSearch store failed: %s", type(e).__name__)
    try:
        for r in collect_gmail_digests(settings):
            if db.insert_manual_job(**r):
                counts["gmail_digest"] += 1
    except Exception as e:  # noqa: BLE001
        log.warning("manual track Gmail digest store failed: %s", type(e).__name__)
    return counts
