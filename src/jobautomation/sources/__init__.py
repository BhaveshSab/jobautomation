"""Source registry: config-driven collection of leads from every platform."""
from __future__ import annotations

import logging
from pathlib import Path

import yaml

from . import ats, boards, hn, rss, yc

log = logging.getLogger("jobauto.sources")
CONFIG_DIR = Path(__file__).resolve().parent.parent.parent.parent / "config"


def _load_yaml(name: str) -> dict:
    for p in (CONFIG_DIR / name, Path.cwd() / "config" / name):
        if p.exists():
            with open(p, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
    log.warning("config/%s not found; using built-in defaults", name)
    return {}


def collect_all(settings) -> list:
    leads: list = []
    feeds_cfg = _load_yaml("feeds.yaml")
    watchlist_cfg = _load_yaml("watchlist.yaml")

    def stage(label, fn):
        try:
            got = fn()
            log.info("source %-24s -> %d leads", label, len(got))
            leads.extend(got)
        except Exception as e:  # noqa: BLE001 — one bad source must never kill the run
            log.warning("source %s failed: %s (continuing)", label, e)

    stage("yc", lambda: yc.fetch_yc(feeds_cfg.get("yc_batches", ["fall-2026", "winter-2027"])))
    hn_cfg = feeds_cfg.get("hn", {})
    if hn_cfg.get("who_is_hiring", True):
        stage("hn-whohiring", lambda: hn.fetch_who_is_hiring(45))
    if hn_cfg.get("show_hn", True):
        stage("show-hn", lambda: hn.fetch_show_hn(int(hn_cfg.get("show_hn_min_points", 25)), settings.lookback_days))
    stage("rss-funding", lambda: rss.fetch_rss(feeds_cfg.get("rss_feeds", []), settings.lookback_days))
    stage("boards", lambda: boards.fetch_boards(feeds_cfg.get("boards", {}), max(settings.max_post_age_days // 2, 14)))
    stage("ats-watchlist", lambda: ats.fetch_watchlist(watchlist_cfg.get("watchlist", [])))
    return leads


def collect_paste_url(url: str, posted_date: str = "", force: bool = False):
    from . import paste
    text, note = paste.fetch_post_public(url)
    if not text:
        return None, note
    return paste.build_lead_from_payload(url=url, text=text, posted_date=posted_date), note


def collect_paste_text(text: str, posted_date: str = "", source_hint: str = "paste"):
    from . import paste
    return paste.build_lead_from_payload(url="", text=text, posted_date=posted_date), "manual paste"
