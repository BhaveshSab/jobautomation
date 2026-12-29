"""ATS landing-page handling: clicks ONLY job-ID-matched Apply triggers.

Boundaries (hard):
  * never clicks "Similar jobs" / recommended-card Apply buttons (job-ID match required)
  * on Workday "Start Your Application" modal: clicks "Apply Manually" only —
    never "Autofill with Resume" / "Use My Last Application"
  * never accepts legal/NDA/terms on the user's behalf; cookie banners only
    for obvious consent chrome, never for Terms/Privacy/NDA inside a form
  * after any landing click: password / 2FA / CAPTCHA -> status=paused_human
"""
from __future__ import annotations

import logging
import re
import urllib.parse
from dataclasses import dataclass, field

from .detect import detect_blocker
from .domain import domain_allowed

log = logging.getLogger("jobauto.autofill.landing")

_APPLY_TEXT_RX = re.compile(
    r"(apply now|apply for (this )?(job|role|position)|apply to (this )?(job|role|position)|"
    r"start application|begin application|apply\b)", re.I)
_SIMILAR_CARD_RX = re.compile(
    r"(similar|recommended|more jobs|related jobs|you may also|browse all|view all)", re.I)
_CONSENT_TEXT_RX = re.compile(
    r"^\s*(accept( all)?( cookies)?|agree|i agree|ok(ay)?|got it|allow( all)?|accept & close)\s*$", re.I)
_LEGAL_BAN_RX = re.compile(
    r"(terms|privacy|nda|arbitration|consent|policy|agreement|legal|e-sign)", re.I)
# "One click · your profile is sent as it is today": a portal's instant-apply button posts the
# saved profile with no form and no confirmation step — it must never be clicked by automation.
_ONE_CLICK_RX = re.compile(
    r"(one[- ]click|profile (?:is|will be|gets) (?:sent|submitted)|sent as (?:it|they) (?:is|are)|"
    r"apply instantly|instant(?:ly)? apply|application (?:is )?sent immediately)", re.I)
_ALREADY_APPLIED_RX = re.compile(
    r"(already applied|track this application|application (?:is |was )?(?:already )?submitted)", re.I)
_CLOSED_RX = re.compile(
    r"(applications? (?:have |has )?closed|no longer accepting applications)", re.I)
_AUTH_PATH_HINTS = ("/auth", "/login", "/signin", "/sign-in", "/register", "/signup", "/sign-up")

_CANDIDATE_SEL = "button, a[href], [role=button], input[type=submit], input[type=button]"
_SCAN_CAP = 500          # AICTE-style portals put 100+ mega-menu/footer links before the real Apply
_APPLY_SCAN_JS = """(sel) => {
  const rx = /(apply now|apply for (this )?(job|role|position)|apply to (this )?(job|role|position)|start application|begin application|apply\\b)/i;
  const out = [];
  const els = document.querySelectorAll(sel);
  for (let i = 0; i < els.length && i < 1000; i++) {
    const el = els[i];
    if (!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)) continue;
    // Mega-menu / footer links like "Closing This Week · Apply before the gate shuts" are chrome,
    // not the job's Apply trigger — they used to satisfy the SPA wait before the job even painted.
    if (el.closest('nav, footer, [role=navigation], [role=contentinfo]')) continue;
    const hdr = el.closest('header');
    if (hdr && !hdr.closest('main, article, [role=main]')) continue;
    let cs = null;
    try { cs = window.getComputedStyle(el); } catch (e) {}
    if (cs && (cs.visibility === 'hidden' || cs.display === 'none')) continue;
    const t = (el.innerText || el.value || '').trim();
    const al = el.getAttribute('aria-label') || '';
    if ((t && t.length <= 80 && rx.test(t)) || (al && rx.test(al))) out.push(i);
  }
  return out;
}"""


@dataclass
class LandingResult:
    status: str           # 'form' | 'paused_human' | 'failed' | 'landing'
    rounds: int = 0
    note: str = ""
    jd_excerpt: str = ""
    job_id: str = ""
    job_title: str = ""     # exact posting title scraped from the landing page (keeps "Intern")


def extract_job_tokens(url: str) -> list[str]:
    """Pull job-ID-ish tokens out of common ATS url shapes."""
    url = url or ""
    toks: list[str] = []
    pats = [
        r"[?&]gh_jid=(\d+)",                            # Greenhouse embed
        r"[?&]jid=(\d+)",
        r"[?&]jobId=(\d+)",
        r"[_/]R?-?(\d{5,17})",                          # Workday _R-1234567 / R-1234567 / SmartRecruiters ids
        r"/jobs/(\d{5,10})",                            # SmartRecruiters / numeric ATS ids
        r"/positions/(\d{4,10})",
        r"/job/[^/]+/(\d{5,10})",
    ]
    for p in pats:
        for m in re.finditer(p, url):
            if m.group(1) not in toks:
                toks.append(m.group(1))
    # UUIDs (Lever/Ashby/Greenhouse boards use these as the job slug)
    for m in re.finditer(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", url):
        if m.group(0).lower() not in toks:
            toks.append(m.group(0).lower())
    # Last-resort: any 6-10 digit number in the path
    path = urllib.parse.urlsplit(url).path
    for m in re.finditer(r"\b(\d{6,10})\b", path):
        if m.group(1) not in toks:
            toks.append(m.group(1))
    return toks


def domain_of(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).netloc.lower().removeprefix("www.")
    except Exception:
        return ""


def capture_job_title(page, cap: int = 140) -> str:
    """Exact posting title from the landing page (h1 first, then <title>), e.g. 'AI Full-Stack Engineer Intern'."""
    cand = ""
    for sel in ("h1", "[data-testid*='job-title']", "[class*='job-title']", "h2"):
        try:
            t = page.inner_text(sel, timeout=1200) or ""
            t = re.sub(r"\s+", " ", t).strip()
            if 3 <= len(t) <= cap:
                cand = t
                break
        except Exception:
            continue
    if not cand:
        try:
            t = re.sub(r"\s+", " ", page.title() or "").strip()
            # "AI Full-Stack Engineer Intern | FPA AI" -> keep the role part only
            for sep in (" | ", " - ", " – ", " — ", " :: "):
                if sep in t:
                    t = t.split(sep)[0].strip()
                    break
            if 3 <= len(t) <= cap:
                cand = t
        except Exception:
            pass
    return cand[:cap]


def capture_jd_excerpt(page, cap: int = 3000) -> str:
    for sel in ("main", "article", "[role=main]", ".job-description", "#job-description", "body"):
        try:
            t = page.inner_text(sel, timeout=1500) or ""
            t = re.sub(r"\s+", " ", t).strip()
            if len(t) > 80:
                return t[:cap]
        except Exception:
            continue
    return ""


def _visible(el) -> bool:
    try:
        return el.is_visible()
    except Exception:
        return False


def _dismiss_consent(page) -> int:
    """Click harmless cookie-consent chrome. Never terms/legal/NDA text."""
    dismissed = 0
    try:
        candidates = page.locator(
            "button, a, [role=button], input[type=button], input[type=submit]")
        n = min(candidates.count(), 40)
        for i in range(n):
            el = candidates.nth(i)
            if not _visible(el):
                continue
            try:
                t = (el.inner_text(timeout=300) or "").strip()
            except Exception:
                t = (el.get_attribute("value") or "").strip()
            if not t or len(t) > 40:
                continue
            if _LEGAL_BAN_RX.search(t):
                continue
            if _CONSENT_TEXT_RX.match(t):
                # only inside a consent-ish container: page has cookie language
                ctx = ""
                try:
                    ctx = (el.evaluate("e => { const c = e.closest('[id*=cookie i],[class*=cookie i],[id*=consent i],[class*=consent i],[role=dialog],[role=banner]'); return c ? (c.innerText||'') : ''; }") or "").lower()
                except Exception:
                    ctx = ""
                if ctx and any(w in ctx for w in ("cookie", "consent", "gdpr", "ccpa")):
                    try:
                        el.click(timeout=1000)
                        dismissed += 1
                    except Exception:
                        pass
                    if dismissed >= 2:
                        break
    except Exception:
        pass
    return dismissed


_HAYSTACK_ATTRS = ("aria-label", "title", "href", "data-testid", "data-automation-id",
                   "data-job", "data-job-id", "data-jobid", "data-jid", "data-req", "data-requisition",
                   "id", "name")
_HAYSTACK_JS = """(e, attrs) => {
  const parts = [];
  const txt = (e.innerText || e.value || '').trim();
  if (txt) parts.push(txt);
  for (const a of attrs) { const v = e.getAttribute(a); if (v) parts.push(v); }
  return parts.join(' ').toLowerCase();
}"""


def _element_haystack(el) -> str:
    try:
        return el.evaluate(_HAYSTACK_JS, list(_HAYSTACK_ATTRS)) or ""
    except Exception:
        parts = []
        try:
            parts.append(el.inner_text(timeout=300) or "")
        except Exception:
            try:
                parts.append(el.get_attribute("value") or "")
            except Exception:
                parts.append("")
        for attr in _HAYSTACK_ATTRS:
            try:
                parts.append(el.get_attribute(attr) or "")
            except Exception:
                pass
        return " ".join(p for p in parts if p).lower()


def _looks_like_apply(el) -> bool:
    try:
        t = (el.inner_text(timeout=300) or "").strip()
    except Exception:
        t = (el.get_attribute("value") or "").strip()
    if t and len(t) <= 80 and _APPLY_TEXT_RX.search(t):
        return True
    al = (el.get_attribute("aria-label") or "").lower()
    return bool(al and _APPLY_TEXT_RX.search(al))


def _is_similar_card(el) -> bool:
    try:
        ctx = el.evaluate(
            "e => { const c = e.closest('li, [class*=similar i], [class*=recommend i], [class*=related i], [id*=similar i], [data-testid*=similar i], article, section'); return c ? (c.innerText||'') : ''; }") or ""
    except Exception:
        ctx = ""
    return bool(_SIMILAR_CARD_RX.search(ctx))


def _is_one_click_apply(el) -> bool:
    """True for an instant-apply control: a plain button (no link, no form) whose card says
    the saved profile is sent in one click. Clicking it would submit without review."""
    try:
        meta = el.evaluate(
            "e => ({tag: (e.tagName||'').toUpperCase(), href: e.getAttribute('href')||'', "
            "form: e.getAttribute('form')||'', type: (e.getAttribute('type')||'').toLowerCase()})") or {}
    except Exception:
        return False
    if meta.get("tag") == "A" or meta.get("href") or meta.get("form"):
        return False
    if meta.get("type") == "submit":
        return False
    try:
        ctx = el.evaluate(
            "e => { let n = e.parentElement; const out = []; "
            "for (let i = 0; i < 6 && n; i++, n = n.parentElement) { const t = n.innerText || ''; if (t.length <= 900) out.push(t); } "
            "return out.join(' \\n '); }") or ""
    except Exception:
        ctx = ""
    return bool(_ONE_CLICK_RX.search(ctx))


def _apply_candidate_indices(page, candidates) -> list[int]:
    """Indices of visible apply-like controls, pre-filtered in one JS call (fast on 150+ links)."""
    try:
        idxs = page.evaluate(_APPLY_SCAN_JS, _CANDIDATE_SEL)
        if isinstance(idxs, list):
            return [int(i) for i in idxs if isinstance(i, (int, float))][: _SCAN_CAP]
    except Exception:
        pass
    out: list[int] = []
    try:
        n = min(candidates.count(), _SCAN_CAP)
        for i in range(n):
            el = candidates.nth(i)
            if _visible(el) and _looks_like_apply(el):
                out.append(i)
    except Exception:
        pass
    return out


def _auth_wall_note(page, blocker: str, where: str) -> str:
    """Human-readable pause note; explains account walls and how to resume."""
    base = f"{where}: {blocker}"
    if blocker != "login":
        return base
    try:
        path = urllib.parse.urlsplit(page.url or "").path.lower()
    except Exception:
        path = ""
    if any(k in path for k in _AUTH_PATH_HINTS):
        return ("sign-in required — the portal opened its account login/registration page. "
                "Sign in (or register) in this browser window, then send 'fill' in Telegram to continue — "
                "I never type passwords or 2FA codes")
    return base


def _terminal_note(page) -> str:
    """When there is no Apply button: distinguish 'already applied' / 'closed' from a broken page."""
    try:
        txt = page.inner_text("body") or ""
    except Exception:
        return ""
    if _ALREADY_APPLIED_RX.search(txt):
        return "already applied — this page shows an application status instead of an Apply button; nothing to fill"
    if _CLOSED_RX.search(txt):
        return "applications are closed for this posting — nothing to fill"
    return ""


def _in_main_container(el) -> bool:
    try:
        return bool(el.evaluate(
            "e => !!e.closest('main, article, [role=main], #job-description, .job-description, "
            "[data-automation-id*=jobPosting], form, dialog, [role=dialog]')"
        ))
    except Exception:
        return False


def _tag_and_click(page, el) -> bool:
    try:
        el.evaluate("e => e.setAttribute('data-ja-landing-ok', '1')")
        el.click(timeout=4000)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("landing click failed: %s", e)
        return False


def _form_present(page) -> bool:
    try:
        fillable = 0
        for sel in ("input:not([type=hidden]):not([type=submit]):not([type=button])",
                    "textarea", "select"):
            fillable += page.locator(sel).count()
        if fillable >= 3:
            return True
        # Workday renders the real form with rich custom fields
        if page.locator("[data-automation-id*=field i], [data-automation-id*=question i]").count() >= 2:
            return True
    except Exception:
        pass
    return False


def _click_apply_manually(page) -> bool:
    """Workday 'Start Your Application' modal -> 'Apply Manually' (explicitly NOT autofill/last)."""
    try:
        # 1) scan buttons/links by whitespace-normalized exact text (Workday renders the
        #    option as a <button> whose innerText can contain line breaks/padding spaces)
        cands = page.locator("button, a, [role=button], input[type=button], input[type=submit]")
        n = min(cands.count(), 80)
        for i in range(n):
            el = cands.nth(i)
            if not _visible(el):
                continue
            try:
                t = (el.inner_text(timeout=300) or "").strip()
            except Exception:
                t = (el.get_attribute("value") or "").strip()
            t = re.sub(r"\s+", " ", t or "")
            if t.lower() != "apply manually":
                continue
            # refuses to touch the other two options by construction (exact text match only)
            if _tag_and_click(page, el):
                page.wait_for_timeout(1200)
                return True
    except Exception as e:  # noqa: BLE001
        log.debug("Apply Manually scan failed: %s", e)
    try:
        loc = page.get_by_text("Apply Manually", exact=True)
        n = min(loc.count(), 3)
        for i in range(n):
            el = loc.nth(i)
            if not _visible(el):
                continue
            # refuses to touch the other two options by construction (exact text match only)
            if _tag_and_click(page, el):
                page.wait_for_timeout(1200)
                return True
    except Exception as e:  # noqa: BLE001
        log.debug("Apply Manually not present/clickable: %s", e)
    return False


def _has_landing_trigger(page) -> bool:
    """True if an Apply / Apply Manually / Start Your Application control is visible now."""
    try:
        txt = (page.inner_text("body") or "").lower()
    except Exception:
        txt = ""
    if "apply manually" in txt or "start your application" in txt:
        return True
    try:
        cands = page.locator(_CANDIDATE_SEL)
        for i in _apply_candidate_indices(page, cands):
            el = cands.nth(i)
            if not _looks_like_apply(el):
                continue
            if _is_one_click_apply(el) or not _is_similar_card(el):
                return True
    except Exception:
        pass
    return False


def run_landing(page, cfg, jd_excerpt_out: list | None = None) -> LandingResult:
    """Drive from JD page -> real application form. Mutates nothing outside the page.

    Also captures the exact posting title (job_title) before any navigation, so open-ended
    answers can preserve "Intern" instead of inflating the role title.
    """
    job_title = capture_job_title(page)
    res = _run_landing_core(page, cfg, jd_excerpt_out=jd_excerpt_out)
    if job_title and not res.job_title:
        res.job_title = job_title
    return res


def _run_landing_core(page, cfg, jd_excerpt_out: list | None = None) -> LandingResult:
    """Drive from JD page -> real application form. Mutates nothing outside the page."""
    url = page.url or ""
    initial_domain = domain_of(url)
    tokens = extract_job_tokens(url)
    job_id = tokens[0] if tokens else ""
    jd = capture_jd_excerpt(page)
    if jd_excerpt_out is not None:
        jd_excerpt_out.append(jd)
    _dismiss_consent(page)

    blocker = detect_blocker(page)
    if blocker:
        return LandingResult("paused_human", 0, _auth_wall_note(page, blocker, "blocker on landing page"), jd, job_id)

    if _form_present(page):
        return LandingResult("form", 0, "form already present on load", jd, job_id)

    # SPA shells (Workday, some Greenhouse/Lever pages) can show the nav bar first and paint
    # the job/apply content several seconds later — wait a little before scanning.
    import time as _time
    _wait_deadline = _time.monotonic() + 12.0
    while _time.monotonic() < _wait_deadline:
        if _form_present(page) or _has_landing_trigger(page):
            break
        try:
            page.wait_for_timeout(400)
        except Exception:
            break
    if _form_present(page):
        return LandingResult("form", 0, "form appeared while waiting for content", jd, job_id)

    for rnd in range(1, int(cfg.max_landing_rounds) + 1):
        # 1) Workday modal path
        if _click_apply_manually(page):
            if not domain_allowed(page.url or "", initial_domain):
                return LandingResult("failed", rnd,
                                     f"stopped: the page left the application domain ({domain_of(page.url or '')})", jd, job_id)
            blocker = detect_blocker(page)
            if blocker:
                return LandingResult("paused_human", rnd, f"after Apply Manually: {blocker}", jd, job_id)
            if _form_present(page):
                return LandingResult("form", rnd, "Apply Manually -> form", jd, job_id)
            continue

        # 2) ordinary landing: job-ID-matched Apply trigger
        best = None
        best_score = 0
        one_click = None
        try:
            candidates = page.locator(_CANDIDATE_SEL)
            for i in _apply_candidate_indices(page, candidates):
                el = candidates.nth(i)
                if not _visible(el) or not _looks_like_apply(el):
                    continue
                if _is_one_click_apply(el):
                    if one_click is None:
                        one_click = el
                    continue
                if _is_similar_card(el):
                    continue
                # A link that carries a DIFFERENT job id (e.g. /internships/1-INTERNSHIP_<other>)
                # is a similar/related card even when its container never says "similar".
                try:
                    href = el.get_attribute("href") or ""
                except Exception:
                    href = ""
                if tokens and href:
                    href_toks = extract_job_tokens(href)
                    if href_toks and not any(t in href_toks for t in tokens):
                        continue
                hay = _element_haystack(el)
                score = 10
                if tokens and any(t.lower() in hay for t in tokens):
                    score += 100          # job-ID match = strong apply trigger
                aria = (el.get_attribute("aria-label") or "").lower()
                if any(w in aria for w in ("apply for this", "apply now", "apply to this")):
                    score += 20
                # near the job title / within the main JD container?
                try:
                    in_main = el.evaluate(
                        "e => !!e.closest('main, article, [role=main], #job-description, .job-description, [data-automation-id*=jobPosting], form, dialog, [role=dialog]')"
                    )
                    if in_main:
                        score += 5
                except Exception:
                    pass
                if score > best_score:
                    best_score = score
                    best = el
        except Exception as e:  # noqa: BLE001
            log.warning("candidate scan failed: %s", e)

        threshold = 100 if tokens else 15
        if tokens and best is not None and best_score < threshold and _in_main_container(best):
            # A single Apply button inside the job's main content (e.g. Amazon A to Z "Apply now"):
            # no candidate carried the job id, so accept this main-content trigger when no other
            # apply candidate exists outside it (similar cards were already filtered out).
            threshold = 15
        if one_click is not None and best_score < threshold:
            # Instant-apply button: clicking would submit the saved profile with no form and no
            # review step. Never click — hand it to the human with the button in view.
            try:
                one_click.scroll_into_view_if_needed(timeout=1500)
            except Exception:
                pass
            return LandingResult(
                "paused_human", rnd,
                "one-click apply — this portal submits your saved profile immediately (there is no form to fill), "
                "so I did not click it. Review your profile and press the Apply button yourself.",
                jd, job_id)

        if best is not None and best_score >= threshold:
            url_before = page.url or ""
            if not _tag_and_click(page, best):
                return LandingResult("failed", rnd, "Apply click failed", jd, job_id)
            # SPA portals (Next.js etc.) navigate/repaint slowly after the click: poll for the next
            # screen (sign-in wall or form) instead of one short fixed wait — otherwise the next
            # round re-scans the auth page for an Apply button and reports "no Apply trigger found".
            import time as _t
            _deadline = _t.monotonic() + 10.0
            while _t.monotonic() < _deadline:
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    break
                blocker = detect_blocker(page)
                if blocker:
                    return LandingResult("paused_human", rnd, _auth_wall_note(page, blocker, "after Apply click"), jd, job_id)
                try:
                    _click_path = urllib.parse.urlsplit(page.url or "").path.lower()
                except Exception:
                    _click_path = ""
                if any(k in _click_path for k in _AUTH_PATH_HINTS):
                    return LandingResult("paused_human", rnd,
                                         _auth_wall_note(page, "login", "after Apply click"), jd, job_id)
                if not domain_allowed(page.url or "", initial_domain):
                    return LandingResult("failed", rnd,
                                         f"stopped: the page left the application domain ({domain_of(page.url or '')})", jd, job_id)
                if _form_present(page):
                    return LandingResult("form", rnd, f"landing click -> form (round {rnd})", jd, job_id)
            try:
                _p = urllib.parse.urlsplit(page.url or "").path.lower()
            except Exception:
                _p = ""
            if any(k in _p for k in _AUTH_PATH_HINTS):
                return LandingResult("paused_human", rnd,
                                     _auth_wall_note(page, "login", "after Apply click"), jd, job_id)
            # modal may still be opening — let the next round look again
            continue

        # no candidate good enough — stop rather than gamble
        if best is not None:
            return LandingResult("failed", rnd,
                                 f"Apply button found but not job-ID-verified (score {best_score}); refusing to click",
                                 jd, job_id)
        if rnd < int(cfg.max_landing_rounds):
            # content may still be rendering (SPA) — give it another moment, then re-scan
            try:
                page.wait_for_timeout(2500)
            except Exception:
                pass
            continue
        note = _terminal_note(page)
        if note:
            return LandingResult("paused_human", rnd, note, jd, job_id)
        return LandingResult("failed", rnd, "no Apply trigger found on this page", jd, job_id)

    if _form_present(page):
        return LandingResult("form", int(cfg.max_landing_rounds), "form appeared at round limit", jd, job_id)
    return LandingResult("failed", int(cfg.max_landing_rounds),
                         f"exceeded {cfg.max_landing_rounds} landing rounds without reaching a form",
                         jd, job_id)
