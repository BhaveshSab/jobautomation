"""Verifier + review overlay.

Re-reads every acted field (masked/auto-cleared detection), retries common
formats once (phone/email/date), flags validation errors, draws the
non-blocking review overlay, then RELEASES the submit guard for the human.
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("jobauto.autofill.verifier")

_PHONE_RX = re.compile(r"\b(phone|mobile|contact|tel|whatsapp)\b", re.I)
_EMAIL_RX = re.compile(r"\be-?mail\b", re.I)
_DATE_RX = re.compile(r"\b(date|dob|birth|graduation|start)\b", re.I)

_ERROR_SEL = ("[aria-invalid='true'], [aria-invalid=\"true\"], .error, .field-error, .validation-error, "
              "[role=alert], .invalid-feedback, .error-message")



def _locate_all(page, ja_id):
    for fr in page.frames:
        try:
            loc = fr.locator(f'[data-ja-id="{ja_id}"]')
            if loc.count():
                return loc.first
        except Exception:
            continue
    return None


def _field_filled_or_checked(page, ja_id: str) -> bool:
    loc = _locate_all(page, ja_id)
    if loc is None:
        return False
    try:
        tag = (loc.evaluate("e => e.tagName") or "").upper()
        role = (loc.get_attribute("role") or "").lower()
        typ = (loc.get_attribute("type") or "").lower()
        if tag == "INPUT" and typ == "checkbox":
            return loc.is_checked(timeout=800)
        if role in ("checkbox", "switch", "radio"):
            return (loc.get_attribute("aria-checked") or "false").lower() == "true"
        val = _read_value(loc)
        return bool(val.strip())
    except Exception:
        return False

def _read_value(loc) -> str:
    try:
        tag = (loc.evaluate("e => e.tagName") or "").upper()
    except Exception:
        tag = ""
    try:
        if tag in ("INPUT", "TEXTAREA", "SELECT"):
            return loc.input_value(timeout=1200) or ""
        if tag:
            return (loc.inner_text(timeout=1200) or "").strip()
        return ""
    except Exception:
        return ""


def _checkbox_state(loc) -> bool:
    try:
        if (loc.evaluate("e => e.tagName") or "").upper() == "INPUT":
            return loc.is_checked(timeout=1000)
        return (loc.get_attribute("aria-checked") or "false") == "true"
    except Exception:
        return False


def _correction_attempts(value: str, kind: str) -> list[str]:
    if kind == "phone":
        digits = re.sub(r"\D", "", value or "")
        if len(digits) == 12 and digits.startswith("91"):
            return ["+" + digits, digits, "+91 " + digits[2:], f"0{digits[2:]}"]
        if len(digits) == 10:
            return ["+91" + digits, "91" + digits, digits, f"+91 {digits[:5]} {digits[5:]}"]
        return [digits]
    if kind == "email":
        return [(value or "").strip().lower()]
    return []


def count_unmarked_visible(page) -> int:
    """Count visible form controls that still have no data-ja-id (a conditional reveal adds more)."""
    new_visible = 0
    try:
        unmarked = page.locator(
            "input:not([type=hidden]):not([type=submit]):not([type=button]):not([data-ja-id]), "
            "textarea:not([data-ja-id]):not([id^=g-recaptcha-response]), "
            "select:not([data-ja-id])")
        n = min(unmarked.count(), 50)
        for i in range(n):
            try:
                el = unmarked.nth(i)
                if not el.is_visible():
                    continue
                try:
                    if el.is_disabled():
                        continue
                except Exception:
                    pass
                try:
                    nm = (el.get_attribute("name") or "").lower()
                    if "recaptcha" in nm:
                        continue
                except Exception:
                    pass
                new_visible += 1
            except Exception:
                continue
    except Exception:
        pass
    return new_visible


def verify_actions(page, perception_fields, actions, results) -> dict:
    """Re-read acted fields; retry one format fix; collect attention items."""
    fmap = {f.ja_id: f for f in perception_fields}
    filled, attention, retried = 0, [], 0
    new_filled_ids: list[str] = []

    for ja_id, rep in list(results.items()):
        act = rep.get("action")
        if act in ("skip", "click_safe_nav", "click_add_section", "upload"):
            if act == "upload" and rep.get("ok"):
                filled += 1
                new_filled_ids.append(ja_id)
                continue
            if act == "skip" and _field_filled_or_checked(page, ja_id):
                filled += 1          # user (or a previous pass) filled it — don't nag
                rep["ok"] = True
                rep["detail"] = "filled (by you or a previous pass)"
                continue
            if not rep.get("ok") and rep.get("needs_human", True):
                f = fmap.get(ja_id)
                attention.append({"ja_id": ja_id, "label": _lab(f), "reason": rep.get("detail", "needs you")})
            continue
        if not rep.get("ok"):
            attention.append({"ja_id": ja_id, "label": _lab(fmap.get(ja_id)), "reason": rep.get("detail", "failed")})
            continue
        loc = None
        for fr in page.frames:
            try:
                l = fr.locator(f'[data-ja-id="{ja_id}"]')
                if l.count():
                    loc = l.first
                    break
            except Exception:
                pass
        if loc is None:
            continue
        # re-read & retry
        if act in ("fill", "date"):
            val = _read_value(loc)
            if val.strip():
                filled += 1
                new_filled_ids.append(ja_id)
                continue
            # auto-cleared -> one retry with a corrected format guess
            f = fmap.get(ja_id)
            label = (f.label if f else "") or ""
            kind = "phone" if _PHONE_RX.search(label) else ("email" if _EMAIL_RX.search(label) else ("date" if _DATE_RX.search(label) else ""))
            original = next((a.value for a in actions if a.ja_id == ja_id), "")
            fixed = _correction_attempts(original, kind)
            retried += 1
            done = False
            for candidate in fixed:
                try:
                    loc.click(timeout=1200)
                    loc.fill(candidate, timeout=1500)
                    if _read_value(loc).strip():
                        done = True
                        break
                except Exception:
                    continue
            if done:
                filled += 1
                new_filled_ids.append(ja_id)
                rep["detail"] = "retyped with corrected format"
            else:
                rep.update(ok=False, detail="value auto-cleared by the app — retyped, still empty")
                attention.append({"ja_id": ja_id, "label": _lab(f), "reason": rep["detail"]})
        elif act in ("select", "combobox_pick"):
            val = _read_value(loc)
            if val.strip() or rep.get("detail") == "selected (display unverified)":
                filled += 1
                new_filled_ids.append(ja_id)
            else:
                rep.update(ok=False, detail="selection did not stick / not visible")
                attention.append({"ja_id": ja_id, "label": _lab(fmap.get(ja_id)), "reason": rep["detail"]})
        elif act in ("check", "uncheck"):
            want = act == "check"
            if _checkbox_state(loc) == want:
                filled += 1
                new_filled_ids.append(ja_id)
            else:
                rep.update(ok=False, detail="checkbox state flipped back by the app")
                attention.append({"ja_id": ja_id, "label": _lab(fmap.get(ja_id)), "reason": rep["detail"]})

    # visible validation errors (non-blocking, informational)
    page_errors: list[str] = []
    try:
        errs = page.locator(_ERROR_SEL)
        n = min(errs.count(), 10)
        for i in range(n):
            e = errs.nth(i)
            try:
                if not e.is_visible():
                    continue
                t = (e.inner_text(timeout=300) or "").strip()
                if t and len(t) < 200:
                    page_errors.append(t)
            except Exception:
                continue
    except Exception:
        pass

    # fields revealed by our actions that have no data-ja-id yet
    new_visible = count_unmarked_visible(page)

    return {"filled": filled, "new_filled": len(new_filled_ids), "new_filled_ids": new_filled_ids,
            "attention": attention, "page_errors": page_errors,
            "new_visible_fields": new_visible, "retried": retried}


def _lab(f) -> str:
    if not f:
        return ""
    return (f.label or f.placeholder or f.name or "")[:80]


_OVERLAY_JS = r"""
(args) => {
  const filledCount = args.filled || 0; const attentionCount = args.attention || 0;
  document.querySelectorAll('[data-ja-overlay]').forEach(e => e.remove());
  const style = document.createElement('style');
  style.setAttribute('data-ja-overlay', 'style');
  style.textContent =
    '[data-ja-filled="1"]{outline:2px solid #16a34a !important;outline-offset:1px !important;}' +
    '[data-ja-attention="1"]{outline:2.5px solid #e11d48 !important;outline-offset:1px !important;}';
  document.head.appendChild(style);
  document.querySelectorAll('[data-ja-attention="1"]').forEach(el => {
    if (!el.getAttribute('title')) el.setAttribute('title', 'Needs your input — see the Ready for Review badge');
  });
  const badge = document.createElement('div');
  badge.setAttribute('data-ja-overlay', 'badge');
  badge.style.cssText = 'position:fixed;bottom:18px;right:18px;z-index:2147483647;background:#0f172a;color:#fff;'
    + 'font:600 13px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:12px 16px;border-radius:12px;'
    + 'box-shadow:0 8px 30px rgba(0,0,0,.45);max-width:340px;pointer-events:auto;border:1px solid #334155';
  const x = document.createElement('button');
  x.textContent = '×';
  x.setAttribute('aria-label', 'Dismiss review badge');
  x.style.cssText = 'position:absolute;top:2px;right:8px;background:transparent;color:#94a3b8;border:none;font-size:18px;cursor:pointer';
  x.addEventListener('click', () => badge.remove());
  const title = document.createElement('div');
  title.textContent = 'Ready for Review — NOT Submitted';
  title.style.cssText = 'color:#4ade80;font-size:13px;margin-bottom:2px;padding-right:16px';
  const sub = document.createElement('div');
  sub.textContent = `${filledCount} filled · ${attentionCount} need attention`;
  sub.style.cssText = 'color:#e2e8f0;font-weight:500;font-size:12px';
  badge.appendChild(x); badge.appendChild(title); badge.appendChild(sub);
  document.body.appendChild(badge);
  return true;
}
"""

_TAG_JS = r"""
(args) => {
  const q = (root) => {
    for (const el of root.querySelectorAll('[data-ja-id="' + args.ja_id + '"]')) return el;
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) { const f = q(el.shadowRoot); if (f) return f; }
    }
    return null;
  };
  const el = q(document);
  if (el) {
    el.setAttribute(args.attr, '1');
    if (args.title) el.setAttribute('title', args.title);
  }
  return !!el;
}
"""


def tag_results(page, results) -> None:
    """Mark actioned elements so the overlay can outline them (stable across re-scans)."""
    fills = [jid for jid, r in results.items()
             if r.get("ok") and r.get("action") in ("fill", "date", "select", "combobox_pick", "check", "upload")]
    attn = [jid for jid, r in results.items() if not r.get("ok")]
    for attr, ids in (("data-ja-filled", fills), ("data-ja-attention", attn)):
        for ja_id in ids:
            reason = ""
            if attr == "data-ja-attention":
                r = results.get(ja_id) or {}
                reason = str(r.get("detail") or r.get("reason") or "")[:240]
            for fr in page.frames:
                try:
                    fr.evaluate(_TAG_JS, {"ja_id": ja_id, "attr": attr, "title": reason})
                except Exception:
                    pass


def inject_overlay(page, filled_count: int, attention_count: int) -> bool:
    try:
        page.evaluate(_OVERLAY_JS, {"filled": int(filled_count), "attention": int(attention_count)})
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("overlay injection failed: %s", e)
        return False
