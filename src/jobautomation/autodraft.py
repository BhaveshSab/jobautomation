"""Automated daily draft batch: cold sources + Gmail remote-intern job alerts -> Gmail Drafts (NEVER sent).

Safety & cost model:
- Auto-save only runs when SEND_MODE=draft (never auto-sends an email).
- Gmail alerts read read-only via Gmail API; LinkedIn guest JD fetched read-only (skips closed jobs).
- Spends ZERO Hunter/Datagma/ZeroBounce finder or verifier credits in the Gmail-alert lane.
- Human reviews every draft in Gmail -> Drafts before hitting Send.
"""
from __future__ import annotations

import logging
import os
import re

from . import gmail, http
from .db import Database, utcnow
from .gemini import GeminiClient
from .models import (
    STATUS_DRAFTED, STATUS_ENRICHED, STATUS_REJECTED_HARD, STATUS_REJECTED_SCORE,
)
from .profile import load_profile
from .score import score_lead
from .sources.base import fresh_lead
from .sources.manual_track import _parse_digest_message
from .sources.paste import UA_BROWSER
from .textutil import extract_emails, strip_html, clean_email_address

log = logging.getLogger("jobauto.autodraft")

GMAIL_ALERT_QUERY = (
    '-from:me from:(jobalerts-noreply@linkedin.com OR donotreply@jobalert.indeed.com OR indeed.com '
    'OR noreply@unstop.buzz OR wellfound.com OR hiring.cafe OR cutshort.io OR cutshort.com '
    'OR hirehire.in OR monsterindia.com OR monster.com OR instahyre.com) newer_than:5d (intern OR internship)'
)
_INTERN_TITLE_RE = re.compile(r"\bintern(?:ship)?s?\b", re.I)
_SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.|sr\b|staff engineer|principal|engineering manager|engineering lead|team lead|director|vp of)\b", re.I)
_BAD_EMAIL_LOCAL_RE = re.compile(r"(?:noreply|no-reply|donotreply|do-not-reply|mailer-daemon|notifications|bounce)", re.I)


def _gmail_list_ids(settings, q: str = GMAIL_ALERT_QUERY, max_results: int = 25) -> list[str]:
    import requests
    tok = gmail._access_token(settings)
    r = requests.get(f"{gmail.API}/messages", headers={"Authorization": f"Bearer {tok}"},
                     params={"q": q, "maxResults": int(max_results)}, timeout=20)
    if r.status_code != 200:
        log.info("Gmail alert list HTTP %s", r.status_code)
        return []
    return [m["id"] for m in (r.json() or {}).get("messages", []) if m.get("id")]


def _gmail_get_full(settings, mid: str) -> dict:
    import requests
    tok = gmail._access_token(settings)
    r = requests.get(f"{gmail.API}/messages/{mid}", headers={"Authorization": f"Bearer {tok}"},
                     params={"format": "full"}, timeout=20)
    return r.json() if r.status_code == 200 else {}


def _li_job_id(url: str) -> str:
    m = re.search(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)", url or "", re.I)
    if m:
        return m.group(1)
    m2 = re.search(r"[?&]currentJobId=(\d+)", url or "", re.I)
    return m2.group(1) if m2 else ""


def fetch_linkedin_jd(url: str, timeout: int = 15) -> tuple[str, bool]:
    """Fetch public LinkedIn job description (read-only, no login). Returns (text, still_open)."""
    jid = _li_job_id(url)
    if not jid:
        return "", True
    try:
        r = http.get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}",
                     timeout=timeout, headers={"User-Agent": UA_BROWSER})
        if r.status_code != 200:
            return "", True
        text = strip_html(r.text or "")
        open_flag = ("No longer accepting applications" not in text)
        return text[:5000], open_flag
    except Exception as e:  # noqa: BLE001
        log.info("LinkedIn guest JD fetch skipped (%s)", type(e).__name__)
        return "", True


def _title_is_intern_candidate(title: str) -> bool:
    t = (title or "").strip()
    low = t.lower()
    if low.startswith("hi bhavesh") or " is hiring for " in low or low in ("wfh internship alert!", "wfh internship alert"):
        return False
    return bool(_INTERN_TITLE_RE.search(t)) and not bool(_SENIOR_TITLE_RE.search(t))


def _is_specific_job_link(url: str) -> bool:
    low = (url or "").lower()
    if not low.startswith("http"):
        return False
    bad_patterns = ("/comm/jobs/search-results", "linkedin.com/jobs/search", "/jobs?q=", "delivery.unstop.buzz")
    return not any(p in low for p in bad_patterns)


def _kv_seen_key(dedupe_key: str) -> str:
    return f"galert_processed:{dedupe_key}"


def collect_gmail_alert_roles(settings, db: Database, max_candidates: int | None = None) -> tuple[list, dict]:
    """Pull fresh internship job alerts from Gmail -> list of (Lead, manual_row).

    Candidates are marked processed in kv ONLY when actually processed (not merely collected),
    so candidates left over by today's cap stay eligible tomorrow.
    """
    cap_n = int(max_candidates or getattr(settings, "gmail_alert_max_candidates", 20) or 20)
    stats = {"messages": 0, "parsed": 0, "skipped_title": 0, "skipped_seen": 0, "skipped_closed": 0,
             "skipped_indeed": 0}
    items: list = []
    try:
        ids = _gmail_list_ids(settings)
    except Exception as e:  # noqa: BLE001
        log.info("Gmail alert IDs unavailable: %s", type(e).__name__)
        return [], stats
    for mid in ids:
        if len(items) >= cap_n:
            break
        try:
            msg = _gmail_get_full(settings, mid)
        except Exception:  # noqa: BLE001
            continue
        if not msg:
            continue
        stats["messages"] += 1
        rows, _ = _parse_digest_message(msg, mid, False, max_jobs_per_msg=6)
        for row in rows:
            stats["parsed"] += 1
            if len(items) >= cap_n:
                break
            if not _title_is_intern_candidate(row.get("title", "")):
                stats["skipped_title"] += 1
                continue
            app_link = row.get("application_link") or ""
            if not _is_specific_job_link(app_link):
                stats["skipped_title"] += 1
                continue
            db.insert_manual_job(**row)  # keep manual-apply board informed (INSERT OR IGNORE)
            # Harvest Greenhouse/Ashby slugs from alert links -> auto-added to the ATS watchlist.
            try:
                from . import ats_discovery
                ats_discovery.harvest_slugs_from_urls([app_link, row.get("source_url")], db,
                                                      source=row.get("source") or "gmail-alert")
            except Exception:  # noqa: BLE001
                pass
            # Selective promotion: Indeed leads only enter cold outreach when the alert names a real
            # company whose own website/domain resolves. Everything else stays manual-apply only.
            resolved_domain = ""
            if str(row.get("source") or "") == "gmail-indeed":
                company = (row.get("company") or "").strip()
                if not company:
                    stats["skipped_indeed"] += 1
                    continue
                try:
                    from .company_search import resolve_company_domain
                    resolved_domain = resolve_company_domain(
                        company, context=f"{row.get('title', '')} {row.get('raw_text', '')}"[:500],
                        max_checks=2, timeout=10)
                except Exception:  # noqa: BLE001
                    resolved_domain = ""
                if not resolved_domain:
                    stats["skipped_indeed"] += 1
                    continue
            if db.kv_get(_kv_seen_key(row.get("dedupe_key", "")), "") == "1":
                stats["skipped_seen"] += 1
                continue
            already = db.conn.execute(
                "SELECT 1 FROM leads WHERE source_url=? AND status IN ('drafted','gmail_draft','sent','approved') LIMIT 1",
                (app_link,)).fetchone()
            if already:
                stats["skipped_seen"] += 1
                continue

            jd_text = ""
            open_flag = True
            if _li_job_id(app_link):
                jd_text, open_flag = fetch_linkedin_jd(app_link)
            if not open_flag:
                # Mark closed jobs seen so we don't re-fetch them every single day
                db.kv_set(_kv_seen_key(row.get("dedupe_key", "")), "1")
                stats["skipped_closed"] += 1
                continue

            combined = f"{row.get('raw_text', '')}\n\nFull job description:\n{jd_text}".strip() if jd_text else row.get("raw_text", "")
            lead = fresh_lead(
                company=row.get("company") or "",
                domain=resolved_domain,
                source="gmail-alert",
                source_url=app_link,
                role=row.get("title") or "",
                raw_text=combined[:6500],
                pub_date=row.get("pub_date") or "",
                remote=False,
                intern=True,
                lane="cold",
            )
            lead.sources = lead.source
            lead.application_link = app_link  # verbatim link from alert
            items.append((lead, row))
    return items, stats


def _first_human_email(lead: Lead, db: Database) -> str:
    for e in (lead.candidate_emails or []):
        ce = clean_email_address(e or "")
        if not ce:
            continue
        local = ce.split("@", 1)[0]
        if _BAD_EMAIL_LOCAL_RE.search(local):
            continue
        if db.email_bounced(ce):
            continue
        return ce
    return ""


def process_gmail_alert_lead(lead, settings, db: Database, gemini: GeminiClient, profile: dict,
                             *, manual_row: dict | None = None) -> str:
    """Classify -> policy/age gate -> draft (Template 3) -> save into Gmail Drafts (with or without To:)."""
    from .pipeline import (
        _apply_classification, _draft_with_retry, _persist, age_violation,
        policy_violations, pre_ai_violations, DraftValidationError,
    )
    from .review import ensure_gmail_draft

    dk = (manual_row or {}).get("dedupe_key")
    if dk:
        db.kv_set(_kv_seen_key(dk), "1")

    local_reasons = pre_ai_violations(lead, settings)
    if local_reasons:
        lead.status = STATUS_REJECTED_HARD
        lead.last_error = "; ".join(local_reasons)
        _persist(db, lead)
        return lead.status

    cls = gemini.classify_lead(lead.raw_text, lane="cold", source=lead.source, company_hint=lead.company)
    if isinstance(cls, dict):
        _apply_classification(lead, cls)
    if not lead.company:
        lead.company = (cls or {}).get("company") or "the hiring company"
    lead.domain = ""
    lead.company_domain = ""

    reasons = policy_violations(lead, settings)
    av = age_violation(lead, settings)
    if av:
        reasons.append(av)
    if not lead.is_genuine and (cls or {}).get("confidence", 100) >= 60:
        reasons.append("classifier flagged low genuineness")
    if reasons:
        lead.status = STATUS_REJECTED_HARD
        lead.last_error = "; ".join(reasons)
        _persist(db, lead)
        return lead.status

    # Inline contact email only (no paid finder/verifier credits burned on portal alerts)
    ce = _first_human_email(lead, db)
    if ce:
        lead.contact_email = ce
        lead.verify_status = "unknown"
        lead.email_verification_status = "unknown"
        lead.email_provider = "post_inline"

    lead.score = score_lead(lead, settings)
    floor = max(0, settings.score_threshold - 15)
    if lead.score < floor:
        lead.status = STATUS_REJECTED_SCORE
        lead.last_error = f"gmail-alert score {lead.score} below floor {floor}"
        _persist(db, lead)
        return lead.status

    try:
        lead = _draft_with_retry(lead, settings, db, gemini, profile)
    except DraftValidationError as e:
        lead.status = STATUS_ENRICHED
        lead.last_error = f"gmail-alert draft failed validation after retry: {e}"
        _persist(db, lead)
        return lead.status

    lead.status = STATUS_DRAFTED
    lid = _persist(db, lead)
    if lid:
        ok, _msg = ensure_gmail_draft(lid, settings, db, gemini=gemini)
        row = db.get_lead(lid)
        if row is not None:
            lead.status = row["status"]
        lead.id = lid
        if ok:
            return lead.status
        # No recipient email found anywhere -> the draft was discarded (never a blank-To Gmail draft)
        return f"discarded_no_email:{lead.status}" if "no recipient email found" in str(
            (row["last_error"] if row is not None else "") or "") else f"draft_not_saved:{lead.status}"
    return lead.status


def _row_get(row, key: str, default=""):
    try:
        v = row[key]
        return default if v is None else v
    except (KeyError, IndexError, TypeError):
        return default


def _website_for(row) -> str:
    """Company website link for the compact Telegram line (never a Gmail/LinkedIn wrapper link)."""
    dom = str(_row_get(row, "domain") or _row_get(row, "company_domain") or "").strip().lower()
    dom = dom.replace("https://", "").replace("http://", "").strip("/")
    blocked = ("linkedin.com", "lnkd.in", "indeed.com", "unstop.buzz", "mail.google.com")
    if dom and "." in dom and " " not in dom and not any(b in dom for b in blocked):
        return f"https://{dom}"
    for key in ("application_link", "source_url"):
        link = str(_row_get(row, key) or "").strip()
        if link.startswith("http") and "mail.google.com" not in link:
            return link
    return ""


def _founder_for(row) -> str:
    name = str(_row_get(row, "contact_name") or "").strip()
    role = str(_row_get(row, "contact_role") or "").strip()
    if name and role and role.lower() not in ("unknown", "generic"):
        return f"{name} ({role})"
    return name or role or "team"


def compact_sent_line(row, prefix: str = "Sent to the - ") -> str:
    """One-line Telegram summary: 'Sent to the - [company, founder, website link]'. Never the email body."""
    company = str(_row_get(row, "company") or "Unknown company").strip() or "Unknown company"
    site = _website_for(row) or "no website on file"
    return f"{prefix}{company}, {_founder_for(row)}, {site}"


def choose_reason(row) -> str:
    """One-line reason why this company was picked (shown in the daily Telegram list)."""
    source = str(_row_get(row, "source") or "").strip()
    lane = str(_row_get(row, "lane") or "").strip().lower()
    role = str(_row_get(row, "role") or "").strip()
    funded = int(_row_get(row, "funded") or 0)
    fsum = str(_row_get(row, "funding_summary") or "").strip()
    fstage = str(_row_get(row, "funding_stage") or "").strip()
    reason = ""
    if lane == "paste" or source == "linkedin":
        reason = "you sent this LinkedIn hiring post"
    elif source == "gmail-alert":
        reason = "appeared in your Gmail job alert" + (f" ({role})" if role else "")
    elif (source.startswith("rss:") and funded) or fstage in ("pre_seed", "seed", "series_a", "series_b_plus"):
        detail = fsum or (f"{fstage.replace('_', ' ')} round" if fstage and fstage not in ("unknown", "none") else "funding announcement")
        outlet = source.split(":", 1)[1] if ":" in source else ""
        reason = f"raised funding: {detail}" + (f" ({outlet})" if outlet and outlet.lower() not in detail.lower() else "")
    elif source.startswith("launch:"):
        reason = f"product launch on {source.split(':', 1)[1]}"
    elif source == "show-hn":
        reason = "launched on Show HN"
    elif source in ("remotive", "jobicy", "remoteok", "arbeitnow", "himalayas", "weworkremotely",
                    "hiredoor", "bluesky", "hn-whohiring", "gullyhire") or source.startswith("ats"):
        reason = f"hiring post{(': ' + role) if role else ''} on {source}"
    elif source == "yc":
        reason = "YC startup directory" + (f" ({role})" if role else "")
    elif source == "wellfound":
        reason = "Wellfound startup" + (f" ({role})" if role else "")
    elif source.startswith("rss:"):
        reason = f"startup news on {source.split(':', 1)[1]}"
    else:
        reason = f"startup sourced from {source or 'cold list'}"
    return " ".join(reason.split())[:160]


def daily_company_list_text(rows) -> str:
    """Group today's cold drafts by company -> one line per company with the one-line reason."""
    groups: dict[str, dict] = {}
    order: list[str] = []
    for r in rows:
        company = (str(_row_get(r, "company") or "") or "Unknown company").strip()
        key = company.lower()
        if key not in groups:
            groups[key] = {"company": company, "reason": choose_reason(r), "emails": set()}
            order.append(key)
        g = groups[key]
        g["emails"].add(str(_row_get(r, "contact_email") or "").lower() or f"row:{_row_get(r, 'id')}")
        if g["reason"].startswith("startup sourced"):
            g["reason"] = choose_reason(r)
    if not order:
        return ""
    total_emails = sum(len(g["emails"]) for g in groups.values())
    lines = [
        f"📋 Today's list — {len(order)} compan{'y' if len(order) == 1 else 'ies'}, "
        f"{total_emails} email(s) drafted (NOT sent yet):"
    ]
    for i, key in enumerate(order, 1):
        g = groups[key]
        n = len(g["emails"])
        lines.append(f"{i}. {g['company']} — {g['reason']} ({n} email{'s' if n != 1 else ''})")
    return "\n".join(lines)[:3900]


def draft_notification_text(row, settings) -> str:
    from .review import resume_path_for_track
    track = row["resume_track"] or "ai"
    attach_flag = row["attach_resume"] if "attach_resume" in row.keys() else 1
    pdf_name = os.path.basename(resume_path_for_track(settings, track))
    pdf_line = f"Resume attached: {pdf_name} (track={track})" if attach_flag else "Resume: offered on reply (not attached — per cold-email rule)"
    to_txt = (f"{row['contact_name'] or ''} <{row['contact_email']}>".strip() if row["contact_email"]
              else "(blank — add a recipient email in Gmail, OR apply via the link below)")
    lines = [
        f"📝 Gmail DRAFT (NOT sent) #{row['id']} · {row['company']}",
        f"Role: {row['role'] or 'Remote internship'}",
        f"To: {to_txt}",
        f"Verify status: {row['verify_status'] or 'unknown'} · {pdf_line}",
        f"Subject: {row['subject']}",
    ]
    if "apply_deadline" in row.keys() and row["apply_deadline"]:
        lines.append(f"⏰ DEADLINE (send before cutoff): {row['apply_deadline']}")
    lines += ["", row["body"]]
    link = row["application_link"] or row["source_url"]
    if link and "mail.google.com" not in link:
        lines += ["", f"Apply / view link: {link}"]
    if "linkedin_dm" in row.keys() and (row["linkedin_dm"] or row["linkedin_comment"]):
        lines += [
            "",
            "--- Companion LinkedIn copy (paste yourself) ---",
            f"Comment: {row['linkedin_comment'] or '(none)'}",
            f"DM: {row['linkedin_dm'] or '(none)'}",
            f"Connect note: {row['linkedin_connect_note'] or '(none)'}",
        ]
    return "\n".join(lines)[:3900]


def run_auto_draft_batch(settings, db: Database, *, run_cold: bool = True,
                         send_notifications: bool = True, cold_limit: int | None = None) -> dict:
    """Run the daily batch: cold pipeline drafts + Gmail alert intern drafts, saved to Gmail Drafts.

    Total new Gmail drafts per run are capped by DAILY_DRAFT_CAP (default 20 = 10 startups x 2 people;
    LinkedIn-post drafts never count). `cold_limit` caps how many cold candidates are processed this run.
    Nothing is ever sent — user reviews in Gmail -> Drafts at night and hits Send themselves.
    """
    if settings.send_mode != "draft":
        return {"error": f"SEND_MODE={settings.send_mode} (batch only auto-saves drafts when SEND_MODE=draft)"}

    before_ids = {r["id"] for r in db.list_leads(status="gmail_draft", limit=500)}
    out: dict = {"cold_summary": {}, "gmail_alert": {}}

    # Older runs could save Gmail drafts with a blank To:. Check every source/API for the recipient and
    # recreate the draft with it; if no address exists anywhere, delete the blank draft (never leave unsendable drafts).
    try:
        from .review import recover_recipientless_drafts
        out["recipientless_cleanup"] = recover_recipientless_drafts(settings, db, limit=25)
    except Exception as e:  # noqa: BLE001
        log.info("recipientless draft cleanup skipped: %s", type(e).__name__)
        out["recipientless_cleanup"] = {}

    # Recover drafts left in `drafted` by an interrupted earlier run (daemon/machine stopped mid-batch
    # before the Gmail-save step): save them to Gmail Drafts now instead of leaving them unsaved.
    try:
        from .review import ensure_gmail_draft
        swept = 0
        for row in db.list_leads(status="drafted", limit=max(20, settings.daily_draft_cap * 3)):
            ok, _msg = ensure_gmail_draft(row["id"], settings, db)
            if ok:
                swept += 1
        out["drafted_sweep"] = swept
    except Exception as e:  # noqa: BLE001
        log.info("pending drafted sweep skipped: %s", type(e).__name__)
        out["drafted_sweep"] = 0

    if run_cold:
        from .pipeline import run_daily
        try:
            out["cold_summary"] = run_daily(settings, db, limit=cold_limit, notify_fn=None)
        except Exception as e:  # noqa: BLE001
            log.warning("cold run_daily failed: %s", type(e).__name__)
            out["cold_summary"] = {"error": type(e).__name__}

    remaining = max(0, settings.daily_draft_cap - db.drafts_made_today())
    ga_stats: dict = {"drafted": 0, "checked": 0, "skipped": 0}
    if getattr(settings, "gmail_alert_auto_draft", True) and remaining > 0:
        gemini = GeminiClient(settings)
        profile = load_profile()
        candidates, cstats = collect_gmail_alert_roles(settings, db)
        ga_stats.update(cstats)
        for cand, mrow in candidates:
            if ga_stats["drafted"] >= remaining or db.drafts_made_today() >= settings.daily_draft_cap:
                break
            ga_stats["checked"] += 1
            try:
                st = process_gmail_alert_lead(cand, settings, db, gemini, profile, manual_row=mrow)
            except Exception as e:  # noqa: BLE001
                log.warning("gmail-alert processing failed: %s", type(e).__name__)
                st = "error"
            if st == "gmail_draft":
                ga_stats["drafted"] += 1
            else:
                ga_stats["skipped"] += 1
    out["gmail_alert"] = ga_stats

    after_rows = [r for r in db.list_leads(status="gmail_draft", limit=500) if r["id"] not in before_ids]
    after_rows.sort(key=lambda r: r["id"])
    out["gmail_drafts_created"] = len(after_rows)
    today_rows = db.today_cold_drafted_rows()
    out["companies_today"] = len({(str(r["company"] or "").strip().lower()) for r in today_rows})
    out["emails_today"] = db.drafts_made_today()
    out["daily_list"] = daily_company_list_text(today_rows)

    if send_notifications and settings.telegram_bot_token and settings.telegram_chat_id:
        from .telegram import TelegramBot
        bot = TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id)
        # Telegram gets ONLY one-liners (company, founder, website) — never the full email body.
        if after_rows:
            for r in after_rows:
                bot.send_text(compact_sent_line(r))
        else:
            bot.send_text(
                f"🌙 JobAuto daily run finished — 0 new Gmail drafts created this run "
                f"(draft slots left today: {remaining}; candidates were filtered by remote/paid/scam/score rules).")
        if out["daily_list"]:
            bot.send_text(out["daily_list"])
    return out
