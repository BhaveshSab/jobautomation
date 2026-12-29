"""Shared referral actions for CLI + Telegram + dashboard.

Everything here is human-in-the-loop: nothing in this module sends a
Connect request, a message, or an email. Browser actions only OPEN and
PRE-FILL; the human clicks the final Send. Daily connect cap is enforced
at assist time (Mark Sent remains a record, never blocked retroactively).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from .. import db as db_mod
from . import dm_drafter, discovery
from .env import ReferralConfig

log = logging.getLogger("jobauto.referrals.services")

TIER_LABELS = {
    "0_connected_pec": "🟦 1st-deg PEC",
    "0_connected_other": "🟦 1st-deg",
    "1_pec": "🟧 PEC alumni",
    "2_other_college": "🟨 Other college",
    "3_peer": "⬜ Peer engineer",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def campaign_or_error(db, campaign_id: int | None):
    camp = None
    if campaign_id:
        camp = db_mod.ref_get_campaign(db, int(campaign_id))
        if camp is None:
            return None, f"campaign {campaign_id} not found"
    else:
        rows = db_mod.ref_campaigns(db, status="active", limit=1) or db_mod.ref_campaigns(db, status=None, limit=1)
        camp = rows[0] if rows else None
        if camp is None:
            return None, "no referral campaigns yet — run `jobauto refer <job_url>` first"
    return dict(camp), None


def pause_campaign(db, campaign_id: int, reason: str) -> None:
    db_mod.ref_update_campaign(db, int(campaign_id), status="paused", last_error=str(reason)[:300])
    db_mod.ref_log_action(db, "campaign_paused", campaign_id=int(campaign_id))


def resume_campaign(db, campaign_id: int) -> None:
    db_mod.ref_update_campaign(db, int(campaign_id), status="active", last_error="")
    db_mod.ref_log_action(db, "campaign_resumed", campaign_id=int(campaign_id))


def daily_cap_status(db, cfg: ReferralConfig) -> dict:
    used = db_mod.ref_daily_connect_count(db)
    return {"used": used, "cap": cfg.daily_connect_cap, "remaining": max(0, cfg.daily_connect_cap - used)}


# ---------------- campaign creation ----------------

def create_campaign_from_url(db, cfg: ReferralConfig, profile: dict, *, url: str,
                             company_override: str = "", job_id_override: str = "",
                             role_override: str = "", jd_excerpt: str = "",
                             fetcher=None) -> dict:
    from .job_extractor import extract_job_fields
    try:
        fields = extract_job_fields(url, fetch=True, timeout=8.0)
    except TypeError:
        fields = extract_job_fields(url)
    except Exception as e:  # noqa: BLE001
        fields = {"company_name": "", "role_title": "", "job_id": "", "needs": ["parse_failed"], "error": str(e)}
    company = (company_override or fields.get("company_name") or "").strip()
    role = (role_override or fields.get("role_title") or "").strip()
    job_id = (job_id_override or fields.get("job_id") or "").strip()
    needs = list(fields.get("needs") or [])
    if not company:
        needs.append("company")
    if not role:
        needs.append("role")
    if needs and not (company and role):
        return {"ok": False, "ask": {"needs": sorted(set(needs)),
                                     "parsed": {"company_name": company, "role_title": role,
                                                "job_id": job_id, "company_domain": fields.get("company_domain", "")}},
                "error": "need clarification — rerun with --company/--role/--job-id"}
    cid = db_mod.ref_create_campaign(db, company_name=company, role_title=role,
                                     job_url=url, job_id=job_id,
                                     company_domain=fields.get("company_domain", ""),
                                     linkedin_company_slug=fields.get("linkedin_company_slug", ""),
                                     jd_excerpt=jd_excerpt or fields.get("jd_excerpt", ""))
    db_mod.ref_log_action(db, "campaign_created", campaign_id=cid)
    out = {"ok": True, "campaign_id": cid,
           "campaign": dict(db_mod.ref_get_campaign(db, cid))}
    if fetcher is not None:
        try:
            out["discovery"] = discovery.run_discovery(db, cfg, cid, fetcher=fetcher, profile=profile)
        except Exception as e:  # noqa: BLE001
            from .browser import ReferralCircuitBreaker
            if isinstance(e, ReferralCircuitBreaker):
                pause_campaign(db, cid, f"{e.kind}: {e.detail}")
                out["discovery"] = {"ok": False, "blocked": "circuit_breaker", "kind": e.kind}
                out["circuit_breaker"] = {"kind": e.kind, "detail": e.detail}
            else:
                db_mod.ref_update_campaign(
                    db, cid,
                    last_error=f"discovery could not run: {type(e).__name__}: {e}"[:400])
                out["discovery"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return out


# ---------------- queue & assists ----------------

def current_batch(db, campaign_id: int, *, limit: int | None = None) -> list:
    """Latest active (non-actioned) batch: newest batch_number with status queued."""
    camp = db_mod.ref_get_campaign(db, campaign_id)
    if camp is None:
        return []
    batch = int(camp["batch_count"] or 0)
    rows = db_mod.ref_prospects(db, campaign_id, statuses=["queued"])
    latest = [r for r in rows if int(r["batch_number"] or 0) == batch]
    return (latest[:limit] if limit else latest)


def all_queued(db, campaign_id: int) -> list:
    return db_mod.ref_prospects(db, campaign_id, statuses=["queued"])


_PROFILE: dict | None = None


def _profile_cache() -> dict:
    global _PROFILE
    if _PROFILE is None:
        try:
            from ..profile import load_profile
            _PROFILE = load_profile() or {}
        except Exception:
            _PROFILE = {}
    return _PROFILE


def note_for(prospect, campaign, *, profile: dict | None = None, primary_domain: str = "backend") -> str:
    profile = profile if profile is not None else _profile_cache()
    return dm_drafter.build_note(profile, prospect, campaign, primary_domain=primary_domain)


def assist_connect(db, cfg: ReferralConfig, prospect_id: int, *,
                   profile: dict | None = None, browser=None,
                   force: bool = False, note_mode: str | None = None) -> dict:
    """Open the Connect flow for a queued prospect. Blocked by the daily cap."""
    prospect = db_mod.ref_prospect(db, int(prospect_id))
    if prospect is None:
        return {"ok": False, "error": f"prospect {prospect_id} not found"}
    campaign = db_mod.ref_get_campaign(db, prospect["campaign_id"])
    if str(campaign["status"]) == "paused":
        return {"ok": False, "error": "campaign is paused — resume it first"}
    cap = daily_cap_status(db, cfg)
    if cap["remaining"] <= 0:
        return {"ok": False, "blocked": "daily_cap",
                "error": f"daily Connect cap reached ({cap['used']}/{cap['cap']} today, IST) — try tomorrow"}
    if prospect["prior_campaign_touch_at"] and not force:
        return {"ok": False, "needs_confirm": True,
                "error": f"[PRIOR CONTACT] touched {str(prospect['prior_campaign_touch_at'])[:10]} — confirm with --force"}

    mode = (note_mode or cfg.note_mode or "blank").lower()
    note = ""
    if mode in ("draft", "ask"):
        note = note_for(prospect, campaign, profile=profile)
    if browser is None:
        return {"ok": False, "error": "no browser session supplied (assist is browser-assisted by design)"}
    try:
        browser.open_profile(prospect["linkedin_url"])
        result = browser.connect_assist(note=note, note_mode=mode)
    except Exception as e:  # noqa: BLE001
        from .browser import ReferralCircuitBreaker
        if isinstance(e, ReferralCircuitBreaker):
            pause_campaign(db, campaign["id"], f"{e.kind}: {e.detail}")
            return {"ok": False, "blocked": "circuit_breaker", "kind": e.kind, "error": str(e)}
        return {"ok": False, "error": f"browser assist failed: {e}"}
    db_mod.ref_update_prospect(db, prospect["id"], connect_note_draft=note or "")
    db_mod.ref_log_action(db, "connect_assist", prospect_id=prospect["id"], campaign_id=campaign["id"])
    return {"ok": True, **result, "note_mode": mode, "prospect_id": int(prospect["id"]),
            "cap": cap}


def mark_sent(db, prospect_id: int) -> dict:
    prospect = db_mod.ref_prospect(db, int(prospect_id))
    if prospect is None:
        return {"ok": False, "error": f"prospect {prospect_id} not found"}
    db_mod.ref_update_prospect(db, prospect["id"], status="requested", requested_at=utcnow())
    db_mod.ref_log_action(db, "mark_sent", prospect_id=prospect["id"], campaign_id=prospect["campaign_id"])
    return {"ok": True, "status": "requested", "prospect_id": int(prospect["id"]),
            "daily_sent": db_mod.ref_daily_connect_count(db)}


def mark_accepted(db, prospect_id: int) -> dict:
    prospect = db_mod.ref_prospect(db, int(prospect_id))
    if prospect is None:
        return {"ok": False, "error": f"prospect {prospect_id} not found"}
    db_mod.ref_update_prospect(db, prospect["id"], status="accepted", accepted_at=utcnow())
    db_mod.ref_log_action(db, "mark_accepted", prospect_id=prospect["id"], campaign_id=prospect["campaign_id"])
    return {"ok": True, "status": "accepted", "prospect_id": int(prospect["id"])}


def mark_dm_sent(db, prospect_id: int, *, profile: dict | None = None) -> dict:
    prospect = db_mod.ref_prospect(db, int(prospect_id))
    if prospect is None:
        return {"ok": False, "error": f"prospect {prospect_id} not found"}
    db_mod.ref_update_prospect(db, prospect["id"], status="dm_sent", dm_sent_at=utcnow())
    db_mod.ref_log_action(db, "mark_dm_sent", prospect_id=prospect["id"], campaign_id=prospect["campaign_id"])
    return {"ok": True, "status": "dm_sent", "prospect_id": int(prospect["id"])}


def mark_skipped(db, prospect_id: int, reason: str = "") -> dict:
    prospect = db_mod.ref_prospect(db, int(prospect_id))
    if prospect is None:
        return {"ok": False, "error": f"prospect {prospect_id} not found"}
    db_mod.ref_update_prospect(db, prospect["id"], status="skipped")
    db_mod.ref_log_action(db, "mark_skipped", prospect_id=prospect["id"], campaign_id=prospect["campaign_id"])
    return {"ok": True, "status": "skipped"}


def mark_referred(db, prospect_id: int) -> dict:
    prospect = db_mod.ref_prospect(db, int(prospect_id))
    if prospect is None:
        return {"ok": False, "error": f"prospect {prospect_id} not found"}
    db_mod.ref_update_prospect(db, prospect["id"], status="referred")
    db_mod.ref_log_action(db, "mark_referred", prospect_id=prospect["id"], campaign_id=prospect["campaign_id"])
    return {"ok": True, "status": "referred"}


# ---------------- email (on-demand, ONE lookup, Gmail DRAFT only) ----------------

def _one_finder_lookup(settings, db, first: str, last: str, full_name: str, domain: str,
                       company: str) -> dict | None:
    order = list(getattr(settings, "finder_order", ["hunter", "datagma", "snov", "tomba", "salesql"]) or [])
    for provider in order:
        try:
            if provider == "hunter":
                from ..enrich import HunterClient
                client = HunterClient(settings, db)
                if not client.available:
                    continue
                hit = client.find_email(first, last, domain, full_name=full_name)
                if hit and hit.get("email"):
                    return {"email": hit["email"].strip().lower(), "provider": "hunter",
                            "detail": f"score {hit.get('score', '?')}"}
                return None
            if provider == "datagma":
                from ..enrich import DatagmaClient
                client = DatagmaClient(settings, db)
                if not client.available:
                    continue
                hit = client.find_email(full_name, domain, first_name=first, last_name=last,
                                        company=company)
                email = _extract_email(hit)
                return ({"email": email, "provider": "datagma", "detail": "datagma"} if email else None)
            if provider == "snov":
                from ..enrich import SnovClient
                client = SnovClient(settings, db)
                if client.skip_reason():
                    continue
                hits = client.find_by_name(first, last, domain)
                email = _extract_email((hits or [None])[0]) if hits else ""
                return ({"email": email, "provider": "snov", "detail": "snov"} if email else None)
            if provider == "tomba":
                from ..enrich import TombaClient
                client = TombaClient(settings, db)
                if not client.available:
                    continue
                hit = client.find_email(full_name, domain, first_name=first, last_name=last,
                                        company=company)
                email = _extract_email(hit)
                return ({"email": email, "provider": "tomba", "detail": "tomba"} if email else None)
        except Exception as e:  # noqa: BLE001
            log.warning("ref-email finder %s failed (%s)", provider, type(e).__name__)
            return {"email": "", "provider": provider, "detail": f"error: {type(e).__name__}"}
        # first SUPPORTED provider gets exactly one attempt — never fail over to a second lookup
        break
    return None


def _extract_email(hit) -> str:
    if not hit:
        return ""
    if isinstance(hit, str):
        return hit.strip().lower() if "@" in hit else ""
    if isinstance(hit, dict):
        for k in ("email", "work_email", "email_address", "value"):
            v = hit.get(k)
            if isinstance(v, str) and "@" in v and "*" not in v:
                return v.strip().lower()
    return ""


def _track_for_role(role_title: str) -> str:
    """Deterministic resume-track guess from the role title (ai|backend|devops|frontend).

    Mirrors the codebase's resume_track vocabulary; falls back to "ai" (the primary CV).
    """
    t = role_title.lower()
    if any(k in t for k in ("devops", "sre", "site reliability", "platform engineer", "infrastructure", "cloud engineer")):
        return "devops"
    if any(k in t for k in ("frontend", "front-end", "react", "ui engineer", "web engineer")):
        return "frontend"
    if any(k in t for k in ("backend", "back-end", "server-side", "api engineer", "services engineer")):
        return "backend"
    return "ai"


def ref_email(db, settings, cfg: ReferralConfig, prospect_id: int, *,
              profile: dict | None = None, gmail_fn=None, finder_fn=None) -> dict:
    """On-demand /ref-email: ONE finder lookup + ONE Gmail draft. Never sends."""
    profile = profile if profile is not None else _profile_cache()
    prospect = db_mod.ref_prospect(db, int(prospect_id))
    if prospect is None:
        return {"ok": False, "error": f"prospect {prospect_id} not found"}
    campaign = db_mod.ref_get_campaign(db, prospect["campaign_id"])
    if str(campaign["status"]) == "paused":
        return {"ok": False, "error": "campaign is paused — resume it first"}
    if prospect["email"] and prospect["gmail_draft_id"]:
        return {"ok": True, "already": True, "email": prospect["email"],
                "gmail_draft_id": prospect["gmail_draft_id"],
                "detail": "email lookup already done and a Gmail draft exists"}

    name = str(prospect["full_name"] or "").strip()
    parts = name.split()
    first = parts[0] if parts else ""
    last = parts[-1] if len(parts) > 1 else ""
    domain = str(campaign["company_domain"] or "").strip()
    if not domain:
        from .job_extractor import company_domain_guess
        domain = company_domain_guess(str(campaign["company_name"] or "")) or ""
    if not domain or not first:
        return {"ok": False, "error": "missing company domain or prospect name — set company_domain on the campaign"}

    if finder_fn is not None:
        hit = finder_fn(first=first, last=last, full_name=name, domain=domain,
                        company=str(campaign["company_name"] or ""))
    else:
        hit = _one_finder_lookup(settings, db, first, last, name, domain,
                                 str(campaign["company_name"] or ""))
    email = (hit or {}).get("email") if hit else ""
    provider = (hit or {}).get("provider") if hit else ""
    if not email:
        db_mod.ref_update_prospect(db, prospect["id"], email_lookup_status="not_found" if hit is not False else "finder_unavailable")
        db_mod.ref_log_action(db, "email_not_found", prospect_id=prospect["id"], campaign_id=campaign["id"])
        return {"ok": False, "error": f"no email found for {name} ({domain}) — nothing drafted. "
                                      f"Lookup via {provider or 'finder'} attempted once.",
                "provider": provider}

    from ..review import resume_path_for_track
    track = _track_for_role(str(campaign["role_title"] or ""))
    try:
        pdf = resume_path_for_track(settings, track)
        has_pdf = bool(pdf) and Path(pdf).expanduser().exists()
    except Exception:  # noqa: BLE001
        pdf, has_pdf = "", False
    email_pkg = dm_drafter.build_email(profile, prospect, campaign, has_attachment=has_pdf)
    if email_pkg["needs_human"]:
        db_mod.ref_update_prospect(db, prospect["id"], email=email,
                                   email_lookup_status=f"found:{provider}", dm_needs_human=1)
        return {"ok": False, "error": "email draft failed the linter (needs human review) — not saved to Gmail",
                "lint_warnings": email_pkg["lint_warnings"]}
    attachment = pdf if has_pdf else None
    if gmail_fn is not None:
        result = gmail_fn(to_addr=email, subject=email_pkg["subject"], body=email_pkg["text"],
                          attachment_path=attachment)
    else:
        from ..gmail import send_or_draft
        result = send_or_draft(settings, to_addr=email, subject=email_pkg["subject"],
                               body=email_pkg["text"], attachment_path=attachment, draft_only=True)
    draft_id = str((result or {}).get("id") or (result or {}).get("draft_id") or "")
    db_mod.ref_update_prospect(db, prospect["id"], email=email,
                               email_lookup_status=f"found:{provider}",
                               gmail_draft_id=draft_id)
    db_mod.ref_log_action(db, "email_draft", prospect_id=prospect["id"], campaign_id=campaign["id"])
    return {"ok": True, "email": email, "provider": provider, "gmail_draft_id": draft_id,
            "subject": email_pkg["subject"], "attached_pdf": bool(attachment)}
