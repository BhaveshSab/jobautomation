"""Referral discovery orchestration: Pass 0 (connections) + tiered 2nd-degree passes.

Pure of any *live* browser dependency — the network fetch is injected as
`fetcher(url) -> list[card dict]`, so tests drive it with fixtures.

Guarantees (enforced here, not by convention):
  * dedupe by normalized /in/<slug> (DB UNIQUE + in-memory seen set)
  * every prospect carries tier/priority/score_reason from the pure ranker
  * Pass-0 (1st-degree) prospects land in status='dm_drafted' with a drafted DM
    and BYPASS the queue/cap (they are existing connections, no Connect click)
  * pagination cursors persist on the campaign row; overflow beyond one batch is
    parked as status='backlog' (never lost) and promoted by later "Get Next" calls
  * callers may stop/resume anytime — everything resumes from the DB
"""
from __future__ import annotations

import logging
import re

from .. import db as db_mod
from . import dm_drafter, ranking
from .env import ReferralConfig
from .search import (card_company_match, company_token, is_pec_card, normalize_card,
                     other_search_url, pass0_search_url, pec_search_url)

log = logging.getLogger("jobauto.referrals.discovery")


def _company_name(camp) -> str:
    return str(camp["company_name"] if hasattr(camp, "keys") else getattr(camp, "company_name", "") or "")


def _cfg_referrals(profile: dict | None) -> dict:
    return dict((profile or {}).get("referrals") or {})


def _insert_pass0(db, campaign_id: int, card: dict, tier: str, camp, profile) -> int | None:
    url = card["url"]
    fields = {
        "batch_number": 0,
        "full_name": card["name"],
        "linkedin_url": url,
        "headline": card["headline"],
        "current_title": card["headline"][:160],
        "degree_level": "1st",
        "is_pec_alumni": 1 if tier == "0_connected_pec" else 0,
        "is_existing_connection": 1,
        "tier": tier,
        "priority_score": 150 if tier == "0_connected_pec" else 130,
        "score_reason": ("1st-degree connection • PEC alumnus" if tier == "0_connected_pec"
                         else "1st-degree connection"),
        "status": "dm_drafted",
    }
    prior = db_mod.ref_prior_touch(db, url)
    if prior:
        fields["prior_campaign_touch_at"] = str(prior["touched"])
    pid = db_mod.ref_insert_prospect(db, campaign_id, **fields)
    if pid is None:
        return None
    prospect = db_mod.ref_prospect(db, pid)
    try:
        dm = dm_drafter.build_dm(profile, prospect, camp)
        db_mod.ref_update_prospect(db, pid, dm_draft=dm["text"],
                                   dm_template_variant=dm["template_variant"],
                                   dm_needs_human=1 if dm["needs_human"] else 0)
    except Exception as e:  # noqa: BLE001
        log.warning("pass0 dm draft failed for prospect %s: %s", pid, e)
        db_mod.ref_update_prospect(db, pid, dm_needs_human=1)
    db_mod.ref_log_action(db, "pass0_dm_drafted", prospect_id=pid, campaign_id=campaign_id)
    return pid


def _backlog_count(db, campaign_id: int) -> int:
    rows = db_mod.ref_prospects(db, campaign_id, statuses=["backlog"])
    return len(rows)


def _promote_backlog(db, campaign_id: int, count: int) -> list[int]:
    """Promote the best backlog rows into the active batch. Returns promoted prospect ids."""
    if count <= 0:
        return []
    camp = db_mod.ref_get_campaign(db, campaign_id)
    new_batch = int(camp["batch_count"] or 0) + 1
    rows = db_mod.ref_prospects(db, campaign_id, statuses=["backlog"], limit=int(count),
                                order_sql="ORDER BY tier ASC, priority_score DESC, id ASC")
    promoted: list[int] = []
    for r in rows:
        db_mod.ref_update_prospect(db, int(r["id"]), status="queued", batch_number=new_batch)
        promoted.append(int(r["id"]))
    if promoted:
        db_mod.ref_update_campaign(db, campaign_id, batch_count=new_batch)
        db_mod.ref_log_action(db, "backlog_promoted", campaign_id=campaign_id)
    return promoted


def run_discovery(db, cfg: ReferralConfig, campaign_id: int, *, fetcher,
                  profile: dict | None = None) -> dict:
    """Fill the referral queue. Safe to call repeatedly; resumes from persisted cursors."""
    profile = profile or {}
    ref_cfg = _cfg_referrals(profile)
    camp = db_mod.ref_get_campaign(db, campaign_id)
    if camp is None:
        return {"ok": False, "error": f"campaign {campaign_id} not found", "has_more": False}
    if str(camp["status"]) == "paused":
        return {"ok": False, "status": "paused", "has_more": False,
                "error": "campaign is paused (circuit breaker) — confirm the account in the browser, then `ref-mark --resume`"}
    company = _company_name(camp)
    token = company_token(company)

    summary = {"ok": True, "campaign_id": int(campaign_id), "pass0": 0, "queued": 0,
               "promoted": 0, "backlogged": 0, "pec_candidates": 0, "other_candidates": 0,
               "skipped_company": 0, "batch_number": None, "has_more": True}

    seen = db_mod.ref_seen_slugs(db, campaign_id)

    # ---------- Step 0: promote parked backlog into the active batch ----------
    # "Get Next 25" always aims for a full fresh batch; the dedupe + backlog keep rows unique.
    need = cfg.queue_size
    promoted = _promote_backlog(db, campaign_id, need)
    summary["promoted"] = len(promoted)
    summary["queued"] += len(promoted)
    if promoted:
        camp = db_mod.ref_get_campaign(db, campaign_id)
        summary["batch_number"] = int(camp["batch_count"])
    need -= len(promoted)

    # ---------- Pass 0: 1st-degree connections at the company (bypasses queue/cap) ----------
    if not bool(camp["pass0_exhausted"]):
        page = int(camp["pass0_search_page"] or 1)
        for _ in range(cfg.max_search_pages):
            url = pass0_search_url(cfg, company, page)
            cards = [normalize_card(c) for c in (fetcher(url) or [])]
            if not cards:
                db_mod.ref_update_campaign(db, campaign_id, pass0_exhausted=1, pass0_search_page=page)
                break
            for card in cards:
                slug = card.get("slug") or ""
                if not slug or slug in seen:
                    continue
                if not card_company_match(card, token):
                    summary["skipped_company"] += 1
                    continue
                seen.add(slug)
                tier = "0_connected_pec" if is_pec_card(card) else "0_connected_other"
                if _insert_pass0(db, campaign_id, card, tier, camp, profile):
                    summary["pass0"] += 1
            page += 1
            db_mod.ref_update_campaign(db, campaign_id, pass0_search_page=page)
        camp = db_mod.ref_get_campaign(db, campaign_id)

    if need <= 0:
        summary["has_more"] = _has_more(db, camp)
        return summary

    # ---------- Tier passes: 2nd-degree PEC-then-other ----------
    # pec pass
    pec_items: list[dict] = []
    pec_exhausted = bool(camp["pec_exhausted"])
    if not pec_exhausted:
        page = int(camp["pec_search_page"] or 1)
        for _ in range(cfg.max_search_pages):
            url = pec_search_url(cfg, company, page)
            cards = [normalize_card(c) for c in (fetcher(url) or [])]
            if not cards:
                pec_exhausted = True
                break
            for card in cards:
                if not card_company_match(card, token):
                    summary["skipped_company"] += 1
                    continue
                pec_items.append(card)
            page += 1
        db_mod.ref_update_campaign(db, campaign_id, pec_search_page=page,
                                   pec_exhausted=1 if pec_exhausted else 0)
    summary["pec_candidates"] = len(pec_items)

    # other pass
    camp = db_mod.ref_get_campaign(db, campaign_id)
    other_items: list[dict] = []
    other_exhausted = bool(camp["other_exhausted"])
    if not other_exhausted:
        page = int(camp["other_search_page"] or 1)
        for _ in range(cfg.max_search_pages):
            url = other_search_url(cfg, company, page)
            cards = [normalize_card(c) for c in (fetcher(url) or [])]
            if not cards:
                other_exhausted = True
                break
            for card in cards:
                if not card_company_match(card, token):
                    summary["skipped_company"] += 1
                    continue
                other_items.append(card)
            page += 1
        db_mod.ref_update_campaign(db, campaign_id, other_search_page=page,
                                   other_exhausted=1 if other_exhausted else 0)
    summary["other_candidates"] = len(other_items)

    # merge + dedupe (pec first so a PEC hit wins over the generic pass)
    merged: dict[str, dict] = {}
    for card in pec_items + other_items:
        slug = card.get("slug") or ""
        if not slug or slug in seen:
            continue
        merged.setdefault(slug, card)

    _SCHOOLISH = re.compile(r"university|college|institute|\b(iit|nit|bits|vit|iiit|nsut|dtu)\b", re.I)

    def _school_raw(card: dict) -> str:
        head, cur = card.get("headline", ""), card.get("current_line", "")
        text = f"{head} {cur}".strip()
        if is_pec_card(card):
            return text[:200]
        m = _SCHOOLISH.search(text)
        if m:
            start = max(0, m.start() - 60)
            return text[start:m.end() + 60].strip()[:200]
        return ""

    def _as_rank_raw(card: dict) -> dict:
        head = card.get("headline", "")
        cur = card.get("current_line", "")
        return {
            "full_name": card.get("name", ""),
            "linkedin_url": card.get("url", ""),
            "headline": head,
            "current_title": cur or head,
            "school_raw": _school_raw(card),
            "degree_level": "2nd",
            "graduation_year": "",
        }

    ranked = ranking.rank_prospects([_as_rank_raw(c) for c in merged.values()], ref_cfg)
    picked = ranked[:need]
    overflow = ranked[need:]
    if not picked and not overflow:
        camp = db_mod.ref_get_campaign(db, campaign_id)
        summary["has_more"] = _has_more(db, camp)
        return summary

    if picked:
        camp = db_mod.ref_get_campaign(db, campaign_id)
        batch_number = int(camp["batch_count"] or 0) + 1
        summary["batch_number"] = batch_number
        _insert_batch(db, campaign_id, picked, batch_number, seen, profile)
        summary["queued"] += len(picked)
        db_mod.ref_update_campaign(db, campaign_id, batch_count=batch_number)
    if overflow:
        _insert_batch(db, campaign_id, overflow, 0, seen, profile, status="backlog")
        summary["backlogged"] = len(overflow)

    camp = db_mod.ref_get_campaign(db, campaign_id)
    summary["has_more"] = _has_more(db, camp)
    return summary


def _insert_batch(db, campaign_id: int, picked: list[dict], batch_number: int,
                  seen: set[str], profile: dict, *, status: str = "queued") -> None:
    for p in picked:
        prior = db_mod.ref_prior_touch(db, p["linkedin_url"])
        fields = {
            "batch_number": int(batch_number),
            "full_name": p["full_name"],
            "linkedin_url": p["linkedin_url"],
            "headline": p["headline"],
            "current_title": p["current_title"],
            "school_raw": p["school_raw"],
            "graduation_year": p["graduation_year"],
            "degree_level": p["degree_level"],
            "is_pec_alumni": 1 if p["tier"] == "1_pec" else 0,
            "is_existing_connection": 0,
            "tier": p["tier"],
            "priority_score": p["priority_score"],
            "score_reason": p["score_reason"],
            "status": status,
        }
        if prior:
            fields["prior_campaign_touch_at"] = str(prior["touched"])
        pid = db_mod.ref_insert_prospect(db, campaign_id, **fields)
        if pid is not None:
            slug = ranking.slug_of(p["linkedin_url"])
            seen.add(slug)
            db_mod.ref_log_action(db, status, prospect_id=pid, campaign_id=campaign_id)


def _has_more(db, camp) -> bool:
    campaign_id = int(camp["id"])
    if _backlog_count(db, campaign_id) > 0:
        return True
    return not (bool(camp["pec_exhausted"]) and bool(camp["other_exhausted"]))
