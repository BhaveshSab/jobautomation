"""Referral-specific no-auto-send guard.

Separate from the autofill SUBMIT_GUARD_JS because the blocklist is different:
  blocked   -> clicks on LinkedIn "Send" / "Send without a note" / "Send now" /
               "Send invitation" / "Send message" (Connect modal, DM compose)
  allowed   -> everything else (Open, Connect, search, filters, tabs, Add a note,
               Close/Dismiss, Message button to OPEN the composer)

The guard NEVER releases itself. Release happens only when the human clicks
"Mark Sent" in the review dashboard / CLI (which just stops the automation from
being needed — the actual Send click is always the human's), or via
release_referral_guard() used by the dashboard when it opens tabs.
"""
from __future__ import annotations

REFERRAL_GUARD_JS = r"""
(() => {
  if (window.__jaRefGuardInstalled) return;
  window.__jaRefGuardInstalled = true;
  window.__jaRefBlocked = [];
  const BLOCKED = [
    /^\s*send\s*$/i,
    /^\s*send without a note\s*$/i,
    /^\s*send now\s*$/i,
    /^\s*send invitation\s*$/i,
    /^\s*send in ?vite\s*$/i,
    /^\s*send message\s*$/i,
    /^\s*send\s+direct\s+message\s*$/i,
  ];
  function textOf(el) {
    return [el.innerText || el.textContent || '',
            el.getAttribute && el.getAttribute('aria-label') || '',
            el.getAttribute && el.getAttribute('value') || '',
            el.getAttribute && el.getAttribute('title') || '']
           .join(' ').replace(/\s+/g, ' ').trim().toLowerCase();
  }
  function isBlocked(el) {
    if (!el) return false;
    const t = textOf(el);
    if (!t) return false;
    return BLOCKED.some(rx => rx.test(t));
  }
  function markBlocked(el, why) {
    try {
      el.style.setProperty('outline', '3px solid #e11d48', 'important');
      el.style.setProperty('outline-offset', '2px', 'important');
      el.setAttribute('data-ja-ref-blocked', why || 'send');
      const info = { why: why || 'send', text: textOf(el).slice(0, 80), tag: (el.tagName || '').toLowerCase(), ts: Date.now() };
      window.__jaRefBlocked.push(info);
      if (window.__jaRefBlocked.length > 25) window.__jaRefBlocked.shift();
    } catch (e) { /* ignore */ }
  }
  document.addEventListener('click', function (ev) {
    try {
      const el = ev.target && ev.target.closest
        ? ev.target.closest('button, input, a, [role="button"], [role="link"]') : null;
      if (el && isBlocked(el)) {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        markBlocked(el, 'send-click');
      }
    } catch (e) { /* ignore */ }
  }, true);
  // Enter inside a message composer boxes would also fire send on some surfaces.
  document.addEventListener('keydown', function (ev) {
    try {
      if (ev.key !== 'Enter') return;
      const t = ev.target;
      const tag = (t && t.tagName || '').toLowerCase();
      const ce = t && t.isContentEditable;
      if (ce || tag === 'textarea' || tag === 'input') {
        const inComposer = !!(t.closest && t.closest('.msg-form, .msg-convo, [role="dialog"], .artdeco-modal, div[aria-label*="essage" i]'));
        if (inComposer && !ev.ctrlKey && !ev.metaKey) {
          ev.preventDefault(); ev.stopImmediatePropagation();
          markBlocked(t, 'send-enter');
        }
      }
    } catch (e) { /* ignore */ }
  }, true);
})();
"""


def apply_referral_guard(page) -> None:
    try:
        for frame in page.frames:
            try:
                frame.evaluate(REFERRAL_GUARD_JS)
            except Exception:
                pass
    except Exception:
        pass


def read_blocked(page) -> list:
    try:
        return list(page.evaluate("window.__jaRefBlocked || []") or [])
    except Exception:
        return []
