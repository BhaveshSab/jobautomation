"""End-to-end pipeline: discover -> policy filter -> dedupe -> enrich -> verify -> score -> draft -> queue for approval."""
from __future__ import annotations

import logging
import random
from dataclasses import asdict
from collections import Counter

from . import __version__
from .db import Database
from .enrich import Enricher
from .gemini import GeminiClient, contains_banned_phrase, has_placeholder
from .models import Lead
from .prompts import build_draft_prompt
from .profile import load_profile
from .score import score_lead
from .sources import collect_all
from .textutil import is_unpaid, looks_paid, looks_remote, extract_emails, STACK_KEYWORDS
import re

log = logging.getLogger("jobauto.pipeline")

JOB_LIKE = {"remotive", "jobicy", "remoteok", "arbeitnow", "himalayas", "hn-whohiring"}
PASTE_LIKE = {"linkedin", "wellfound", "paste"}


def is_job_like(source: str) -> bool:
    return source in JOB_LIKE or source.startswith("ats:") or source in PASTE_LIKE


def is_paste_like(source: str) -> bool:
    return source in PASTE_LIKE


# ----------------------- hard policy filters -----------------------
def policy_violations(lead: Lead, settings) -> list[str]:
    reasons = []
    blob = f"{lead.raw_text} {lead.funding_summary}"
    if settings.reject_unpaid and (lead.unpaid_signal or is_unpaid(blob)):
        reasons.append("explicitly unpaid / volunteer / no-stipend")
    if is_paste_like(lead.source):
        if settings.paste_require_stipend and not (lead.stipend_signal or looks_paid(blob)):
            reasons.append("post mentions no pay/stipend (PASTE_REQUIRE_STIPEND=1)")
        if settings.paste_require_email and not extract_emails(blob):
            reasons.append("post contains no email address (PASTE_REQUIRE_EMAIL=1)")
        if settings.require_remote and not lead.remote and not looks_remote(blob):
            reasons.append("post does not say remote")
    elif settings.require_remote and is_job_like(lead.source):
        if not lead.remote and not looks_remote(blob):
            reasons.append("not marked remote")
    return reasons


def genuineness_check(lead: Lead, gemini, settings) -> tuple[bool, str]:
    """Paste lane only. Returns (ok, reason). Heuristic fallback when Gemini unavailable/fails."""
    text = lead.raw_text or ""
    if gemini and gemini.available:
        out = gemini.classify_post(text)
        if isinstance(out, dict):
            if not out.get("is_genuine_job_post", False):
                return False, f"not genuine ({out.get('confidence', '?')}/100): {out.get('reason', '')[:120]}"
            if out.get("unpaid_or_volunteer", False):
                return False, "classifier: unpaid/volunteer"
            if settings.paste_require_stipend and not out.get("mentions_paid_or_stipend", False):
                return False, "classifier: no pay/stipend mentioned"
            if settings.require_remote and not out.get("remote", False):
                return False, "classifier: not remote"
            return True, f"genuine ({out.get('confidence', '?')}/100)"
        log.info("classifier failed — falling back to heuristics")
    # heuristic fallback
    if len(text) < 150:
        return False, "post too short to be genuine"
    if len(re.findall(r"https?://", text)) > 8:
        return False, "too many links — looks like spam"
    if is_unpaid(text):
        return False, "unpaid/volunteer wording"
    if settings.paste_require_stipend and not looks_paid(text):
        return False, "no pay/stipend keywords"
    if settings.require_remote and not looks_remote(text):
        return False, "not stated remote"
    hiring_words = re.compile(r"\b(hir(e|ing)|intern|apply|join|opening|position|referral|recruit)\b", re.I)
    if not hiring_words.search(text):
        return False, "no hiring/internship language found"
    return True, "heuristic pass"


# ----------------------- draft validation -----------------------
class DraftValidationError(Exception):
    pass


def validate_draft(parsed: dict) -> dict:
    fit = str(parsed.get("fit", "skip")).lower()
    if fit not in ("ai", "backend", "hw_ai"):
        raise DraftValidationError(f"fit={fit} — model chose to skip")
    subject = parsed.get("subject", "").strip()
    if not (8 <= len(subject) <= 60):
        raise DraftValidationError(f"subject length {len(subject)} outside 8–60")
    if re.match(r"(?i)^(re|fwd)\s*:", subject) or "!" in subject:
        raise DraftValidationError("subject has Re:/Fwd:/!")
    body = parsed.get("body", "").strip()
    words = len(body.split())
    if words < 40:
        raise DraftValidationError(f"body only {words} words")
    if words > 220:
        raise DraftValidationError(f"body {words} words — too long for cold mail")
    banned = contains_banned_phrase(body)
    if banned:
        raise DraftValidationError(f"banned filler phrase: {banned!r}")
    if has_placeholder(body):
        raise DraftValidationError("unfilled placeholder in body")
    if "Bhavesh" not in body:
        raise DraftValidationError("body must sign off as Bhavesh")
    parsed["resume_track"] = "backend" if parsed.get("resume_track", "").lower() == "backend" else "ai"
    return parsed


def _priority_key(lead: Lead):
    return (
        1 if lead.stipend_signal else 0,
        1 if lead.remote else 0,
        1 if lead.intern else 0,
        len(lead.stack_hits),
        1 if lead.funded else 0,
    )


def _draft_for_lead(lead: Lead, settings, db: Database, gemini: GeminiClient, profile: dict, note: str = "") -> Lead:
    prompt = build_draft_prompt(lead, profile)
    if note:
        prompt += f"\nEXTRA INSTRUCTION FROM BHAVESH: {note}\n"
    parsed = gemini.draft_email(prompt)
    if parsed is None:
        raise DraftValidationError("gemini returned unparseable JSON")
    parsed = validate_draft(parsed)
    lead.fit = parsed["fit"]
    lead.subject = parsed["subject"]
    lead.body = parsed["body"]
    lead.matched_project = parsed.get("matched_project", "")[:200]
    lead.one_line_hook = parsed.get("one_line_hook", "")[:300]
    lead.resume_track = parsed.get("resume_track", "ai")
    lead.status = "pending_approval"
    return lead


def process_lead(lead: Lead, settings, db: Database, gemini: GeminiClient, enricher: Enricher,
                 profile: dict, *, skip_cap: bool = False, force: bool = False,
                 notify_fn=None) -> str:
    """Full single-lead pipeline. Returns final status."""
    # dedupe (manual paste with force=True bypasses)
    domain = (lead.domain or "").strip().lower()
    if not force:
        if domain and db.domain_seen(domain):
            return "duplicate"
        if lead.contact_email and db.lead_exists(domain, lead.contact_email):
            return "duplicate"

    reasons = policy_violations(lead, settings)
    if reasons and not force:
        lead.status = "rejected"
        lead.last_error = "; ".join(reasons)
        db.insert_lead(lead)
        return lead.status

    if is_paste_like(lead.source) and not force:
        ok, reason = genuineness_check(lead, gemini, settings)
        if not ok:
            lead.status = "rejected"
            lead.last_error = f"genuineness: {reason}"
            db.insert_lead(lead)
            return lead.status

    # Pre-score gate: skip enrichment (page fetches + Hunter credits) for hopeless leads.
    # Contact-role bonus (+20) and personal-mailbox bonus (+10) are added after enrichment,
    # so we only bail when even WITH a bonus the lead can't reach the threshold.
    pre_score = score_lead(lead, settings)
    if pre_score < settings.score_threshold - 20 and not force:
        lead.score = pre_score
        lead.status = "low_score"
        lead.last_error = f"pre-score {pre_score} < {settings.score_threshold - 20}"
        db.insert_lead(lead)
        return lead.status

    # enrich (site -> patterns -> hunter), verify happens inside
    enricher.enrich(lead)
    if not lead.contact_email:
        lead.status = "failed"
        db.insert_lead(lead)
        return lead.status
    if lead.verify_status == "invalid":
        # Don't spend a draft slot on an undeliverable address.
        lead.status = "failed"
        lead.last_error = f"email failed verification ({lead.verify_detail})"
        db.insert_lead(lead)
        return lead.status

    lead.score = score_lead(lead, settings)
    if lead.score < settings.score_threshold and not force:
        lead.status = "low_score"
        db.insert_lead(lead)
        return lead.status

    drafted_today = db.drafts_made_today()
    if not skip_cap and drafted_today >= settings.daily_draft_cap:
        # do NOT insert — leave undiscovered so tomorrow's run can pick it up
        return "daily_cap"

    if gemini.available:
        try:
            lead = _draft_for_lead(lead, settings, db, gemini, profile)
        except DraftValidationError as e:
            log.warning("draft failed for %s: %s", lead.company, e)
            lead.last_error = f"draft: {e}"
            lead.status = "failed"
            db.insert_lead(lead)
            return lead.status
    else:
        lead.status = "verified"  # no key yet — parked for `jobauto draft-pending`
        lead.last_error = "no GEMINI_API_KEY — parked un-drafted"

    lead_id = db.insert_lead(lead)
    if notify_fn and lead_id and lead.status == "pending_approval":
        try:
            notify_fn(f"📬 Draft queued: {lead.company} — {lead.subject}")
        except Exception:  # noqa: BLE001
            pass
    return lead.status


def run_daily(settings, db: Database, *, limit: int | None = None, dry_run: bool = False,
              notify_fn=None) -> dict:
    gemini = GeminiClient(settings)
    enricher = Enricher(settings, db)
    profile = load_profile()
    summary = Counter()
    warnings: list[str] = []

    if dry_run:
        leads = collect_all(settings)
        by_source = Counter(l.source for l in leads)
        print("DRY RUN — sources collected:", dict(by_source))
        print(f"total candidate leads: {len(leads)} (nothing written to DB)")
        return {"dry_run": True, "total": len(leads), "by_source": dict(by_source)}

    leads = collect_all(settings)
    summary["collected"] = len(leads)
    leads = sorted(leads, key=_priority_key, reverse=True)
    if limit:
        leads = leads[:limit]

    for lead in leads:
        try:
            outcome = process_lead(lead, settings, db, gemini, enricher, profile, notify_fn=notify_fn)
            summary[outcome] += 1
            if outcome == "daily_cap":
                warnings.append(f"daily draft cap ({settings.daily_draft_cap}) reached — rest wait for tomorrow")
                break
        except Exception as e:  # noqa: BLE001 — never crash the whole run on one lead
            log.exception("lead processing crashed")
            lead.status = "failed"
            lead.last_error = str(e)[:300]
            try:
                db.insert_lead(lead)
            except Exception:  # noqa: BLE001
                pass
            summary["failed"] += 1

    out = dict(summary)
    out["warnings"] = warnings
    return out


def draft_pending(settings, db: Database, limit: int | None = None) -> dict:
    """Draft any verified leads that were parked earlier (e.g. Gemini key was missing)."""
    gemini = GeminiClient(settings)
    profile = load_profile()
    rows = db.conn.execute(
        "SELECT * FROM leads WHERE status IN ('verified','enriched') AND contact_email != '' AND subject = '' "
        "AND score >= ? ORDER BY score DESC LIMIT ?",
        (settings.score_threshold, limit or settings.daily_draft_cap)).fetchall()
    done = 0
    for row in rows:
        if db.drafts_made_today() >= settings.daily_draft_cap:
            break
        lead = Lead(**{k: row[k] for k in row.keys() if k in Lead.__dataclass_fields__})
        lead.stack_hits = [s for s in str(row["stack_hits"]).split(",") if s]
        try:
            lead = _draft_for_lead(lead, settings, db, gemini, profile)
            db.update_lead(row["id"], fit=lead.fit, subject=lead.subject, body=lead.body,
                           matched_project=lead.matched_project, one_line_hook=lead.one_line_hook,
                           resume_track=lead.resume_track, status="pending_approval", last_error="")
            done += 1
        except DraftValidationError as e:
            db.update_lead(row["id"], status="failed", last_error=f"draft: {e}")
    return {"drafted": done}
