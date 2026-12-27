"""Lane B — manual LinkedIn/Wellfound URL or raw text paste. Never logs in behind auth.

Handles Wellfound JSON-LD JobPosting (so <script> stripping never eats the real description),
de-obfuscates [at]/[dot] emails, and never treats linkedin.com/wellfound.com as the company domain.
"""
from __future__ import annotations

import html as htmlmod
import json
import logging
import re
from urllib.parse import quote, urlparse

from .base import fetch_text, fresh_lead, parse_iso_date
from .. import http
from ..textutil import (
    canonical_company_domain, extract_emails, extract_outbound_domain, is_blocked_domain,
    is_freemail, is_linkedin_url, is_unpaid, is_wellfound_url, looks_paid, looks_remote,
    normalize_domain, strip_html,
)

log = logging.getLogger("jobauto.sources.paste")

UA_BROWSER = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")


_LNKD_RE = re.compile(r"https?://(?:[a-z0-9-]+\.)?lnkd\.in/", re.I)
_LI_END_RE = re.compile(r"\s+\d+\s+(?:\d+\s+Comments\s+)?Like Comment\b|\s+Like Comment Share Copy\b")


def is_supported_url(url: str) -> bool:
    return bool(url) and (is_linkedin_url(url) or bool(_LNKD_RE.search(url or "")) or is_wellfound_url(url)
                          or re.search(r"linkedin\.com/posts/|wellfound\.com/jobs/|angel\.co/jobs/", url, re.I))


def clean_linkedin_post_text(text: str) -> str:
    """Strip LinkedIn page chrome/nav and trailing comments out of public post HTML text."""
    t = (text or "").strip()
    # Drop leading 'Emails: ...' prefix temporarily so marker search runs on body
    prefix = ""
    if t.lower().startswith("emails:") and "\n" in t:
        first, rest = t.split("\n", 1)
        prefix, t = first + "\n", rest
    idx = t.find("Report this post")
    if idx >= 0:
        t = t[idx + len("Report this post"):].strip()
    m = _LI_END_RE.search(t)
    if m and m.start() >= 120:
        t = t[:m.start()].strip()
    out = (prefix + t).strip() if prefix else t
    return out if len(out) >= 120 else (text or "").strip()


def resolve_url_redirect(url: str, timeout: int = 20) -> str:
    """Follow redirects (e.g. lnkd.in shortlinks) and return canonical URL without tracking query params."""
    r = http.session().get(url, timeout=timeout, headers={"User-Agent": UA_BROWSER}, allow_redirects=True)
    return r.url


def _jsonld_blocks(html: str) -> list:
    blocks = []
    for raw in re.findall(r'(?is)<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html or ""):
        raw = htmlmod.unescape(raw.strip())
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        items = data if isinstance(data, list) else [data]
        for it in items:
            if isinstance(it, dict) and isinstance(it.get("@graph"), list):
                blocks.extend(x for x in it["@graph"] if isinstance(x, dict))
            elif isinstance(it, dict):
                blocks.append(it)
    return blocks


def _salary_text(js: dict) -> str:
    bs = js.get("baseSalary") or {}
    if isinstance(bs, list):
        bs = bs[0] if bs else {}
    if not isinstance(bs, dict):
        return ""
    cur = str(bs.get("currency") or "")
    val = bs.get("value")
    unit = bs.get("unitText") or ""
    parts = []
    if isinstance(val, dict):
        mn, mx = val.get("minValue"), val.get("maxValue")
        if mn and mx:
            parts.append(f"{cur} {mn} - {mx}".strip())
        elif val.get("value"):
            parts.append(f"{cur} {val['value']}".strip())
    elif val:
        parts.append(f"{cur} {val}".strip())
    if parts and unit:
        parts.append(f"per {str(unit).lower()}")
    return " ".join(parts)


def _parse_wellfound_html(html: str) -> dict:
    details: dict = {"text": "", "company": "", "role": "", "domain": "", "emails": [], "salary": "", "posted_date": "", "remote": False}
    jd = next((b for b in _jsonld_blocks(html) if str(b.get("@type", "")).lower() == "jobposting"), None)
    emails = extract_emails(html)  # raw HTML first: preserves mailto: and inline text before scripts stripped
    og = " ".join(re.findall(r'<meta[^>]+(?:property|name)="(?:og:description|description)"[^>]+content="([^"]+)"', html or "", re.I))
    if jd:
        org = jd.get("hiringOrganization") or {}
        if isinstance(org, dict):
            details["company"] = str(org.get("name") or "").strip()
            same_as = str(org.get("sameAs") or "").strip()
            if same_as and not is_blocked_domain(normalize_domain(same_as)):
                details["domain"] = canonical_company_domain(same_as) or normalize_domain(same_as)
        details["role"] = str(jd.get("title") or "").strip()
        desc_text = strip_html(str(jd.get("description") or ""))
        sal = _salary_text(jd)
        details["salary"] = sal
        loc_type = str(jd.get("jobLocationType") or "")
        loc = ""
        jl = jd.get("jobLocation")
        if isinstance(jl, dict):
            addr = jl.get("address") or {}
            if isinstance(addr, dict):
                loc = str(addr.get("addressCountry") or addr.get("addressLocality") or "")
        elif isinstance(jl, list) and jl and isinstance(jl[0], dict):
            addr = jl[0].get("address") or {}
            if isinstance(addr, dict):
                loc = str(addr.get("addressCountry") or "")
        details["remote"] = loc_type.upper() == "TELECOMMUTE"
        details["posted_date"] = parse_iso_date(jd.get("datePosted")) or ""
        emails.extend(extract_emails(desc_text))
        text_parts = [
            f"Company: {details['company']}" + (f" ({same_as})" if details["domain"] else ""),
            f"Role: {details['role']}",
            f"Location type: {loc_type} {loc}".strip(),
        ]
        if sal:
            text_parts.append(f"Salary: {sal}")
        if emails:
            text_parts.append("Emails: " + ", ".join(dict.fromkeys(emails)))
        text_parts.append(desc_text)
        details["text"] = "\n".join(p for p in text_parts if p and p != "Company: ()")[:6000]
    else:
        text = strip_html(html or "")
        details["text"] = (f"{og}\n{text}" if og else text)[:5000]
    if not details["domain"]:
        details["domain"] = extract_outbound_domain(html or "") or ""
    dedup_emails = list(dict.fromkeys(emails))
    details["emails"] = dedup_emails
    if not details["domain"]:
        for e in dedup_emails:
            ed = e.split("@")[-1]
            if not is_freemail(ed) and not is_blocked_domain(ed):
                details["domain"] = canonical_company_domain(ed) or ed
                break
    return details


def fetch_post_details(url: str) -> tuple[dict | None, str]:
    if not url or len(url) > 500:
        return None, "url rejected (empty or too long)"

    if is_linkedin_url(url) or _LNKD_RE.search(url):
        resolved_url = url
        html = ""
        try:
            r = http.session().get(url, timeout=20, headers={"User-Agent": UA_BROWSER}, allow_redirects=True)
            resolved_url = (r.url or url).split("?")[0] or r.url
            if r.status_code == 200 and r.text:
                html = r.text
        except Exception as e:  # noqa: BLE001
            log.info("linkedin direct fetch failed: %s", type(e).__name__)
        if html and len(html) > 800 and "authwall" not in html.lower():
            emails = extract_emails(html)
            # Poster name & company from og:title like "Full Stack Intern at Byte Byte Workshop | Krish Mathur posted on the topic | LinkedIn"
            tm = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html, re.I) or re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
            og_title = htmlmod.unescape(tm.group(1).strip()) if tm else ""
            author_name, comp_name = "", ""
            am = re.search(r"\|\s*([^|]+?)\s+posted on\b", og_title, re.I)
            if am:
                author_name = am.group(1).strip()
            if "|" in og_title:
                head = og_title.split("|", 1)[0].strip()
                cm = re.search(r"\bat\s+(.+)$", head)
                comp_name = (cm.group(1).strip() if cm else head)[:80]
            text = clean_linkedin_post_text(strip_html(html))[:5000]
            if len(text) >= 200:
                return {"text": text, "emails": emails, "url": resolved_url,
                        "company": comp_name, "author_name": author_name}, "fetched public post HTML"
        try:
            r = http.session().get(f"https://www.linkedin.com/oembed?url={quote(resolved_url, safe='')}",
                                   timeout=15, headers={"User-Agent": UA_BROWSER, "Accept": "application/json"})
            if r.status_code == 200:
                try:
                    data = r.json()
                    parts = [str(data.get(k, "")) for k in ("title", "author_name", "html")]
                    oembed_text = strip_html(" ".join(parts))
                    if len(oembed_text) > 40:
                        return ({"text": oembed_text[:4000], "company": str(data.get("author_name") or ""),
                                 "emails": extract_emails(oembed_text), "url": resolved_url},
                                "partial: LinkedIn oEmbed only (paste full post text for best results)")
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            log.info("linkedin oembed failed: %s", type(e).__name__)
        return None, "LinkedIn blocked anonymous fetch — paste the post text (with --url for attribution)"

    if is_wellfound_url(url):
        html = fetch_text(url, timeout=15, headers={"User-Agent": UA_BROWSER})
        if html and len(html) > 500:
            details = _parse_wellfound_html(html)
            return details, "fetched public Wellfound page (JSON-LD)" if details["role"] else "fetched public page"
        return None, "Wellfound blocked anonymous fetch — paste the job text"

    html = fetch_text(url, timeout=15, headers={"User-Agent": UA_BROWSER})
    if html:
        emails = extract_emails(html)
        text = strip_html(html)[:5000]
        if emails:
            text = f"Emails: {', '.join(emails)}\n{text}"
        return {"text": text, "emails": emails, "domain": extract_outbound_domain(html or "") or ""}, "fetched page"
    return None, "could not fetch URL"


def fetch_post_public(url: str) -> tuple[str, str]:
    """Best-effort public fetch. Returns (text, note). Empty text => ask user to paste manually."""
    details, note = fetch_post_details(url)
    if not details or not details.get("text"):
        return "", note
    return details["text"], note


def build_lead_from_payload(*, url: str = "", text: str = "", posted_date: str = "",
                            company: str = "", role: str = "", domain: str = "",
                            candidate_emails: list[str] | None = None, remote_hint: bool = False) -> fresh_lead:
    from ..jobpost import application_instructions, extract_company, extract_role_title, looks_like_post_prose, looks_like_role_title

    is_li = bool(url and (is_linkedin_url(url) or _LNKD_RE.search(url)))
    source = "linkedin" if is_li else ("wellfound" if (url and is_wellfound_url(url)) else "paste")
    text = (text or "").strip()
    # Pasted job posts / LinkedIn posts: read the post itself (application email, company, role title).
    post_mode = (not url) or is_li
    apply_info = application_instructions(text) if (post_mode and text) else {}
    apply_email = str(apply_info.get("apply_email") or "") if apply_info else ""
    # De-obfuscation happens inside extract_emails ([at], (at), [dot], 'name at domain dot com')
    # The application email named in the post's "how to apply" instruction is the primary recipient.
    emails = list(dict.fromkeys(
        ([apply_email] if apply_email else []) + list(candidate_emails or []) + extract_emails(text)))
    dom = canonical_company_domain(domain or "") if domain else ""
    if not dom and url:
        d = normalize_domain(url)
        if d and not is_blocked_domain(d):
            dom = canonical_company_domain(d) or d
    if not dom:
        for m in re.finditer(r"https?://([A-Za-z0-9.\-]+)", text):
            cand = normalize_domain(m.group(1))
            if cand and not is_blocked_domain(cand):
                dom = canonical_company_domain(cand) or cand
                break
    if not dom and emails:
        ed = emails[0].split("@")[-1].lower()
        dom = ("" if is_freemail(ed) else canonical_company_domain(ed))  # freemail != company domain

    text_lines = [ln for ln in text.split("\n") if ln.strip() and not ln.lower().startswith("emails:")]
    first_line = (text_lines[0] if text_lines else text.split("\n", 1)[0])[:140]
    # Company-name fallback domain: the domain the post/email actually belongs to (never a link shortener / job board host)
    name_dom = canonical_company_domain(domain or "") if domain else ""
    if not name_dom and dom:
        name_dom = dom
    if not name_dom and emails:
        ed0 = emails[0].split("@")[-1].lower()
        name_dom = "" if is_freemail(ed0) else (canonical_company_domain(ed0) or ed0)
    parsed_company = extract_company(text, name_dom) if post_mode else ""
    parsed_role = extract_role_title(text) if post_mode else ""
    comp_name = ""
    if company:
        comp_name = company
    elif parsed_company:
        comp_name = parsed_company
    else:
        cand = first_line.split("|")[0].split(" - ")[0].strip()
        if (cand and len(cand) <= 60 and not looks_like_role_title(cand)
                and not looks_like_post_prose(cand)):
            comp_name = cand[:80]
    if not comp_name:
        comp_name = name_dom or "Unknown company"
    role_title = role or parsed_role or "Remote internship (post)"
    lead = fresh_lead(
        company=comp_name,
        domain=dom or "",
        source=source,
        source_url=url,
        role=role_title,
        raw_text=text[:6000],
        contact_email=emails[0] if emails else "",
        candidate_emails=emails[:8],
        pub_date=parse_iso_date(posted_date) if posted_date else "",
        remote=remote_hint or looks_remote(text),
        stipend_signal=looks_paid(text),
        unpaid_signal=is_unpaid(text),
        intern=bool(re.search(r"intern", text, re.I)),
        lane="cold",
    )
    lead.stack_hits = list(dict.fromkeys(lead.stack_hits))
    return lead
