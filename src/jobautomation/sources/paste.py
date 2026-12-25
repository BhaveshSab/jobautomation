"""Lane B — you hand us a LinkedIn/Wellfound post (URL or raw text). We never log in or scrape behind auth."""
from __future__ import annotations

import logging
import re
from urllib.parse import quote

from .base import fetch_text, fresh_lead
from .. import http
from ..textutil import (
    extract_emails, normalize_domain, is_linkedin_url, is_wellfound_url,
    strip_html, looks_remote, looks_paid, is_unpaid, extract_outbound_domain, is_blocked_domain,
    is_freemail,
)

log = logging.getLogger("jobauto.sources.paste")

UA_BROWSER = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")


def is_supported_url(url: str) -> bool:
    return bool(url) and (is_linkedin_url(url) or is_wellfound_url(url)
                          or re.search(r"linkedin\.com/posts/|wellfound\.com/jobs/|angel\.co/jobs/", url, re.I))


def fetch_post_public(url: str) -> tuple[str, str]:
    """Best-effort public fetch. Returns (text, note). Empty text => ask user to paste manually."""
    if not url or len(url) > 500:
        return "", "url rejected (empty or too long)"

    if is_linkedin_url(url):
        # oEmbed is public and returns author + title, no auth. Full body almost never needs login-free fetch to work.
        try:
            r = http.session().get(f"https://www.linkedin.com/oembed?url={quote(url, safe='')}",
                                   timeout=15, headers={"User-Agent": UA_BROWSER, "Accept": "application/json"})
            if r.status_code == 200:
                try:
                    data = r.json()
                    parts = [str(data.get(k, "")) for k in ("title", "author_name", "html")]
                    oembed_text = strip_html(" ".join(parts))
                    if len(oembed_text) > 40:
                        return oembed_text[:3000], "partial: LinkedIn oEmbed only (paste full post text for best results)"
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            log.info("linkedin oembed failed: %s", e)
        html = fetch_text(url, timeout=15, headers={"User-Agent": UA_BROWSER})
        if html and len(html) > 800 and "authwall" not in html.lower():
            return strip_html(html)[:4000], "fetched public post HTML"
        return "", "LinkedIn blocked anonymous fetch — paste the post text"

    if is_wellfound_url(url):
        html = fetch_text(url, timeout=15, headers={"User-Agent": UA_BROWSER})
        if html and len(html) > 500:
            text = strip_html(html)
            # keep og: tags too — wellfound sometimes renders the job description in meta tags only
            og = " ".join(re.findall(r'<meta[^>]+(?:property|name)="(?:og:description|description)"[^>]+content="([^"]+)"', html, re.I))
            if og:
                text = f"{og} {text}"
            return text[:5000], "fetched public page"
        return "", "Wellfound blocked anonymous fetch — paste the job text"

    html = fetch_text(url, timeout=15, headers={"User-Agent": UA_BROWSER})
    if html:
        return strip_html(html)[:4000], "fetched page"
    return "", "could not fetch URL"


def build_lead_from_payload(*, url: str = "", text: str = "", posted_date: str = "") -> fresh_lead:
    source = "linkedin" if (url and is_linkedin_url(url)) else ("wellfound" if (url and is_wellfound_url(url)) else "paste")
    text = (text or "").strip()
    emails = extract_emails(text)
    dom = ""
    if url:
        d = normalize_domain(url)
        # wellfound/linkedin host is never the startup domain
        if d and not is_blocked_domain(d):
            dom = d
    if not dom:
        m = re.search(r"https?://([A-Za-z0-9.\-]+)", text)
        if m:
            d = normalize_domain(m.group(1))
            if d and not is_blocked_domain(d):
                dom = d
    if not dom and emails:
        ed = emails[0].split("@")[-1].lower()
        dom = "" if is_freemail(ed) else ed  # a freemail address is never the startup's domain

    first_line = text.split("\n", 1)[0][:140]
    lead = fresh_lead(
        company=(first_line.split("|")[0].split(" - ")[0].strip()[:80] or dom or "Unknown company"),
        domain=dom,
        source=source,
        source_url=url,
        role="Remote internship (post)",
        raw_text=text[:6000],
        contact_email=emails[0] if emails else "",
        pub_date=posted_date or "",
        remote=looks_remote(text),
        stipend_signal=looks_paid(text),
        unpaid_signal=is_unpaid(text),
        intern=bool(re.search(r"intern", text, re.I)),
    )
    lead.stack_hits = list(dict.fromkeys(lead.stack_hits))
    return lead
