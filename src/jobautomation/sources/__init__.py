"""Source registry: config-driven collection of COLD outreach leads (apply_manual kept strictly separate)."""
from __future__ import annotations

import logging
from pathlib import Path

import yaml

from ..config import REPO_ROOT
from .. import eligibility
from . import ats, bluesky, boards, gullyhire, hn, rss, yc

log = logging.getLogger("jobauto.sources")
CONFIG_DIR = REPO_ROOT / "config"
last_health: dict[str, bool] = {}


def _load_yaml(name: str) -> dict:
    for p in (CONFIG_DIR / name, Path.cwd() / "config" / name):
        if p.exists():
            with open(p, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
    log.warning("config/%s not found; using built-in defaults", name)
    return {}


def compute_lookback(db, source_key: str, default_days: int, max_age_days: int) -> int:
    """Effective lookback days for a source: since last successful watermark, else LOOKBACK_DAYS, capped at max age."""
    days = min(max(1, int(default_days)), max(1, int(max_age_days)))
    if db is None:
        return days
    wm = db.get_watermark(source_key)
    if wm:
        from datetime import datetime, timedelta, timezone
        try:
            dt = datetime.fromisoformat(wm.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta_days = (datetime.now(timezone.utc) - dt).days + 1
            if delta_days >= 1:
                days = min(delta_days, max_age_days)
        except ValueError:
            pass
    return days


def collect_all(settings, db=None) -> list:
    """Collect cold-outreach leads only (YC, HN, Show HN, RSS funding/launches, ATS, boards, Himalayas).

    JSearch and Gmail digest live in sources/manual_track.py and NEVER enter this list.
    """
    global last_health
    leads: list = []
    health: dict[str, bool] = {}
    feeds_cfg = _load_yaml("feeds.yaml")
    watchlist_cfg = _load_yaml("watchlist.yaml")

    def stage(label, fn):
        try:
            got = fn()
            log.info("source %-24s -> %d leads", label, len(got))
            leads.extend(got)
            health[label] = True
        except Exception as e:  # noqa: BLE001 — one bad source must never kill the run
            log.warning("source %s failed: %s (continuing)", label, e)
            health[label] = False

    lookback = max(1, int(getattr(settings, "lookback_days", 7) or 7))
    max_job_age = max(1, int(getattr(settings, "max_job_age_days", 30) or 30))
    max_post_age = max(1, int(getattr(settings, "max_post_age_days", 45) or 45))
    max_funding_age = max(1, int(getattr(settings, "max_funding_age_days", 90) or 90))

    # Watermark-aware lookbacks (only when db supplied; fall back to LOOKBACK_DAYS=7 capped at max age)
    hn_days = compute_lookback(db, "hn-whohiring", max(lookback, 30), max_post_age)
    show_hn_days = compute_lookback(db, "show-hn", lookback, max_post_age)
    show_hn_wm = db.get_watermark("show-hn") if db is not None else ""

    if feeds_cfg.get("yc_hiring_enabled", True):
        stage("yc-hiring", lambda: yc.fetch_yc_hiring(int(feeds_cfg.get("yc_hiring_limit", 250))))
    stage("yc", lambda: yc.fetch_yc(feeds_cfg.get("yc_batches", ["winter-2027", "fall-2026", "summer-2026"])))
    hn_cfg = feeds_cfg.get("hn", {})
    if hn_cfg.get("who_is_hiring", True):
        def _wh():
            try:
                return hn.fetch_who_is_hiring(min(hn_days, max_post_age),
                                              remote_only=eligibility.work_mode_allowed("remote"),
                                              max_age_days=min(hn_days, max_post_age))
            except TypeError:
                return hn.fetch_who_is_hiring(min(hn_days, max_post_age))
        stage("hn-whohiring", _wh)
    if hn_cfg.get("show_hn", True):
        def _sh():
            try:
                return hn.fetch_show_hn(int(hn_cfg.get("show_hn_min_points", 25)), show_hn_days, watermark=show_hn_wm)
            except TypeError:
                return hn.fetch_show_hn(int(hn_cfg.get("show_hn_min_points", 25)), show_hn_days)
        stage("show-hn", _sh)

    rss_ok: dict[str, bool] = {}
    rss_watermarks = {}
    if db is not None:
        for f in feeds_cfg.get("rss_feeds", []) or []:
            nm = f.get("name", "rss")
            key = f"launch:{nm}" if rss._is_launch_feed(f) else f"rss:{nm}"
            rss_watermarks[key] = db.get_watermark(key)
            rss_watermarks[nm] = db.get_watermark(key)

    def _rss():
        return rss.fetch_rss(feeds_cfg.get("rss_feeds", []),
                             compute_lookback(db, "rss", lookback, max_funding_age),
                             watermarks=rss_watermarks, max_age_days=max_funding_age,
                             source_ok=rss_ok)
    stage("rss-funding", _rss)
    for k, ok in rss_ok.items():
        health[k] = ok

    def _boards_call():
        try:
            return boards.fetch_boards(feeds_cfg.get("boards", {}), max_job_age, db=db)
        except TypeError:
            return boards.fetch_boards(feeds_cfg.get("boards", {}), max_job_age)
    stage("boards", _boards_call)
    bs_cfg = feeds_cfg.get("bluesky", {}) or {}
    if bs_cfg.get("enabled", True):
        stage("bluesky", lambda: bluesky.fetch_bluesky(settings, bs_cfg, db=db, max_age_days=max_post_age))
    stage("ats-watchlist", lambda: ats.fetch_watchlist(watchlist_cfg.get("watchlist", [])))

    # ---- ATS slug discovery: periodic search (Google CSE / Brave / Bing) + Gmail-harvested slugs ----
    disc_cfg = feeds_cfg.get("ats_discovery", {}) or {}
    if disc_cfg.get("enabled", True) and db is not None:
        try:
            from .. import ats_discovery
            if ats_discovery.should_run(db, int(disc_cfg.get("interval_hours", 24) or 24)):
                stats = ats_discovery.discover_and_store(settings, db, disc_cfg)
                if stats.get("new"):
                    log.info("ATS discovery added %d new slug(s): %s", stats["new"], ", ".join(stats.get("slugs", [])[:10]))
        except Exception as e:  # noqa: BLE001
            log.warning("ATS slug discovery failed: %s (continuing)", type(e).__name__)

    # Merge DB-discovered slugs (from search + Gmail alert links) into the watchlist.
    extra_watch: list[dict] = []
    if db is not None:
        try:
            for row in db.list_discovered_ats():
                extra_watch.append({
                    "name": row["company"] or row["slug"],
                    "ats": row["ats"],
                    "slug": row["slug"],
                    "domain": row["domain"] or "",
                })
        except Exception as e:  # noqa: BLE001
            log.warning("loading discovered ATS slugs failed: %s", type(e).__name__)
    if extra_watch:
        seen_ats = {(str(e.get("ats", "")).lower(), str(e.get("slug", "")).lower())
                    for e in (watchlist_cfg.get("watchlist", []) or [])}
        merged = list(watchlist_cfg.get("watchlist", []) or [])
        for e in extra_watch:
            key = (e["ats"].lower(), e["slug"].lower())
            if key not in seen_ats:
                seen_ats.add(key)
                merged.append(e)
        stage("ats-discovered", lambda: ats.fetch_watchlist(merged[len(watchlist_cfg.get("watchlist", []) or []):]))

    # ---- GullyHire (Indian startup intern/fresher roles via public MCP) — only when config regions include India ----
    gh_cfg = feeds_cfg.get("gullyhire", {}) or {}
    if gh_cfg.get("enabled", True) and eligibility.india_selected():
        def _gh():
            got = gullyhire.fetch_gullyhire(settings, gh_cfg)
            if db is not None:
                try:
                    from .. import ats_discovery
                    ats_discovery.harvest_slugs_from_urls(
                        [l.application_link for l in got] + [l.source_url for l in got], db, source="gullyhire")
                except Exception:  # noqa: BLE001
                    pass
            return got
        stage("gullyhire", _gh)

    last_health = health
    collect_all.last_health = health  # type: ignore[attr-defined]
    return leads


collect_all.last_health = {}  # type: ignore[attr-defined]


def collect_paste_url(url: str, posted_date: str = "", force: bool = False):
    from . import paste
    details, note = paste.fetch_post_details(url)
    if not details or not details.get("text"):
        return None, note
    lead = paste.build_lead_from_payload(
        url=details.get("url") or url, text=details["text"], posted_date=posted_date or details.get("posted_date", ""),
        company=details.get("company", ""), role=details.get("role", ""),
        domain=details.get("domain", ""), candidate_emails=details.get("emails") or [],
        remote_hint=bool(details.get("remote", False)),
    )
    lead.source = "linkedin" if ("linkedin.com" in (lead.source_url or "") or "lnkd.in" in (lead.source_url or "")) else lead.source
    return lead, note


def collect_paste_text(text: str, posted_date: str = "", source_hint: str = "paste"):
    from . import paste
    lead = paste.build_lead_from_payload(url="", text=text, posted_date=posted_date)
    if source_hint and source_hint != "paste":
        lead.source = source_hint
        lead.sources = source_hint
    return lead, "manual paste"
