"""Referral CLI command implementations (wired into cli.py).

Kept separate from cli.py so the referral command surface stays auditable
and unit-testable: every function takes argv-style args and returns an int exit code.
"""
from __future__ import annotations

import csv
import logging
from pathlib import Path

from .. import db as db_mod
from . import services
from .env import ReferralConfig

log = logging.getLogger("jobauto.referrals.cli")


def _settings():
    from ..config import load_settings
    return load_settings()


def _db(settings):
    return db_mod.Database(settings.db_path)


def _notify(settings, text: str) -> None:
    try:
        if settings.telegram_bot_token and settings.telegram_chat_id:
            from ..telegram import TelegramBot
            TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id).send_text(text)
    except Exception as e:  # noqa: BLE001
        log.info("telegram notify failed: %s", e)


def _profile():
    from ..profile import load_profile
    return load_profile() or {}



def _enabled_or_err(cfg) -> bool:
    if not getattr(cfg, "enabled", True):
        print("referral finder is disabled (REFERRAL_ENABLED=false) — enable it in .env to use ref-* commands")
        return False
    return True

def _browser(cfg):
    from .browser import ReferralBrowser
    return ReferralBrowser(cfg)


def _print_queue(rows, *, title: str) -> None:
    print(f"\n{title}")
    if not rows:
        print("  (empty)")
        return
    for r in rows:
        badges = []
        if r["prior_campaign_touch_at"]:
            badges.append(f"[PRIOR CONTACT {str(r['prior_campaign_touch_at'])[:10]}]")
        if r["dm_needs_human"]:
            badges.append("[NEEDS HUMAN]")
        if r["has_existing_thread"]:
            badges.append("[EXISTING THREAD]")
        head = (r["headline"] or "")[:72]
        print(f"  #{r['id']:>4} | {r['full_name'][:28]:<28} | {r['tier']:<17} | {head:<72} | {' '.join(badges)}")


# ---------------- refer ----------------

def cmd_refer(args) -> int:
    settings = _settings()
    db = _db(settings)
    profile = _profile()
    cfg = ReferralConfig.from_env()
    if not _enabled_or_err(cfg):
        return 2
    jd_excerpt = ""
    if getattr(args, "jd_file", ""):
        jd_excerpt = Path(args.jd_file).read_text(encoding="utf-8")
    elif getattr(args, "jd", ""):
        jd_excerpt = args.jd

    rb = None

    def fetcher(url):
        nonlocal rb
        if rb is None:
            rb = _browser(cfg)
        return rb.fetch_search_page(url)

    try:
        out = services.create_campaign_from_url(
            db, cfg, profile, url=args.url,
            company_override=getattr(args, "company", "") or "",
            job_id_override=getattr(args, "job_id", "") or "",
            role_override=getattr(args, "role", "") or "",
            jd_excerpt=jd_excerpt, fetcher=fetcher)
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}")
        return 2
    finally:
        if rb is not None:
            rb.close()
    cb = out.get("circuit_breaker")
    if cb:
        _notify(settings, f"⛔ Referral circuit breaker ({cb['kind']}) during discovery — campaign #{out.get('campaign_id')} paused. "
                          f"Open the browser, confirm you're fine, then `jobauto ref-resume <id>`.")
        print(f"⛔ LinkedIn circuit breaker tripped ({cb['kind']}): {cb.get('detail', '')}\n"
              f"   Campaign #{out.get('campaign_id')} paused — no further automation until you resume it.")
        return 3

    if not out.get("ok"):
        ask = out.get("ask") or {}
        print("Need a bit more info — I never guess company/role/job_id:")
        print(f"  missing: {', '.join(ask.get('needs') or [])}")
        parsed = ask.get("parsed") or {}
        print(f"  parsed: company={parsed.get('company_name')!r} role={parsed.get('role_title')!r} job_id={parsed.get('job_id')!r}")
        print("  rerun with: --company X --role Y --job-id Z")
        return 2

    camp = out["campaign"]
    print(f"✓ Campaign #{out['campaign_id']} created: {camp['company_name']} — {camp['role_title']} (job {camp.get('job_id') or '—'})")
    disc = out.get("discovery") or {}
    if out.get("discovery") is not None and not disc.get("ok") and not disc.get("blocked"):
        reason = str(disc.get("error", "unknown error")).splitlines()[0]
        print(f"  ⚠ Discovery did not run: {reason}")
        print("    The campaign is saved (nothing was queued). Fix the browser — install Google Chrome")
        print("    or set AUTOFILL_CHROME_CHANNEL='' and run `playwright install chromium` — then rerun")
        print(f"    `jobauto ref-more --campaign {out['campaign_id']}` after signing into LinkedIn (visible window).")
        return 4
    print(f"  pass 0 (1st-degree): {disc.get('pass0', 0)} DM draft(s) ready — fast-tracked")
    print(f"  queued for batch {disc.get('batch_number')}: {disc.get('queued', 0)} prospect(s) (PEC-first), backlog +{disc.get('backlogged', 0)}")
    _print_queue(services.current_batch(db, out['campaign_id'], limit=25), title="Batch (current)")
    print(f"\nNext: `jobauto ref-queue` · `jobauto ref-review` (dashboard) · `jobauto ref-mark <id> sent` after you Connect")
    return 0


# ---------------- ref-more ----------------

def cmd_ref_more(args) -> int:
    settings = _settings()
    db = _db(settings)
    profile = _profile()
    cfg = ReferralConfig.from_env()
    if not _enabled_or_err(cfg):
        return 2
    camp, err = services.campaign_or_error(db, getattr(args, "campaign", None))
    if camp is None:
        print(err)
        return 2
    try:
        rb = _browser(cfg)
    except Exception as e:  # noqa: BLE001
        reason = str(e).splitlines()[0] if str(e) else type(e).__name__
        print(f"error: could not launch the referral browser: {reason}")
        print("  Install Google Chrome (default channel), or set AUTOFILL_CHROME_CHANNEL=''")
        print("  and run `playwright install chromium`. Nothing was changed.")
        return 2

    def fetcher(url):
        return rb.fetch_search_page(url)

    from . import discovery
    try:
        out = discovery.run_discovery(db, cfg, int(camp["id"]), fetcher=fetcher, profile=profile)
    except Exception as e:  # noqa: BLE001
        from .browser import ReferralCircuitBreaker
        if isinstance(e, ReferralCircuitBreaker):
            services.pause_campaign(db, int(camp["id"]), f"{e.kind}: {e.detail}")
            _notify(settings, f"⛔ Referral circuit breaker ({e.kind}) during Get Next 25 — campaign paused.")
            print(f"⛔ circuit breaker ({e.kind}) — campaign paused; resume with `jobauto ref-resume {camp['id']}` after you confirm.")
            return 3
        msg = str(e)
        low = msg.lower()
        if "could not launch" in low or "executable doesn't exist" in low or "playwright" in low:
            print("error: could not launch the referral browser — install Google Chrome or run")
            print("  `playwright install chromium` (or set AUTOFILL_CHROME_CHANNEL=''). Nothing was changed.")
            return 2
        print(f"error: {e}")
        return 2
    finally:
        try:
            rb.close()
        except Exception:  # noqa: BLE001
            pass
    n = out.get("queued", 0) + out.get("promoted", 0)
    print(f"Batch {out.get('batch_number')}: {n} prospect(s) active"
          + (f" ({out.get('promoted')} from backlog)" if out.get('promoted') else "")
          + f" | pass 0 new DMs: {out.get('pass0', 0)} | more available: {'yes' if out.get('has_more') else 'no — search exhausted'}")
    _print_queue(services.current_batch(db, int(camp["id"])), title="Current batch")
    return 0


# ---------------- ref-queue ----------------

def cmd_ref_queue(args) -> int:
    settings = _settings()
    db = _db(settings)
    camp, err = services.campaign_or_error(db, getattr(args, "campaign", None))
    if camp is None:
        print(err)
        return 2
    cid = int(camp["id"])
    batch_rows = services.current_batch(db, cid)
    if getattr(args, "all", False):
        batch_rows = services.all_queued(db, cid)
    pass0 = db_mod.ref_prospects(db, cid, statuses=["dm_drafted", "dm_sent"])
    pass0 = [r for r in pass0 if r["is_existing_connection"]]
    _print_queue(pass0, title=f"Fast-Track — 1st-degree connections with DM drafts (campaign #{cid})")
    _print_queue(batch_rows, title=f"Queue — batch {camp['batch_count']} (campaign #{cid})")
    backlog = db_mod.ref_prospects(db, cid, statuses=["backlog"])
    if backlog:
        print(f"\n  backlog (auto-promoted by `ref-more`): {len(backlog)} prospect(s)")
    cap = services.daily_cap_status(db, ReferralConfig.from_env())
    print(f"\n  daily Connects today: {cap['used']}/{cap['cap']} (IST) | portfolio: https://bhaveshsabnani.tech")
    return 0


# ---------------- ref-email ----------------

def cmd_ref_email(args) -> int:
    settings = _settings()
    db = _db(settings)
    profile = _profile()
    cfg = ReferralConfig.from_env()
    if not _enabled_or_err(cfg):
        return 2
    out = services.ref_email(db, settings, cfg, int(args.prospect_id), profile=profile)
    if not out.get("ok"):
        print(f"✗ {out.get('error')}")
        if out.get("lint_warnings"):
            for w in out["lint_warnings"]:
                print(f"   - {w}")
        return 1
    if out.get("already"):
        print(f"Already done: {out['email']} — Gmail draft {out['gmail_draft_id']}")
        return 0
    print(f"✓ Email found via {out['provider']}: {out['email']}")
    print(f"✓ Gmail DRAFT created (id={out.get('gmail_draft_id') or '—'}, PDF attached: {out.get('attached_pdf')}) — NEVER sent")
    print("  Open Gmail → Drafts, review, attach/adjust if needed, send when happy.")
    return 0


# ---------------- ref-sync ----------------

def cmd_ref_sync(args) -> int:
    settings = _settings()
    db = _db(settings)
    profile = _profile()
    cfg = ReferralConfig.from_env()
    if not _enabled_or_err(cfg):
        return 2
    from . import sync
    rb = _browser(cfg)
    try:
        out = sync.run_sync(db, cfg, profile=profile, deep=getattr(args, "deep", False), browser=rb)
    finally:
        rb.close()
    if not out.get("ok"):
        print(f"✗ {out.get('error')}")
        return 3 if out.get("blocked") == "circuit_breaker" else 1
    n = len(out.get("accepted") or [])
    print(f"ref-sync{' --deep' if out.get('deep') else ''}: checked ~{out.get('checked', 0)} requested row(s); {n} newly accepted; {out.get('drafts', 0)} DM draft(s) written")
    for row in out.get("accepted") or []:
        flag = " [NEEDS HUMAN]" if row.get("needs_human") else ""
        print(f"  ✓ #{row['prospect_id']} {row['name']:<28} dm_words={row['dm_words']}{flag}")
    if n:
        _notify(settings, f"🤝 {n} referral connection(s) accepted — DM drafts ready (jobauto ref-review)")
    return 0


# ---------------- ref-review ----------------

def _review_actions(settings, db, cfg):
    profile = _profile()

    def open_chat(pid: int) -> dict:
        cfg2 = ReferralConfig.from_env()
        rb = _browser(cfg2)
        try:
            row = db_mod.ref_prospect(db, int(pid))
            if row is None:
                return {"ok": False, "error": f"prospect {pid} not found"}
            rb.open_profile(row["linkedin_url"])
            text = row["dm_draft"] or ""
            result = rb.message_assist(dm_text=text)
            if result.get("status") == "existing_thread":
                db_mod.ref_update_prospect(db, int(pid), has_existing_thread=1)
                return {"ok": False, "status": "existing_thread",
                        "message": "Existing thread detected — pre-fill paused; thread opened for you"}
            db_mod.ref_log_action(db, "dm_open_prefill", prospect_id=int(pid), campaign_id=row["campaign_id"])
            return {"ok": True, "status": result.get("status"),
                    "message": result.get("detail") or "composer open, draft pre-filled — review and Send yourself"}
        except Exception as e:  # noqa: BLE001
            from .browser import ReferralCircuitBreaker
            if isinstance(e, ReferralCircuitBreaker):
                camp = db_mod.ref_prospect(db, int(pid))
                if camp is not None:
                    services.pause_campaign(db, int(camp["campaign_id"]), f"{e.kind}: {e.detail}")
                return {"ok": False, "error": f"circuit breaker ({e.kind}) — campaign paused"}
            return {"ok": False, "error": str(e)}
        finally:
            rb.close()

    def open_tabs(max_tabs: int) -> dict:
        cfg2 = ReferralConfig.from_env()
        rb = _browser(cfg2)
        try:
            camp, err = services.campaign_or_error(db, None)
            if camp is None:
                return {"ok": False, "error": err}
            rows = services.current_batch(db, int(camp["id"]))
            drafts = [r for r in rows][:max_tabs]
            if not drafts:
                return {"ok": False, "error": "current batch is empty — run `jobauto ref-more`"}
            opened = 0
            for r in drafts:
                try:
                    rb.open_profile(r["linkedin_url"])
                    rb.message_assist(dm_text=r["dm_draft"] or "")
                    opened += 1
                except Exception as e:  # noqa: BLE001
                    log.info("open tab for %s failed: %s", r["id"], e)
                    from .browser import ReferralCircuitBreaker
                    if isinstance(e, ReferralCircuitBreaker):
                        services.pause_campaign(db, int(camp["id"]), f"{e.kind}: {e.detail}")
                        return {"ok": False, "opened": opened,
                                "error": f"circuit breaker after {opened} tab(s) — campaign paused"}
            return {"ok": True, "opened": opened,
                    "message": f"Opened {opened} tab(s) — review and Send each yourself (never automated)"}
        finally:
            rb.close()

    def ref_more() -> dict:
        from . import discovery
        profile2 = _profile()
        camp, err = services.campaign_or_error(db, None)
        if camp is None:
            return {"ok": False, "error": err}
        rb = _browser(cfg)

        def fetcher(url):
            return rb.fetch_search_page(url)
        try:
            out = discovery.run_discovery(db, cfg, int(camp["id"]), fetcher=fetcher, profile=profile2)
            return out
        finally:
            rb.close()

    return {"open_chat": open_chat, "open_tabs": open_tabs, "ref_more": ref_more}


def cmd_ref_review(args) -> int:
    settings = _settings()
    db = _db(settings)
    cfg = ReferralConfig.from_env()
    if not _enabled_or_err(cfg):
        return 2
    if getattr(args, "port", None):
        cfg.review_port = int(args.port)
    profile = _profile()
    from .dashboard import DMReviewServer
    if getattr(args, "demo", False):
        srv = DMReviewServer(cfg=cfg, db_factory=None, profile=profile, demo=True)
        srv.start()
        print(f"DEMO dashboard (no DB writes): {srv.url}")
        print("Ctrl+C to stop")
        try:
            import threading
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            srv.stop()
        return 0
    actions = _review_actions(settings, db, cfg)

    def factory():
        return db_mod.Database(settings.db_path)

    srv = DMReviewServer(cfg=cfg, db_factory=factory, profile=profile,
                         campaign_id=getattr(args, "campaign", None), actions=actions)
    srv.start()
    print(f"Referral DM review dashboard: {srv.url}")
    print("Loopback only (127.0.0.1). Ctrl+C to stop.")
    try:
        import threading
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0


# ---------------- ref-mark / ref-status / ref-resume ----------------

def cmd_ref_mark(args) -> int:
    settings = _settings()
    db = _db(settings)
    action = args.action
    pid = int(args.prospect_id)
    if action == "sent":
        out = services.mark_sent(db, pid)
        if out.get("ok"):
            print(f"✓ #{pid} marked CONNECT SENT (record only). Today: {out['daily_sent']} Connect(s) sent (IST cap 12).")
    elif action == "accepted":
        out = services.mark_accepted(db, pid)
        if out.get("ok"):
            print(f"✓ #{pid} marked ACCEPTED — run `jobauto ref-sync` to draft their DM")
    elif action == "dm-sent":
        out = services.mark_dm_sent(db, pid)
        if out.get("ok"):
            print(f"✓ #{pid} marked DM SENT (record only — actual Send happened in LinkedIn)")
    elif action == "skip":
        out = services.mark_skipped(db, pid)
        if out.get("ok"):
            print(f"✓ #{pid} skipped")
    elif action == "referred":
        out = services.mark_referred(db, pid)
        if out.get("ok"):
            print(f"✓ #{pid} referred 🎉 (referral logged)")
    else:
        print(f"unknown action {action!r}")
        return 2
    if not out.get("ok"):
        print(f"✗ {out.get('error')}")
        return 1
    return 0


def cmd_ref_status(args) -> int:
    settings = _settings()
    db = _db(settings)
    cfg = ReferralConfig.from_env()
    camp, err = services.campaign_or_error(db, getattr(args, "campaign", None))
    cap = services.daily_cap_status(db, cfg)
    print(f"daily Connects: {cap['used']}/{cap['cap']} (IST) | note_mode={cfg.note_mode} | queue_size={cfg.queue_size} | max_search_pages={cfg.max_search_pages}")
    if camp is None:
        print(err)
        return 2
    cid = int(camp["id"])
    funnel = db_mod.ref_funnel(db, cid)
    print(f"\ncampaign #{cid}: {camp['company_name']} — {camp['role_title']} (job {camp.get('job_id') or '—'})")
    print(f"  status: {camp['status']} | batch_count: {camp['batch_count']} | pec_search_page: {camp['pec_search_page']} | other_search_page: {camp['other_search_page']}")
    for key in ("dm_drafted", "queued", "backlog", "requested", "accepted", "dm_sent", "referred", "skipped"):
        if funnel.get(key):
            print(f"  {key:<12} {funnel[key]}")
    print(f"  total        {funnel.get('total', 0)}")
    return 0


def cmd_ref_resume(args) -> int:
    settings = _settings()
    db = _db(settings)
    camp = db_mod.ref_get_campaign(db, int(args.campaign_id))
    if camp is None:
        print(f"campaign {args.campaign_id} not found")
        return 2
    services.resume_campaign(db, int(args.campaign_id))
    print(f"✓ campaign #{args.campaign_id} resumed (status=active). Be careful — the circuit breaker exists for a reason.")
    return 0


# ---------------- ref-import (manual fallback) ----------------

def cmd_ref_import(args) -> int:
    """Manual import (CSV or single LinkedIn URL) — bypasses scraping, straight into ranking."""
    settings = _settings()
    db = _db(settings)
    profile = _profile()
    cfg = ReferralConfig.from_env()
    camp, err = services.campaign_or_error(db, getattr(args, "campaign", None))
    if camp is None:
        print(err)
        return 2
    cid = int(camp["id"])
    source = args.source
    raw_rows: list[dict] = []
    path = Path(source)
    if path.exists() and path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8") as fh:
            for rec in csv.DictReader(fh):
                raw_rows.append({
                    "full_name": (rec.get("name") or rec.get("full_name") or "").strip(),
                    "linkedin_url": (rec.get("linkedin_url") or rec.get("url") or rec.get("linkedin") or "").strip(),
                    "headline": (rec.get("headline") or rec.get("title") or "").strip(),
                    "school_raw": (rec.get("school") or rec.get("school_raw") or "").strip(),
                    "graduation_year": (rec.get("graduation_year") or rec.get("grad_year") or "").strip(),
                    "current_title": (rec.get("current_title") or rec.get("headline") or "").strip(),
                })
    elif "linkedin.com/in/" in source:
        raw_rows.append({"full_name": getattr(args, "name", "") or source.rstrip("/").rsplit("/in/", 1)[-1],
                         "linkedin_url": source, "headline": getattr(args, "headline", "") or "",
                         "school_raw": getattr(args, "school", "") or "", "graduation_year": "",
                         "current_title": getattr(args, "headline", "") or ""})
    else:
        print("source must be a .csv file (columns: name, linkedin_url, headline?, school?, graduation_year?) or a linkedin.com/in/ URL")
        return 2

    from . import ranking
    ranked = ranking.rank_prospects(raw_rows, profile.get("referrals") or {})
    camp_row = db_mod.ref_get_campaign(db, cid)
    batch = int(camp_row["batch_count"] or 0) + 1
    seen = db_mod.ref_seen_slugs(db, cid)
    added = 0
    for p in ranked:
        fields = {
            "batch_number": batch, "full_name": p["full_name"], "linkedin_url": p["linkedin_url"],
            "headline": p["headline"], "current_title": p["current_title"], "school_raw": p["school_raw"],
            "graduation_year": p["graduation_year"], "degree_level": p["degree_level"],
            "is_pec_alumni": 1 if p["tier"] == "1_pec" else 0, "is_existing_connection": 0,
            "tier": p["tier"], "priority_score": p["priority_score"], "score_reason": p["score_reason"],
            "status": "queued",
        }
        pid = db_mod.ref_insert_prospect(db, cid, **fields)
        if pid:
            added += 1
            db_mod.ref_log_action(db, "imported", prospect_id=pid, campaign_id=cid)
    if added:
        db_mod.ref_update_campaign(db, cid, batch_count=batch)
    print(f"✓ imported {added}/{len(raw_rows)} prospect(s) into campaign #{cid} (batch {batch}) — ranked, deduped")
    return 0
