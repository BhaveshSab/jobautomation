"""Navigation confinement: the automation may only act on the application domain
(or an approved embedded-form host) — ever. Page text can say anything; the
engine stops rather than follow the page out of domain."""
from __future__ import annotations

import urllib.parse

# Embedded application forms legitimately hosted on other domains (read-only allowlist).
APPROVED_EMBED_DOMAINS = (
    "docs.google.com",
    "tally.so",
    "airtable.com",
    "typeform.com",
    "greenhouse.io",
    "ashbyhq.com",
    "lever.co",
    "myworkdayjobs.com",
)


def host_of(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url or "").netloc.lower().removeprefix("www.")
    except Exception:
        return ""


def domain_allowed(url: str, initial_domain: str) -> bool:
    """True when url's host is the initial domain (or a subdomain) or an approved embed host."""
    host = host_of(url)
    if not host or not initial_domain:
        return False
    if host == initial_domain or host.endswith("." + initial_domain):
        return True
    return any(host == d or host.endswith("." + d) for d in APPROVED_EMBED_DOMAINS)
