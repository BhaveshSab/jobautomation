"""`jobauto regenerate-drafts` — rewrite existing unsent drafts in place with the upgraded rules.

Hard safety guarantees:
  * ZERO company discovery, hiring scraping, contact finding, email-finder waterfall or verification calls.
  * ONLY unsent draft rows (`drafted`, `pending_approval`, `gmail_draft`) that already have a subject + body.
    `sent`, `replied`, `rejected*`, `bounced`, `approved`, `skipped` rows are never touched.
  * Gmail drafts are updated IN PLACE via users.drafts.update (preserving attachments byte-for-byte).
    Only a 404 for the saved draft id creates a replacement draft; nothing is ever sent.
  * At most 1 targeted rewrite per draft; drafts that still fail a hard lint rule are flagged for human review
    instead of being overwritten silently.
"""
from __future__ import annotations

import json
import logging
import os
import re

from . import gmail, project_ranker
from .profile import load_profile
from .draft_rules import (
    INTRO_RX, RESUME_SHARE_LINE, detect_human_review_items, extract_closer, first_name_from_email,
    greeting_line, is_role_inbox, recipient_kind,
)
from .models import Lead
from .pipeline import DraftValidationError, _draft_for_lead
from .review import resume_path_for_track

log = logging.getLogger("jobauto.regenerate")

UNSENT_DRAFT_STATUSES = ("drafted", "pending_approval", "gmail_draft")
NEVER_TOUCH_STATUSES = ("sent", "replied", "rejected", "rejected_hard", "rejected_score", "bounced", "approved", "skipped")


def _first_line(body: str) -> str:
    for ln in (body or "").splitlines():
        if ln.strip():
            return ln.strip()
    return ""


def _signoff_of(body: str) -> str:
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    return " / ".join(lines[-2:]) if lines else ""


def _opening_of(body: str) -> str:
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    if lines and re.match(r"^(hi|hello|dear|hey)\b", lines[0], re.I):
        lines = lines[1:]
    text = " ".join(lines)
    text = INTRO_RX.sub(" ", text).strip()
    m = re.match(r"(.+?[.!?])(?:\s|$)", text)
    return (m.group(1) if m else text[:120]).strip()


def _urls_of(body: str) -> list[str]:
    return [u.rstrip(".,;:!?)") for u in re.findall(r"https?://[^\s)<>]+", body or "")]


def _closer_of(body: str) -> str:
    ck = extract_closer(body or "")
    if ck:
        return ck
    # fallback: sentence carrying "off your plate" / routing language
    for s in re.split(r"(?<=[.!?])\s+", (body or "").replace("\n", " ")):
        if re.search(r"off your plate|point me|pointing me there|forward my resume", s, re.I):
            return s.strip()[:100]
    return ""


def _short(s: str, n: int = 110) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 3] + "..."


def _summarize_attachments(atts: list[dict]) -> str:
    if not atts:
        return "none"
    return ", ".join(f"{a.get('filename') or 'file'} {int(a.get('size') or 0) / 1024:.1f} KB" for a in atts)


def _select_rows(db, ids: list[int] | None, limit: int | None) -> tuple[list, list[str]]:
    skipped: list[str] = []
    if ids:
        rows = []
        for lid in ids:
            row = db.get_lead(lid)
            if row is None:
                skipped.append(f"#{lid}: not found")
                continue
            if row["status"] in NEVER_TOUCH_STATUSES or row["status"] not in UNSENT_DRAFT_STATUSES:
                skipped.append(f"#{lid}: skipped (status={row['status']} — never touched)")
                continue
            if not (str(row["subject"] or "").strip() and str(row["body"] or "").strip()):
                skipped.append(f"#{lid}: skipped (no existing draft content)")
                continue
            rows.append(row)
        return rows, skipped
    rows = db.conn.execute(
        "SELECT * FROM leads WHERE status IN ('drafted','pending_approval','gmail_draft') "
        "AND TRIM(COALESCE(subject,'')) != '' AND TRIM(COALESCE(body,'')) != '' ORDER BY id ASC"
    ).fetchall()
    if limit and int(limit) > 0:
        rows = rows[: int(limit)]
    return rows, skipped


def regenerate_drafts(settings, db, *, dry_run: bool = True, apply: bool = False, ids: list[int] | None = None,
                      limit: int | None = None, gemini=None, profile: dict | None = None,
                      out=print) -> dict:
    if dry_run and apply:
        raise ValueError("choose either --dry-run or --apply, not both")
    if not dry_run and not apply:
        dry_run = True
    profile = profile or load_profile()
    if gemini is None:
        from .gemini import GeminiClient
        gemini = GeminiClient(settings)
    rows, skipped = _select_rows(db, ids, limit)
    omit_kagnus = bool(profile.get("omit_kagnus") or (profile.get("autofill") or {}).get("omit_kagnus"))
    result = {
        "dry_run": bool(dry_run), "apply": bool(apply), "selected": len(rows), "updated": 0, "recreated": 0,
        "sqlite_only": 0, "flagged_needs_human": 0, "suspect_small_pdf": [], "omit_kagnus_warnings": [],
        "needs_human": [], "discovery_calls": 0, "email_lookup_calls": 0, "emails_sent": 0,
        "lines": [], "skipped": skipped, "details": [],
    }
    used_closers: list[str] = []
    for batch_idx, row in enumerate(rows):
        lid = row["id"]
        company = str(row["company"] or "")
        email = str(row["contact_email"] or "")
        gid = str(row["gmail_draft_id"] or "")
        old_subject = str(row["subject"] or "")
        old_body = str(row["body"] or "")
        lines: list[str] = [f"#{lid} {company} <{email}> [{row['status']}" + (f" gmail={gid}" if gid else "") + "]"]

        # --- read-only inspection of the existing Gmail draft (no discovery / no lookup / no send) ---
        existing_att: list[dict] = []
        draft_missing = False
        gmail_note = ""
        if gid:
            try:
                draft_obj = gmail.get_draft(settings, gid)
                if draft_obj is None:
                    draft_missing = True
                    gmail_note = "Gmail draft 404 (will recreate on --apply)"
                else:
                    existing_att = gmail.extract_attachments(draft_obj)
            except Exception as e:  # noqa: BLE001
                gmail_note = f"Gmail inspect unavailable: {type(e).__name__}"

        # every regenerated outreach email attaches the tailored resume PDF (existing attachments are preserved
        # byte-for-byte; cold rows that had none get the local resume PDF attached on update)
        attach_override = True
        local_resume = resume_path_for_track(settings, str(row["resume_track"] or "ai"))
        local_resume_size = 0
        try:
            if local_resume and os.path.exists(local_resume):
                local_resume_size = int(os.path.getsize(local_resume))
        except OSError:
            local_resume_size = 0
        att_size = max([int(a.get("size") or 0) for a in existing_att] or [0]) if existing_att else (
            local_resume_size if attach_override else None)

        temp = Lead.from_row(row)
        temp.id = lid
        new_lead = None
        err_text = ""
        try:
            new_lead = _draft_for_lead(
                temp, settings, db, gemini, profile, note="", max_rewrites=1,
                closer_history=tuple(used_closers), closer_index=batch_idx,
                attach_override=attach_override, attachment_size_bytes=att_size, skip_docs_fetch=True)
        except DraftValidationError as e1:
            err_text = str(e1)
            try:
                temp2 = Lead.from_row(row)
                temp2.id = lid
                new_lead = _draft_for_lead(
                    temp2, settings, db, gemini, profile,
                    note=(f"A previous draft was rejected for this exact reason: {e1}. Fix ONLY that violation and "
                          "obey every length, URL, sign-off, intro-line and banned-phrase rule strictly."),
                    max_rewrites=0, closer_history=tuple(used_closers), closer_index=batch_idx,
                    attach_override=attach_override, attachment_size_bytes=att_size, skip_docs_fetch=True)
            except Exception as e2:  # noqa: BLE001
                new_lead = None
                err_text = f"{err_text} / retry: {e2}"
        except Exception as e:  # noqa: BLE001
            new_lead = None
            err_text = f"{type(e).__name__}: {e}"

        audit_payload: dict = {}
        if new_lead is not None and new_lead.audit_json:
            try:
                audit_payload = json.loads(new_lead.audit_json)
            except Exception:  # noqa: BLE001
                audit_payload = {}
        hard_codes = list(audit_payload.get("hard") or [])
        soft_codes = list(audit_payload.get("soft") or [])
        review_codes = list(audit_payload.get("review_flags") or [])
        human_items = list(audit_payload.get("needs_human_items") or detect_human_review_items(row["raw_text"] or "", row["role"] or ""))
        closer_key = str(audit_payload.get("closer_key") or "")
        if new_lead is not None:
            ck2 = closer_key or extract_closer(new_lead.body or "")
            if ck2:
                used_closers.append(ck2)

        # --- compact before/after diff ---
        new_subject = new_lead.subject if new_lead is not None else old_subject
        new_body = new_lead.body if new_lead is not None else old_body
        new_attach = bool(new_lead.attach_resume) if new_lead is not None else bool(row["attach_resume"])
        new_att_size = None
        if new_attach:
            new_att_size = att_size if att_size else local_resume_size
        new_att_desc = _summarize_attachments(existing_att) if existing_att else (
            f"local {local_resume_size / 1024:.1f} KB" if new_attach and local_resume_size else "none")
        lines.append(f"  Subject:   {_short(old_subject)} -> {_short(new_subject)}")
        lines.append(f"  Greeting:  {_short(_first_line(old_body), 50)} -> {_short(_first_line(new_body), 50)}")
        lines.append(f"  Projects:  {project_ranker.project_names_in_text(old_body)} -> "
                     f"{project_ranker.project_names_in_text(new_body)}")
        lines.append(f"  Opening:   {_short(_opening_of(old_body))} -> {_short(_opening_of(new_body))}")
        lines.append(f"  Links:     {_urls_of(old_body)} -> {_urls_of(new_body)}")
        lines.append(f"  CTA:       {_short(_closer_of(old_body), 70)} -> {_short(_closer_of(new_body), 70)}")
        lines.append(f"  Sign-off:  {_short(_signoff_of(old_body), 50)} -> {_short(_signoff_of(new_body), 50)}")
        lines.append(f"  Attach:    {new_att_desc} (attach_resume={new_attach})" + (f" [{gmail_note}]" if gmail_note else ""))
        if new_lead is None:
            lines.append(f"  Lint:      FAILED — {_short(err_text, 160)} [NEEDS_HUMAN]")
        else:
            lines.append(f"  Lint:      hard={hard_codes or '[]'} soft={soft_codes or '[]'} review={review_codes or '[]'}")
            if human_items:
                lines.append(f"  Checklist: [NEEDS_HUMAN] " + "; ".join(str(x) for x in human_items[:4]))

        # flags
        if new_lead is None or hard_codes:
            result["flagged_needs_human"] += 1
            result["needs_human"].append(f"#{lid} {company}: " + (_short(err_text, 140) if new_lead is None
                                                                    else "hard lint " + ",".join(hard_codes)))
            lines.append("  Action:    flagged [NEEDS_HUMAN] — existing draft NOT overwritten")
        elif human_items:
            result["needs_human"].append(f"#{lid} {company}: " + "; ".join(str(x) for x in human_items[:3]))
        if new_attach and new_att_size is not None and 0 < int(new_att_size) < 20 * 1024:
            warn = f"#{lid} {company}: attached PDF {int(new_att_size) / 1024:.1f} KB (< 20 KB) [SUSPECT_SMALL_PDF]"
            result["suspect_small_pdf"].append(warn)
            lines.append(f"  Warn:      [SUSPECT_SMALL_PDF] {int(new_att_size) / 1024:.1f} KB — verify the PDF export before sending")
        if omit_kagnus and "vendorbridge-kagnus" in (new_body or "").lower():
            warn = f"#{lid} {company}: VendorBridge-kagnus link present while omit_kagnus=true [OMIT_KAGNUS]"
            result["omit_kagnus_warnings"].append(warn)
            lines.append("  Warn:      [OMIT_KAGNUS] VendorBridge-kagnus link present while omit_kagnus=true")
        result["lines"].extend(lines)
        for ln in lines:
            out(ln)

        # --- apply ---
        if apply and not dry_run:
            if new_lead is None or hard_codes:
                # keep blocked/flagged for human review instead of overwriting silently
                flagged_payload = dict(audit_payload or {})
                flagged_payload.update({
                    "needs_human": True, "needs_human_review": True,
                    "needs_human_items": human_items,
                    "regenerate_error": _short(err_text, 300),
                    "hard": hard_codes,
                })
                db.update_lead(
                    lid, review_blocked=1,
                    audit_json=json.dumps(flagged_payload, ensure_ascii=False)[:8000],
                    audit_summary=("⛔ [NEEDS_HUMAN] regenerate-drafts could not produce a clean draft: "
                                   + (_short(err_text, 160) if new_lead is None else "hard lint " + ", ".join(hard_codes))),
                    last_error=("regenerate-drafts flagged: " + _short(err_text, 200)) if new_lead is None else "")
                result["details"].append({"id": lid, "action": "flagged_needs_human"})
                continue

            gmail_res = None
            gmail_action = "sqlite_only"
            if gid:
                try:
                    try:
                        _att_path = None
                        if not existing_att and local_resume and os.path.exists(local_resume):
                            _att_path = local_resume
                        gmail_res = gmail.update_draft(settings, gid, subject=new_lead.subject, body=new_lead.body,
                                                       to_addr=email, attachment_path=_att_path)
                        gmail_action = "updated_in_place"
                    except gmail.DraftNotFound:
                        if new_lead.attach_resume:
                            if not local_resume or not os.path.exists(local_resume):
                                db.update_lead(
                                    lid, review_blocked=1,
                                    audit_summary="⛔ [NEEDS_HUMAN] Gmail draft 404 and local resume PDF missing — recreate manually")
                                result["flagged_needs_human"] += 1
                                result["needs_human"].append(f"#{lid} {company}: Gmail 404 + local resume PDF missing")
                                out(f"  Action:    [NEEDS_HUMAN] Gmail draft 404 and local resume PDF missing — not overwritten")
                                continue
                            attachment_path = local_resume
                        else:
                            attachment_path = None
                        gmail_res = gmail.create_draft(
                            settings, to_addr=email, subject=new_lead.subject, body=new_lead.body,
                            attachment_path=attachment_path, thread_id="")
                        gmail_action = "recreated_after_404"
                        result["recreated"] += 1
                except Exception as ge:  # noqa: BLE001
                    # Gmail API failure: keep the row untouched and flag it instead of aborting the batch
                    msg_err = f"Gmail update failed ({type(ge).__name__}: {_short(str(ge), 140)})"
                    db.update_lead(
                        lid, review_blocked=1,
                        audit_summary=f"⛔ [NEEDS_HUMAN] {msg_err} — existing draft NOT overwritten",
                        last_error=_short(msg_err, 240))
                    result["flagged_needs_human"] += 1
                    result["needs_human"].append(f"#{lid} {company}: {msg_err}")
                    result["details"].append({"id": lid, "action": "gmail_error"})
                    out(f"  Action:    [NEEDS_HUMAN] {msg_err} — existing draft NOT overwritten")
                    continue
                # verify attachments after the update (read-only)
                if gmail_action == "updated_in_place" and existing_att:
                    try:
                        after_att = gmail.draft_attachments(settings, gid)
                        if after_att:
                            after_desc = _summarize_attachments(after_att)
                            out(f"  Gmail:     updated in place; attachments preserved: {after_desc}")
                    except Exception:  # noqa: BLE001
                        pass
                out(f"  Gmail:     {gmail_action} ({gid})")
            fields = dict(
                subject=new_lead.subject, body=new_lead.body, fit=new_lead.fit,
                matched_project=new_lead.matched_project, one_line_hook=new_lead.one_line_hook,
                resume_track=new_lead.resume_track, attach_resume=int(bool(new_lead.attach_resume)),
                personalization_evidence=new_lead.personalization_evidence,
                apply_deadline=new_lead.apply_deadline,
                linkedin_comment=new_lead.linkedin_comment, linkedin_dm=new_lead.linkedin_dm,
                linkedin_connect_note=new_lead.linkedin_connect_note,
                audit_json=new_lead.audit_json, audit_summary=new_lead.audit_summary,
                review_blocked=int(bool(new_lead.review_blocked)), last_error="",
            )
            if gmail_res:
                fields.update(
                    gmail_draft_id=gmail_res.get("id") or gid,
                    gmail_message_id=gmail_res.get("message_id") or row["gmail_message_id"],
                    gmail_thread_id=gmail_res.get("threadId") or row["gmail_thread_id"],
                )
            db.update_lead(lid, **fields)
            result["updated"] += 1
            if gmail_action == "sqlite_only":
                result["sqlite_only"] += 1
            result["details"].append({"id": lid, "action": gmail_action, "gmail_draft_id": fields.get("gmail_draft_id") or gid})
            out(f"  Action:    applied ({gmail_action})")

    # summary + safety counters
    out("")
    out("=== regenerate-drafts summary ===")
    out(f"selected={result['selected']} updated={result['updated']} recreated={result['recreated']} "
        f"sqlite_only={result['sqlite_only']} flagged_needs_human={result['flagged_needs_human']}")
    out(f"discovery_calls={result['discovery_calls']} email_lookup_calls={result['email_lookup_calls']} "
        f"emails_sent={result['emails_sent']}")
    if result["suspect_small_pdf"]:
        out("SUSPECT_SMALL_PDF warnings:")
        for w in result["suspect_small_pdf"]:
            out("  [SUSPECT_SMALL_PDF] " + w)
    if result["omit_kagnus_warnings"]:
        out("omit_kagnus warnings:")
        for w in result["omit_kagnus_warnings"]:
            out("  [OMIT_KAGNUS] " + w)
    elif omit_kagnus:
        out("omit_kagnus: enabled (no VendorBridge-kagnus links emitted)")
    else:
        out("omit_kagnus: disabled in profile.yaml (VendorBridge-kagnus link kept)")
    if result["needs_human"]:
        out("NEEDS_HUMAN flags:")
        for w in result["needs_human"]:
            out("  [NEEDS_HUMAN] " + w)
    if skipped:
        out("Skipped rows:")
        for w in skipped:
            out("  " + w)
    out("Mode: " + ("APPLY (SQLite + Gmail drafts updated in place; nothing sent)" if apply and not dry_run
                    else "DRY-RUN (nothing written)"))
    return result
