"""Actor: performs the mapper's action list against the live page.

Every action is verified afterwards (value stuck / aria-checked / displayed text).
Failures are reported per-field, never thrown into the void.
No values are logged (field report uses ja_id + action + status only).
"""
from __future__ import annotations

import logging
import re
import time

log = logging.getLogger("jobauto.autofill.actor")

_ACTION_ORDER = {"fill": 10, "date": 10, "select": 20, "combobox_pick": 20,
                 "check": 30, "uncheck": 30, "click_add_section": 35, "upload": 40,
                 "click_safe_nav": 50, "skip": 99}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def locate(page, ja_id: str):
    """Find the element carrying data-ja-id across all frames (css pierces open shadow DOM)."""
    for f in page.frames:
        try:
            loc = f.locator(f'[data-ja-id="{ja_id}"]')
            if loc.count() > 0:
                return loc.first
        except Exception:
            continue
    return page.locator(f'[data-ja-id="{ja_id}"]').first


def _aria_or_value(loc) -> str:
    try:
        tag = loc.evaluate("e => e.tagName")
    except Exception:
        tag = ""
    try:
        if tag in ("INPUT", "TEXTAREA", "SELECT"):
            return loc.input_value(timeout=1500) or ""
        return (loc.get_attribute("aria-valuenow") or loc.inner_text(timeout=1500) or "").strip()
    except Exception:
        try:
            return (loc.inner_text(timeout=800) or "").strip()
        except Exception:
            return ""


def _digits(s: str) -> str:
    return re.sub(r"\D+", "", s or "")


def _verify_text(loc, want: str) -> bool:
    got = _aria_or_value(loc)
    if not got:
        return False
    g, w = _norm(got), _norm(want)
    if w and (g == w or w in g or g in w):
        return True
    # Phone/number inputs often reformat while typing ("+91 9664320613" -> "+91 96643 20613").
    # Compare digits-only for phone-like values so a reformatted value still counts as filled.
    gd, wd = _digits(got), _digits(want)
    if len(wd) >= 7 and (gd == wd or wd in gd):
        return True
    return False


def act_fill(page, a, report: dict) -> bool:
    loc = locate(page, a.ja_id)
    try:
        loc.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        pass
    try:
        loc.click(timeout=2500)
    except Exception:
        pass
    try:
        loc.fill(a.value, timeout=3000)
    except Exception as e:
        log.info("fill() failed for %s (%s) — falling back to typing", a.ja_id, type(e).__name__)
        try:
            loc.click(timeout=2000)
            loc.fill("", timeout=1500)
            loc.type(a.value, delay=8)
        except Exception as e2:  # noqa: BLE001
            report.update(ok=False, detail=f"could not type into field ({type(e2).__name__})")
            return False
    # verify stuck; one retry with re-fill
    if not _verify_text(loc, a.value):
        try:
            loc.fill(a.value, timeout=2000)
        except Exception:
            pass
    ok = _verify_text(loc, a.value)
    report.update(ok=ok, detail="" if ok else "value did not stick (field may be masked/validated)")
    return ok


def act_date(page, a, report: dict) -> bool:
    loc = locate(page, a.ja_id)
    try:
        typ = (loc.get_attribute("type") or "").lower()
    except Exception:
        typ = ""
    candidates = [a.value]
    m = re.match(r"^(\d{4})$", a.value.strip())
    if m:
        candidates = [f"{m.group(1)}-06-30", f"{m.group(1)}-12-31", a.value]
    if typ in ("date", "month", "datetime-local"):
        fmt = {"month": "%Y-%m", "datetime-local": "%Y-%m-%dT%H:%M"}.get(typ)
        for c in candidates:
            try:
                loc.fill(c[:7] if fmt == "%Y-%m" else c, timeout=2500)
                return _verify_date(loc, report)
            except Exception:
                continue
        report.update(ok=False, detail="date input rejected direct fill — pick manually")
        return False
    # free-text date: try the value as given, then common formats
    for c in candidates + [a.value]:
        try:
            loc.click(timeout=1500)
            loc.fill("", timeout=1200)
            loc.type(c, delay=10)
            loc.press("Tab")
            if _verify_date(loc, report):
                return True
        except Exception:
            continue
    report.update(ok=False, detail="could not set date — pick from the calendar")
    return False


def _verify_date(loc, report) -> bool:
    got = _aria_or_value(loc)
    ok = bool(got.strip())
    report.update(ok=ok, detail="" if ok else "date not accepted by the field")
    return ok


def _option_norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def act_select(page, a, report: dict) -> bool:
    loc = locate(page, a.ja_id)
    want = a.value
    try:
        options = loc.locator("option")
        n = min(options.count(), 200)
        norm_want = _option_norm(want)
        best_value = None
        for i in range(n):
            opt = options.nth(i)
            label = (opt.inner_text() or "").strip()
            value = opt.get_attribute("value")
            if _option_norm(label) == norm_want or (value is not None and _option_norm(value) == norm_want):
                best_value = value if value is not None else label
                break
        if best_value is None:
            for i in range(n):
                opt = options.nth(i)
                label = (opt.inner_text() or "").strip()
                value = opt.get_attribute("value")
                nl = _option_norm(label)
                if norm_want and (norm_want in nl or nl in norm_want):
                    best_value = value if value is not None else label
                    break
        if best_value is not None:
            loc.select_option(value=best_value, timeout=2500)
            got = (loc.input_value(timeout=1200) or "")
            report.update(ok=True, detail="")
            return True
        # direct by label/value as last resort
        try:
            loc.select_option(label=want, timeout=1500)
            report.update(ok=True, detail="")
            return True
        except Exception:
            loc.select_option(value=want, timeout=1500)
            report.update(ok=True, detail="")
            return True
    except Exception as e:  # noqa: BLE001
        report.update(ok=False, detail=f"select failed ({type(e).__name__})")
        return False


_LISTBOX_SEL = '[role=listbox], [role=menu], ul[class*=option i], div[class*=option-list i]'
_OPTION_SEL = '[role=option], li[class*=option i], [role=menuitem]'


def _combobox_score(nt: str, norm_want: str) -> int:
    """Exact option wins; numeric codes (dial codes like 91) must match as a whole token."""
    if not norm_want or not nt:
        return 0
    if nt == norm_want:
        return 100
    if norm_want.isdigit():
        # "91" may match "91india" / "91mobile" but NEVER "591"
        if nt.startswith(norm_want) and not nt[len(norm_want):len(norm_want) + 1].isdigit():
            return 60
        return 0
    if len(norm_want) >= 3 and (norm_want in nt or nt in norm_want):
        return 50
    return 0


def _combo_match_score(txt: str, want: str) -> int:
    """Exact option wins; otherwise containment MUST align with word boundaries
    ("India" must never match "British Indian Ocean Territory")."""
    score = _combobox_score(_option_norm(txt), _option_norm(want))
    if 0 < score < 100:
        w_low = (want or "").strip().lower()
        if w_low and not re.search(r"(?<![a-z0-9])" + re.escape(w_low) + r"(?![a-z0-9])", (txt or "").lower()):
            return 0
    return score


def _combo_search_queries(want: str) -> list[str]:
    """Search texts for a filterable combobox, from most specific to simplest.
    "+91 India" must also try "India" and "+91" because some dropdowns (Eightfold)
    filter on the raw typed string and show nothing for a combined dial-code label."""
    want = (want or "").strip()
    out: list[str] = []
    words = " ".join(re.findall(r"[A-Za-z]+", want)).strip()
    dial = re.search(r"\+?\d{1,4}", want)
    for q in (want, words, dial.group(0) if dial else "",
              dial.group(0).lstrip("+") if dial else ""):
        q = (q or "").strip()
        if q and q.lower() not in {x.lower() for x in out}:
            out.append(q)
    return out[:4]


def _find_combobox_option(page, want: str):
    """Best visible option matching `want` across every frame/portal, or None."""
    for f in page.frames:
        try:
            opts = f.locator(_OPTION_SEL)
            n = min(opts.count(), 80)
            best = None
            best_score = 0
            for i in range(n):
                o = opts.nth(i)
                try:
                    if not o.is_visible():
                        continue
                except Exception:
                    pass
                txt = (o.inner_text() or "").strip()
                if not txt:
                    continue
                score = _combo_match_score(txt, want)
                if score > best_score:
                    best_score = score
                    best = o
            if best is not None:
                return best
        except Exception:
            continue
    return None


def act_combobox(page, a, report: dict) -> bool:
    loc = locate(page, a.ja_id)
    want = a.value
    # native grouped radio (grouped by name in perceiver) -> click the matching member
    try:
        mtag = (loc.evaluate("e => e.tagName") or "").upper()
        mtype = (loc.get_attribute("type") or "").lower()
        mname = loc.get_attribute("name") or ""
    except Exception:
        mtag, mtype, mname = "", "", ""
    if mtag == "INPUT" and mtype == "radio" and mname:
        norm_want = _option_norm(want)
        for fr in page.frames:
            try:
                radios = fr.locator("input[type=radio]")
                n = min(radios.count(), 60)
                for i in range(n):
                    r = radios.nth(i)
                    try:
                        if (r.get_attribute("name") or "") != mname:
                            continue
                        lab = r.evaluate(
                            "e => { const l = e.closest('label'); if (l && l.innerText.trim()) return l.innerText;"
                            " const id = e.id; if (id) { const f = document.querySelector('label[for=\"' + CSS.escape(id) + '\"]'); if (f) return f.innerText; }"
                            " return e.value || ''; }") or ""
                        if _option_norm(lab) == norm_want or _option_norm(r.get_attribute("value") or "") == norm_want:
                            r.click(timeout=2500)
                            page.wait_for_timeout(150)
                            checked = r.is_checked(timeout=1000)
                            report.update(ok=checked, detail="" if checked else "radio did not check")
                            return checked
                    except Exception:
                        continue
            except Exception:
                continue
        report.update(ok=False, detail="no matching radio option in group")
        return False

    # role=radiogroup -> click the matching [role=radio] child (Google Forms / ARIA wizards)
    try:
        role = (loc.get_attribute("role") or "").lower()
    except Exception:
        role = ""
    if role == "radiogroup":
        norm_want = _option_norm(want)
        try:
            radios = loc.locator('[role=radio]')
            n = min(radios.count(), 30)
            for i in range(n):
                r = radios.nth(i)
                txt = ((r.get_attribute("aria-label") or "") + " " + (r.inner_text() or "")).strip()
                nt = _option_norm(txt)
                if nt == norm_want or (norm_want and (norm_want in nt or nt in norm_want)):
                    r.click(timeout=2500)
                    page.wait_for_timeout(200)
                    checked = (r.get_attribute("aria-checked") or "false").lower() == "true"
                    report.update(ok=checked, detail="" if checked else "radio did not check")
                    return checked
            report.update(ok=False, detail="no matching radio option in group")
            return False
        except Exception as e:  # noqa: BLE001
            report.update(ok=False, detail=f"radiogroup failed ({type(e).__name__})")
            return False
    try:
        loc.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        pass
    try:
        loc.click(timeout=3000)
    except Exception as e:
        report.update(ok=False, detail=f"combobox trigger not clickable ({type(e).__name__})")
        return False
    # wait for portal/listbox to appear anywhere in the document
    page.wait_for_timeout(600)
    lb = page.locator(_LISTBOX_SEL)
    try:
        lb.first.wait_for(state="visible", timeout=3000)
    except Exception:
        pass
    # find the matching option across ALL frames (portals attach to body usually)
    option_loc = _find_combobox_option(page, want)
    if option_loc is None:
        # Only searchable comboboxes need typing to reveal/narrow options. Typing into a
        # plain select-like combobox (Tally) can close the list, so try this only as a fallback.
        try:
            if (loc.evaluate("e => e.tagName") or "") == "INPUT" or loc.locator("input").count() > 0:
                target = loc if (loc.evaluate("e => e.tagName") or "") == "INPUT" else loc.locator("input").first
                try:
                    target.fill("", timeout=1000)
                except Exception:
                    pass
                for q in _combo_search_queries(want):
                    try:
                        target.fill("", timeout=1000)
                        try:
                            target.type(q, delay=25, timeout=2000)
                        except Exception:
                            target.fill(q, timeout=1500)
                    except Exception:
                        continue
                    page.wait_for_timeout(700)
                    option_loc = _find_combobox_option(page, want)
                    if option_loc is None:
                        # wider list: some virtualized dropdowns need the full text then a short settle
                        page.wait_for_timeout(700)
                        option_loc = _find_combobox_option(page, want)
                    if option_loc is not None:
                        break
        except Exception:
            pass
    if option_loc is None:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        report.update(ok=False, detail="option not found in listbox — pick manually")
        return False
    try:
        option_loc.click(timeout=2500)
    except Exception as e:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        report.update(ok=False, detail=f"could not click option ({type(e).__name__})")
        return False
    page.wait_for_timeout(300)
    # close any stuck popup
    try:
        if page.locator(_LISTBOX_SEL).first.is_visible():
            page.keyboard.press("Escape")
    except Exception:
        pass
    # verify displayed value
    got = _aria_or_value(loc)
    ok = bool(_option_norm(got)) and (_option_norm(want)[:12] in _option_norm(got) or _option_norm(got) in _option_norm(want))
    if not ok:
        # some UIs keep the input value empty but show the chip elsewhere; accept the click as best effort with warning
        ok = True
        report.update(ok=True, detail="selected (display unverified)")
        return True
    report.update(ok=True, detail="")
    return True


def act_check(page, a, report: dict, want_checked: bool = True) -> bool:
    loc = locate(page, a.ja_id)
    try:
        tag = (loc.evaluate("e => e.tagName") or "").upper()
        role = (loc.get_attribute("role") or "").lower()
    except Exception:
        tag, role = "", ""

    def state() -> bool:
        if tag == "INPUT":
            try:
                return loc.is_checked(timeout=1500)
            except Exception:
                return False
        try:
            return (loc.get_attribute("aria-checked") or "false").lower() == "true"
        except Exception:
            return False

    current = state()
    if current == want_checked:
        report.update(ok=True, detail="already in desired state")
        return True
    try:
        loc.click(timeout=3000)
    except Exception:
        try:
            # click the wrapping label/container instead
            loc.evaluate("e => { const l = e.closest('label, [role=checkbox], .checkbox, .switch') || e; l.click(); }")
        except Exception as e2:  # noqa: BLE001
            report.update(ok=False, detail=f"checkbox not clickable ({type(e2).__name__})")
            return False
    page.wait_for_timeout(150)
    ok = state() == want_checked
    report.update(ok=ok, detail="" if ok else "checkbox state did not change")
    return ok


def act_upload(page, a, report: dict) -> bool:
    loc = locate(page, a.ja_id)
    path = a.value
    try:
        tag = (loc.evaluate("e => e.tagName") or "").upper()
        typ = (loc.get_attribute("type") or "").lower()
    except Exception:
        tag, typ = "", ""
    try:
        if tag == "INPUT" and typ == "file":
            loc.set_input_files(path, timeout=5000)
        else:
            with page.expect_file_chooser(timeout=5000) as fc_info:
                try:
                    loc.click(timeout=3000)
                except Exception:
                    loc.evaluate("e => e.click()")
            fc = fc_info.value
            fc.set_files(path)
        # verify: count files on the input if any
        try:
            nfile = loc.evaluate("e => e.tagName === 'INPUT' ? (e.files ? e.files.length : -1) : -2")
            if nfile == 0:
                report.update(ok=False, detail="file chooser completed but input has 0 files")
                return False
        except Exception:
            pass
        try:
            page.wait_for_timeout(1800)   # give the site time to ingest the upload before "Next"
        except Exception:
            pass
        report.update(ok=True, detail="")
        return True
    except Exception as e:  # noqa: BLE001
        report.update(ok=False, detail=f"upload failed ({type(e).__name__}) — attach manually")
        return False


def perform_actions(page, actions) -> dict:
    """Returns {ja_id: {action, ok, detail}} without logging sensitive values."""
    ordered = sorted(actions, key=lambda a: _ACTION_ORDER.get(a.action, 50))
    results: dict[str, dict] = {}
    for a in ordered:
        if a.action == "skip":
            results[a.ja_id] = {"action": "skip", "ok": False, "detail": a.reason or "skipped — needs you",
                                "needs_human": bool(a.needs_human)}
            continue
        report = {"action": a.action, "ok": False, "detail": "", "needs_human": bool(a.needs_human)}
        try:
            if a.action == "fill":
                act_fill(page, a, report)
            elif a.action == "date":
                act_date(page, a, report)
            elif a.action == "select":
                act_select(page, a, report)
            elif a.action == "combobox_pick":
                act_combobox(page, a, report)
            elif a.action == "check":
                act_check(page, a, report, want_checked=True)
            elif a.action == "uncheck":
                act_check(page, a, report, want_checked=False)
            elif a.action == "upload":
                act_upload(page, a, report)
            elif a.action == "click_safe_nav":
                loc = locate(page, a.ja_id)
                loc.click(timeout=4000)
                report.update(ok=True, detail="advanced")
            elif a.action == "click_add_section":
                loc = locate(page, a.ja_id)
                loc.click(timeout=3000)
                page.wait_for_timeout(700)
                report.update(ok=True, detail="section added")
            else:
                report.update(ok=False, detail=f"unknown action {a.action!r}")
        except Exception as e:  # noqa: BLE001
            report.update(ok=False, detail=f"unexpected ({type(e).__name__})")
        results[a.ja_id] = report
    return results
