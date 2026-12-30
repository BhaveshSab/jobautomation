"""GullyHire public MCP source (Indian startup jobs, keyless, read-only).

Endpoint: https://gullyhire.in/jobs-mcp (Streamable HTTP JSON-RPC, anonymous).
Tools used: search_jobs (city="remote", levels Intern/Fresher, category Engineering) and
optionally companies_hiring. Every role carries apply_url (company's own application page)
and page (GullyHire page) — both are kept verbatim.

Zero API credits: plain public JSON-RPC over HTTP. Fails soft like every other source.
"""
from __future__ import annotations

import json
import logging
import re

from .. import http
from .base import fresh_lead, parse_iso_date
from .boards import excluded_board_title

log = logging.getLogger("jobauto.sources.gullyhire")

DEFAULT_MCP_URL = "https://gullyhire.in/jobs-mcp"
_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def _parse_rpc_response(resp) -> dict:
    """Parse plain JSON or SSE (text/event-stream) JSON-RPC responses."""
    text = (resp.text or "").strip()
    if not text:
        return {}
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/event-stream" in ctype or text.startswith("event:") or text.startswith("data:"):
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
                if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                    return obj
            except Exception:  # noqa: BLE001
                continue
        return {}
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        return {}


def mcp_call(settings, tool: str, arguments: dict | None = None, timeout: int = 30) -> dict:
    """Call one GullyHire MCP tool. Returns structuredContent (or parsed JSON) or {}."""
    url = (getattr(settings, "gullyhire_mcp_url", "") or DEFAULT_MCP_URL).strip()
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments or {}},
    }
    try:
        r = http.post(url, json=payload, headers=_HEADERS, timeout=timeout)
        if r.status_code != 200:
            log.warning("GullyHire MCP %s HTTP %s", tool, r.status_code)
            return {}
        data = _parse_rpc_response(r)
    except Exception as e:  # noqa: BLE001
        log.warning("GullyHire MCP %s failed: %s", tool, type(e).__name__)
        return {}
    result = (data or {}).get("result") or {}
    if (data or {}).get("error"):
        log.warning("GullyHire MCP %s error: %s", tool, str(data.get("error"))[:160])
        return {}
    sc = result.get("structuredContent")
    if isinstance(sc, dict):
        return sc
    # Fallback: parse the first JSON block out of the text content
    for item in result.get("content") or []:
        txt = str((item or {}).get("text") or "")
        try:
            return json.loads(txt)
        except Exception:  # noqa: BLE001
            m = re.search(r"\{.*\}", txt, re.S)
            if m:
                try:
                    return json.loads(m.group(0))
                except Exception:  # noqa: BLE001
                    pass
    return {}


def _job_to_lead(job: dict, city: str):
    title = str(job.get("title") or "").strip()
    company = str(job.get("company") or "").strip()
    if not title or not company or excluded_board_title(title):
        return None
    apply_url = str(job.get("apply_url") or "").strip()
    page = str(job.get("page") or "").strip()
    jid = str(job.get("id") or "").strip()
    # Stable per-job URL for dedupe: prefer apply_url (unique per posting), then page.
    source_url = apply_url or page or (f"https://gullyhire.in/jobs/{jid}" if jid else "")
    if not source_url:
        return None
    pay = str(job.get("pay") or "").strip()
    level = str(job.get("level") or "").strip()
    category = str(job.get("category") or "").strip()
    skills = [str(s) for s in (job.get("skills") or []) if s]
    cities = [str(c) for c in (job.get("cities") or []) if c]
    remote = bool(job.get("remote")) or city.lower() == "remote"
    posted = parse_iso_date(job.get("posted")) or str(job.get("posted") or "")
    raw = (
        f"{title} at {company} (GullyHire id {jid}).\n"
        f"Level: {level} | Category: {category} | Company type: {job.get('company_type') or 'unknown'}\n"
        f"Location: {'Remote (India)' if remote else ', '.join(cities) or city} | Pay: {pay or 'not stated'}\n"
        f"Skills: {', '.join(skills) or 'not listed'}\n"
        f"Posted: {posted}\n"
        f"Apply URL: {apply_url or page}\nGullyHire page: {page or 'n/a'}"
    )
    return fresh_lead(
        company=company,
        domain="",
        source="gullyhire",
        source_url=source_url,
        application_link=apply_url or page,
        role=title,
        raw_text=raw[:4000],
        pub_date=posted,
        remote=remote,
        stipend_signal=bool(pay),
        intern=("intern" in title.lower()) or level.lower() in ("intern", "fresher"),
        stack_hits=skills,
    )


def fetch_gullyhire(settings, cfg: dict | None = None) -> list:
    """Collect Indian startup intern/fresher roles from GullyHire MCP (city from config: default 'remote' when
    remote is a preferred work mode, else 'india')."""
    cfg = cfg or {}
    if not cfg.get("enabled", True):
        return []
    from .. import eligibility
    if not eligibility.india_selected():
        return []
    # Config-driven work mode: 'remote' when remote is a preferred work mode, else 'india' (all locations)
    default_city = "remote" if eligibility.work_mode_allowed("remote") else "india"
    city = str(cfg.get("city") or default_city)
    levels = cfg.get("levels") or ["Intern", "Fresher"]
    category = cfg.get("category") or "Engineering"
    company_type = cfg.get("company_type") or "startup"
    limit = max(1, min(25, int(cfg.get("limit", 20) or 20)))
    queries = cfg.get("queries") or [""]
    if isinstance(queries, str):
        queries = [queries]
    max_jobs = max(1, int(cfg.get("max_jobs", 40) or 40))

    seen_ids: set[str] = set()
    out: list = []
    for q in queries:
        if len(out) >= max_jobs:
            break
        args = {"city": city, "levels": list(levels), "category": category,
                "company_type": company_type, "limit": limit}
        if str(q or "").strip():
            args["query"] = str(q).strip()
        data = mcp_call(settings, "search_jobs", args)
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            continue
        for job in jobs:
            if not isinstance(job, dict):
                continue
            jid = str(job.get("id") or job.get("apply_url") or job.get("title") or "")
            if not jid or jid in seen_ids:
                continue
            seen_ids.add(jid)
            lead = _job_to_lead(job, city)
            if lead is not None:
                out.append(lead)
            if len(out) >= max_jobs:
                break
    log.info("gullyhire -> %d intern/fresher leads (city=%s, queries=%d)", len(out), city, len(queries))
    return out


def companies_hiring(settings, city: str = "remote", levels: list | None = None, limit: int = 20) -> list:
    """Return companies currently hiring on GullyHire (for discovery/debug)."""
    data = mcp_call(settings, "companies_hiring",
                    {"city": city, "levels": levels or ["Intern", "Fresher"], "limit": min(50, max(1, limit))})
    comps = data.get("companies") if isinstance(data, dict) else None
    return comps if isinstance(comps, list) else []
