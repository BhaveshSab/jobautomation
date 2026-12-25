"""Bluesky public post search (app.bsky.feed.searchPosts) -> cold outreach leads.

Live-verified late-2026 behavior:
- Unauthenticated search on public.api.bsky.app frequently 403s; api.bsky.app works unauth for page 1,
  but passing `cursor` unauthenticated returns HTTP 403 -> paginate unauth ONLY with `until` (ISO timestamp keyset).
- With a free Bluesky account + app password (BLUESKY_HANDLE / BLUESKY_APP_PASSWORD), createSession on bsky.social
  returns an accessJwt -> authenticated searchPosts on bsky.social supports normal `cursor` paging.
- Secrets (app password, access JWTs) are NEVER logged.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from .. import http
from ..textutil import canonical_company_domain, extract_emails, is_blocked_domain, normalize_domain
from .base import fresh_lead, parse_iso_date, within_days

log = logging.getLogger("jobauto.sources.bluesky")

UNAUTH_HOST = "https://api.bsky.app"
AUTH_HOST = "https://bsky.social"
DEFAULT_QUERIES = [
    "hiring intern remote", "remote internship software", "hiring backend python remote",
    "summer internship software remote", "summer 2027 intern",
]
_HIRING_RE = re.compile(r"\b(hiring|intern(?:ship)?s?|we['’]re\s+hiring|open\s+role|looking\s+for)\b", re.I)
_REMOTE_RE = re.compile(r"\b(remote|wfh|work\s+from\s+home)\b", re.I)
_URL_RE = re.compile(r"https?://[^\s)\]<>\"']+")


def _get_json(base: str, path: str, params: dict, token: str = "") -> dict | None:
    headers = {"Authorization": f"Bearer {token}"} if token else None
    try:
        r = http.get(f"{base}{path}", params=params, headers=headers, timeout=20)
        if r.status_code != 200:
            log.warning("Bluesky searchPosts HTTP %s (skipping page; cursor used=%s)", r.status_code, bool(params.get("cursor")))
            return None
        return r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("Bluesky request failed: %s (continuing)", type(e).__name__)
        return None


def _create_session(handle: str, app_password: str) -> tuple[str, str]:
    """Returns (access_jwt, auth_host). Never logs credentials or tokens."""
    try:
        r = http.post(f"{AUTH_HOST}/xrpc/com.atproto.server.createSession",
                      json={"identifier": handle, "password": app_password}, timeout=20)
        if r.status_code != 200:
            log.warning("Bluesky createSession failed with HTTP %s — falling back to unauth api.bsky.app", r.status_code)
            return "", ""
        tok = str((r.json() or {}).get("accessJwt") or "")
        return (tok, AUTH_HOST) if tok else ("", "")
    except Exception as e:  # noqa: BLE001
        log.warning("Bluesky session creation failed: %s — using unauth search", type(e).__name__)
        return "", ""


def _post_urls(post: dict, text: str) -> list[str]:
    urls = list(_URL_RE.findall(text or ""))
    rec = post.get("record") or {}
    embed = rec.get("embed") or post.get("embed") or {}
    ext = embed.get("external") if isinstance(embed, dict) else None
    if isinstance(ext, dict) and ext.get("uri"):
        urls.append(str(ext["uri"]))
    for fac in rec.get("facets") or []:
        for feat in (fac or {}).get("features") or []:
            if isinstance(feat, dict) and str(feat.get("uri") or "").startswith("http"):
                urls.append(str(feat["uri"]))
    out, seen = [], set()
    for u in urls:
        u = u.rstrip(".,;:!?)>\"'")
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _permalink(post: dict) -> str:
    uri = str(post.get("uri") or "")
    handle = str((post.get("author") or {}).get("handle") or "unknown").strip()
    rkey = uri.rsplit("/", 1)[-1] if "/" in uri else ""
    return f"https://bsky.app/profile/{handle}/post/{rkey}" if rkey else f"https://bsky.app/profile/{handle}"


def _company_and_role(text: str, author: dict) -> tuple[str, str]:
    m = re.search(
        r"([A-Z][A-Za-z0-9&._\-]{1,35}(?:\s+[A-Z][A-Za-z0-9&._\-]{1,25}){0,2})\s+"
        r"(?:is\s+hiring|has\s+(?:an?\s+)?|is\s+looking\s+for|are\s+hiring)",
        text)
    company = m.group(1).strip() if m else ""
    if not company:
        m2 = re.search(r"\bat\s+([A-Z][A-Za-z0-9&._\-]{1,35})\b", text)
        if m2:
            company = m2.group(1).strip()
    if not company:
        company = str((author or {}).get("displayName") or (author or {}).get("handle") or "").strip()
    rm = re.search(r"((?:Software|Backend|Back-end|Frontend|Front-end|Full[- ]?Stack|AI|ML|Data|DevOps|Product)?\s*"
                   r"(?:Engineering\s+)?Intern(?:ship)?(?:\s*[-–:/,]\s*[^\n|,]{2,45})?)", text, re.I)
    role = (rm.group(1).strip(" -–:/,") if rm else "") or "Cold outreach (Bluesky hiring post)"
    return company[:80], role[:120]


def _oldest_ts(posts: list[dict]) -> str:
    best = None
    for p in posts:
        iso = parse_iso_date((p.get("record") or {}).get("createdAt") or p.get("indexedAt"))
        if not iso:
            continue
        dt = datetime.fromisoformat(iso)
        if best is None or dt < best:
            best = dt
    if best is None:
        return ""
    # Subtract 1s so until keyset strictly moves backwards even with identical-second posts
    return (best - timedelta(seconds=1)).isoformat(timespec="seconds").replace("+00:00", "Z")


def fetch_bluesky(settings, cfg: dict | None = None, db=None, max_age_days: int = 45) -> list:
    cfg = cfg or {}
    if not cfg.get("enabled", True):
        return []
    queries = list(cfg.get("queries") or DEFAULT_QUERIES)[:5]
    limit = min(max(1, int(cfg.get("limit", 25) or 25)), 100)
    max_age = int(cfg.get("max_age_days") or max_age_days or 45)

    handle = (getattr(settings, "bluesky_handle", "") or "").strip()
    password = (getattr(settings, "bluesky_app_password", "") or "").strip()
    token, auth_base = ("", "")
    if handle and password:
        token, auth_base = _create_session(handle, password)

    is_auth = bool(token and auth_base)
    base = auth_base if is_auth else UNAUTH_HOST
    pages = max(1, min(int(cfg.get("pages", 2 if is_auth else 1) or 1), 3))

    out = []
    seen_uris: set[str] = set()
    for q in queries:
        cursor = ""
        until = ""
        for page in range(pages):
            params: dict = {"q": q, "limit": limit}
            if is_auth:
                if cursor:
                    params["cursor"] = cursor  # cursor ONLY on authenticated bsky.social session
            else:
                if page > 0:
                    if not until:
                        break
                    params["until"] = until  # keyset timestamp — NEVER cursor unauthenticated
            data = _get_json(base, "/xrpc/app.bsky.feed.searchPosts", params, token=token if is_auth else "")
            posts = (data or {}).get("posts") or [] if isinstance(data, dict) else []
            if not posts:
                break
            new_on_page = 0
            for p in posts:
                if not isinstance(p, dict):
                    continue
                uri = str(p.get("uri") or "")
                if not uri or uri in seen_uris:
                    continue
                seen_uris.add(uri)
                new_on_page += 1
                rec = p.get("record") or {}
                text = str(rec.get("text") or "").strip()
                if len(text) < 20 or not _HIRING_RE.search(text):
                    continue
                pub = parse_iso_date(rec.get("createdAt") or p.get("indexedAt"))
                if pub and not within_days(pub, max_age):
                    continue
                urls = _post_urls(p, text)
                ext_company_urls = []
                for u in urls:
                    host = normalize_domain(u)
                    if not host or is_blocked_domain(host):
                        continue
                    ext_company_urls.append(u)
                domain = canonical_company_domain(normalize_domain(ext_company_urls[0])) if ext_company_urls else ""
                apply_urls = [u for u in urls if "bsky.app" not in normalize_domain(u) and "bsky.social" not in normalize_domain(u)]
                permalink = _permalink(p)
                app_link = apply_urls[0] if apply_urls else permalink
                company, role = _company_and_role(text, p.get("author") or {})
                emails = extract_emails(text)
                is_remote = bool(_REMOTE_RE.search(text))
                out.append(fresh_lead(
                    company=company,
                    domain=domain,
                    source="bluesky",
                    source_url=permalink,
                    application_link=app_link,
                    role=role,
                    raw_text=f"{text} | Source: Bluesky post ({permalink})"[:4000],
                    pub_date=pub,
                    remote=is_remote,
                    contact_email=emails[0] if emails else "",
                    candidate_emails=emails[:5],
                    intern=bool(re.search(r"\bintern", text, re.I)),
                    lane="cold",
                ))
            if new_on_page == 0:
                break
            cursor = str((data or {}).get("cursor") or "")
            until = _oldest_ts(posts)
            if is_auth and not cursor:
                break
            if not is_auth and not until:
                break
    log.info("bluesky collector (%s) -> %d leads", "authenticated" if is_auth else "unauth-until-keyset", len(out))
    return out
