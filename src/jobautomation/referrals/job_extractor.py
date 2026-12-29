"""URL-only job link parser for `jobauto refer <job_url>`.

Deterministic first: URL shapes (Workday, Greenhouse, Lever, Ashby,
SmartRecruiters, Google Careers, Microsoft/Amazon/Meta/Qualcomm, UUIDs).
Then a read-only HTTP fetch for JSON-LD JobPosting / og tags / <title>.
The visible browser is only a last resort for JS-rendered pages and NEVER
typed into when a login wall appears.

When company or job_id cannot be determined confidently we say so
(`needs`) instead of guessing — the CLI/bot then asks the user for that
single missing piece (or accepts --company / --job-id overrides).
"""
from __future__ import annotations

import json
import logging
import re
import urllib.parse

from .. import http

log = logging.getLogger("jobauto.referrals.extract")

_WORKDAY_R = re.compile(r"[_/-]R-?(\d{5,17})", re.I)      # Workday _R-2639579 / R-2639579
_UNDERSCORE_ID = re.compile(r"_(\d{5,17})\b")              # Workday _2639579
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_NUMERIC_ID = re.compile(r"\b(\d{5,15})\b")

# host -> company display name (exact, case-correct)
_KNOWN_HOSTS = {
    "careers.google.com": "Google",
    "www.google.com": "Google",
    "careers.microsoft.com": "Microsoft",
    "jobs.microsoft.com": "Microsoft",
    "amazon.jobs": "Amazon",
    "www.amazon.jobs": "Amazon",
    "metacareers.com": "Meta",
    "www.metacareers.com": "Meta",
    "careers.qualcomm.com": "Qualcomm",
    "careers.apple.com": "Apple",
    "jobs.apple.com": "Apple",
    "jobs.netflix.com": "Netflix",
    "www.ibm.com": "IBM",
    "careers.nvidia.com": "NVIDIA",
    "boards.greenhouse.io": "",
    "jobs.lever.co": "",
    "jobs.ashbyhq.com": "",
    "jobs.smartrecruiters.com": "",
    "myworkdayjobs.com": "",
}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _title_case_company(slug: str) -> str:
    slug = (slug or "").strip().strip("/").split("/")[0]
    if not slug:
        return ""
    parts = re.split(r"[-_]+", slug)
    return " ".join(p[:1].upper() + p[1:] for p in parts if p)


def _host_and_path(url: str):
    try:
        u = urllib.parse.urlsplit(url)
        return (u.netloc.lower().removeprefix("www."), u.path or "/", u.query or "")
    except Exception:
        return "", "/", ""


def extract_job_id(url: str) -> str:
    u = (url or "")
    host, path, query = _host_and_path(u)
    q = urllib.parse.parse_qs(query)
    for key in ("gh_jid", "jid", "jobId", "job_id", "jk", "req_id", "requisition_id", "id"):
        vals = q.get(key)
        if vals and vals[0].strip():
            return vals[0].strip()
    m = re.search(r"jobs/results/(\d{6,20})", path)         # Google Careers
    if m:
        return m.group(1)
    m = _WORKDAY_R.search(path + "?" + query)
    if m:
        return m.group(1)
    m = _UNDERSCORE_ID.search(path + "?" + query)
    if m:
        return m.group(1)
    m = _UUID.search(path)
    if m:
        return m.group(0).lower()
    # company boards: greenhouse /jobs/<id>, smartrecruiters /<co>/<id>
    for pat in (r"/jobs/(\d{4,15})", r"/positions?/(\d{4,15})", r"/job/[^/]+/(\d{5,15})",
                r"/details/(\d{5,15})", r"/(\d{8,15})(?:/|$|\?)"):
        m = re.search(pat, path)
        if m:
            return m.group(1)
    m = _NUMERIC_ID.search(path)
    return m.group(1) if m else ""


def guess_company(url: str) -> tuple[str, str]:
    """Return (company_name, linkedin_company_slug). Best effort; ('','') when unsure."""
    host, path, _ = _host_and_path(url)
    for known, name in _KNOWN_HOSTS.items():
        if host == known or host.endswith("." + known):
            if name:
                return name, re.sub(r"[^a-z0-9]+", "", name.lower())
            break
    if host.endswith("myworkdayjobs.com"):
        # <company>.wd<n>.myworkdayjobs.com
        m = re.match(r"([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com", host)
        if m:
            return _title_case_company(m.group(1)), m.group(1).replace("-", "")
    parts = [p for p in path.split("/") if p]
    for board in ("boards.greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com", "jobs.smartrecruiters.com"):
        if host == board and parts:
            return _title_case_company(parts[0]), re.sub(r"[^a-z0-9]+", "", parts[0].lower())
    if host == "careers.google.com":
        return "Google", "google"
    return "", ""


# host -> employer's real domain (for the email finder/verifier waterfall)
_DOMAIN_MAP = {
    "careers.google.com": "google.com",
    "careers.microsoft.com": "microsoft.com",
    "jobs.microsoft.com": "microsoft.com",
    "amazon.jobs": "amazon.com",
    "metacareers.com": "meta.com",
    "careers.qualcomm.com": "qualcomm.com",
    "careers.apple.com": "apple.com",
    "jobs.apple.com": "apple.com",
    "jobs.netflix.com": "netflix.com",
    "www.ibm.com": "ibm.com",
    "careers.nvidia.com": "nvidia.com",
}


def company_domain_guess(url: str) -> str:
    host, _, _ = _host_and_path(url)
    if host in _DOMAIN_MAP:
        return _DOMAIN_MAP[host]
    # ATS hosts are never the company's own domain
    ats = ("greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com", "myworkdayjobs.com")
    if any(host == a or host.endswith("." + a) for a in ats):
        return ""
    return host


def _json_ld_jobposting(html: str) -> dict:
    for m in re.finditer(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html or "", re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            typ = item.get("@type") or ""
            if (isinstance(typ, list) and "JobPosting" in typ) or typ == "JobPosting":
                return item
            graph = item.get("@graph")
            if isinstance(graph, list):
                for sub in graph:
                    if isinstance(sub, dict) and sub.get("@type") == "JobPosting":
                        return sub
    return {}


def _tag(html: str, pattern: str) -> str:
    m = re.search(pattern, html or "", re.I | re.S)
    return _clean(m.group(1)) if m else ""


def _html_title(html: str) -> str:
    t = _tag(html, r"<title[^>]*>(.*?)</title>")
    # strip trailing " | Company", " - Careers" style suffixes but KEEP intern/suffix roles
    t = re.sub(r"\s*[|–—-]\s*(careers|jobs|join us|apply|open positions)\s*$", "", t, flags=re.I)
    return t


def _clean_role(title: str) -> str:
    t = _clean(title)
    for sep in (" | ", " — ", " – ", " - ", " at "):
        if sep in t:
            head = t.split(sep)[0].strip()
            if head and len(head) < len(t):
                t = head
                break
    return t.strip()


def compose_jd_excerpt(html: str, cap: int = 3000) -> str:
    text = html or ""
    for sel in (r"<main[^>]*>(.*?)</main>", r"<article[^>]*>(.*?)</article>",
                r'<[^>]*id=["\']?job-description["\']?[^>]*>(.*?)</div>', r"<body[^>]*>(.*?)</body>"):
        m = re.search(sel, text, re.S | re.I)
        if m:
            text = m.group(1)
            break
    text = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    from html import unescape
    text = unescape(text)
    return _clean(text)[:cap]


def extract_job_fields(url: str, *, html: str | None = None, fetch: bool = True,
                       timeout: float = 8.0) -> dict:
    """Extract company/domain/slug/role/job_id/jd_excerpt. Never raises."""
    out = {
        "job_url": url or "",
        "company_name": "",
        "company_domain": "",
        "linkedin_company_slug": "",
        "role_title": "",
        "job_id": "",
        "jd_excerpt": "",
        "needs": [],
    }
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        out["needs"] = ["valid_url"]
        return out

    out["job_id"] = extract_job_id(url)
    host, _, _ = _host_and_path(url)
    company, slug = guess_company(url)
    out["company_name"], out["linkedin_company_slug"] = company, slug
    out["company_domain"] = company_domain_guess(url)

    if html is None and fetch:
        try:
            r = http.get(url, timeout=timeout)
            if r is not None and getattr(r, "status_code", 0) == 200:
                html = r.text or ""
        except Exception as e:  # noqa: BLE001
            log.info("job page fetch failed (%s) — using URL-only extraction", type(e).__name__)
            html = ""

    if html:
        ld = _json_ld_jobposting(html)
        org = ld.get("hiringOrganization") or {}
        if isinstance(org, dict):
            ld_company = _clean(org.get("name") or "")
            ld_site = _clean(org.get("sameAs") or org.get("url") or "")
            if ld_company:
                out["company_name"] = ld_company
                if not out["linkedin_company_slug"]:
                    out["linkedin_company_slug"] = re.sub(r"[^a-z0-9]+", "", ld_company.lower())
            if ld_site and not out["company_domain"]:
                h, _, _ = _host_and_path(ld_site)
                if h:
                    out["company_domain"] = h.removeprefix("www.")
        ident = ld.get("identifier")
        if isinstance(ident, dict):
            ident = ident.get("value")
        if ident and not out["job_id"]:
            out["job_id"] = str(ident).strip()
        elif ld.get("url") and not out["job_id"]:
            m = _UUID.search(str(ld["url"]))
            if m:
                out["job_id"] = m.group(0).lower()
        ld_title = _clean(ld.get("title") or "")
        if ld_title:
            out["role_title"] = ld_title
        if not out["role_title"]:
            out["role_title"] = _clean_role(_html_title(html))
        og_site = _tag(html, r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)')
        if og_site and not out["company_name"]:
            out["company_name"] = og_site
            out["linkedin_company_slug"] = out["linkedin_company_slug"] or re.sub(r"[^a-z0-9]+", "", og_site.lower())
        out["jd_excerpt"] = compose_jd_excerpt(html)
    if not out["role_title"]:
        t = _tag(html or "", r"<h1[^>]*>(.*?)</h1>")
        out["role_title"] = _clean(t)[:160]

    needs = []
    if not out["company_name"]:
        needs.append("company")
    if not out["job_id"]:
        needs.append("job_id")
    if not out["role_title"]:
        needs.append("role_title")
    out["needs"] = needs
    return out
