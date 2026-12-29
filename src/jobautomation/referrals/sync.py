"""ref-sync — detect newly accepted Connect requests and draft their DMs.

Normal mode: recent-connections diff (scrape /mynetwork/connections, order by
recently added) against prospects still in status='requested'.
Deep mode (--deep): re-checks requested rows older than 7 days by visiting each
profile and looking for a Message button (implies 1st-degree = accepted).

Pure diffing is separated from browser access so it is unit-testable offline.
NEVER sends anything — accepted prospects get a DM DRAFT for human review.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone, timedelta

from .. import db as db_mod
from . import dm_drafter
from .env import ReferralConfig

log = logging.getLogger("jobauto.referrals.sync")

_STALE_DAYS = 7
_DEEP_BUDGET = 10

_CONNECTIONS_JS = r"""
(() => {
  const out = new Set();
  const sels = ['mn-connection-card a[href*="/in/"]',
                'li.mn-connection-card a[href*="/in/"]',
                'a[href*="/in/"]'];
  for (const s of sels) {
    document.querySelectorAll(s).forEach(a => {
      const href = (a.getAttribute('href') || '').split('?')[0];
      const m = href.match(/\/in\/([A-Za-z0-9\-_%]+)/);
      if (m) out.add('/in/' + m[1].toLowerCase());
    });
    if (out.size >= 5) break;
  }
  return Array.from(out);
})()
"""


def requested_prospects(db, *, stale_only: bool = False) -> list:
    sql = """SELECT p.*, c.company_name, c.role_title, c.job_id, c.job_url, c.jd_excerpt
             FROM referral_prospects p JOIN referral_campaigns c ON c.id = p.campaign_id
             WHERE p.status = 'requested'"""
    args: tuple = ()
    if stale_only:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=_STALE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        sql += " AND p.requested_at IS NOT NULL AND p.requested_at < ?"
        args = (cutoff,)
    sql += " ORDER BY p.requested_at ASC"
    return db.conn.execute(sql, args).fetchall()


def diff_accepted(requested: list, recent_slugs: set[str]) -> list:
    """Rows whose slug appears in the recent-connections set. Pure."""
    recent = {s.lower().rstrip("/") for s in (recent_slugs or set())}
    accepted = []
    for row in requested:
        slug = db_mod.ref_normalize_slug(row["linkedin_url"])
        if slug and slug in recent:
            accepted.append(row)
    return accepted


def fetch_recent_connection_slugs(browser, *, scrolls: int = 6) -> set[str]:
    """Scrape /mynetwork/connections (recently added first). Best effort."""
    url = f"{browser.cfg.linkedin_base_url}/mynetwork/connections/"
    browser.goto(url)
    slugs: set[str] = set()
    try:
        browser._settle(1500)
        for _ in range(max(1, scrolls)):
            got = browser.page.evaluate(_CONNECTIONS_JS) or []
            slugs.update(got)
            try:
                browser.page.mouse.wheel(0, 1800)
            except Exception:
                pass
            browser._settle(900)
    except Exception as e:  # noqa: BLE001
        log.info("recent-connections scrape partial: %s", e)
    return slugs


def _accept_row(db, cfg, row, profile, dm_client=None):
    camp = db_mod.ref_get_campaign(db, row["campaign_id"])
    db_mod.ref_update_prospect(db, row["id"], status="accepted",
                               accepted_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    db_mod.ref_log_action(db, "sync_accepted", prospect_id=row["id"], campaign_id=row["campaign_id"])
    fresh = db_mod.ref_prospect(db, row["id"])
    try:
        dm = dm_drafter.build_dm(profile, fresh, camp, client=dm_client,
                                 jd_excerpt=str(row["jd_excerpt"] or ""))
        db_mod.ref_update_prospect(db, row["id"], status="dm_drafted",
                                   dm_draft=dm["text"], dm_template_variant=dm["template_variant"],
                                   dm_needs_human=1 if dm["needs_human"] else 0)
        db_mod.ref_log_action(db, "dm_drafted", prospect_id=row["id"], campaign_id=row["campaign_id"])
    except Exception as e:  # noqa: BLE001
        log.warning("dm draft on accept failed (%s) for prospect %s", e, row["id"])
        db_mod.ref_update_prospect(db, row["id"], dm_needs_human=1)
    return db_mod.ref_prospect(db, row["id"])


def deep_check_profile(browser, row) -> bool:
    """True when the profile shows a Message button (1st-degree ⇒ accepted)."""
    try:
        browser.open_profile(row["linkedin_url"])
        browser._settle(800)
        btn = browser._message_button()
        return btn is not None
    except Exception as e:  # noqa: BLE001
        log.info("deep check failed for %s: %s", row["id"], e)
        return False


def run_sync(db, cfg: ReferralConfig, *, profile: dict | None = None, deep: bool = False,
             browser=None, dm_client=None, notify_fn=None) -> dict:
    profile = profile or {}
    result = {"ok": True, "accepted": [], "checked": 0, "drafts": 0, "deep": bool(deep)}
    candidates = requested_prospects(db, stale_only=False)
    if browser is not None:
        try:
            recent = fetch_recent_connection_slugs(browser)
        except Exception as e:  # noqa: BLE001
            from .browser import ReferralCircuitBreaker
            if isinstance(e, ReferralCircuitBreaker):
                for camp_id in {int(r["campaign_id"]) for r in candidates}:
                    from .services import pause_campaign
                    pause_campaign(db, camp_id, f"{e.kind}: {e.detail}")
                return {"ok": False, "blocked": "circuit_breaker", "kind": e.kind,
                        "error": str(e), "accepted": [], "checked": 0, "drafts": 0}
            log.warning("recent-connections fetch failed: %s", e)
            recent = set()
        result["checked"] = len(recent)
        accepted_rows = diff_accepted(candidates, recent)
    else:
        accepted_rows = []

    if deep and browser is not None:
        stale = requested_prospects(db, stale_only=True)
        remaining = _DEEP_BUDGET - 0
        already = {int(r["id"]) for r in accepted_rows}
        for row in stale:
            if remaining <= 0:
                break
            if int(row["id"]) in already:
                continue
            remaining -= 1
            if deep_check_profile(browser, row):
                accepted_rows.append(row)
                already.add(int(row["id"]))

    if browser is None:
        result["ok"] = False
        result["error"] = "no browser session — run ref-sync in an environment where Chrome can open (visible window)"
        return result

    drafted = 0
    for row in accepted_rows:
        updated = _accept_row(db, cfg, row, profile, dm_client=dm_client)
        drafted += 1
        result["accepted"].append({
            "prospect_id": int(updated["id"]),
            "name": updated["full_name"],
            "linkedin_url": updated["linkedin_url"],
            "campaign_id": int(updated["campaign_id"]),
            "dm_words": len((updated["dm_draft"] or "").split()),
            "needs_human": bool(updated["dm_needs_human"]),
        })
    result["drafts"] = drafted
    result["checked"] = len(candidates)
    if notify_fn and drafted:
        try:
            names = ", ".join(r["name"] for r in result["accepted"][:5])
            notify_fn(f"🤝 {drafted} new referral connection(s) accepted: {names} — "
                      f"DM drafts ready for review in the dashboard (jobauto ref-review)")
        except Exception:  # noqa: BLE001
            pass
    return result
