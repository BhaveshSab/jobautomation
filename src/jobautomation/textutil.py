"""Text/regex utilities: emails, domains, funding & pay signals. Pure functions, no I/O."""
from __future__ import annotations

import re
from urllib.parse import urlparse

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Assets & junk addresses we never want to email (images, fonts, tracking pixels, generators)
_BAD_EMAIL_DOMAINS = {
    "example.com", "example.org", "sentry.io", "wixpress.com", "wix.com", "schema.org",
    "w3.org", "gstatic.com", "googleusercontent.com", "gravatar.com", "sentry-cdn.com",
    "cloudflare.com", "jsdelivr.net", "unpkg.com", "googleapis.com",
}
_BAD_EMAIL_LOCALPARTS = {"noreply", "no-reply", "donotreply", "mailer-daemon", "postmaster"}

FUNDING_RE = re.compile(
    r"\b(rais(e|ed|es|ing)|funding|seed|pre-seed|series\s*[a-f]\b|secures?|bags?|"
    r"closes?\s+\$?[0-9]|snags?|lands?\s+\$?[0-9]|million|\bmn\b|crore|\bcr\b|"
    r"backed\s+by|round)\b", re.I)

UNPAID_RE = re.compile(
    r"\b(unpaid|un[- ]paid|volunteer|no\s+stipend|without\s+pay|without\s+any\s+pay|"
    r"not\s+paid|non[- ]paid|free\s+internship|equity[- ]only|commission[- ]only(?!.*stipend))\b", re.I)

PAID_RE = re.compile(
    r"\b(stipend|paid\b|paid\s+intern|paid\s+position|compensation|salary|remuneration|"
    r"₹\s?\d|rs\.?\s?\d|inr\s?\d|\$\s?\d[\d,]*(\s?(per|/|a)\s?(month|mo|week|hour|hr))?|"
    r"\d[\d,]*\s?(per\s+month|/month|pcm|p\.m\.|per\s+week|/week|per\s+hour|/hour)|"
    r"(lpa|per\s+annum|per\s+year))\b", re.I)

REMOTE_RE = re.compile(
    r"\b(remote|remote[- ]first|remote[- ]friendly|worldwide|work\s+from\s+home|wfh|"
    r"anywhere|distributed\s+team|fully\s+distributed|async(chronous)?|"
    r"utc\s*\+?\s*5:?30|ist\b|anywhere\s+in\s+(the\s+)?world)\b", re.I)

INTERN_RE = re.compile(r"\b(intern(ship)?s?|summer\s+intern|work\s+from\s+home\s+intern)\b", re.I)

STACK_KEYWORDS = [
    "nestjs", "node.js", "nodejs", "node js", "typescript", "javascript", "react", "next.js",
    "postgresql", "postgres", "prisma", "redis", "fastapi", "python", "django", "flask",
    "rag", "mcp", "llm", "agent", "docker", "kubernetes", "n8n", "langchain", "langgraph",
    "vector", "pgvector", "graphql", "aws", "gcp", "express", "go\b", "rust", "supabase",
]

_LINKEDIN_POST_RE = re.compile(r"linkedin\.com/(posts|pulse|in|company|jobs/view)/", re.I)
_WELLFOUND_RE = re.compile(r"(wellfound\.com|angel\.co)", re.I)

FREEMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com", "yahoo.co.in",
    "proton.me", "protonmail.com", "icloud.com", "aol.com", "zoho.com", "yandex.com", "mail.com",
}

BLOCKED_DOMAINS = {
    "techcrunch.com", "inc42.com", "entrackr.com", "yourstory.com", "vccircle.com",
    "economictimes.indiatimes.com", "livemint.com", "businessinsider.com", "forbes.com",
    "reuters.com", "bloomberg.com", "twitter.com", "x.com", "linkedin.com", "facebook.com",
    "instagram.com", "youtube.com", "medium.com", "github.com", "crunchbase.com",
    "producthunt.com", "sifted.eu", "eu-startups.com", "tech.eu", "google.com", "t.co",
    "news.ycombinator.com", "wellfound.com", "angel.co",
}

BAD_EXT_RE = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|pdf|css|js|xml|rss|ico|woff2?|mp4|zip|tar|gz)(\?|$)", re.I)


def normalize_domain(host_or_url: str) -> str:
    """Normalize to bare registrable-ish domain: strip scheme, path, user, port, leading www."""
    s = (host_or_url or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        s = urlparse(s).netloc or s
    s = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    s = s.split("@")[-1].split(":")[0]
    if s.startswith("www."):
        s = s[4:]
    return s.strip(".")


def is_blocked_domain(domain: str) -> bool:
    d = normalize_domain(domain)
    if not d:
        return True
    for blocked in BLOCKED_DOMAINS:
        if d == blocked or d.endswith("." + blocked):
            return True
    return False


def extract_emails(text: str) -> list[str]:
    """Extract plausible contact emails, dropping asset/tracking/noreply addresses."""
    if not text:
        return []
    found, seen = [], set()
    for m in EMAIL_RE.finditer(text):
        e = m.group(0).rstrip(".").lower()
        local, _, domain = e.partition("@")
        if domain in _BAD_EMAIL_DOMAINS or is_blocked_domain(domain):
            continue
        if local in _BAD_EMAIL_LOCALPARTS or local.startswith(("noreply", "no-reply", "donotreply")):
            continue
        if local.startswith(("image", "banner", "logo", "font", "pixel", "track")):
            continue
        if e not in seen:
            seen.add(e)
            found.append(e)
    return found


def is_unpaid(text: str) -> bool:
    return bool(UNPAID_RE.search(text or ""))


def looks_paid(text: str) -> bool:
    return bool(PAID_RE.search(text or ""))


def looks_remote(text: str) -> bool:
    return bool(REMOTE_RE.search(text or ""))


def looks_intern(text: str) -> bool:
    return bool(INTERN_RE.search(text or ""))


def is_funding_news(text: str) -> bool:
    return bool(FUNDING_RE.search(text or ""))


def stack_hits(text: str) -> list[str]:
    t = (text or "").lower()
    hits = []
    for kw in STACK_KEYWORDS:
        if re.search(rf"(^|[^a-z]){kw}", t):
            hits.append(kw.replace("\\b", ""))
    return hits


def is_linkedin_url(url: str) -> bool:
    return bool(url and _LINKEDIN_POST_RE.search(url))


def is_wellfound_url(url: str) -> bool:
    return bool(url and _WELLFOUND_RE.search(url))


def strip_html(html: str) -> str:
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html or "")
    html = re.sub(r"(?s)<!--.*?-->", " ", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    import html as _html
    return re.sub(r"\s+", " ", _html.unescape(html)).strip()


def extract_outbound_domain(article_html: str, own_domain: str = "") -> str | None:
    """First external, non-blocked http(s) link in an article — used to find the startup's site."""
    hrefs = re.findall(r'href=["\'](https?://[^"\'<>\s]+)["\']', article_html or "", re.I)
    own = normalize_domain(own_domain)
    for h in hrefs:
        d = normalize_domain(h)
        if not d or d == own or is_blocked_domain(d):
            continue
        if BAD_EXT_RE.search(h):
            continue
        return d
    return None


def email_domain(email: str) -> str:
    return (email or "").split("@")[-1].strip().lower() if "@" in (email or "") else ""


def guess_patterns(first: str, last: str, domain: str) -> list[str]:
    first = re.sub(r"[^a-z]", "", (first or "").lower())
    last = re.sub(r"[^a-z]", "", (last or "").lower())
    domain = normalize_domain(domain)
    if not first or not domain:
        return []
    cands = [f"{first}@{domain}"]
    if last:
        cands += [f"{first}.{last}@{domain}", f"{first}{last[0]}@{domain}",
                  f"{first[0]}{last}@{domain}", f"{first}_{last}@{domain}"]
    # de-dupe preserving order
    out, seen = [], set()
    for c in cands:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def is_freemail(domain: str) -> bool:
    d = normalize_domain(domain)
    return d in FREEMAIL_DOMAINS
