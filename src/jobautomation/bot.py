"""Long-running Telegram bot daemon:
1) Send any LinkedIn post link (linkedin.com/... or lnkd.in/...) -> reads it -> writes email from scratch ->
   saves it in Gmail Drafts with the matching resume PDF attached (NEVER sends) -> replies on Telegram.
2) Runs the daily draft batch (cold sources + Gmail job-alert remote internships) at AUTO_DRAFT_TIME (default 20:30)
   so up to DAILY_DRAFT_CAP drafts are waiting in Gmail Drafts for night review.
"""
from __future__ import annotations

import copy
import logging
import re
import threading
import time
from datetime import datetime

from . import http
from .autodraft import compact_sent_line, daily_company_list_text, run_auto_draft_batch
from .models import DRAFT_PENDING_STATUSES
from .sources import collect_paste_text
from .sources import paste as paste_mod
from .telegram import TelegramBot
from .referrals import telegram_flow

log = logging.getLogger("jobauto.bot")

_LI_URL_RE = re.compile(r"https?://[^\s<>()\"']*(?:lnkd\.in|linkedin\.com)[^\s<>()\"']*", re.I)
_WEB_URL_RE = re.compile(r"https?://[^\s<>()\"']+", re.I)
_TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")

# Inline buttons: "⏹ Stop bot" lives on /help; tapping it opens a confirm card so a stray tap never kills the daemon.
STOP_BUTTON = {"text": "⏹ Stop bot", "callback_data": "ja:stop:0"}
STOP_CONFIRM_BUTTONS = [[
    {"text": "✅ Yes, stop the bot", "callback_data": "ja:stop:1"},
    {"text": "↩️ Cancel", "callback_data": "ja:cancel:0"},
]]
STOP_CONFIRM_TEXT = (
    "⏹ Stop the JobAuto bot?\n\n"
    "The daemon will exit and the supervisor will NOT restart it. It stops reading Telegram messages and the "
    "daily draft batch will not run until you launch JobAutoTelegramBot.cmd again."
)
# Set when the owner confirms "Stop bot" on Telegram: run_bot() exits with STOP_EXIT_CODE, the supervisor sees
# the stop flag / exit code and exits instead of restarting (unlike RELOAD_EXIT_CODE or a crash).
_STOP_EVENT = threading.Event()


def _stop_flag_path():
    from pathlib import Path
    from .config import REPO_ROOT
    return Path(REPO_ROOT) / "data" / "bot_stop.flag"


def request_stop() -> None:
    """Mark a Telegram-requested stop (in-memory event for this process + flag file the supervisor checks)."""
    _STOP_EVENT.set()
    try:
        p = _stop_flag_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(time.time()), encoding="utf-8")
    except Exception:  # noqa: BLE001
        log.debug("could not write bot stop flag", exc_info=True)


def stop_requested() -> bool:
    return _STOP_EVENT.is_set()


def clear_stop_request() -> None:
    _STOP_EVENT.clear()
    try:
        _stop_flag_path().unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


def stop_flag_set() -> bool:
    try:
        return _stop_flag_path().exists()
    except Exception:  # noqa: BLE001
        return False


def clear_stop_flag() -> None:
    try:
        _stop_flag_path().unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass

HELP_TEXT = (
    "🤖 JobAuto bot is ready.\n\n"
    "• Send me any LinkedIn post link (linkedin.com or lnkd.in) — I will read the post, write a custom email "
    "for it, and save it in your Gmail Drafts (resume PDF attached if the post asks for it), plus send you companion LinkedIn comment/DM text.\n"
    "• Send a careers-page or job-post link (any other http/https URL, e.g. https://www.supero.dev/careers/#interns) — "
    "I read the page, pick the role you linked to, follow its \"How to apply\" block (apply email, subject line, CV, "
    "screening questions) and save the application as a Gmail draft.\n"
    "• Tip: after a LinkedIn post link, add the role and work type: '<post-link> Backend Intern Remote Only' or "
    "'<post-link> Backend Intern Remote and Summer Only'. I use that exact role and ask for remote or remote+summer.\n"
    "• Same after /hr: '/hr <profile-link> Backend Intern Remote Only' or '/hr <profile-link> Backend Intern Remote and Summer Only'.\n"
    "• Or paste a full job post text here directly.\n"
    "• /run — start today's daily draft batch right now (10 startups × 2 people = up to 20 unique cold emails, plus Gmail job-alert internships if slots remain).\n"
    "• /today — today's list: which companies I wrote to and the one-line reason I picked each.\n"
    "• /list — show your recent Gmail drafts.\n"
    "• /stop — stop the bot daemon (or tap the ⏹ Stop bot button below). It stops reading Telegram and the daily batch won't run until you launch JobAutoTelegramBot.cmd again.\n"
    "• /fill <application-url> — I open the form in a visible browser, fill everything I know, and STOP before submit. You review and submit yourself. (Takes a minute; I'll message progress.)\n"
    "• /refer <job-url> [count] — LinkedIn referral outreach (dry-run): finds engineers CURRENTLY working at that job's company, senior engineers first.\n"
    "• /refer go <job-url> [count] — sends up to 25 connection requests ONE BY ONE to engineers only (senior engineers first, human pauses), then saves DM drafts for up to 5 existing 1st-degree connections. Review all DMs at http://127.0.0.1:8765/dm-review and open pre-filled chat tabs in small batches (nothing is sent from there). Needs you logged into LinkedIn in the Chrome window opened by start-jobauto-chrome.bat.\n"
    "• /referal <count> <career-page-link> (or /referral) — sends <count> connection requests ONE BY ONE for that job posting (e.g. /referal 10 https://atoz.amazon/en-us/jobs/job/10627794). Same LinkedIn rules as /refer go, no DM step.\n"
    "• /dashboard — opens your DM review dashboard (http://127.0.0.1:8765/dm-review): Ready to Message + Sent Requests, with Draft / Copy & Open LinkedIn buttons.\n"
    "• /hr <recruiter-profile-url or pasted profile text> — cold-email style outreach for a recruiter: reads their LinkedIn profile + latest post and company website, finds their email with the same finder waterfall, writes a personalized COLD EMAIL (same rules as every cold email) and saves it to Gmail Drafts (never sent).\n"
    "• /ref-sync [count] — draft DMs (saved to the dashboard, not sent) for up to 5 (or count) existing 1st-degree connections at the last job's company.\n\n"
    "Telegram only gets one-line receipts like 'Sent to the - [company, founder, website link]' — never the full email text.\n"
    "Initial emails are NEVER auto-sent: review in Gmail → Drafts at night and hit Send yourself.\n"
    "Follow-ups (Day 4 and Day 10 after the real send, configurable via FOLLOWUP_DAY_1 / FOLLOWUP_DAY_2) ARE sent automatically "
    "in-thread (30-50 words, after checking for replies/bounces/OOO). You get a one-line Telegram receipt for each.\n"
    "• /ref <job-url> — LinkedIn referral finder: opens your visible Chrome, fast-tracks 1st-degree connections at that company and queues PEC-first prospects (PEC alumni first). NOTHING is ever sent automatically — you click every Send. (CLI: jobauto refer <url> / ref-more / ref-queue; detect new acceptances with jobauto ref-sync.)\n"
    "• /ref-review — start the DM review dashboard on http://127.0.0.1:8765/dm-review (editable drafts, lint badges).\n"
    "• /ref-status — referral funnel + today's Connect count/cap (12/day, IST)."
)


def send_msg_fn(bot: TelegramBot):
    return lambda text: send_msg(bot, text)


def send_msg(bot: TelegramBot, text: str) -> None:
    bot.api("sendMessage", chat_id=bot.chat_id, text=(text or "")[:4000], disable_web_page_preview=True)


def send_help(bot: TelegramBot) -> None:
    """Send HELP_TEXT with the ⏹ Stop bot inline button (shown on /start, /help and the daily startup ping)."""
    bot.api("sendMessage", chat_id=bot.chat_id, text=HELP_TEXT[:4000],
            reply_markup={"inline_keyboard": [[STOP_BUTTON]]}, disable_web_page_preview=True)


def send_stop_confirm(bot: TelegramBot) -> None:
    """Confirmation card for stopping the bot (Yes, stop / Cancel)."""
    bot.api("sendMessage", chat_id=bot.chat_id, text=STOP_CONFIRM_TEXT,
            reply_markup={"inline_keyboard": STOP_CONFIRM_BUTTONS}, disable_web_page_preview=True)


def extract_linkedin_url(text: str) -> str:
    m = _LI_URL_RE.search(text or "")
    if not m:
        return ""
    return m.group(0).rstrip(".,;:!?)]}>")


def _fetch_linkedin_text(url: str, fetch_details_fn=None) -> tuple[str, str, str, list[str], str, str]:
    """Returns (clean_text, final_url, note, emails, company_hint, author_name)."""
    fn = fetch_details_fn or paste_mod.fetch_post_details
    details, note = fn(url)
    text = (details or {}).get("text") or ""
    final_url = (details or {}).get("url") or url
    emails = list((details or {}).get("emails") or [])
    comp = (details or {}).get("company") or ""
    author_name = (details or {}).get("author_name") or ""
    if len(text) < 250 or (note or "").startswith("partial:"):
        # Best-effort reader fallback for login-walled or thin pages
        try:
            r = http.get(f"https://r.jina.ai/{final_url}", timeout=25,
                         headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200 and len(r.text or "") > 250 and "authwall" not in r.text.lower():
                text = r.text[:6000]
                note = f"{note}; reader fallback"
        except Exception:  # noqa: BLE001
            pass
    return text, final_url, note, emails, comp, author_name


def _report_draft_result(lead_id, status, fallback_url, settings, db, bot: TelegramBot) -> str:
    from .review import ensure_gmail_draft
    row = db.get_lead(lead_id) if lead_id else None
    if row is None and fallback_url:
        row = db.find_by_source_url(fallback_url)
    if row is not None and row["status"] in DRAFT_PENDING_STATUSES and not row["review_blocked"]:
        ensure_gmail_draft(row["id"], settings, db)
        row = db.get_lead(row["id"])
    if row is not None and row["review_blocked"]:
        # Shared-linter hard errors survived the rewrite: keep the draft for review only, never promote it.
        audit = str(row["audit_summary"] or "").strip()
        send_msg(bot, f"⛔ Review-blocked draft for {row['company']} — hard linter errors survived the rewrite. "
                      f"NOT ready to send and NOT saved as a Gmail draft. Regenerate or fix it first."
                      + (f"\n\n{audit}" if audit else ""))
        return "review_blocked"
    if row is not None and row["status"] == "gmail_draft":
        # Compact one-line receipt only — never the full email text in Telegram
        send_msg(bot, compact_sent_line(row))
        audit = str(row["audit_summary"] or "").strip()
        if audit:
            send_msg(bot, audit)
        return "gmail_draft"
    if row is not None and "no recipient email found" in str(row["last_error"] or ""):
        who = str(row["contact_name"] or "").strip()
        author = f" ({who})" if who else ""
        send_msg(bot, f"🗑 Draft discarded for {row['company']} — no recipient email{author} was found after checking "
                      f"the posting, company site, careers page and every finder API (Hunter, Datagma, Snov, Tomba, "
                      f"SalesQL). A draft without a To: address can't be sent, so it was NOT saved to Gmail.")
        return "discarded_no_email"
    if status == "duplicate" or (row is not None and row["status"] == "duplicate"):
        send_msg(bot, "ℹ️ Looks like we already contacted or drafted this company recently (company cooldown). Not creating a duplicate.")
        return "duplicate"
    if status == "daily_cap":
        send_msg(bot, "ℹ️ Daily draft cap reached — try again tomorrow, or run with --force locally.")
        return status
    reason = (row["last_error"] if row else "") or status
    from . import eligibility
    modes_txt = ", ".join(sorted(eligibility.preferred_work_modes())) or "remote"
    send_msg(bot, f"⚠️ Skipped drafting this one.\nReason: {reason}\nLink: {fallback_url}\n\n"
                  f"(Rules enforced: preferred work modes = {modes_txt} (config job_search), no unpaid/equity-only, "
                  f"no scams/paid programs, non-senior fit.)")
    return status or "skipped"


def draft_from_linkedin_url(url: str, extra_note: str, settings, db, bot: TelegramBot, *,
                            gemini=None, enricher=None, profile=None,
                            fetch_details_fn=None, process_lead_fn=None) -> str:
    send_msg(bot, f"🔗 Reading your LinkedIn link and writing a custom email…\n{url}")
    text, final_url, note, emails, comp, author_name = _fetch_linkedin_text(url, fetch_details_fn)
    if len(text) < 120:
        send_msg(bot, "⚠️ Couldn't read the post text publicly (LinkedIn blocked anonymous fetch).\n"
                      "Just paste the full post text here in Telegram and I'll draft it right away.")
        return "fetch_failed"

    raw_post = text
    if extra_note.strip():
        text = f"{text}\n\n[Instructions from Bhavesh for this email]: {extra_note.strip()}"

    lead = paste_mod.build_lead_from_payload(
        url=final_url, text=text, company=comp, candidate_emails=emails, remote_hint=False)
    lead.source = "linkedin"
    lead.sources = "linkedin"
    lead.lane = "paste"
    lead.raw_post_text = raw_post
    # Separate the post from Bhavesh's instruction: target_role, work_mode_ask (asked as a question) + raw note.
    from .draft_rules import apply_user_instruction
    apply_user_instruction(lead, extra_note, raw_post_text=raw_post)
    if author_name:
        parts = author_name.split()
        lead.contact_name = author_name
        lead.contact_first = parts[0]
        lead.contact_last = parts[-1] if len(parts) > 1 else ""
    if comp.startswith("Emails:"):
        lead.company = "Unknown company"

    # Explicit user-requested link: allow drafts without an inline email (Gmail draft gets blank To: if none found)
    st = copy.copy(settings)
    st.paste_require_email = False
    st.auto_gmail_drafts = True
    st.send_mode = "draft"  # never auto-send from bot

    if gemini is None or enricher is None or profile is None:
        from .enrich import Enricher
        from .gemini import GeminiClient
        from .profile import load_profile
        gemini = gemini or GeminiClient(st)
        enricher = enricher or Enricher(st, db, gemini=gemini)
        profile = profile or load_profile()

    if process_lead_fn is None:
        from .pipeline import process_lead as process_lead_fn
    try:
        status = process_lead_fn(lead, st, db, gemini, enricher, profile,
                                 skip_cap=True, force=False, notify_fn=None)
    except Exception as e:  # noqa: BLE001
        log.exception("Telegram link draft failed")
        send_msg(bot, f"❌ Drafting failed with an internal error ({type(e).__name__}). Try again or paste the post text.")
        return "error"
    return _report_draft_result(getattr(lead, "id", None), status, lead.source_url or final_url, settings, db, bot)


def _fetch_web_page_lines(url: str) -> tuple[list[str], str, list[str]]:
    """Fetch a public careers page / job post and return (text lines, final URL, emails on the page)."""
    from .textutil import decode_cloudflare_emails, extract_emails, html_to_text_lines

    html = ""
    final_url = url
    try:
        r = http.session().get(url, timeout=20, allow_redirects=True, headers={
            "User-Agent": paste_mod.UA_BROWSER,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        })
        final_url = r.url or url
        if r.status_code == 200 and r.text:
            html = r.text
    except Exception as e:  # noqa: BLE001
        log.info("web page fetch failed: %s", type(e).__name__)
    if len(html) >= 400:
        decoded = decode_cloudflare_emails(html)
        lines = html_to_text_lines(decoded)
        if lines:
            return lines, final_url, list(dict.fromkeys(extract_emails(decoded)))
    # Reader fallback for JS-rendered / bot-protected pages
    try:
        jr = http.get(f"https://r.jina.ai/{url}", timeout=25,
                      headers={"User-Agent": "Mozilla/5.0", "X-Return-Format": "text"})
        if jr.status_code == 200 and len(jr.text or "") > 200:
            text = jr.text
            lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
            return lines, final_url, list(dict.fromkeys(extract_emails(text)))
    except Exception as e:  # noqa: BLE001
        log.info("web page reader fallback failed: %s", type(e).__name__)
    return [], final_url, []


def web_lead_from_page(url: str, lines: list[str], emails: list[str], extra_note: str = "",
                       final_url: str = ""):
    """Build a paste-lane lead from a careers-page / job-post URL.

    The page is sliced to the role the user linked to (URL fragment like #interns, path or the note he typed;
    otherwise the entry-level role), plus the page's shared "How to apply" block (apply email, subject line,
    requested CV, screening questions). The role block stays in front of the "--- careers page ---" marker so
    policy checks (remote / India-eligible) judge the linked role, not other roles listed on the same page.
    """
    from urllib.parse import urlparse

    from .jobpost import slice_careers_page
    from .textutil import is_blocked_domain, normalize_domain

    parsed = urlparse(url or "")
    hint = " ".join(p for p in (parsed.fragment or "", parsed.path or "", extra_note or "") if p)
    sl = slice_careers_page(lines, hint=hint)
    role_text = sl.get("role_text") or ""
    apply_text = sl.get("apply_text") or ""
    raw_text = role_text
    if apply_text:
        raw_text = role_text.rstrip() + "\n\n--- careers page ---\n" + apply_text
    raw_post = raw_text
    if extra_note.strip():
        raw_text = raw_text.rstrip() + f"\n\n[Instructions from Bhavesh for this email]: {extra_note.strip()}"

    dom = normalize_domain(url)
    if dom and is_blocked_domain(dom):
        dom = ""
    lead = paste_mod.build_lead_from_payload(
        url="", text=raw_text, domain=dom, candidate_emails=emails, remote_hint=False)
    lead.source = "paste"
    lead.sources = "paste"
    lead.lane = "paste"
    lead.source_url = final_url or url
    lead.raw_post_text = raw_post
    from .draft_rules import apply_user_instruction
    apply_user_instruction(lead, extra_note, raw_post_text=raw_post)
    role = (sl.get("role") or "").strip()
    if role and not getattr(lead, "requested_role", "") and (not lead.role or lead.role == "Remote internship (post)"):
        lead.role = role[:90]
    return lead


def draft_from_web_url(url: str, extra_note: str, settings, db, bot: TelegramBot, *,
                       gemini=None, enricher=None, profile=None,
                       fetch_lines_fn=None, process_lead_fn=None) -> str:
    send_msg(bot, f"🔗 Reading the job page and writing a custom application email…\n{url}")
    lines, final_url, emails = (fetch_lines_fn or _fetch_web_page_lines)(url)
    if len("\n".join(lines)) < 120:
        send_msg(bot, "⚠️ Couldn't read that page (blocked, login-walled or empty).\n"
                      "Just copy the role text from the page and paste it here — I'll draft it right away.")
        return "fetch_failed"

    lead = web_lead_from_page(url, lines, emails, extra_note, final_url=final_url)
    st = copy.copy(settings)
    st.paste_require_email = False
    st.auto_gmail_drafts = True
    st.send_mode = "draft"  # never auto-send from bot

    if gemini is None or enricher is None or profile is None:
        from .enrich import Enricher
        from .gemini import GeminiClient
        from .profile import load_profile
        gemini = gemini or GeminiClient(st)
        enricher = enricher or Enricher(st, db, gemini=gemini)
        profile = profile or load_profile()

    if process_lead_fn is None:
        from .pipeline import process_lead as process_lead_fn
    try:
        status = process_lead_fn(lead, st, db, gemini, enricher, profile,
                                 skip_cap=True, force=False, notify_fn=None)
    except Exception as e:  # noqa: BLE001
        log.exception("web page draft failed")
        send_msg(bot, f"❌ Drafting failed with an internal error ({type(e).__name__}). "
                      f"Try again or paste the post text.")
        return "error"
    return _report_draft_result(getattr(lead, "id", None), status, lead.source_url or final_url, settings, db, bot)


def _parse_refer_args(rest: str, default_connect: int = 25, default_dm: int = 5) -> tuple[str, int, int, bool]:
    """Parse `/refer [go] <url> [count] [dm=N]` tokens -> (url, connect, dm, apply)."""
    url, connect, dm, apply = "", default_connect, default_dm, False
    for tok in (rest or "").split():
        tl = tok.lower()
        if tl in ("go", "send", "apply", "--apply"):
            apply = True
        elif tl.startswith(("http://", "https://")):
            url = tok.rstrip(".,;:!?)]}>")
        elif tl.startswith("dm="):
            try:
                dm = max(0, int(tl[3:]))
            except ValueError:
                pass
        elif tl.isdigit():
            connect = max(0, int(tl))
    return url, connect, dm, apply


def _handle_refer(low: str, rest: str, db, bot: TelegramBot, settings=None) -> str:
    from .linkedin_outreach import DM_REVIEW_URL, format_summary, run_outreach, sync_accepted_dms
    if low in ("/ref-sync",):
        url, connect, dm, _ = _parse_refer_args(rest, default_connect=0, default_dm=5)
        send_msg(bot, "💬 Scanning for 1st-degree connections at that company and drafting DMs (typed, never sent)…")
        try:
            res = sync_accepted_dms(url, dm=dm, apply=True, db=db, notify=send_msg_fn(bot))
        except Exception as e:  # noqa: BLE001
            log.exception("/ref-sync failed")
            send_msg(bot, f"❌ LinkedIn DM drafting hit an error ({type(e).__name__}): {e}")
            return "ref-sync"
        send_msg(bot, format_summary(res))
        if res.get("status") == "login_required":
            send_msg(bot, "👉 Open the Chrome window started by start-jobauto-chrome.bat, sign in to LinkedIn, then resend the command.")
        return "ref-sync"

    is_referal = low in ("/referal", "/referral")
    if is_referal:
        # /referal <count> <career-page-link> -> live run: send <count> connection requests one by one, no DM step
        url, connect, dm, _apply = _parse_refer_args(rest, default_connect=10, default_dm=0)
        apply = True
        cmd = "referal"
    else:
        url, connect, dm, apply = _parse_refer_args(rest)
        cmd = "refer"
    if low == "/refer-send":
        apply = True
    if not url:
        if is_referal:
            send_msg(bot, "Usage: /referal <count> <career-page-link>\n"
                          "Example: /referal 10 https://atoz.amazon/en-us/jobs/job/10627794\n"
                          "Sends <count> connection requests one by one to engineers at that job's company (no DM step).")
        else:
            send_msg(bot, "Usage:\n"
                          "• /refer <job-url> [count] — dry-run: lists people CURRENTLY at that company, senior posts first.\n"
                          "• /refer go <job-url> [count] — sends up to 25 connection requests one by one, then drafts DMs to up to 5 existing 1st-degree connections.\n"
                          "• /referal <count> <career-page-link> — sends <count> connection requests one by one for that job posting.\n"
                          "• /ref-sync [count] — draft DMs to existing connections for the last job.\n"
                          "Example: /referal 10 https://atoz.amazon/en-us/jobs/job/10627794")
        return cmd
    mode = "APPLY — sending requests one by one" if apply else "dry-run — nothing will be sent"
    send_msg(bot, f"🔎 LinkedIn referral outreach for {url}\nMode: {mode}\nLooking up people currently at that company (senior first)…")
    try:
        res = run_outreach(url, connect=connect, dm=dm, apply=apply, db=db, notify=send_msg_fn(bot))
    except Exception as e:  # noqa: BLE001
        log.exception("/refer failed")
        send_msg(bot, f"❌ LinkedIn outreach hit an error ({type(e).__name__}): {e}")
        return cmd
    send_msg(bot, format_summary(res))
    if res.get("status") == "login_required":
        send_msg(bot, "👉 Open the Chrome window started by start-jobauto-chrome.bat, sign in to LinkedIn, then resend the command.")
    if is_referal and res.get("apply") and (res.get("dm_drafted") or 0) > 0:
        send_msg(bot, f"📝 DMs saved to {DM_REVIEW_URL}")
    return cmd


def _handle_dashboard(bot: TelegramBot, open_url_fn=None) -> str:
    from .linkedin_outreach import DM_REVIEW_URL
    opened = False
    if open_url_fn is not None:
        try:
            open_url_fn(DM_REVIEW_URL)
            opened = True
        except Exception:  # noqa: BLE001
            opened = False
    else:
        try:
            import webbrowser
            opened = bool(webbrowser.open(DM_REVIEW_URL))
        except Exception:  # noqa: BLE001
            opened = False
    send_msg(bot, f"🖥 DM review dashboard: {DM_REVIEW_URL}\n"
                  + ("Opened it in your browser — Ready to Message is on top, Sent Requests (Cannot DM Yet) below."
                     if opened else "Open it in your browser (the bot daemon serves it on port 8765)."))
    return "dashboard"


def _parse_hr_request(rest: str, fallback_role: str = "") -> tuple[str, str, str]:
    """Split `/hr <profile-url-or-text> [Role title] [Remote Only|Remote and Summer Only|Summer Only]`.
    Returns (target, role, intern_mode)."""
    from .draft_rules import parse_role_mode_request
    from .linkedin_outreach import extract_linkedin_profile_url
    text = (rest or "").strip()
    url = extract_linkedin_profile_url(text)
    if not url:
        m = _WEB_URL_RE.search(text)
        if m:
            url = m.group(0).rstrip(".,;:!?)]}>\"'")
    if url:
        note = (text[:text.find(url)] + " " + text[text.find(url) + len(url):]).strip()
        role, mode = parse_role_mode_request(note)
        return url, (role or (fallback_role or "").strip()), mode
    return text, (fallback_role or "").strip(), ""


def _handle_hr(arg: str, settings, db, bot: TelegramBot, **deps) -> str:
    from .draft_rules import MODEL_MODE_LABELS
    from .linkedin_outreach import hr_outreach
    if not arg.strip():
        send_msg(bot, "Usage: /hr <recruiter LinkedIn profile URL or pasted profile text> [Role title] [Remote Only | Remote and Summer Only | Summer Only]\n"
                      "Example: /hr https://www.linkedin.com/in/some-recruiter/ Backend Intern Remote Only\n"
                      "Or: /hr https://www.linkedin.com/in/some-recruiter/ Backend Intern Remote and Summer Only\n"
                      "I read their profile + latest post + company website, find their email like the cold-email lane, "
                      "write a personalized COLD EMAIL (same rules as every cold email) and save it to Gmail Drafts "
                      "(never sent).")
        return "hr"
    target, req_role, req_mode = _parse_hr_request(arg, deps.get("role_hint") or "")
    role_hint = req_role or (deps.get("role_hint") or "")
    if req_role or req_mode:
        send_msg(bot, f"🎯 Target: {req_role or 'auto role'} | Work type: "
                      f"{MODEL_MODE_LABELS.get(req_mode, req_mode) if req_mode else 'auto'}")
    send_msg(bot, "🔎 Reading the recruiter profile, their latest post and the company website — finding their email "
                  "and writing a personalized cold email…")
    try:
        res = hr_outreach(target, db=db, settings=settings, notify=send_msg_fn(bot),
                          page=deps.get("page"), session=deps.get("session"),
                          role_hint=role_hint, intern_mode=req_mode,
                          dry_run=bool(deps.get("dry_run")), open_browser=deps.get("open_browser", True))
    except Exception as e:  # noqa: BLE001
        log.exception("/hr failed")
        send_msg(bot, f"❌ /hr hit an error ({type(e).__name__}): {e}")
        return "hr"
    if res.get("status") != "ok":
        lines = res.get("lines") or ["Could not process that recruiter profile."]
        send_msg(bot, "\n".join(lines))
        return "hr"
    # /hr emails live in Gmail Drafts (review + send there). Telegram only gets a short status —
    # never the subject/body of the email itself.
    lines = [f"👤 {res.get('name') or 'Recruiter'}" + (f" — {res.get('headline')}" if res.get("headline") else "")]
    comp = res.get("company") or ""
    if comp or res.get("domain"):
        lines.append(f"🏢 {comp or res.get('domain')}" + (f" ({res.get('domain')})" if res.get("domain") else ""))
    if res.get("email"):
        lines.append(f"📧 {res['email']} ({res.get('email_status') or 'unverified'}"
                     + (f", {res['email_provider']}" if res.get("email_provider") else "") + ")")
    else:
        lines.append("📧 Email: not found — nothing saved to Gmail (no To: address).")
    if res.get("role"):
        lines.append(f"🎯 Role: {res['role']} ({res.get('role_kind')})")
    if res.get("gmail_draft"):
        lines.append(f"✅ Saved to Gmail → Drafts (lead #{res.get('lead_id')}) — open Gmail Drafts to review and hit Send yourself.")
    elif res.get("body"):
        lines.append(f"📝 Draft kept in the approval queue (lead #{res.get('lead_id') or '?'}) — not saved to Gmail Drafts.")
    send_msg(bot, "\n".join(lines))
    return "hr"


def handle_text_message(text: str, settings, db, bot: TelegramBot, **deps) -> str:
    t = (text or "").strip()
    if not t:
        return "empty"
    low = t.lower().split()[0].split("@")[0]
    if low in ("/start", "/help"):
        send_help(bot)
        return "help"
    if low == "/stop":
        send_stop_confirm(bot)
        return "stop_confirm"
    if low == "/list":
        rows = db.list_leads(status="gmail_draft", limit=10)
        lines = ["Recent Gmail drafts (NOT sent — open Gmail → Drafts):"] + (
            [f"#{r['id']} {r['company']} — {r['subject']} (track={r['resume_track']})" for r in rows] if rows else ["none yet"])
        send_msg(bot, "\n".join(lines))
        return "list"
    if low == "/today":
        txt = daily_company_list_text(db.today_cold_drafted_rows())
        send_msg(bot, txt or "No cold-outreach drafts yet today.")
        return "today"
    if low == "/run":
        send_msg(bot, "⏳ Starting your daily draft batch now (cold startups: 10 companies × 2 people = up to 20 unique emails, "
                      "plus Gmail job-alert internships if slots remain). I'll send one short line per email and today's company list…")
        res = run_auto_draft_batch(settings, db, run_cold=True, send_notifications=True)
        send_msg(bot, f"🏁 Batch finished — {res.get('gmail_drafts_created', 0)} new Gmail draft(s) saved. Check Gmail → Drafts.")
        return "run"

    if low in ("fill", "/fill", "/resume") and len(t.split(maxsplit=1)) == 1:
        # Resume the paused autofill run after the user signed in / finished a human step.
        last_url, last_run = "", ""
        try:
            last_url = str(db.kv_get("autofill:last_url", "") or "").strip()
            last_run = str(db.kv_get("autofill:last_run", "") or "").strip()
        except Exception:  # noqa: BLE001
            pass
        if not last_url or not last_run.isdigit():
            if low == "/fill":
                send_msg(bot, "Usage: /fill <application-url> — e.g. /fill https://boards.greenhouse.io/acme/jobs/12345")
            else:
                send_msg(bot, "No paused form to resume. Send /fill <application-url> to start a new one.")
            return "fill"
        send_msg(bot, f"▶️ Continuing the paused form on {last_url[:110]} — filling the next pages and stopping before submit.")
        try:
            from .autofill.runner import run_fill
            from .autofill.telegram_cards import send_result_card
            result = run_fill(last_url, db=db, notify=send_msg_fn(bot), wait_human=False,
                              run_id=int(last_run), resume_run=True)
            send_result_card(bot, result)
        except Exception as e:  # noqa: BLE001
            log.exception("resume /fill failed")
            send_msg(bot, f"❌ Autofill resume failed ({type(e).__name__}). Browser may still be open — take a look.")
        return "fill"
    # Referral finder (PEC-first, assist-only): `/ref <job-url> [--company X] [--role Y] [--job-id Z]`.
    # Also reachable as `/refer <job-url> --flags…`; bare `/refer …` without flags stays the outreach dry-run below.
    if low == "/ref" or low.startswith("/ref ") or ((low == "/refer" or low.startswith("/refer ")) and "--" in t):
        parts = t.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg:
            send_msg(bot, "Usage: /ref <job-url> [--company X] [--role Y] [--job-id Z] — e.g. /ref https://boards.greenhouse.io/acme/jobs/5123456")
            return "refer_usage"
        return telegram_flow.refer_from_telegram(arg, settings, db, bot, **deps)
    if low == "/ref-review":
        return telegram_flow.handle_ref_callback({"id": "review", "data": "ref:review:0"}, settings, db, bot)
    if low == "/ref-status":
        send_msg(bot, telegram_flow.ref_status_text(db, settings))
        return "ref_status"

    if low == "/fill" or low.startswith("/fill "):
        parts = t.split(maxsplit=1)
        url = parts[1].strip() if len(parts) > 1 else ""
        if not url.startswith(("http://", "https://")):
            send_msg(bot, "Usage: /fill <application-url> — e.g. /fill https://boards.greenhouse.io/acme/jobs/12345")
            return "fill"
        send_msg(bot, f"🤖 Opening {url[:120]} in a browser now — I'll fill what I know and STOP before submit. Watch for the review badge.")
        try:
            from .autofill.runner import run_fill
            from .autofill.telegram_cards import send_result_card
            result = run_fill(url, db=db, notify=send_msg_fn(bot), wait_human=False)
            send_result_card(bot, result)
            if result.status == "paused_human":
                send_msg(bot, "🔐 If the page asks you to sign in: sign in in the browser window, then send 'fill' here on Telegram. I will continue from the same page and still never submit.")
        except Exception as e:  # noqa: BLE001
            log.exception("/fill failed")
            send_msg(bot, f"❌ Autofill hit an error ({type(e).__name__}). Browser may still be open — take a look.")
        return "fill"

    if low == "/dashboard":
        return _handle_dashboard(bot, open_url_fn=deps.get("open_url_fn"))

    if low == "/hr" or low.startswith("/hr "):
        parts = t.split(maxsplit=1)
        rest = parts[1].strip() if len(parts) > 1 else ""
        return _handle_hr(rest, settings, db, bot, **deps)

    if low in ("/refer", "/refer-send", "/ref-sync", "/referal", "/referral") or low.startswith(
            ("/refer ", "/refer-send ", "/ref-sync ", "/referal ", "/referral ")):
        parts = t.split(maxsplit=1)
        rest = parts[1].strip() if len(parts) > 1 else ""
        return _handle_refer(low, rest, db, bot, settings=settings)

    url = extract_linkedin_url(t)
    if url:
        extra = (t[:t.find(url)] + " " + t[t.find(url) + len(url):]).strip()
        return draft_from_linkedin_url(url, extra, settings, db, bot, **deps)

    # A careers-page / job-post link (not LinkedIn): read the page and draft from the role the user linked to.
    # Only when the message is basically just the link (+ a short note); a pasted post that merely contains a
    # link keeps going down the paste lane below.
    m_web = _WEB_URL_RE.search(t)
    if m_web and "\n" not in t.strip():
        wurl = m_web.group(0).rstrip(".,;:!?)]}>")
        rest = (t[:m_web.start()] + " " + t[m_web.end():]).strip()
        if len(rest) < 80:
            return draft_from_web_url(wurl, rest, settings, db, bot, **deps)

    if len(t) >= 40:
        from .draft_rules import apply_user_instruction, split_post_and_instruction
        from .enrich import Enricher
        from .gemini import GeminiClient
        from .profile import load_profile
        st = copy.copy(settings)
        st.paste_require_email = False
        st.auto_gmail_drafts = True
        st.send_mode = "draft"
        # Separate the pasted post from Bhavesh's own instruction (e.g. a trailing "ask them for remote AI
        # intern available" line): the post is judged as data, the instruction as a high-priority user override.
        post_text, instruction = split_post_and_instruction(t)
        lead, note = collect_paste_text(post_text)
        lead.raw_post_text = post_text
        lead.lane = "paste"
        apply_user_instruction(lead, instruction, raw_post_text=post_text)
        send_msg(bot, "📝 Got your pasted post — drafting an email and saving to Gmail Drafts…")
        gemini = deps.get("gemini") or GeminiClient(st)
        enricher = deps.get("enricher") or Enricher(st, db, gemini=gemini)
        profile = deps.get("profile") or load_profile()
        from .pipeline import process_lead
        pfn = deps.get("process_lead_fn") or process_lead
        try:
            status = pfn(lead, st, db, gemini, enricher, profile, skip_cap=True, force=False, notify_fn=None)
        except Exception as e:  # noqa: BLE001
            log.exception("paste text draft failed")
            send_msg(bot, f"❌ Drafting failed ({type(e).__name__}).")
            return "error"
        return _report_draft_result(getattr(lead, "id", None), status, "", settings, db, bot)

    send_msg(bot, "Send a LinkedIn link (linkedin.com or lnkd.in) or paste the full post text (40+ characters).\nType /help for options.")
    return "ignored"


def handle_callback_query(cq: dict, settings, db, bot: TelegramBot, msg_id=None) -> str:
    """Route `ja:<verb>:<run_id>` inline-keyboard callbacks (owner-chat only; caller checks)."""
    data = str(cq.get("data") or "")
    try:
        kind, verb, ident = data.split(":", 2)
        run_id = int(ident)
    except Exception:
        bot.answer(cq.get("id", ""), "unrecognized button")
        return "ignored"
    if kind == "ref":
        return telegram_flow.handle_ref_callback(cq, settings, db, bot, msg_id)
    if kind != "ja":
        bot.answer(cq.get("id", ""), "unrecognized button")
        return "ignored"
    if verb == "stop":
        if str(ident) != "1":
            # First tap (⏹ Stop bot button on /help): ask for confirmation — never stop on a stray tap.
            bot.answer(cq.get("id", ""), "Confirm below to stop the bot")
            send_stop_confirm(bot)
            return "stop_confirm"
        request_stop()
        bot.answer(cq.get("id", ""), "Stopping the bot…")
        if msg_id:
            try:
                bot.edit(msg_id, "🛑 Bot stopped. It will not read Telegram or run the daily batch until you launch "
                                 "JobAutoTelegramBot.cmd again.", reply_markup={"inline_keyboard": []})
            except Exception:  # noqa: BLE001
                pass
        log.info("stop requested from Telegram — daemon exiting")
        return "stop"
    if verb == "cancel":
        bot.answer(cq.get("id", ""), "Cancelled")
        if msg_id:
            try:
                bot.edit(msg_id, "▶️ Cancelled — the bot is still running.", reply_markup={"inline_keyboard": []})
            except Exception:  # noqa: BLE001
                pass
        return "stop_cancelled"
    if verb == "mark":
        from .autofill.telegram_cards import mark_applied
        ok = mark_applied(db, run_id)
        bot.answer(cq.get("id", ""), "Marked Applied ✓" if ok else "Could not update the run")
        if ok and msg_id:
            try:
                bot.edit(msg_id, f"✅ Applied (run #{run_id}) — status updated in SQLite.")
            except Exception:  # noqa: BLE001
                pass
        return "mark_applied"
    if verb == "fill":
        try:
            row = db.conn.execute("SELECT url FROM autofill_runs WHERE id=?", (run_id,)).fetchone()
        except Exception:  # noqa: BLE001
            row = None
        url = (row["url"] if row else "") or ""
        if not url.startswith(("http://", "https://")):
            bot.answer(cq.get("id", ""), "That apply link is missing — paste the URL with /fill <url>")
            return "fill_missing"
        bot.answer(cq.get("id", ""), "Opening the form now — watch for the review badge…")
        try:
            from .autofill.runner import run_fill
            from .autofill.telegram_cards import send_result_card
            result = run_fill(url, db=db, notify=send_msg_fn(bot), wait_human=False, run_id=run_id)
            send_result_card(bot, result)
        except Exception as e:  # noqa: BLE001
            log.exception("tap-to-fill failed")
            try:
                db.conn.execute("UPDATE autofill_runs SET status='failed', error=?, updated_at=(SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')) WHERE id=?",
                                (f"{type(e).__name__}", run_id))
                db.conn.commit()
            except Exception:  # noqa: BLE001
                pass
            send_msg(bot, f"❌ Could not fill that form ({type(e).__name__}). Browser may be open — check it.")
        return "fill"
    bot.answer(cq.get("id", ""), "unknown autofill action")
    return "ignored"


def _scheduled_daily_batch(settings, db) -> None:
    """The long daily batch (tens of minutes when LLM providers are degraded). Sends its own Telegram messages."""
    try:
        run_auto_draft_batch(settings, db, run_cold=True, send_notifications=True)
        try:
            from .followups import maybe_auto_send_followups
            maybe_auto_send_followups(settings, db, force=True)
        except Exception:  # noqa: BLE001
            log.exception("scheduled follow-up pass failed")
    except Exception as e:  # noqa: BLE001
        log.exception("scheduled daily batch failed")
        if settings.telegram_bot_token and settings.telegram_chat_id:
            try:
                TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id).send_text(
                    f"⚠️ Scheduled daily draft batch hit an error ({type(e).__name__}). Send /run on Telegram to retry.")
            except Exception:  # noqa: BLE001
                pass


def maybe_run_scheduled_daily(settings, db, now: datetime | None = None, background: bool = False) -> bool:
    """Run today's daily batch once after AUTO_DRAFT_TIME.

    background=True (used by the bot daemon): the batch runs in a worker thread with its OWN Database
    connection so the Telegram poll loop keeps answering messages/commands while the batch is running.
    """
    target = (getattr(settings, "auto_draft_time", "20:30") or "20:30").strip()
    if not _TIME_RE.match(target):
        return False
    hh, mm = target.split(":")
    target_norm = f"{int(hh):02d}:{int(mm):02d}"
    now = now or datetime.now()
    if now.strftime("%H:%M") < target_norm:
        return False
    today = now.strftime("%Y-%m-%d")
    if db.kv_get("bot:last_daily_run", "") == today:
        return False
    db.kv_set("bot:last_daily_run", today)  # stamp first so restarts/crashes don't re-run same day
    if background:
        import threading
        path = getattr(db, "path", "") or ""
        log.info("running scheduled daily auto-draft batch in background (trigger >= %s)", target_norm)

        def _worker():
            bg_db = None
            try:
                if path and path != ":memory:":
                    from .db import Database
                    bg_db = Database(path)
                    _scheduled_daily_batch(settings, bg_db)
                else:
                    _scheduled_daily_batch(settings, db)
            except Exception:  # noqa: BLE001
                log.exception("scheduled daily background worker failed")
            finally:
                if bg_db is not None:
                    try:
                        bg_db.close()
                    except Exception:  # noqa: BLE001
                        pass

        threading.Thread(target=_worker, name="scheduled-daily", daemon=True).start()
        return True
    log.info("running scheduled daily auto-draft batch (trigger >= %s)", target_norm)
    _scheduled_daily_batch(settings, db)
    return True


# ---------------------------------------------------------------------------
# auto-reload: the daemon always runs the newest code (even when it was autostarted)
# ---------------------------------------------------------------------------
_WATCH_GLOBS = ("src/jobautomation/**/*.py", "config/*.yaml")
_ENV_DROP_ON_RESTART = (
    "NODE_OPTIONS", "NODE_PATH", "CODEBUDDY_SESSION_ID", "CLAUDE_SESSION_ID",
    "CODEBUDDY_SAFE_DELETE_ENABLED", "CODEBUDDY_SAFE_DELETE_SANDBOX", "CODEBUDDY_BROKERED_FS_HOOK_ENABLED",
)


def _code_fingerprint(root=None) -> str:
    """Fingerprint of all bot source/config files (path + mtime + size); changes whenever the code is updated."""
    import hashlib
    from pathlib import Path
    from .config import REPO_ROOT
    base = Path(root or REPO_ROOT)
    h = hashlib.sha1()
    for pat in _WATCH_GLOBS:
        for p in sorted(base.glob(pat)):
            if "__pycache__" in p.parts or not p.is_file():
                continue
            try:
                st = p.stat()
                h.update(f"{p.relative_to(base).as_posix()}|{st.st_mtime_ns}|{st.st_size}\n".encode("utf-8"))
            except OSError:
                continue
    return h.hexdigest()


def _auto_reload_enabled() -> bool:
    import os
    return str(os.environ.get("BOT_AUTO_RELOAD", "1")).strip().lower() not in ("0", "false", "no", "off")


# Exit code returned by run_bot when the source/config changed: the supervisor process then starts a fresh
# `jobauto bot --child` interpreter (newest code). Never use os.execv here — on Windows the CRT joins argv
# with spaces and the venv pythonw path contains spaces, so execv dies silently and the daemon vanishes.
RELOAD_EXIT_CODE = 42
# Exit code returned by run_bot when the owner pressed "Stop bot" / sent /stop on Telegram: the supervisor
# exits instead of restarting (it also checks data/bot_stop.flag, because the pythonw redirector can mask the
# child's exit code with 0).
STOP_EXIT_CODE = 43


def run_bot(settings, db, *, bot: TelegramBot | None = None, poll_timeout: int = 25,
            max_cycles: int | None = None) -> int:
    bot = bot or TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id)
    if not bot.available:
        raise RuntimeError("Telegram bot token / chat_id missing — check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")

    saved_offset = db.kv_get("telegram_bot:offset", "")
    offset: int | None = int(saved_offset) if saved_offset.isdigit() else None
    if offset is None:
        # Very first run: skip any pre-existing backlog so old messages never trigger drafts
        try:
            u0 = bot.get_updates(-1, timeout=0)
            if u0:
                offset = int(max(u["update_id"] for u in u0)) + 1
                db.kv_set("telegram_bot:offset", str(offset))
        except Exception:  # noqa: BLE001
            pass

    log.info("jobauto bot daemon started (offset=%s, daily batch time=%s, allowed chat=%s)",
             offset, settings.auto_draft_time, settings.telegram_chat_id)
    # Local DM review dashboard (http://127.0.0.1:8765/dm-review) runs alongside the bot (best effort).
    srv = None
    try:
        import threading
        from .dm_review import make_server
        srv = make_server(getattr(db, "path", "") or "", port=8765)
        threading.Thread(target=srv.serve_forever, name="dm-review", daemon=True).start()
        log.info("DM review dashboard on http://127.0.0.1:8765/dm-review")
    except Exception as e:  # noqa: BLE001
        log.info("DM review dashboard not started (%s) — run: jobauto dm-review", e)
    # Auto-reload: if the source/config files change while the daemon is running (e.g. a new build was
    # pulled/deployed), spawn a fresh daemon with the new code and exit this one so the lock is released.
    auto_reload = _auto_reload_enabled()
    code_fp = _code_fingerprint()
    log.info("auto-reload %s (fingerprint %s)", "enabled" if auto_reload else "disabled", code_fp[:10])
    # One short startup confirmation per calendar day
    from datetime import date
    today_s = date.today().isoformat()
    if db.kv_get("bot:last_start_ping", "") != today_s:
        db.kv_set("bot:last_start_ping", today_s)
        send_help(bot)

    def _shutdown() -> None:
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass

    cycles = 0
    poll_failures = 0
    while True:
        if stop_requested():
            log.info("stop requested from Telegram — closing daemon (exit code %s)", STOP_EXIT_CODE)
            _shutdown()
            return STOP_EXIT_CODE
        if max_cycles is not None and cycles >= max_cycles:
            return cycles
        cycles += 1
        if auto_reload:
            try:
                fp = _code_fingerprint()
                if fp != code_fp:
                    log.info("source code changed — restarting bot daemon with the new code")
                    _shutdown()
                    return RELOAD_EXIT_CODE   # supervisor starts a fresh interpreter with the new code
            except Exception:  # noqa: BLE001
                log.debug("code fingerprint check failed", exc_info=True)
        try:
            # Background thread + own DB connection: the batch can take many minutes (LLM retries) and
            # must never block the Telegram poll loop — commands/messages keep working while it runs.
            maybe_run_scheduled_daily(settings, db, background=True)
        except Exception:  # noqa: BLE001
            log.exception("schedule check failed")
        try:
            from .autofill.telegram_cards import maybe_send_apply_cards
            maybe_send_apply_cards(settings, db, bot, limit=3)
        except Exception:  # noqa: BLE001
            log.debug("apply-manually autofill cards skipped", exc_info=True)
        try:
            from .followups import maybe_auto_send_followups
            fu_out = maybe_auto_send_followups(settings, db)
            if fu_out and fu_out.get("sent"):
                log.info("auto-sent %d follow-up(s)", fu_out["sent"])
        except Exception:  # noqa: BLE001
            log.exception("periodic follow-up check failed")
        try:
            updates = bot.get_updates(offset, timeout=poll_timeout)
            poll_failures = 0
        except Exception as e:  # noqa: BLE001 — transient network failures only; bounded backoff
            poll_failures = min(poll_failures + 1, 6)
            backoff = min(60.0, 5.0 * (2 ** (poll_failures - 1)))  # 5,10,20,40,60,60
            log.warning("getUpdates failed (%s) — retrying in %.0fs (consecutive failure %d)",
                        type(e).__name__, backoff, poll_failures)
            time.sleep(backoff)
            continue
        for upd in updates or []:
            offset = int(upd["update_id"]) + 1
            # Persist the offset BEFORE handling. `/run` blocks the loop for the whole daily batch
            # (tens of minutes); if the daemon is restarted mid-batch, an offset saved only afterwards
            # would replay the same `/run` update and start the batch again (the "Starting your daily
            # draft batch now" message sent three times). Advancing first makes every update processed once.
            try:
                db.kv_set("telegram_bot:offset", str(offset))
            except Exception:  # noqa: BLE001
                pass
            try:
                if "callback_query" in upd:
                    cq = upd["callback_query"]
                    msg = cq.get("message") or {}
                    chat_id = str((msg.get("chat") or {}).get("id") or "")
                    data = str(cq.get("data") or "")
                    msg_id = msg.get("message_id")
                    if not chat_id or chat_id != str(settings.telegram_chat_id):
                        log.info("ignoring callback from non-owner chat_id=%s", chat_id)
                    else:
                        handle_callback_query(cq, settings, db, bot, msg_id)
                else:
                    msg = upd.get("message") or {}
                    chat_id = str((msg.get("chat") or {}).get("id") or "")
                    if not chat_id or chat_id != str(settings.telegram_chat_id):
                        log.info("ignoring message from non-owner chat_id=%s", chat_id)
                    else:
                        text = msg.get("text") or ""
                        if text:
                            handle_text_message(text, settings, db, bot)
            except Exception as e:  # noqa: BLE001
                log.exception("update handling failed")
                try:
                    send_msg(bot, f"⚠️ Could not process that message ({type(e).__name__}). Please try again.")
                except Exception:  # noqa: BLE001
                    pass
            finally:
                # Kept as a safety net (offset was already persisted before handling above).
                try:
                    db.kv_set("telegram_bot:offset", str(offset))
                except Exception:  # noqa: BLE001
                    pass
            if stop_requested():
                break   # loop top exits the daemon with STOP_EXIT_CODE
