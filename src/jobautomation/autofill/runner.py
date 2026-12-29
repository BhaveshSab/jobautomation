"""Run orchestrator: open -> landing -> perceive/map/qa/act/verify -> overlay -> handoff.

NEVER submits anything. The browser is left open; the guard is released only
AFTER the review overlay is injected and control passes to the human.
"""
from __future__ import annotations

import json
import logging
import sys
import urllib.parse
import re
from dataclasses import dataclass, field

from ..db import utcnow
from . import actor, detect, landing, mapper, perceiver, qa_writer, verifier
from .env import AutofillConfig

log = logging.getLogger("jobauto.autofill.runner")


@dataclass
class RunResult:
    run_id: int | None
    url: str
    domain: str
    job_id: str
    status: str                    # landing|filling|paused_human|ready_for_review|submitted|failed|dry_run
    filled: int = 0
    needs_review: int = 0
    attention: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    dry_run_actions: list = field(default_factory=list)
    page_errors: list = field(default_factory=list)
    jd_excerpt: str = ""
    landing_rounds: int = 0
    note: str = ""
    qa_lint_warnings: list = field(default_factory=list)
    error: str = ""
    browser_session: object = None  # set for tests/debug; None when close_browser=True

    @property
    def needs_human_labels(self) -> list[str]:
        return [a.get("label") or a.get("ja_id") for a in self.attention]



def _valid_url(url: str) -> tuple[bool, str]:
    try:
        u = urllib.parse.urlsplit(url or "")
        if u.scheme not in ("http", "https"):
            return False, "only http(s) URLs are supported"
        if not u.netloc or "." not in u.netloc:
            return False, "URL has no host"
        return True, ""
    except Exception:
        return False, "unparseable URL"


def _domain(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).netloc.lower().removeprefix("www.")
    except Exception:
        return ""


def _db_insert(db, url: str, domain: str) -> int | None:
    if db is None:
        return None
    try:
        cur = db.conn.execute(
            "INSERT INTO autofill_runs(url, domain, status, created_at, updated_at) VALUES (?,?,?,?,?)",
            (url, domain, "landing", utcnow(), utcnow()))
        db.conn.commit()
        return cur.lastrowid
    except Exception as e:  # noqa: BLE001
        log.warning("autofill_runs insert failed: %s", e)
        return None


def _db_update(db, run_id: int | None, **fields) -> None:
    if db is None or run_id is None:
        return
    try:
        sets = ", ".join(f"{k}=?" for k in fields) + ", updated_at=?"
        vals = list(fields.values()) + [utcnow(), run_id]
        db.conn.execute(f"UPDATE autofill_runs SET {sets} WHERE id=?", vals)
        db.conn.commit()
    except Exception as e:  # noqa: BLE001
        log.warning("autofill_runs update failed: %s", e)


def _wait_for_dom_ready(page, timeout_ms: int = 25000) -> None:
    """Wait for slow JS-rendered ATS pages (Ashby/Greenhouse SPAs) to paint their form.

    Some boards take several seconds to download their JS bundle + GraphQL data; the old
    fixed 1.2s wait saw an empty spinner and failed with 'no Apply trigger found'. We poll
    until real controls exist (fillable inputs or buttons), not merely body text — Ashby
    paints the job header first and the application form a few seconds later.
    """
    import time as _time
    deadline = _time.monotonic() + max(1.0, timeout_ms / 1000.0)
    while _time.monotonic() < deadline:
        try:
            fillable = page.locator(
                "input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select").count()
            buttons = page.locator("button, [role=button], input[type=submit]").count()
            if fillable >= 2:
                page.wait_for_timeout(600)  # let the first paint settle
                return
            if buttons >= 1:
                # Header buttons alone are not enough: SPA shells (e.g. Workday) paint the
                # nav bar first and the job/apply content several seconds later. Require
                # either apply-like text or a meaningful amount of body text.
                try:
                    txt = page.inner_text("body") or ""
                except Exception:
                    txt = ""
                low = txt.lower()
                has_apply = any(w in low for w in (
                    "apply manually", "apply now", "start your application", "start application",
                    "apply for this job", "submit application", "apply for this position"))
                if has_apply or len(txt.strip()) >= 350:
                    page.wait_for_timeout(600)  # let the first paint settle
                    return
        except Exception:
            pass
        try:
            page.wait_for_timeout(400)
        except Exception:
            return


def _page_signature(page) -> str:
    """Cheap fingerprint of the visible page content (used to detect multi-page wizards advancing)."""
    try:
        return page.evaluate(
            """() => {
              const fields = Array.from(document.querySelectorAll('input:not([type=hidden]), textarea, select'))
                .map(el => [el.id || '', el.getAttribute('placeholder') || '', el.getAttribute('aria-label') || '',
                            el.getAttribute('type') || ''].join('|')).join('~');
              const body = (document.body && document.body.innerText ? document.body.innerText : '')
                .replace(/\\s+/g, ' ').trim().slice(0, 700);
              return (fields + '#' + body).slice(0, 2000);
            }"""
        ) or ""
    except Exception:
        return ""


def _field_signature(page) -> str:
    """Fingerprint of ONLY the form controls (ignores validation/help text changes)."""
    try:
        return page.evaluate(
            """() => Array.from(document.querySelectorAll('input:not([type=hidden]), textarea, select'))
              .map(el => [el.tagName || '', el.id || '', el.getAttribute('name') || '', el.getAttribute('type') || '',
                          el.getAttribute('aria-label') || '', (el.labels && el.labels[0] ? el.labels[0].innerText : ''),
                          (el.offsetParent !== null || el.getClientRects().length > 0) ? '1' : '0']
                         .join('|')).join('~')"""
        ) or ""
    except Exception:
        return ""


def _find_safe_nav(page):
    """Locate a visible safe wizard-navigation button (never a final submit)."""
    import re as _re
    from .guard import classify_button
    forward = _re.compile(r"(next|continue|proceed|step\s*\d+|save\s*(&|and)\s*continue)", _re.I)
    try:
        cands = page.locator("button, input[type=button], input[type=submit], [role=button], a[role=button]")
        n = min(cands.count(), 60)
        for i in range(n):
            el = cands.nth(i)
            try:
                if not el.is_visible():
                    continue
                t = ((el.inner_text(timeout=250) or "") + " " + (el.get_attribute("aria-label") or "") + " " +
                     (el.get_attribute("value") or "")).strip()
                if not forward.search(t):
                    continue                     # never auto-click Back/Previous/OK
                bt = el.get_attribute("type") or ""
                fa = el.get_attribute("formaction") or ""
                if classify_button(t, button_type=bt, formaction=fa, in_form=True, mode="form") == "safe_nav":
                    return el, t[:60]
            except Exception:
                continue
    except Exception:
        pass
    return None, ""


def _has_final_submit_visible(page) -> bool:
    from .guard import classify_button
    try:
        cands = page.locator("button, input[type=submit], [role=button], a[role=button]")
        n = min(cands.count(), 60)
        for i in range(n):
            el = cands.nth(i)
            try:
                if not el.is_visible():
                    continue
                t = ((el.inner_text(timeout=250) or "") + " " + (el.get_attribute("aria-label") or "") + " " +
                     (el.get_attribute("value") or "")).strip()
                bt = el.get_attribute("type") or ""
                fa = el.get_attribute("formaction") or ""
                if classify_button(t, button_type=bt, formaction=fa, in_form=True, mode="form") == "final_submit":
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _required_blockers(perception, results) -> list[str]:
    """Required fields with no successful action this round."""
    blockers = []
    for f in perception.fields:
        if not f.required:
            continue
        rep = results.get(f.ja_id)
        if rep and rep.get("ok"):
            continue
        cur = (f.current_value or "").strip()
        if cur:
            continue
        blockers.append(f.ja_id)
    return blockers


def _wait_human(prompt: str) -> None:
    """Interactive pause — only reached in a TTY; otherwise returns immediately (caller re-checks)."""
    try:
        if sys.stdin and sys.stdin.isatty():
            print(prompt)
            input()
    except Exception:
        pass


def run_fill(url: str, *, cfg: AutofillConfig | None = None, profile: dict | None = None,
             client=None, db=None, notify=None, dry_run: bool = False,
             resume_path: str = "", wait_human: bool = True,
             screenshot: bool = False, max_steps: int | None = None,
             run_id: int | None = None, close_browser: bool = False,
             resume_run: bool = False) -> RunResult:
    cfg = cfg or AutofillConfig.from_env()
    ok, why = _valid_url(url)
    domain = _domain(url)
    if not ok:
        return RunResult(None, url, domain, "", "failed", note=why, error=why)
    if not cfg.enabled:
        return RunResult(None, url, domain, "", "failed",
                         note="AUTOFILL_ENABLED=false — autofill is disabled", error="disabled")

    from ..profile import load_profile
    profile = profile if profile is not None else load_profile()
    if client is None:
        try:
            from ..gemini import GeminiClient
            from ..config import load_settings
            client = GeminiClient(load_settings())
        except Exception as e:  # noqa: BLE001
            log.warning("Gemini client unavailable: %s", e)
            client = None

    resume = resume_path or cfg.resume_path or str(((profile or {}).get("autofill") or {}).get("links_and_assets", {}).get("resume_pdf", "") or "")
    from ..config import resolve_path
    resume = str(resolve_path(resume)) if resume else ""
    import os
    if resume and not os.path.exists(resume):
        log.warning("resume path does not exist: %s — uploads will be skipped", resume)
        resume = ""

    jd_holder: list[str] = []
    warnings: list[str] = []

    if run_id is None:
        run_id = _db_insert(db, url, domain)
    elif db is not None:
        _db_update(db, run_id, status="landing", error="")

    from . import browser
    try:
        if resume_run:
            sess = browser.find_retained_session(cfg)
            if sess is None and cfg.cdp_url:
                sess = browser.attach_cdp(cfg)
            if sess is None:
                sess = browser.open_session(cfg)
        else:
            sess = browser.open_session(cfg)
    except Exception as e:  # noqa: BLE001
        _db_update(db, run_id, status="failed", error=str(e)[:300])
        if notify:
            notify(f"⚠️ Autofill could not start a browser: {e}")
        return RunResult(run_id, url, domain, "", "failed", error=str(e), note="browser launch failed", warnings=[str(e)])

    def _finish(res: RunResult) -> RunResult:
        if close_browser:
            browser.close_session(sess)
        else:
            res.browser_session = sess
        return res

    try:
        if notify:
            if resume_run:
                notify(f"▶️ Continuing {domain} from the current browser page…")
            else:
                notify(f"🌐 Opened {domain} — scanning for the apply flow…")
        page = browser.session_page(sess)
        sess.page = page
        if resume_run and (page.url or "").startswith("http"):
            # Human signed in / completed the step in this tab: stay on the page, never navigate away.
            try:
                page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:
                pass
        else:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        _wait_for_dom_ready(page, timeout_ms=25000)
    except Exception as e:  # noqa: BLE001
        _db_update(db, run_id, status="failed", error=str(e)[:300])
        if notify:
            notify(f"⚠️ Autofill could not open {url}: {e}")
        try:
            sess.set_guard("released")      # window stays open for the human
        except Exception:
            pass
        return _finish(RunResult(run_id, url, domain, "", "failed",
                         error=str(e), note="navigation failed (browser left open)", warnings=[str(e)]))

    # ---------- landing phase ----------
    sess.set_guard("landing")
    landing_res = landing.run_landing(page, cfg, jd_excerpt_out=jd_holder)
    job_id = landing_res.job_id
    jd_excerpt = jd_holder[0] if jd_holder else ""
    job_title = landing_res.job_title or ""
    if landing_res.status == "paused_human":
        _db_update(db, run_id, status="paused_human", job_id=job_id,
                   landing_rounds=landing_res.rounds, error=landing_res.note[:300])
        sess.bring_to_front()
        try:
            # The human must be able to sign in / register / click Apply in this window (the guard
            # would otherwise block "Apply"-labelled links and every form POST). Released state
            # persists across the tab's navigations until we re-arm it for the re-scan below.
            sess.set_guard("released")
        except Exception:
            pass
        if wait_human:
            # Interactive CLI only: the human completes the step in the open browser, then presses
            # Enter here. In bot/daemon mode (wait_human=False) the "Paused" notice below asks the
            # user to send 'fill' in Telegram instead.
            if notify:
                notify(f"⏸️ Bhavesh, I paused on {domain}: {landing_res.note} — finish it in the browser window, then send 'fill' in Telegram to continue. I never type credentials.")
            _wait_human("\n>>> Complete the sign-in / challenge in the browser window, then press Enter to continue…")
            # re-scan after resume (guard re-armed while the automation drives again)
            try:
                sess.set_guard("landing")
            except Exception:
                pass
            landing_res2 = landing.run_landing(page, cfg, jd_excerpt_out=jd_holder)
            jd_excerpt = jd_holder[0] if jd_holder else jd_excerpt
            landing_res = landing_res2
            job_id = landing_res.job_id or job_id
            job_title = landing_res.job_title or job_title

    if landing_res.status != "form":
        status = "paused_human" if landing_res.status == "paused_human" else "failed"
        _db_update(db, run_id, status=status, job_id=job_id, landing_rounds=landing_res.rounds,
                   error=landing_res.note[:300])
        sess.bring_to_front()
        try:
            sess.set_guard("released")      # window stays open for the human to take over
        except Exception:
            pass
        if status == "paused_human":
            try:
                if db is not None and run_id is not None:
                    db.kv_set("autofill:last_run", str(run_id))
                    db.kv_set("autofill:last_url", url)
            except Exception:
                pass
        msg = (f"⏸️ Paused for you on {domain}: {landing_res.note}\nSign in or finish the step in the open browser window, then send 'fill' in Telegram to continue filling. Nothing was submitted."
               if status == "paused_human" else f"⚠️ Autofill stopped on {domain}: {landing_res.note}")
        if notify:
            notify(msg)
        return _finish(RunResult(run_id, url, domain, job_id, status, jd_excerpt=jd_excerpt,
                         landing_rounds=landing_res.rounds, note=landing_res.note,
                         warnings=[landing_res.note]))

    if notify:
        notify(f"📝 Reached the application form (landing: {landing_res.rounds} step(s)) — filling the known fields…")

    # ---------- form phase (bounded loop, interactive resume after human steps) ----------
    sess.set_guard("form")
    _db_update(db, run_id, status="filling", job_id=job_id, landing_rounds=landing_res.rounds)

    from .domain import domain_allowed, host_of
    steps_limit = int(max_steps or cfg.max_steps or 25)
    ctx = qa_writer.FormContext(job_title=job_title)
    dry_run_report: list[dict] = []
    qa_warnings: list[str] = []

    def _labels_for(ids, index) -> list[str]:
        out = []
        for i in ids:
            f = index.get(i)
            lab = (f.label if f else "") or i
            lab = re.sub(r"\s+", " ", lab).strip()[:60]
            if lab:
                out.append(lab)
        return out

    def form_phase() -> dict:
        """One bounded perceive->map->act->verify campaign. Returns totals + stop reason."""
        nonlocal page
        total = 0
        attention: list[dict] = []
        att_keys: set[str] = set()
        filled_keys: set[tuple[str, str]] = set()
        reveal_rescans = 0
        page_errors: list[str] = []
        blocker_labels: list[str] = []
        status = "ready_for_review"
        for _step in range(1, steps_limit + 1):
            page = browser.session_page(sess)
            sess.page = page

            if not domain_allowed(page.url or "", domain):
                return {"status": "failed", "filled": total, "attention": attention,
                        "page_errors": page_errors, "blocker_labels": [],
                        "note": f"stopped: the page left the application domain ({host_of(page.url or '') or 'unknown'})"}
            blocker = detect.detect_blocker(page)
            if blocker:
                return {"status": "paused_human", "filled": total, "attention": attention,
                        "page_errors": page_errors, "blocker_labels": [], "blocker": blocker,
                        "note": f"{blocker} appeared mid-form"}

            perception = perceiver.perceive(page)
            field_index = {f.ja_id: f for f in perception.fields}
            actions, ctx_, step_warnings = mapper.map_perception(
                perception, profile, client=client, jd_excerpt=jd_excerpt,
                resume_path=resume, ctx=ctx, job_title=job_title)
            qa_warnings.extend(step_warnings)

            if dry_run:
                return {"status": "dry_run", "filled": 0, "attention": [], "page_errors": [],
                        "blocker_labels": [], "actions": [a.to_dict() for a in actions]}

            sig_before_actions = _field_signature(page)
            unmarked_before = verifier.count_unmarked_visible(page)
            results = actor.perform_actions(page, actions)
            verifier.tag_results(page, results)
            ver = verifier.verify_actions(page, perception.fields, actions, results)
            new_ids = ver.get("new_filled_ids")
            if new_ids is not None:
                for jid in new_ids:
                    f = field_index.get(jid)
                    key = (f.label or f.name or f.placeholder or jid) if f else jid
                    filled_keys.add((page.url or "", key))
                total = len(filled_keys)
            else:
                total += int(ver.get("new_filled", ver.get("filled") or 0) or 0)
            for a in ver.get("attention") or []:      # dedupe across passes / pages
                akey = (a.get("label") or a.get("ja_id") or "").strip().lower()
                if akey and akey not in att_keys:
                    att_keys.add(akey)
                    attention.append(a)
            page_errors.extend(ver.get("page_errors") or [])
            sig_changed = _field_signature(page) != sig_before_actions
            log.debug("form step %s: actions=%s new_filled=%s new_visible=%s sig_changed=%s url=%s",
                      _step, len(actions), ver.get("new_filled"), ver.get("new_visible_fields"),
                      sig_changed, page.url)

            # Only re-scan when our actions actually REVEALED additional controls (unmarked count
            # grew vs before actions) and the field signature changed. Persistent unmarked widgets
            # (recaptcha wrappers, react-select internals) must not loop the runner, and rescans are capped.
            if (reveal_rescans < 4 and sig_changed
                    and int(ver.get("new_visible_fields") or 0) > int(unmarked_before)):
                reveal_rescans += 1
                continue   # conditional reveal / lazy-loaded fields — re-scan before stopping
            if _has_final_submit_visible(page):
                return {"status": "ready_for_review", "filled": total, "attention": attention,
                        "page_errors": page_errors, "blocker_labels": []}
            blockers = _required_blockers(perception, results)
            blocker_labels = _labels_for(blockers, field_index)
            # Multi-page forms: advance to the next page even when some fields are left for the human,
            # so every page gets filled. Never click a final submit (checked above). A validation
            # block (same page + same fields) stops the loop instead of clicking in circles.
            advanced = False
            nav_el, nav_label = _find_safe_nav(page)
            if nav_el is not None:
                try:
                    before_url = page.url or ""
                    before_sig = _page_signature(page)
                    before_fields = _field_signature(page)
                    nav_el.scroll_into_view_if_needed(timeout=1500)
                    nav_el.click(timeout=3000)
                    changed = False
                    for _w in range(16):
                        page.wait_for_timeout(400)
                        if page.url != before_url:
                            changed = True
                            break
                        if _page_signature(page) != before_sig and _field_signature(page) != before_fields:
                            changed = True
                            break
                    if changed:
                        page.wait_for_timeout(500)
                        advanced = True
                        log.info("advanced wizard via %r", nav_label)
                    else:
                        log.info("safe-nav click on %r did not change the page — stopping here", nav_label)
                except Exception as e:  # noqa: BLE001
                    log.warning("safe-nav click failed: %s", e)
            if advanced:
                continue
            return {"status": "ready_for_review" if not blocker_labels else "paused_human",
                    "filled": total, "attention": attention, "page_errors": page_errors,
                    "blocker_labels": blocker_labels}
        warnings.append(f"hit max steps ({steps_limit}) — stopped with browser open for your review")
        return {"status": "ready_for_review", "filled": total, "attention": attention,
                "page_errors": page_errors, "blocker_labels": []}

    phase = form_phase()
    total_filled = int(phase["filled"])
    all_attention = list(phase["attention"])
    page_errors = list(phase["page_errors"])
    status = phase["status"]
    blocker_labels = list(phase.get("blocker_labels") or [])
    phase_note = phase.get("note", "")

    if dry_run and status == "dry_run":
        dry_run_report = phase.get("actions") or []
        _db_update(db, run_id, status="dry_run", filled_count=0, needs_review_count=0,
                   qa_lint_warnings=json.dumps(qa_warnings[:30]))
        try:
            sess.set_guard("released")      # browser is left open; nothing was typed/submitted
        except Exception:
            pass
        return _finish(RunResult(run_id, url, domain, job_id, "dry_run", jd_excerpt=jd_excerpt,
                                 landing_rounds=landing_res.rounds,
                                 note="dry run — map computed, nothing typed",
                                 qa_lint_warnings=qa_warnings,
                                 dry_run_actions=dry_run_report,
                                 warnings=[]))

    # ---------- interactive resume: human completes a step, Enter re-scans ----------
    resume_attempts = 0
    while (status == "paused_human" and resume_attempts < 3
           and wait_human and sys.stdin is not None and sys.stdin.isatty()):
        resume_attempts += 1
        sess.bring_to_front()
        reason = (f"required field(s): {', '.join(blocker_labels)}" if blocker_labels else phase.get("blocker", "a checkpoint"))
        if notify:
            notify(f"⏸️ {domain} needs you ({reason}). Complete it in the window, then press Enter to re-scan.")
        _wait_human("\n>>> Complete the highlighted step in the browser window, then press Enter to re-scan…")
        try:
            sess.set_guard("form")
        except Exception:
            pass
        phase = form_phase()
        total_filled += int(phase["filled"])
        merged = all_attention + list(phase["attention"])
        seen, deduped = set(), []
        for a in merged:                       # dedupe by label across resume passes
            key = (a.get("label") or a.get("ja_id") or "").lower()
            if key in seen:
                continue
            seen.add(key)
            deduped.append(a)
        all_attention = deduped
        page_errors += list(phase["page_errors"])
        status = phase["status"]
        blocker_labels = list(phase.get("blocker_labels") or [])
        phase_note = phase.get("note", "")

    # ---------- overlay + handoff ----------
    needs_review = len(all_attention)
    if status == "paused_human":
        note = f"paused — {phase_note or ('required field(s): ' + ', '.join(blocker_labels) if blocker_labels else 'a human step is required')}"
        try:
            if db is not None and run_id is not None:
                db.kv_set("autofill:last_run", str(run_id))
                db.kv_set("autofill:last_url", url)
        except Exception:
            pass
        if notify:
            notify(f"⏸️ Paused on {domain} — browser is open. {note}\nFinish the step or sign in there, then send 'fill' in Telegram to continue filling. Nothing was submitted.")
        _db_update(db, run_id, status="paused_human", filled_count=total_filled,
                   needs_review_count=needs_review, job_id=job_id,
                   qa_lint_warnings=json.dumps(qa_warnings[:30])[:2000],
                   error=note[:300])
        sess.bring_to_front()
        try:
            sess.set_guard("released")      # human needs the window fully usable (login POST included)
        except Exception:
            pass
        return _finish(RunResult(run_id, url, domain, job_id, "paused_human", filled=total_filled,
                                 needs_review=needs_review, attention=all_attention,
                                 page_errors=page_errors[:8], jd_excerpt=jd_excerpt,
                                 landing_rounds=landing_res.rounds,
                                 qa_lint_warnings=qa_warnings[:30],
                                 note=note, error=note))

    if status == "failed":
        _db_update(db, run_id, status="failed", filled_count=total_filled,
                   needs_review_count=needs_review, job_id=job_id,
                   error=(phase_note or "stopped for safety")[:300])
        if notify:
            notify(f"🛑 {domain}: {phase_note or 'stopped for safety'}. Browser is open — nothing was submitted.")
        sess.bring_to_front()
        try:
            sess.set_guard("released")
        except Exception:
            pass
        return _finish(RunResult(run_id, url, domain, job_id, "failed", filled=total_filled,
                                 needs_review=needs_review, attention=all_attention,
                                 page_errors=page_errors[:8], jd_excerpt=jd_excerpt,
                                 landing_rounds=landing_res.rounds,
                                 qa_lint_warnings=qa_warnings[:30],
                                 note=phase_note or "stopped for safety",
                                 error=phase_note or "stopped for safety"))

    try:
        verifier.inject_overlay(page, total_filled, needs_review)
    except Exception as e:  # noqa: BLE001
        log.warning("overlay pass failed: %s", e)

    try:
        if screenshot:
            from pathlib import Path
            shot_dir = resolve_path("./data/autofill_runs")
            Path(shot_dir).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(shot_dir) / f"run-{run_id or 0}.png"), full_page=False)
    except Exception as e:  # noqa: BLE001
        log.warning("screenshot failed: %s", e)

    # handoff: release the guard only now — the human takes over the final submit
    try:
        sess.set_guard("released")
    except Exception:
        pass
    sess.bring_to_front()

    _db_update(db, run_id, status=status, filled_count=total_filled,
               needs_review_count=needs_review, job_id=job_id,
               qa_lint_warnings=json.dumps(qa_warnings[:30])[:2000],
               error="")

    needs_labels = ", ".join((a.get("label") or a.get("ja_id") or "")[:40] for a in all_attention[:8])
    summary = (f"Ready for Review — NOT Submitted. {total_filled} filled, "
               f"{needs_review} need your input on {domain}" +
               (f" ({needs_labels})" if needs_labels else "") +
               f". Browser is open at {url}")
    if notify:
        notify(f"✅ {summary}")

    return _finish(RunResult(run_id, url, domain, job_id, status, filled=total_filled,
                     needs_review=needs_review, attention=all_attention,
                     page_errors=page_errors[:8], jd_excerpt=jd_excerpt,
                     landing_rounds=landing_res.rounds,
                     qa_lint_warnings=qa_warnings[:30],
                     note=summary))
