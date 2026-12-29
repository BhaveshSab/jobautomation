"""Telegram wiring for the referral finder (/refer, /ref-sync, /ref-review, /ref-status + ref:* callbacks).

All sends here are assist-only: the human clicks every Send in LinkedIn/Gmail.
Messages carry inline buttons for the next human action, never for sending.
"""
from __future__ import annotations

import logging
import threading

from .. import db as db_mod
from . import services
from .env import ReferralConfig

log = logging.getLogger("jobauto.referrals.telegram")

_dashboard_lock = threading.Lock()
_dashboard_server = None

TIER_SHORT = {"0_connected_pec": "1st·PEC", "0_connected_other": "1st",
              "1_pec": "PEC", "2_other_college": "Other", "3_peer": "Peer"}


def _send(bot, text: str) -> None:
    bot.api("sendMessage", chat_id=bot.chat_id, text=(text or "")[:4000], disable_web_page_preview=True)


def _send_inline(bot, text: str, buttons: list[list[dict]]) -> None:
    bot.send_inline((text or "")[:4000], buttons)


def _browser(cfg):
    from .browser import ReferralBrowser
    return ReferralBrowser(cfg)


def _fetcher_factory(cfg):
    state = {"rb": None}

    def fetcher(url):
        if state["rb"] is None:
            state["rb"] = _browser(cfg)
        return state["rb"].fetch_search_page(url)

    return state, fetcher


def _fmt_rows(rows, limit: int = 10) -> list[str]:
    lines = []
    for i, r in enumerate(rows[:limit], 1):
        tier = TIER_SHORT.get(r["tier"], r["tier"])
        flags = []
        if r["prior_campaign_touch_at"]:
            flags.append("PRIOR")
        if r["dm_needs_human"]:
            flags.append("HUMAN")
        lines.append(f"{i:>2}. {r['full_name'][:26]:<26} {tier:<7} {('·'.join(flags))}".rstrip())
    return lines


def _parse_refer_args(arg: str) -> tuple[str, str, str, str]:
    """/refer <url> [--company "Acme Corp"] [--role "Backend Engineer"] [--job-id 123]."""
    import shlex
    url, company, role, job_id = "", "", "", ""
    try:
        tokens = shlex.split(arg or "")
    except ValueError:
        tokens = (arg or "").split()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--"):
            key = tok[2:].lower().replace("_", "-")
            val = tokens[i + 1] if i + 1 < len(tokens) else ""
            if key == "company":
                company = val
                i += 2
                continue
            if key == "role":
                role = val
                i += 2
                continue
            if key in ("job-id", "jobid", "id"):
                job_id = val
                i += 2
                continue
            i += 1
            continue
        if not url:
            url = tok
        i += 1
    return url, company, role, job_id


def refer_from_telegram(arg: str, settings, db, bot, **deps) -> str:
    url, company, role, job_id = _parse_refer_args(arg)
    if not url.startswith(("http://", "https://")):
        _send(bot, "Usage: /refer <job-url> [--company X] [--role Y] [--job-id Z] — e.g. /refer https://boards.greenhouse.io/acme/jobs/5123456")
        return "refer_usage"
    cfg = ReferralConfig.from_env()
    _send(bot, "⏳ Opening your visible Chrome and scanning LinkedIn for the posting… this can take a few minutes.\n"
               "Nothing is ever Connect-sent or DM-sent automatically — you review every send.")
    if not cfg.enabled:
        _send(bot, "Ref feature is disabled (REFERRAL_ENABLED=false). Enable it in .env to use referrals.")
        return "refer_disabled"
    profile = deps.get("profile")
    if profile is None:
        from ..profile import load_profile
        profile = load_profile()
    state, fetcher = _fetcher_factory(cfg)
    try:
        out = services.create_campaign_from_url(db, cfg, profile, url=url, fetcher=fetcher,
                                                company_override=company, role_override=role,
                                                job_id_override=job_id)
    except Exception as e:  # noqa: BLE001
        log.warning("refer: create_campaign_from_url crashed", exc_info=True)
        _send(bot, f"❌ Could not create the campaign: {type(e).__name__}. Please try again.")
        return "refer_error"
    finally:
        if state["rb"] is not None:
            try:
                state["rb"].close()
            except Exception:  # noqa: BLE001
                pass

    if not out.get("ok"):
        ask = out.get("ask") or {}
        if ask:
            _send(bot, "🤔 I could not parse the company/role/job_id from that URL and I never guess.\n"
                       f"missing: {', '.join(ask.get('needs') or [])}\n"
                       f"parsed: {ask.get('parsed')}\n"
                       f"Re-send as:\n/refer {url} --company \"Acme Corp\" --job-id 123456")
            return "refer_ask"
        _send(bot, f"❌ Could not create the campaign: {out.get('error', 'unknown error')}")
        return "refer_error"

    cb = out.get("circuit_breaker")
    cid = int(out["campaign_id"])
    disc = out.get("discovery") or {}
    if disc and not disc.get("ok") and not disc.get("blocked"):
        reason = str(disc.get("error", "unknown error")).splitlines()[0][:300]
        _send(bot, f"✓ Campaign #{cid} created ({out['campaign']['company_name']} — {out['campaign']['role_title']}), "
                   f"but discovery did not run.\nReason: {reason}\n"
                   "Fix the browser (install Chrome or run `playwright install chromium`), sign in "
                   "manually in the visible window, then tap Get Next 25 / /ref-sync.")
        return "refer_no_browser"
    if cb:
        _send_inline(bot, f"⛔ LinkedIn circuit breaker tripped ({cb['kind']}). Campaign #{cid} paused — "
                          f"nothing further will run until you confirm you're fine.\n{cb.get('detail', '')[:200]}",
                     [[{"text": "✅ I checked — resume campaign", "callback_data": f"ref:resume:{cid}"}]])
        return "refer_circuit_breaker"

    camp = out["campaign"]
    pass0 = db_mod.ref_prospects(db, cid, statuses=["dm_drafted"])
    pass0 = [r for r in pass0 if r["is_existing_connection"]]
    # ---- Fast-Track section first ----
    if pass0:
        lines = [f"⚡ FAST-TRACK — {len(pass0)} 1st-degree connection(s) at {camp['company_name']}:",
                 "DM drafts ready for review (dashboard or `jobauto ref-review`):"]
        lines += [f"• {r['full_name']} — {TIER_SHORT.get(r['tier'], r['tier'])}" for r in pass0]
        buttons = [[{"text": f"DM → {r['full_name'].split()[0]}", "url": r["linkedin_url"]}]
                   for r in pass0[:6]]
        buttons.append([{"text": "Open dashboard", "callback_data": "ref:review:0"}])
        _send_inline(bot, "\n".join(lines), buttons)
    else:
        _send(bot, f"⚡ FAST-TRACK — no 1st-degree connections at {camp['company_name']} found (searched your network).")

    # ---- Batch section ----
    batch_rows = services.current_batch(db, cid)
    batch_no = disc.get("batch_number") or camp.get("batch_count") or 1
    head = (f"📋 BATCH {batch_no} — {camp['company_name']} · {camp['role_title']} "
            f"(job {camp.get('job_id') or '—'})\nPEC-first · {len(batch_rows)} queued · daily Cap {services.daily_cap_status(db, cfg)['used']}/{cfg.daily_connect_cap}")
    body = "\n".join(_fmt_rows(batch_rows, 12)) or "(queue empty — all leads already handled)"
    text = f"{head}\n\n{body}"
    buttons = []
    url_row = []
    for r in batch_rows[:5]:
        url_row.append({"text": f"{TIER_SHORT.get(r['tier'], '•')} {r['full_name'].split()[0]}"[:20], "url": r["linkedin_url"]})
        if len(url_row) == 2:
            buttons.append(url_row)
            url_row = []
    if url_row:
        buttons.append(url_row)
    buttons.append([{"text": "Get Next 25", "callback_data": f"ref:more:{cid}"},
                    {"text": "Open Queue", "callback_data": f"ref:queue:{cid}"}])
    buttons.append([{"text": "🔄 Ref-Sync (accepted?)", "callback_data": "ref:sync:0"},
                    {"text": "✉ Email drafts", "callback_data": f"ref:emails:{cid}"}])
    _send_inline(bot, text, buttons)
    return "refer"


def _ensure_dashboard(settings, db, cfg) -> str:
    global _dashboard_server
    with _dashboard_lock:
        if _dashboard_server is None:
            from .dashboard import DMReviewServer

            def _factory():
                from ..db import Database
                return Database(settings.db_path)

            _dashboard_server = DMReviewServer(cfg=cfg, db_factory=_factory, profile=None)
            _dashboard_server.start()
    return _dashboard_server.url


def handle_ref_callback(cq: dict, settings, db, bot, msg_id=None) -> str:
    data = str(cq.get("data") or "")
    parts = data.split(":")
    verb = parts[1] if len(parts) > 1 else ""
    ident = parts[2] if len(parts) > 2 else "0"
    try:
        pid = int(ident)
    except (TypeError, ValueError):
        pid = 0
    cfg = ReferralConfig.from_env()
    if not cfg.enabled and verb != "resume":
        bot.answer(cq.get("id", ""), "Referrals are disabled (REFERRAL_ENABLED=false)")
        return "ref_disabled"

    if verb == "more":
        bot.answer(cq.get("id", ""), "Fetching the next batch (PEC first)…")
        from . import discovery
        camp, err = services.campaign_or_error(db, pid or None)
        if camp is None:
            _send(bot, f"❌ {err}")
            return "ref_more"
        profile = None
        try:
            from ..profile import load_profile
            profile = load_profile()
        except Exception:
            profile = {}
        state, fetcher = _fetcher_factory(cfg)
        try:
            out = discovery.run_discovery(db, cfg, int(camp["id"]), fetcher=fetcher, profile=profile)
        except Exception as e:  # noqa: BLE001
            from .browser import ReferralCircuitBreaker
            if isinstance(e, ReferralCircuitBreaker):
                services.pause_campaign(db, int(camp["id"]), f"{e.kind}: {e.detail}")
                _send(bot, f"⛔ LinkedIn circuit breaker ({e.kind}) — campaign #{camp['id']} paused. Fix the situation in the browser, then tap Resume.")
                return "ref_more_breaker"
            _send(bot, f"⚠️ Could not run the search ({type(e).__name__}: {str(e)[:200]}). "
                       f"If Chrome isn't available on this machine, run `jobauto ref-more` where it is.")
            return "ref_more_error"
        finally:
            if state["rb"] is not None:
                state["rb"].close()
        n = out.get("queued", 0) + out.get("promoted", 0)
        _send(bot, f"📋 Batch {out.get('batch_number')}: {n} prospect(s) queued (PEC-first)"
                   + (f" · more available" if out.get("has_more") else " · search exhausted — has_more=false"))
        return "ref_more"

    if verb == "queue":
        bot.answer(cq.get("id", ""), "Queue below ⬇")
        camp, err = services.campaign_or_error(db, pid or None)
        if camp is None:
            _send(bot, f"❌ {err}")
            return "ref_queue"
        cid = int(camp["id"])
        rows = services.current_batch(db, cid)
        lines = [f"🗂 Current batch {camp['batch_count']} — {camp['company_name']}"]
        lines += _fmt_rows(rows, 25) or ["(empty — tap Get Next 25)"]
        cap = services.daily_cap_status(db, cfg)
        lines.append(f"\ndaily Connects today: {cap['used']}/{cap['cap']} (IST)")
        _send(bot, "\n".join(lines))
        return "ref_queue"

    if verb == "review":
        bot.answer(cq.get("id", ""), "Starting the DM review dashboard…")
        try:
            url = _ensure_dashboard(settings, db, cfg)
            _send(bot, f"🖥️ DM review dashboard: {url}\n(loopback only; editable drafts, lint badge, Mark Sent)")
        except Exception as e:  # noqa: BLE001
            _send(bot, f"⚠️ Could not start the dashboard ({type(e).__name__}). Run `jobauto ref-review` in a terminal instead.")
        return "ref_review"

    if verb == "sync":
        bot.answer(cq.get("id", ""), "Checking for new acceptances…")
        from . import sync
        rb = _browser(cfg)
        try:
            out = sync.run_sync(db, cfg, profile=_safe_profile(), browser=rb)
        except Exception as e:  # noqa: BLE001
            from .browser import ReferralCircuitBreaker
            if isinstance(e, ReferralCircuitBreaker):
                _send(bot, f"⛔ LinkedIn circuit breaker ({e.kind}) — referral campaigns paused. Check the browser, then resume with `jobauto ref-resume <id>`.")
                return "ref_sync_breaker"
            _send(bot, f"⚠️ ref-sync could not run ({type(e).__name__}: {str(e)[:200]}). Run `jobauto ref-sync` where Chrome is available.")
            return "ref_sync_error"
        finally:
            rb.close()
        n = len(out.get("accepted") or [])
        if n:
            buttons = [[{"text": f"Draft DM → {a['name'].split()[0]}", "url": a["linkedin_url"]}] for a in out["accepted"][:6]]
            buttons.append([{"text": "Open dashboard", "callback_data": "ref:review:0"}])
            _send_inline(bot, f"🤝 {n} connection(s) accepted — DM drafts are ready for review.", buttons)
        else:
            _send(bot, "🤝 No new acceptances detected (recent-connections diff).")
        return "ref_sync"

    if verb == "emails":
        bot.answer(cq.get("id", ""), "Emails are drafted per-prospect with `jobauto ref-email <id>` (one lookup each).")
        camp, err = services.campaign_or_error(db, pid or None)
        if camp is None:
            _send(bot, f"❌ {err}")
            return "ref_emails"
        rows = services.current_batch(db, int(camp["id"]))[:5]
        lines = ["✉ One lookup per prospect, one Gmail DRAFT each (never sent). In the dashboard or CLI:"]
        lines += [f"  jobauto ref-email {r['id']}   # {r['full_name']}" for r in rows]
        _send(bot, "\n".join(lines))
        return "ref_emails"

    if verb == "csent":
        out = services.mark_sent(db, pid)
        bot.answer(cq.get("id", ""), "Marked Connect Sent ✓" if out.get("ok") else (out.get("error") or "failed")[:180])
        if out.get("ok"):
            _send(bot, f"✓ #{pid} marked Connect Sent (record). Today: {out['daily_sent']}/12 (IST).")
        return "ref_csent"

    if verb == "dmsent":
        out = services.mark_dm_sent(db, pid)
        bot.answer(cq.get("id", ""), "Marked DM Sent ✓" if out.get("ok") else (out.get("error") or "failed")[:180])
        return "ref_dmsent"

    if verb == "skip":
        out = services.mark_skipped(db, pid)
        bot.answer(cq.get("id", ""), "Skipped ✓" if out.get("ok") else (out.get("error") or "failed")[:180])
        return "ref_skip"

    if verb == "resume":
        if pid:
            services.resume_campaign(db, pid)
            bot.answer(cq.get("id", ""), f"Campaign #{pid} resumed")
            _send(bot, f"▶ Campaign #{pid} resumed (status=active).")
            return "ref_resume"
        bot.answer(cq.get("id", ""), "missing campaign id")
        return "ref_resume"

    bot.answer(cq.get("id", ""), "unknown referral action")
    return "ref_unknown"


def ref_status_text(db, settings) -> str:
    cfg = ReferralConfig.from_env()
    cap = services.daily_cap_status(db, cfg)
    camp, err = services.campaign_or_error(db, None)
    lines = [f"🤝 Referrals — daily Connects {cap['used']}/{cap['cap']} (IST) · note_mode={cfg.note_mode}"]
    if camp is None:
        lines.append(err or "no campaigns yet — /refer <job-url>")
        return "\n".join(lines)
    cid = int(camp["id"])
    funnel = db_mod.ref_funnel(db, cid)
    lines.append(f"campaign #{cid}: {camp['company_name']} — {camp['role_title']} (job {camp.get('job_id') or '—'}) · status {camp['status']} · batch {camp['batch_count']}")
    for key in ("dm_drafted", "queued", "backlog", "requested", "accepted", "dm_sent", "referred", "skipped"):
        if funnel.get(key):
            lines.append(f"  {key:<12} {funnel[key]}")
    lines.append(f"  total        {funnel.get('total', 0)}")
    return "\n".join(lines)


def _safe_profile() -> dict:
    try:
        from ..profile import load_profile
        return load_profile() or {}
    except Exception:
        return {}
