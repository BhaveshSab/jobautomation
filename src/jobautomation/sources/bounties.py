"""GitHub + Algora bounty scout -> SHORTLIST ONLY (manual_jobs rows for human action).

STRICT BOUNDARIES:
- Never enters collect_all / cold leads table -> NEVER cold-emailed.
- Never posts '/attempt' or '/claim' comments, never opens PRs, never touches GitHub write endpoints.
- Spends 0 Hunter / Datagma / ZeroBounce / Gemini credits (pure GitHub Issue Search read calls).

Late-2026 verified note: Algora's legacy unauth `/api/orgs/{org}/bounties` returns 404, `/api/trpc/bounty.list`
is a stub returning [], and Algora's public site pivoted to engineering recruiting. Open bounties are therefore
discovered through GitHub Issue Search (label:bounty, $ / USDC / USD, Algora mentions) filtered by stack and
low competition proxy (low comment count). Human MUST verify open/unclaimed status & competing PRs manually.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from .. import http
from .base import parse_iso_date, within_days

log = logging.getLogger("jobauto.sources.bounties")

SEARCH_URL = "https://api.github.com/search/issues"
# NOTE: GitHub's search index ignores bare punctuation like "$", so dollar filtering is done
# locally via _extract_bounty_usd rather than a broken ("$" OR ...) search clause.
DEFAULT_QUERIES = [
    "label:bounty type:issue state:open language:TypeScript",
    "label:bounty type:issue state:open language:Python",
    "label:bounty type:issue state:open \"C++\"",
    "algora type:issue state:open",
]
_AMT_DOLLAR_RE = re.compile(r"\$\s?([0-9][0-9,]{1,6})(?![\d.])")
_AMT_USD_RE = re.compile(r"\b([0-9][0-9,]{1,6})\s*(?:USDC|USDT|USD)\b", re.I)
_CROSS_REPO_REF_RE = re.compile(r"\b[A-Za-z0-9_.-]+/([A-Za-z0-9_.-]+)#\d+\b")


def _is_cross_repo_repost(title: str, repo_slug: str) -> bool:
    """True for bounty-farm aggregator repos or issues reposting ANOTHER repo's issue.

    Live check (2026-12-25) showed repos named `bounty-plaza`, `bounty-board`, `bounty-bot` mirroring other
    repos' bounties (often mislabeled, e.g. `[Web3]` on an unrelated C++ issue) so links point to mirrors
    instead of the real upstream repo. Real OSS bounties live in the project repo (`org/project`), not in
    repos named `*bounty*`. Same-repo references (e.g. `myrepo#123` in `org/myrepo`) are allowed.
    """
    own_name = repo_slug.rsplit("/", 1)[-1].lower()
    if not own_name or "bounty" in own_name:
        return True
    for m in _CROSS_REPO_REF_RE.finditer(title):
        if m.group(1).lower() != own_name:
            return True
    return False


def _extract_bounty_usd(text: str) -> int:
    vals = []
    for m in _AMT_DOLLAR_RE.finditer(text):
        try:
            vals.append(int(m.group(1).replace(",", "")))
        except ValueError:
            pass
    for m in _AMT_USD_RE.finditer(text):
        try:
            vals.append(int(m.group(1).replace(",", "")))
        except ValueError:
            pass
    vals = [v for v in vals if 10 <= v <= 1_000_000]
    return max(vals) if vals else 0


def _poll_allowed(db, min_interval_minutes: float) -> bool:
    if db is None or min_interval_minutes <= 0:
        return True
    last = db.kv_get("bounty:last_poll", "")
    if not last:
        return True
    try:
        dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() >= float(min_interval_minutes) * 60.0
    except ValueError:
        return True


def _mark_polled(db) -> None:
    if db is not None:
        db.kv_set("bounty:last_poll", datetime.now(timezone.utc).isoformat(timespec="seconds"))


def collect_bounty_shortlist(settings, cfg: dict | None = None, db=None) -> list[dict]:
    """Discover open cash bounties on GitHub into manual_jobs-ready dicts. NEVER cold leads / comments / PRs."""
    cfg = cfg or {}
    if not cfg.get("enabled", True):
        return []
    min_interval = float(cfg.get("min_interval_minutes", 15) if cfg.get("min_interval_minutes") is not None else 15)
    if not _poll_allowed(db, min_interval):
        log.info("bounty search poll interval guard active (< %.0f min) — skipping GitHub search calls", min_interval)
        return []

    queries = list(cfg.get("queries") or DEFAULT_QUERIES)[:4]
    max_per_q = max(5, min(int(cfg.get("max_per_query", 50) or 50), 100))
    max_results = max(1, min(int(cfg.get("max_results", 30) or 30), 100))
    max_comments = max(0, int(cfg.get("max_comments", 8) if cfg.get("max_comments") is not None else 8))
    max_age_days = max(1, int(cfg.get("max_age_days", 45) or 45))
    min_amount = max(0, int(cfg.get("min_amount_usd", 50) if cfg.get("min_amount_usd") is not None else 50))

    headers = {"Accept": "application/vnd.github+json"}
    tok = (getattr(settings, "github_token", "") or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    candidates: dict[str, tuple[int, int, dict]] = {}
    any_ok = False
    for q in queries:
        try:
            r = http.get(SEARCH_URL, params={
                "q": q, "per_page": max_per_q, "sort": "created", "order": "desc",
            }, headers=headers, timeout=20)
            if r.status_code == 200:
                any_ok = True
            if r.status_code != 200:
                rem = (getattr(r, "headers", None) or {}).get("x-ratelimit-remaining", "?")
                hint = " (unauth search limit is 10/min per public IP; set GITHUB_TOKEN for 30/min)" if r.status_code == 403 else ""
                log.info("GitHub issue search HTTP %s (remaining=%s)%s — skipping query", r.status_code, rem, hint)
                continue
            items = (r.json() or {}).get("items") or []
        except Exception as e:  # noqa: BLE001
            log.info("GitHub issue search failed: %s (continuing)", type(e).__name__)
            continue

        for it in items:
            if not isinstance(it, dict) or "pull_request" in it or it.get("state") != "open":
                continue
            url = str(it.get("html_url") or "")
            if not url or "github.com" not in url or "/issues/" not in url:
                continue
            title = str(it.get("title") or "").strip()
            body = str(it.get("body") or "")[:6000]
            hay = f"{title}\n{body}"
            tl = title.lower()
            if "[test]" in tl or "bounty proposal" in tl or not title or len(title) < 8:
                continue
            comments = int(it.get("comments") or 0)
            if comments > max_comments:
                continue
            created_iso = parse_iso_date(it.get("created_at"))
            if not within_days(created_iso, max_age_days):
                continue
            amt = _extract_bounty_usd(hay[:2500]) or _extract_bounty_usd(hay)
            if amt < min_amount:
                continue
            repo_url = str(it.get("repository_url") or "")
            repo_slug = repo_url.split("/repos/", 1)[-1] if "/repos/" in repo_url else ""
            if _is_cross_repo_repost(title, repo_slug):
                continue
            hay_low = hay.lower()
            is_algora = ("algora" in hay_low)
            source = "bounty:algora" if is_algora else "bounty:github"
            if url not in candidates or amt > candidates[url][0]:
                snippet = re.sub(r"\s+", " ", body).strip()[:900]
                raw = (
                    f"Estimated bounty: ${amt} USD. Issue comments: {comments} "
                    f"(low-competition proxy — check open PRs yourself before starting).\n"
                    f"SHORTLIST ONLY (human action): NEVER auto-commented, NEVER PR'd, NEVER cold-emailed. "
                    f"Manually confirm bounty is still open & unclaimed, inspect open/competing PRs, then comment "
                    f"'/attempt ...' (or repo-specific claim command) and open your PR yourself.\n\n{snippet}"
                ).strip()
                candidates[url] = (amt, comments, {
                    "dedupe_key": f"github-bounty:{url}",
                    "title": title[:140] if f"${amt}" in title[:25] else f"[Bounty ${amt}] {title[:110]}",
                    "company": repo_slug,
                    "source": source,
                    "source_url": url,
                    "application_link": url,
                    "raw_text": raw,
                    "pub_date": created_iso or parse_iso_date(it.get("updated_at")),
                })

    if any_ok:
        _mark_polled(db)  # only stamp poll guard on at least one HTTP 200 so transient 403s stay retryable
    ranked = sorted(candidates.values(), key=lambda t: (t[0], -t[1]), reverse=True)
    return [row for _, _, row in ranked[:max_results]]
