"""HARD no-auto-submit guarantee.

Two layers:
  1. Python classifier (unit-testable without a browser) — decides what a button
     is: final submission / safe wizard navigation / other.
  2. JS submit-guard injected via add_init_script into every document/frame —
     intercepts <form> submit events, form.submit()/requestSubmit(), and click
     capture on final-submit-looking buttons. Modes:
       landing — blocks <form> POST + any final-submit click; allows ONLY clicks
                 on elements explicitly tagged data-ja-landing-ok="1" (vetted Apply).
       form    — blocks <form> POST + any final-submit click; safe-nav clicks allowed.
       released— guard off (used only after handing control to the human).
"""
from __future__ import annotations

import re

# ---------- Python-side classifier ----------

_FINAL_RES = [
    re.compile(r"\bfinal[\s-]?submit\b", re.I),
    re.compile(r"\bsubmit\s+application\b", re.I),
    re.compile(r"\bsubmit\b", re.I),
    re.compile(r"\bsend\s+(my\s+)?application\b", re.I),
    re.compile(r"\bcomplete\s+(my\s+)?application\b", re.I),
    re.compile(r"\bfinish\b", re.I),
    re.compile(r"\bconfirm\b", re.I),
    re.compile(r"\bpost\s+(my\s+)?application\b", re.I),
    re.compile(r"\bsave\s*(&|and)\s*submit\b", re.I),
    re.compile(r"\bfinish\s+application\b", re.I),
    re.compile(r"\bsubmit\s+and\b", re.I),
]
_APPLY_RES = [
    re.compile(r"\bapply\b", re.I),          # in-form Apply == submit; landing Apply vetted separately
]
_SAFE_NAV_RES = [
    re.compile(r"\bnext\b", re.I),
    re.compile(r"\bcontinue\b", re.I),
    re.compile(r"\bsave\s*(&|and)\s*continue\b", re.I),
    re.compile(r"\bproceed\b", re.I),
    re.compile(r"\bstep\s*\d+\b", re.I),
    re.compile(r"\bprevious\b", re.I),
    re.compile(r"\bback\b", re.I),
    re.compile(r"^\s*ok\s*$", re.I),
]


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def classify_button(text: str = "", *, aria_label: str = "", button_type: str = "",
                    formaction: str = "", in_form: bool = True, mode: str = "form") -> str:
    """Return 'final_submit' | 'safe_nav' | 'other'.

    `apply`-like labels are final_submit unless mode == 'landing' AND the element is a
    vetted landing trigger — but vetting happens in landing.py via data-ja-landing-ok,
    never via this classifier, so here Apply is always final_submit.
    """
    label = _norm(" ".join(x for x in [text, aria_label] if x))

    if formaction:
        return "final_submit"                    # any formaction posts the form
    if any(rx.search(label) for rx in _FINAL_RES):
        return "final_submit"
    if any(rx.search(label) for rx in _APPLY_RES):
        return "final_submit"                    # blocked in forms; landing uses data-ja-landing-ok
    if any(rx.search(label) for rx in _SAFE_NAV_RES):
        return "safe_nav"
    if in_form and _norm(button_type) == "submit":
        return "final_submit"                    # unlabeled submit is treated as final
    if in_form and not label and _norm(button_type) == "image":
        return "final_submit"
    return "other"


def is_safe_nav_click(el) -> bool:
    """True when the element is a non-final wizard-navigation control."""
    try:
        t = " ".join([(el.get_attribute("aria-label") or ""), (el.text_content() or "")])
        bt = el.get_attribute("type") or ""
        fa = el.get_attribute("formaction") or ""
    except Exception:
        return False
    return classify_button(t, button_type=bt, formaction=fa, in_form=True, mode="form") == "safe_nav"


# ---------- JS submit-guard ----------

SUBMIT_GUARD_JS = r"""
(() => {
  if (window.__jaGuardInstalled) { window.__jaGuardMode = window.__jaGuardMode || 'landing'; return; }
  window.__jaGuardInstalled = true;
  // A tab handed to the human stays released across navigations (sessionStorage + window.name):
  // without this the init script re-armed itself in 'landing' mode on every new document and
  // blocked the human's own Apply click / login form submit on the next page.
  let __jaReleasedBefore = false;
  try { if (localStorage.getItem('__jaGuardReleased') === '1') __jaReleasedBefore = true; } catch (e0) {}
  try { if (sessionStorage.getItem('__jaGuardReleased') === '1') __jaReleasedBefore = true; } catch (e1) {}
  try { if (window.name === '__ja_released') __jaReleasedBefore = true; } catch (e2) {}
  window.__jaGuardMode = __jaReleasedBefore ? 'released' : 'landing';
  window.__jaBlocked = [];
  const FINAL = [
    /\bfinal[\s-]?submit\b/i, /\bsubmit\s+application\b/i, /\bsubmit\b/i,
    /\bsend\s+(my\s+)?application\b/i, /\bcomplete\s+(my\s+)?application\b/i,
    /\bfinish\b/i, /\bconfirm\b/i, /\bpost\s+(my\s+)?application\b/i,
    /\bsave\s*(&|and)\s*submit\b/i, /\bapply\b/i
  ];
  const SAFE_LANDING_TAG = 'data-ja-landing-ok';
  // Wizard navigation (multi-page forms: Tally / Google Forms / Workday step buttons).
  // A "Next"/"Continue" submit button is allowed to submit the form in 'form' mode so the
  // wizard can advance to the next page; a final Submit/Apply/Confirm never is.
  const SAFE_NAV = [
    /\bnext\b/i, /\bcontinue\b/i, /\bsave\s*(&|and)\s*continue\b/i,
    /\bproceed\b/i, /\bstep\s*\d+\b/i
  ];
  function textOf(el) {
    const t = [el.innerText || el.textContent || '',
               el.getAttribute('aria-label') || '', el.getAttribute('value') || '',
               el.getAttribute('title') || ''].join(' ').replace(/\s+/g, ' ').trim().toLowerCase();
    return t;
  }
  function hasFormaction(el) { const fa = el.getAttribute && el.getAttribute('formaction'); return !!fa && fa.trim() !== ''; }
  function isSafeNav(el) {
    if (!el || !el.tagName) return false;
    if (hasFormaction(el)) return false;
    const t = textOf(el);
    if (!t) return false;
    if (FINAL.some(rx => rx.test(t))) return false;
    return SAFE_NAV.some(rx => rx.test(t));
  }
  function isFinal(el) {
    if (hasFormaction(el)) return true;
    const t = textOf(el);
    const type = ((el.getAttribute && el.getAttribute('type')) || '').toLowerCase();
    if (FINAL.some(rx => rx.test(t))) return true;
    if (!t && (type === 'submit' || type === 'image')) return true;
    if (!t && el.tagName === 'BUTTON' && !type) return true;  // unlabeled button defaults to submit
    return false;
  }
  function markBlocked(el, why) {
    try {
      el.style.setProperty('outline', '3px solid #e11d48', 'important');
      el.style.setProperty('outline-offset', '2px', 'important');
      el.setAttribute('data-ja-blocked', why || 'final-submit');
      const info = { why: why || 'final-submit',
                     text: textOf(el).slice(0, 80),
                     tag: (el.tagName || '').toLowerCase(),
                     ts: Date.now() };
      window.__jaBlocked.push(info);
      if (window.__jaBlocked.length > 25) window.__jaBlocked.shift();
    } catch (e) { /* ignore */ }
  }
  function blockedFor(el) {
    const mode = window.__jaGuardMode;
    if (mode === 'released') return false;
    if (mode === 'landing' && el.hasAttribute && el.hasAttribute(SAFE_LANDING_TAG)) return false;
    return isFinal(el);
  }
  // 1) click capture — block final-submit clicks (landing mode allows only vetted Apply)
  document.addEventListener('click', function (ev) {
    try {
      const el = ev.target && ev.target.closest ? ev.target.closest('button, input, a, [role="button"], [role="link"]') : null;
      if (el && blockedFor(el)) {
        ev.preventDefault(); ev.stopImmediatePropagation(); markBlocked(el, 'click');
      }
    } catch (e) { /* ignore */ }
  }, true);
  // 2) form submit events — always blocked unless released (even in landing mode),
  //    EXCEPT wizard navigation submitted by a "Next"/"Continue" button in 'form' mode.
  document.addEventListener('submit', function (ev) {
    if (window.__jaGuardMode === 'released') return;
    try {
      const sub = ev.submitter || null;
      if (window.__jaGuardMode === 'form' && sub && isSafeNav(sub)) return;
    } catch (e) { /* ignore */ }
    ev.preventDefault(); ev.stopImmediatePropagation();
    markBlocked(ev.target || ev, 'submit-event');
  }, true);
  // 3) form.submit() bypasses the submit event → patch it too
  try {
    const proto = window.HTMLFormElement && window.HTMLFormElement.prototype;
    if (proto && !proto.__jaGuarded) {
      const orig = proto.submit;
      proto.submit = function () {
        if (window.__jaGuardMode !== 'released') { markBlocked(this, 'form.submit'); return; }
        return orig.apply(this, arguments);
      };
      proto.__jaGuarded = true;
    }
  } catch (e) { /* ignore */ }
  // 4) formaction clicks with empty text already covered by hasFormaction()
})();
"""


def set_guard_mode_script(mode: str) -> str:
    if mode not in {"landing", "form", "released"}:
        raise ValueError(f"invalid guard mode: {mode}")
    return f"window.__jaGuardMode = {mode!r};"


def apply_guard_mode(page, mode: str) -> None:
    """Propagate mode to every existing frame of the page.

    'released' is also persisted per tab (sessionStorage + window.name) so the handoff survives
    the human clicking a link to another page (e.g. the portal's login/registration screen);
    arming 'landing'/'form' again clears that marker.
    """
    script = set_guard_mode_script(mode)
    released = "true" if mode == "released" else "false"
    persist = (
        "(() => { const r = %s; "
        "try { if (r) localStorage.setItem('__jaGuardReleased', '1'); else localStorage.removeItem('__jaGuardReleased'); } catch (e) {} "
        "try { if (r) sessionStorage.setItem('__jaGuardReleased', '1'); else sessionStorage.removeItem('__jaGuardReleased'); } catch (e) {} "
        "try { if (r) window.name = '__ja_released'; else if (window.name === '__ja_released') window.name = ''; } catch (e) {} })()"
    ) % released
    for frame in page.frames:
        try:
            frame.evaluate(script)
        except Exception:
            pass
    try:
        main = getattr(page, "main_frame", None) or (page.frames[0] if page.frames else None)
        if main is not None:
            main.evaluate(persist)
    except Exception:
        pass
