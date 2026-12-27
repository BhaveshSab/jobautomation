"""Perceiver: layout-agnostic structured read of the page.

Traverses iframes (same- and cross-origin, via Playwright's frame API) and OPEN
shadow DOM (via a JS walker). Produces an indexed element map (data-ja-id),
a scoped aria-snapshot for LLM context, repeatable-section triggers, and the
final-submit candidates (never clicked).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

log_name = "jobauto.autofill.perceiver"


@dataclass
class Field:
    ja_id: str
    frame_url: str
    in_shadow_dom: bool
    tag: str
    type: str                     # input type | textarea | select | contenteditable | combobox | radiogroup | checkbox-group | date
    role: str
    label: str                    # best single question/label text
    aria_label: str = ""
    placeholder: str = ""
    required: bool = False
    current_value: str = ""
    checked: bool | None = None   # checkboxes/radios
    options: list[dict] = field(default_factory=list)   # [{value,label,selected}]
    maxlength: int | None = None
    pattern: str = ""
    rows: int | None = None
    in_shadow: bool = False
    name: str = ""
    unlabeled: bool = False
    sensitive: bool = False       # password-like: never read/filled
    frame_index: int = 0

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        d["in_shadow_dom"] = self.in_shadow_dom
        return d


@dataclass
class Perception:
    fields: list[Field]
    final_candidates: list[dict]
    add_section_triggers: list[dict]
    form_present: bool
    aria_snapshot: str
    frames: list[str]
    password_present: bool
    unlabeled_ja_ids: list[str]

    def counts(self) -> dict:
        return {"fields": len(self.fields), "final_candidates": len(self.final_candidates),
                "frames": len(self.frames), "password_present": self.password_present}


_WALKER_JS = r"""
(prefix) => {
  const out = { fields: [], finals: [], add_triggers: [], passwordSeen: false, shadowHosts: 0 };
  try { for (const e of document.querySelectorAll('[data-ja-id]')) e.removeAttribute('data-ja-id'); } catch (e) { /* ignore */ }
  let n = 0;
  const nextId = () => `${prefix}-${String(++n).padStart(4, '0')}`;
  const SKIP_TYPES = new Set(['hidden', 'reset', 'image']);
  const ARIA_FILLABLE = new Set(['combobox', 'radiogroup', 'checkbox', 'radio', 'listbox', 'spinbutton', 'slider', 'switch', 'textbox']);

  function rectOf(el) {
    try { const r = el.getBoundingClientRect(); return { w: r.width, h: r.height, top: r.top, left: r.left }; }
    catch (e) { return { w: 0, h: 0, top: 0, left: 0 }; }
  }
  function styleOf(el) {
    try { const s = window.getComputedStyle(el); return { display: s.display, visibility: s.visibility, opacity: s.opacity }; }
    catch (e) { return { display: 'block', visibility: 'visible', opacity: '1' }; }
  }
  function isDisabled(el) {
    return !!(el.disabled || el.getAttribute('aria-disabled') === 'true' || el.closest('[aria-disabled="true"]'));
  }
  function isVisibleEnough(el) {
    const r = rectOf(el); const s = styleOf(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    if (parseFloat(s.opacity || '1') === 0 && !(el.type === 'file')) {
      // fully transparent but file inputs are often visually hidden on purpose; keep those
      return el.type === 'file';
    }
    if (el.type === 'file') return true;               // keep file inputs even when visually hidden
    if (r.w <= 1 && r.h <= 1) {
      // zero-rect: keep if it has a usable tag but mark via unlabeled flag; skip otherwise
      const t = (el.tagName || '').toLowerCase();
      if (t === 'input' && el.type === 'checkbox') return false;
      return false;
    }
    return true;
  }
  function rootOf(el) {
    const r = el.getRootNode && el.getRootNode();
    return (r && r.querySelector) ? r : document;   // pierce shadow roots for label lookup
  }
  function byIdIn(root, i) {
    if (root.getElementById) { const e = root.getElementById(i); if (e) return e; }
    const esc = (window.CSS && CSS.escape) ? CSS.escape(i) : i;
    return root.querySelector('#' + esc);
  }
  function labelText(el) {
    const root = rootOf(el);
    // 1) <label for=id>
    const id = el.id;
    if (id) {
      const esc = (window.CSS && CSS.escape) ? CSS.escape(id) : id;
      const lab = root.querySelector(`label[for="${esc}"]`);
      if (lab && lab.innerText.trim()) return lab.innerText.trim();
    }
    // 2) wrapping <label>
    const wrap = el.closest && el.closest('label');
    if (wrap && wrap.innerText.trim()) return wrap.innerText.trim();
    // 3) aria-labelledby
    const lb = el.getAttribute('aria-labelledby');
    if (lb) {
      const txt = lb.split(/\s+/).map(i => { const e = byIdIn(root, i); return e ? e.innerText.trim() : ''; }).filter(Boolean).join(' ');
      if (txt) return txt;
    }
    // 4) aria-label
    const al = el.getAttribute('aria-label');
    if (al && al.trim()) return al.trim();
    // 5) closest question-ish container (Google Forms listitem / fieldset legend / form groups)
    const cont = el.closest && el.closest('[role=listitem], fieldset, [role=group], .form-group, .form-field, .field, .question, .validation, .jobs-easy-apply-form-section__grouping');
    if (cont) {
      const h = cont.querySelector('legend, [role=heading], h1, h2, h3, h4, h5, h6, .freebirdFormviewerComponentsQuestionBaseTitle, .fb-form-element-label');
      if (h && h.innerText.trim()) return h.innerText.trim();
      let t = (cont.innerText || '').trim().split('\n')[0];
      if (t && t.length <= 250) return t;
    }
    // 6) placeholder / name as last resorts
    const ph = el.getAttribute('placeholder'); if (ph && ph.trim()) return ph.trim();
    const nm = el.getAttribute('name'); if (nm) return nm.replace(/[_\-\[\]]/g, ' ').trim();
    return '';
  }
  // Question text for a radio/checkbox member: the option's own label is NOT the question.
  // Walk up the ancestors looking for a sibling/ancestor label, legend or heading that is
  // not the option label (e.g. Keka: .validation > label = question, .form-check-label = option).
  function questionOf(el, optionLabel) {
    const opt = (optionLabel || '').replace(/\s+/g, ' ').trim().toLowerCase();
    let node = el.parentElement;
    for (let depth = 0; depth < 6 && node; depth++, node = node.parentElement) {
      let cands = [];
      try {
        cands = Array.from(node.querySelectorAll(':scope > label, :scope > legend, :scope > h1, :scope > h2, :scope > h3, :scope > h4, :scope > h5, :scope > h6, :scope > div > label, :scope > div > legend, :scope > div > [role=heading]'));
      } catch (e) { cands = []; }
      for (const l of cands) {
        if (l.contains(el)) continue;
        if (l.classList && l.classList.contains('form-check-label')) continue;
        const t = (l.innerText || '').replace(/\s+/g, ' ').trim();
        if (!t || t.length < 5) continue;
        const low = t.toLowerCase();
        if (low === opt) continue;
        if (/^(select|choose|please select|type your response|option)\b/i.test(low) && low.length < 18) continue;
        return t;
      }
    }
    return '';
  }
  function optionsOf(el) {
    if (el.tagName === 'SELECT') {
      return Array.from(el.options || []).map(o => ({ value: o.value, label: (o.textContent || '').trim(), selected: o.selected }));
    }
    const role = el.getAttribute('role');
    if (role === 'radiogroup') {
      return Array.from(el.querySelectorAll('[role=radio]')).map(r => ({
        value: r.getAttribute('value') || (r.getAttribute('aria-label') || r.innerText || '').trim(),
        label: (r.getAttribute('aria-label') || r.innerText || '').trim(),
        selected: r.getAttribute('aria-checked') === 'true'
      }));
    }
    return [];
  }
  function baseInfo(el, kind) {
    const jaId = nextId();
    el.setAttribute('data-ja-id', jaId);
    const label = labelText(el).replace(/\s+/g, ' ').slice(0, 300);
    return {
      ja_id: jaId, kind: kind,
      tag: (el.tagName || '').toLowerCase(),
      type: kind === 'input' ? (el.type || 'text') : kind,
      role: el.getAttribute('role') || '',
      label: label,
      aria_label: (el.getAttribute('aria-label') || '').trim(),
      placeholder: (el.getAttribute('placeholder') || '').trim(),
      required: !!(el.required || el.getAttribute('aria-required') === 'true' || /\*\s*$/.test(label) || el.closest && el.closest('[aria-required="true"]')),
      maxlength: (() => { const m = parseInt(el.getAttribute('maxlength') || '-1', 10); return m >= 0 && m < 100000 ? m : null; })(),
      pattern: el.getAttribute('pattern') || '',
      rows: el.tagName === 'TEXTAREA' ? (parseInt(el.getAttribute('rows') || '0', 10) || 3) : null,
      name: el.getAttribute('name') || '',
      unlabeled: !label,
      options: optionsOf(el),
      in_shadow_dom: false
    };
  }
  function* walkAll(root, shadow) {
    let els;
    try { els = root.querySelectorAll('*'); } catch (e) { return; }
    for (const el of els) {
      yield { el, shadow };
      if (el.shadowRoot) { out.shadowHosts += 1; yield* walkAll(el.shadowRoot, true); }
    }
  }

  for (const { el, shadow } of walkAll(document, false)) {
    if (!el || !el.tagName) continue;
    if (isDisabled(el)) continue;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const role = (el.getAttribute('role') || '').toLowerCase();
    // select2 renders a visible span inside the real combobox container; that span is display
    // text, not a fillable field (typing into it fails and duplicates the combobox).
    if (el.closest && el.closest('.select2-selection') && !(el.classList && el.classList.contains('select2-selection'))) continue;

    // ---- final-submit candidates (never clicked) ----
    const isSubmitBtn = (tag === 'input' && (type === 'submit' || type === 'image')) ||
                        (tag === 'button' && (!type || type === 'submit')) ||
                        role === 'button' && /submit|apply|confirm|finish|complete/i.test((el.innerText || el.getAttribute('aria-label') || ''));
    // limit final candidates to buttons likely inside/near a form
    if (isSubmitBtn) {
      const info = baseInfo(el, 'final-candidate');
      info.in_shadow_dom = shadow;
      info.inner_text = (el.innerText || '').trim().slice(0, 120);
      info.aria_label = (el.getAttribute('aria-label') || '').trim();
      out.finals.push(info);
      continue;
    }

    // ---- repeatable section triggers ("+ Add education") ----
    if (/add\s+(another\s+)?(education|school|experience|work|position|project)/i.test((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))) {
      if (tag === 'button' || role === 'button' || tag === 'a' || tag === 'div') {
        const info = baseInfo(el, 'add-section');
        info.in_shadow_dom = shadow;
        info.inner_text = (el.innerText || '').trim().slice(0, 120);
        out.add_triggers.push(info);
        continue;
      }
    }

    const ARIA_WIDGET_ROLES = new Set(['combobox', 'radiogroup', 'checkbox', 'switch', 'textbox', 'spinbutton']);
    // ---- native radio/checkbox groups (grouped in Python) ----
    if (tag === 'input' && (type === 'radio' || type === 'checkbox')) {
      if (!isVisibleEnough(el)) continue;
      const info = baseInfo(el, type === 'radio' ? 'native-radio' : 'native-checkbox');
      info.in_shadow_dom = shadow;
      info.checked = el.checked;
      info.current_value = (el.value || '').slice(0, 100);
      info.option_label = labelText(el).replace(/\s+/g, ' ').trim().slice(0, 150);
      // the QUESTION text lives in the container/ancestor (legend/listitem/label), not the option's own label
      const cont = el.closest && el.closest('[role=listitem], fieldset, [role=group], .form-group, .form-field, .field, .question, .validation');
      let q = '';
      if (cont) {
        const h = cont.querySelector('legend, [role=heading], h1, h2, h3, h4, h5, h6, .freebirdFormviewerComponentsQuestionBaseTitle, .fb-form-element-label');
        q = ((h && h.innerText) || '').replace(/\s+/g, ' ').trim();
      }
      if (!q || q.toLowerCase() === info.option_label.toLowerCase()) q = questionOf(el, info.option_label);
      info.question = q.slice(0, 250);
      if (/\*\s*$/.test(info.question) || /\brequired\b/i.test(info.question)) info.required = true;
      out.fields.push(info);
      continue;
    }
    if (tag === 'input' && type === 'password') { out.passwordSeen = true; continue; }
    // ---- ARIA widgets FIRST (role wins over native tag) ----
    if (role === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox') {
      if (!isVisibleEnough(el)) continue;
      const info = baseInfo(el, 'combobox');
      info.in_shadow_dom = shadow;
      info.current_value = ((tag === 'INPUT' ? el.value : el.innerText) || '').trim().slice(0, 120);
      out.fields.push(info);
      continue;
    }
    if (role === 'radiogroup') {
      if (!isVisibleEnough(el)) continue;
      const info = baseInfo(el, 'radiogroup');
      info.in_shadow_dom = shadow;
      info.current_value = '';
      out.fields.push(info);
      continue;
    }
    if (role === 'checkbox' || role === 'switch') {
      if (!isVisibleEnough(el)) continue;
      const info = baseInfo(el, role);
      info.in_shadow_dom = shadow;
      info.checked = el.getAttribute('aria-checked') === 'true';
      info.current_value = info.checked ? 'true' : 'false';
      out.fields.push(info);
      continue;
    }
    if (role === 'textbox' || role === 'spinbutton') {
      if (!isVisibleEnough(el)) continue;
      const info = baseInfo(el, 'input');
      info.role = role;
      info.in_shadow_dom = shadow;
      info.current_value = (el.innerText || el.getAttribute('aria-valuenow') || '').toString().slice(0, 120);
      out.fields.push(info);
      continue;
    }
    // ---- fillable native elements ----
    if (tag === 'input' && !SKIP_TYPES.has(type) && type !== 'password' && type !== 'submit' && type !== 'button' && type !== 'reset' && !ARIA_WIDGET_ROLES.has(role)) {
      if (!isVisibleEnough(el)) continue;
      const info = baseInfo(el, 'input');
      info.in_shadow_dom = shadow;
      info.current_value = (el.value || '').slice(0, 300);
      out.fields.push(info);
      continue;
    }
    if (tag === 'textarea') {
      if (!isVisibleEnough(el)) continue;
      const info = baseInfo(el, 'textarea');
      info.in_shadow_dom = shadow;
      info.current_value = (el.value || '').slice(0, 300);
      out.fields.push(info);
      continue;
    }
    if (tag === 'select') {
      if (!isVisibleEnough(el)) continue;
      const info = baseInfo(el, 'select');
      info.in_shadow_dom = shadow;
      info.current_value = (el.value || '').slice(0, 100);
      out.fields.push(info);
      continue;
    }
    if (el.isContentEditable) {
      if (!isVisibleEnough(el)) continue;
      const info = baseInfo(el, 'contenteditable');
      info.in_shadow_dom = shadow;
      info.current_value = (el.innerText || '').slice(0, 300);
      out.fields.push(info);
      continue;
    }
  }
  return out;
}
"""


def _group_native_inputs(fields: list[Field]) -> list[Field]:
    """Group native radios by (frame, name) into one radiogroup-like field."""
    out: list[Field] = []
    radio_groups: dict[tuple[int, str], list[Field]] = {}
    for f in fields:
        if f.type == "native-radio" and f.name:
            radio_groups.setdefault((f.frame_index, f.name), []).append(f)
        else:
            out.append(f)
    for (fidx, name), members in radio_groups.items():
        first = members[0]
        options = [{"value": m.current_value or m.option_label or m.label,
                    "label": m.option_label or m.current_value or m.label,
                    "selected": bool(m.checked)} for m in members]
        # group label: the question comes from the container (legend/listitem/heading)
        questions = [m.__dict__.get("question", "") for m in members if m.__dict__.get("question")]
        fallback = min((m.label for m in members if m.label and m.label != m.option_label), default=first.label)
        label = (max(questions, key=len) if questions else fallback) or first.label
        out.append(Field(
            ja_id=first.ja_id, frame_url=first.frame_url, in_shadow_dom=first.in_shadow_dom,
            tag="input", type="radiogroup", role="radiogroup", label=label,
            required=any(m.required for m in members), options=options,
            name=name, in_shadow=first.in_shadow_dom, frame_index=first.frame_index,
        ))
    # convert native-checkbox stray type to checkbox
    for f in out:
        if f.type == "native-checkbox":
            f.type = "checkbox"
            if not f.options and getattr(f, "option_label", ""):
                f.options = [{"value": f.current_value, "label": f.option_label, "selected": bool(f.checked)}]
    return out


def _aria_snapshot(page) -> str:
    for sel in ("form", "main", "[role=dialog]", "body"):
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            snap = loc.aria_snapshot(timeout=2000)
            if snap and len(snap) > 40:
                return snap[:6000]
        except Exception:
            continue
    return ""


def perceive(page) -> Perception:
    fields: list[Field] = []
    finals: list[dict] = []
    add_triggers: list[dict] = []
    password_present = False
    frames = list(page.frames)
    for idx, frame in enumerate(frames):
        prefix = f"f{idx}"
        try:
            data = frame.evaluate(_WALKER_JS, prefix)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        password_present = password_present or bool(data.get("passwordSeen"))
        for item in data.get("fields", []) or []:
            fields.append(Field(
                ja_id=item.get("ja_id", ""), frame_url=frame.url, in_shadow_dom=bool(item.get("in_shadow_dom")),
                tag=item.get("tag", ""), type=item.get("type", "") or item.get("kind", ""),
                role=item.get("role", ""), label=item.get("label", ""), aria_label=item.get("aria_label", ""),
                placeholder=item.get("placeholder", ""), required=bool(item.get("required")),
                current_value=item.get("current_value", ""), checked=item.get("checked"),
                options=list(item.get("options", []) or []), maxlength=item.get("maxlength"),
                pattern=item.get("pattern", ""), rows=item.get("rows"), name=item.get("name", ""),
                unlabeled=bool(item.get("unlabeled")), frame_index=idx,
            ))
            # preserve option_label (used for native checkbox groups)
            if item.get("option_label"):
                fields[-1].__dict__["option_label"] = item["option_label"]
            if item.get("question"):
                fields[-1].__dict__["question"] = item["question"]
        for item in data.get("finals", []) or []:
            finals.append({"ja_id": item.get("ja_id"), "text": item.get("inner_text", "") or item.get("aria_label", ""),
                           "tag": item.get("tag"), "type": item.get("type"),
                           "frame_url": frame.url, "in_shadow_dom": bool(item.get("in_shadow_dom"))})
        for item in data.get("add_triggers", []) or []:
            add_triggers.append({"ja_id": item.get("ja_id"), "text": item.get("inner_text", ""),
                                 "frame_url": frame.url})
    fields = _group_native_inputs(fields)
    unlabeled = [f.ja_id for f in fields if f.unlabeled]
    return Perception(
        fields=fields, final_candidates=finals, add_section_triggers=add_triggers,
        form_present=bool(fields), aria_snapshot=_aria_snapshot(page),
        frames=[f.url for f in frames], password_present=password_present,
        unlabeled_ja_ids=unlabeled,
    )


def perception_to_json(p: Perception, cap: int = 9000) -> str:
    """Compact JSON of the map for the LLM mapper pass (no secrets)."""
    items = []
    for f in p.fields:
        items.append({
            "ja_id": f.ja_id, "tag": f.tag, "type": f.type, "role": f.role,
            "label": f.label[:200], "placeholder": f.placeholder[:80],
            "required": f.required, "current_value": ("" if f.sensitive else f.current_value[:80]),
            "checked": f.checked, "options": f.options[:40],
            "maxlength": f.maxlength, "pattern": f.pattern, "rows": f.rows,
            "frame": f.frame_url[:120], "shadow": f.in_shadow_dom,
        })
    blob = json.dumps(items, ensure_ascii=False)
    return blob[:cap]
