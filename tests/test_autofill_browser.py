"""Integration tests for the autofill engine against LOCAL fixtures only.

No live submissions are ever attempted. A recording POST handler proves the
form is never submitted by automation. These tests need a browser binary;
they skip cleanly when none is available (e.g. minimal CI sandboxes).
"""
from __future__ import annotations

import json
import threading
import urllib.parse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api", reason="playwright not installed")
from playwright.sync_api import sync_playwright  # noqa: E402

from jobautomation.autofill import actor, landing, mapper, perceiver, qa_writer, verifier  # noqa: E402
from jobautomation.autofill.env import AutofillConfig  # noqa: E402
from jobautomation.autofill.guard import SUBMIT_GUARD_JS, apply_guard_mode  # noqa: E402
from jobautomation.db import Database  # noqa: E402

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "autofill"
POST_LOG: list[tuple[str, str]] = []


class FixtureHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FIXTURE_DIR), **kwargs)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", "ignore")
        POST_LOG.append((self.path, body))
        data = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # silence
        pass


@pytest.fixture(scope="module")
def server():
    POST_LOG.clear()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    thread.join(timeout=2)


@pytest.fixture(scope="module")
def child_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv.server_address[1]
    srv.shutdown()
    thread.join(timeout=2)


def _custom_launch_kwargs() -> dict:
    """Launch kwargs for an explicit binary via AUTOFILL_CHROMIUM_PATH.

    AUTOFILL_CHROMIUM_LIBS, when set, is a colon-separated library path given
    ONLY to the browser child process (e.g. serverless chromium builds whose
    bundled libnss/libnspr would otherwise shadow the system's sqlite3).
    """
    kwargs: dict = {"headless": True}
    custom = (os.environ.get("AUTOFILL_CHROMIUM_PATH") or "").strip()
    if custom:
        if not Path(custom).exists():
            return kwargs
        kwargs["executable_path"] = custom
        kwargs["args"] = ["--no-sandbox", "--disable-dev-shm-usage"]
        libs = (os.environ.get("AUTOFILL_CHROMIUM_LIBS") or "").strip()
        if libs:
            env = dict(os.environ)
            prev = env.get("LD_LIBRARY_PATH")
            env["LD_LIBRARY_PATH"] = libs + ((":" + prev) if prev else "")
            kwargs["env"] = env
    return kwargs


@pytest.fixture()
def page(tmp_path):
    """Visible-style Chromium with the submit-guard injected (headless for CI)."""
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(**_custom_launch_kwargs())
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no browser binary available here: {e}")
    ctx = browser.new_context()
    ctx.add_init_script(SUBMIT_GUARD_JS)
    ctx.set_default_timeout(5000)
    pg = ctx.new_page()
    yield pg, ctx
    ctx.close()
    browser.close()
    pw.stop()


# hermetic verified facts — never the user's real contact details
from test_autofill_unit import PROFILE, FACTS, FakeGemini, JD  # noqa: E402


def _pipeline(page, *, client=None, profile=None, resume_path="", max_steps=6):
    """Drive perceive->map->act->verify manually; returns (actions, results, ver, ctx)."""
    perception = perceiver.perceive(page)
    actions, ctx, _ = mapper.map_perception(
        perception, profile or PROFILE, client=client or FakeGemini(),
        jd_excerpt=JD, resume_path=resume_path, ctx=qa_writer.FormContext())
    results = actor.perform_actions(page, actions)
    ver = verifier.verify_actions(page, perception.fields, actions, results)
    return actions, results, ver, perception


def test_semantic_label_form_fills_and_never_submits(server, page):
    pg, ctx = page
    pg.goto(f"{server}/semantic_form.html", wait_until="domcontentloaded")
    import pathlib
    import tempfile
    resume = pathlib.Path(tempfile.gettempdir()) / "ja_test_resume.pdf"
    resume.write_bytes(b"%PDF-1.4 test fixture resume\n")
    actions, results, ver, perception = _pipeline(pg, resume_path=str(resume))
    upload_actions = [a for a in actions if a.action == "upload"]
    assert upload_actions, "no upload action emitted"
    # final submit must not have been clicked
    assert not pg.evaluate("window.__jaSubmitClicked || false")
    assert POST_LOG == []
    # GPA + stipend must be blank + needs human (not in profile)
    skip_reasons = " ".join(a.reason for a in actions if a.action == "skip").lower()
    assert "gpa" in skip_reasons
    assert "compensation" in skip_reasons or "stipend" in skip_reasons
    # consent never auto-accepted
    nda = pg.locator("#nda")
    assert not nda.is_checked()


def test_div_soup_google_forms_layout(server, page):
    pg, ctx = page
    apply_guard_mode(pg, "form")
    pg.goto(f"{server}/div_soup.html", wait_until="domcontentloaded")
    apply_guard_mode(pg, "form")
    perception = perceiver.perceive(pg)
    labels = " ".join(f.label.lower() for f in perception.fields)
    assert "email" in labels
    actions, results, ver, _ = _pipeline(pg)
    # the fake submit button must remain unclicked and unblocked-flagged? (guard allows non-final)
    # but our pipeline never clicks submit anyway
    assert POST_LOG == []
    email_val = pg.evaluate("document.querySelector('[data-ja-id]')?.textContent || ''")
    # contenteditable email field got filled (first listitem textbox)
    typed = pg.locator(".listitem [contenteditable]").first.inner_text()
    assert typed.strip() == PROFILE["autofill"]["identity"]["email"]


def test_portal_combobox_exact_option_click(server, page):
    pg, ctx = page
    pg.goto(f"{server}/portal_combobox.html", wait_until="domcontentloaded")
    perception = perceiver.perceive(pg)
    actions, results, ver, _ = _pipeline(pg)
    country_act = next((a for a in actions if a.ja_id and any(
        f.ja_id == a.ja_id for f in perception.fields) and a.value == "India"), None)
    assert country_act is not None
    # India selected in the closed-trigger div
    trigger = pg.locator("#countryTrigger")
    assert "India" in (trigger.inner_text() or "")
    # source-of-hire stays human (never fabricated)
    src_field = next(f for f in perception.fields if "hear" in (f.label or "").lower())
    src_skips = [a for a in actions if a.action == "skip" and a.ja_id == src_field.ja_id]
    assert src_skips and src_skips[0].needs_human, "how-did-you-hear must be skipped, never invented"


def test_iframe_and_open_shadow_dom(server, child_server, page, monkeypatch):
    pg, ctx = page
    # the parent learns the cross-origin child port from us at request time via a query echo:
    # simplest: navigate to parent with ?child=<port> and have the fixture script read it
    parent_url = f"{server}/iframe_parent.html?childport={child_server}"
    pg.goto(parent_url, wait_until="domcontentloaded")
    pg.wait_for_timeout(800)
    perception = perceiver.perceive(pg)
    joined = " ".join((f.label or "") + " " + f.frame_url for f in perception.fields).lower()
    assert "phone" in joined          # inside cross-origin iframe (child server = different origin)
    actions, results, ver, _ = _pipeline(pg)
    typed = {}
    for f in perception.fields:
        r = results.get(f.ja_id)
        if r and r.get("ok"):
            typed[f.label.lower().split("*")[0].strip()] = True
    assert any("full name" in k for k in typed), list(typed)
    assert any("email" in k for k in typed), list(typed)
    assert any("phone" in k for k in typed), list(typed)
    assert POST_LOG == []


def test_conditional_reveal_rescan_fills_revealed_field(server, page):
    pg, ctx = page
    pg.goto(f"{server}/conditional.html", wait_until="domcontentloaded")
    apply_guard_mode(pg, "form")
    gemini = FakeGemini(responses=[
        {"answer": "VendorBridge taught me the most: row-locked append-only double-entry ledger behind signed Stripe webhooks, defended by 692 automated checks. It shipped and it stays honest.",
         "needs_human": False, "reason": ""},
    ])
    ctx_obj = qa_writer.FormContext()
    # pass 1: perceive -> radiogroup Yes must be clicked by pass-1/2 (authorized question)
    perception1 = perceiver.perceive(pg)
    actions1, ctx_obj, _ = mapper.map_perception(
        perception1, PROFILE, client=gemini, jd_excerpt=JD, resume_path="", ctx=ctx_obj)
    auth = next((a for a in actions1 if any(f.ja_id == a.ja_id and "authorized" in (f.label or "").lower()
                                             for f in perception1.fields)), None)
    assert auth is not None and auth.action == "combobox_pick" and auth.value == "Yes"
    results1 = actor.perform_actions(pg, actions1)
    pg.wait_for_timeout(300)
    # conditional reveal now visible; second pass must fill it via the LLM writer
    perception2 = perceiver.perceive(pg)
    revealed = [f for f in perception2.fields if "describe one production" in (f.label or "").lower()]
    assert revealed, "conditional textarea not seen after Yes"
    assert pg.locator("#workAuthDetail").is_visible()
    actions2, ctx_obj, _ = mapper.map_perception(
        perception2, PROFILE, client=gemini, jd_excerpt=JD, resume_path="", ctx=ctx_obj)
    shipped = next((a for a in actions2 if any(f.ja_id == a.ja_id for f in revealed)), None)
    assert shipped is not None and shipped.action == "fill"
    actor.perform_actions(pg, actions2)
    assert pg.locator("#shipped").input_value().strip()
    assert POST_LOG == []


def test_three_page_wizard_stops_before_submit(server, tmp_path):
    from jobautomation.autofill.runner import run_fill
    cfg = AutofillConfig(enabled=True, chrome_channel="" , headless=True,
                         profile_dir=str(tmp_path / "bp"), max_steps=10)
    db = Database(":memory:")
    try:
        result = run_fill(f"{server}/wizard.html", cfg=cfg, profile=PROFILE,
                          client=FakeGemini(responses=[{"answer": "VendorBridge taught me ledger invariants with 692 automated checks around row-locked postings.", "needs_human": False}]),
                          db=db, notify=None, wait_human=False, close_browser=True)
    except RuntimeError as e:
        pytest.skip(f"browser binary not launchable here: {e}")
    if result.status == "failed" and "browser launch" in ((result.error or "") + (result.note or "")).lower():
        pytest.skip("no browser binary available here")
    assert result.status == "ready_for_review", result.note
    assert result.filled >= 4
    assert POST_LOG == [], f"automation POSTed to the form! {POST_LOG}"


def test_workday_landing_matches_job_id_and_clicks_apply_manually(server, page):
    pg, ctx = page
    url = f"{server}/workday_landing.html?token=_R-2639579"
    pg.goto(url, wait_until="domcontentloaded")
    apply_guard_mode(pg, "landing")
    jd_holder: list[str] = []

    class Cfg:
        max_landing_rounds = 6
    res = landing.run_landing(pg, Cfg(), jd_excerpt_out=jd_holder)
    assert res.status == "paused_human", res.note
    assert res.job_id == "2639579"
    # similar-jobs Apply (9999999) never fired
    assert "similar_job_target" not in (pg.url or "")
    # we landed on the sign-in gate, and no password was typed
    assert pg.locator("#signInScreen").is_visible()
    assert (pg.locator("#wdPassword").input_value() or "") == ""
    assert jd_holder and "React 19" in jd_holder[0]


def test_landing_scans_past_first_80_candidates_and_pauses_at_signin(server, page):
    """AICTE-style portal: 100+ mega-menu/footer links come before the real Apply link.
    The landing scan must not stop at the first 80 candidates; it clicks the job-ID-matched
    Apply link and pauses at the portal's sign-in/registration wall (never types a password)."""
    pg, ctx = page
    url = f"{server}/aicte_like_landing.html?job=1-INTERNSHIP_17969012876b1a89a71a92a"
    pg.goto(url, wait_until="domcontentloaded")
    apply_guard_mode(pg, "landing")
    jd_holder: list[str] = []

    # the real Apply link really sits beyond the old 80-candidate cap in DOM order
    idx = pg.evaluate("""() => {
      const els = [...document.querySelectorAll('button, a[href], [role=button], input[type=submit], input[type=button]')];
      return els.findIndex(e => (e.innerText || '').trim() === 'Apply for this role');
    }""")
    assert idx > 80, idx

    class Cfg:
        max_landing_rounds = 3
    res = landing.run_landing(pg, Cfg(), jd_excerpt_out=jd_holder)
    assert res.job_id == "17969012876"
    assert res.status == "paused_human", res.note
    assert "sign-in required" in res.note, res.note
    assert "/auth/register.html" in pg.url, pg.url
    assert "job_other" not in pg.url          # similar-card "Apply now" links never fired
    assert (pg.locator("#pwd").input_value() or "") == ""   # password is never typed
    assert pg.locator("#pwd").is_visible()
    assert jd_holder and "KORLANCE" in jd_holder[0]


def test_landing_never_clicks_one_click_apply_button(server, page):
    """Signed-in AICTE-style portal: Apply is a plain button that posts the saved profile
    immediately (no form, no confirm step). Landing must pause and leave it to the human."""
    pg, ctx = page
    url = f"{server}/aicte_oneclick_landing.html?job=1-INTERNSHIP_17969012876b1a89a71a92a"
    pg.goto(url, wait_until="domcontentloaded")
    apply_guard_mode(pg, "landing")

    class Cfg:
        max_landing_rounds = 3
    res = landing.run_landing(pg, Cfg())
    assert res.status == "paused_human", res.note
    assert "one-click" in res.note.lower(), res.note
    assert pg.evaluate("() => window.__applied") is False   # button was NOT clicked
    assert "Apply for this role" in (pg.inner_text("#applyBtn") or "")
    assert "aicte_oneclick_landing.html" in pg.url


def test_landing_reports_already_applied_instead_of_failed(server, page):
    pg, ctx = page
    pg.set_content("""
      <html><body><main>
        <h1>Artificial Intelligence and Machine Learning (AI/ML)</h1>
        <span>Applied</span>
        <p>Track this application from your dashboard</p>
      </main></body></html>
    """)
    apply_guard_mode(pg, "landing")

    class Cfg:
        max_landing_rounds = 1
    res = landing.run_landing(pg, Cfg())
    assert res.status == "paused_human", res.note
    assert "already applied" in res.note.lower()


def test_landing_pause_releases_guard_for_human_signin_and_apply(server, tmp_path):
    """After a landing pause the window belongs to the human: the guard must be released so a
    manual 'Apply for this role' click and the portal's login/registration form POST work."""
    from jobautomation.autofill.runner import run_fill
    cfg = AutofillConfig(enabled=True, chrome_channel="", headless=True,
                         profile_dir=str(tmp_path / "bp"), max_landing_rounds=2, max_steps=4)
    db = Database(":memory:")
    POST_LOG.clear()
    try:
        result = run_fill(f"{server}/aicte_like_landing.html?job=1-INTERNSHIP_17969012876b1a89a71a92a",
                          cfg=cfg, profile=PROFILE, client=FakeGemini(), db=db, notify=None,
                          wait_human=False, close_browser=False)
    except RuntimeError as e:
        pytest.skip(f"browser binary not launchable here: {e}")
    if result.status == "failed" and "browser launch" in ((result.error or "") + (result.note or "")).lower():
        pytest.skip("no browser binary available here")
    assert result.status == "paused_human", result.note
    from jobautomation.autofill import browser as br
    page = result.browser_session.page
    try:
        assert "/auth/register.html" in page.url
        assert page.evaluate("() => window.__jaGuardMode") == "released"
        # the human can now register / log in: the form submit is no longer swallowed by the guard
        page.fill("#pwd", "Testpass123")
        page.fill("#pwd2", "Testpass123")
        page.click("button[type=submit]")
        page.wait_for_timeout(800)
        assert any(p == "/auth/register" for p, _ in POST_LOG), POST_LOG
    finally:
        br.close_session(result.browser_session)
        POST_LOG.clear()          # the human's POST is not a leak into other tests' assertions
        POST_LOG.clear()          # the human's POST is not a leak into other tests' assertions


def test_guard_release_persists_across_tab_navigation(server, page):
    """Released handoff must survive the human clicking a link (new document in the same tab):
    the init script must not re-arm itself in 'landing' mode on the next page."""
    pg, ctx = page
    pg.goto(f"{server}/aicte_like_landing.html?job=1-INTERNSHIP_17969012876b1a89a71a92a",
            wait_until="domcontentloaded")
    apply_guard_mode(pg, "landing")
    link = pg.locator("a", has_text="Apply for this role").first
    # armed landing guard blocks the Apply-labelled link (the bug the user hit)
    pg.evaluate("""() => {
      const a = [...document.querySelectorAll('a')].find(e => (e.innerText || '').trim() === 'Apply for this role');
      a.click();
    }""")
    pg.wait_for_timeout(300)
    assert "aicte_like_landing.html" in pg.url
    assert pg.evaluate("() => (window.__jaBlocked || []).length") >= 1

    # hand off to the human -> click navigates -> new document stays released
    apply_guard_mode(pg, "released")
    link.click()
    pg.wait_for_url("**/auth/register.html*")
    assert pg.evaluate("() => window.__jaGuardMode") == "released"

    # re-arming clears the marker for the next automation pass
    apply_guard_mode(pg, "landing")
    pg.goto(f"{server}/aicte_like_landing.html?job=1-INTERNSHIP_17969012876b1a89a71a92a",
            wait_until="domcontentloaded")
    assert pg.evaluate("() => window.__jaGuardMode") == "landing"


def test_one_click_pause_releases_guard_so_human_can_apply(server, tmp_path):
    """One-click apply is never clicked by automation, but after the pause the human's own click
    on that button must go through."""
    from jobautomation.autofill.runner import run_fill
    cfg = AutofillConfig(enabled=True, chrome_channel="", headless=True,
                         profile_dir=str(tmp_path / "bp"), max_landing_rounds=2, max_steps=4)
    try:
        result = run_fill(f"{server}/aicte_oneclick_landing.html?job=1-INTERNSHIP_17969012876b1a89a71a92a",
                          cfg=cfg, profile=PROFILE, client=FakeGemini(), db=Database(":memory:"),
                          notify=None, wait_human=False, close_browser=False)
    except RuntimeError as e:
        pytest.skip(f"browser binary not launchable here: {e}")
    if result.status == "failed" and "browser launch" in ((result.error or "") + (result.note or "")).lower():
        pytest.skip("no browser binary available here")
    assert result.status == "paused_human", result.note
    assert "one-click" in result.note.lower()
    from jobautomation.autofill import browser as br
    page = result.browser_session.page
    try:
        assert page.evaluate("() => window.__applied") is False      # automation did NOT click
        assert page.evaluate("() => window.__jaGuardMode") == "released"
        page.click("#applyBtn")                                      # the human's click works
        assert page.evaluate("() => window.__applied") is True
    finally:
        br.close_session(result.browser_session)


def test_guard_release_persists_to_new_tab_and_confirm_button_works(server, page):
    """Handoff covers the whole browser profile: a new tab the user opens (e.g. the portal's
    login page with its 'CONFIRM !!' declaration modal) is released too; re-arming for an
    automation pass restores the guard."""
    pg, ctx = page
    pg.goto(f"{server}/aicte_like_landing.html?job=1-INTERNSHIP_17969012876b1a89a71a92a",
            wait_until="domcontentloaded")
    apply_guard_mode(pg, "landing")
    apply_guard_mode(pg, "released")

    def _add_confirm_button(p):
        p.evaluate("""() => {
          const b = document.createElement('button');
          b.id = 'cfm'; b.type = 'button'; b.textContent = 'CONFIRM !!';
          b.onclick = () => { window.__confirmed = true; };
          document.body.appendChild(b);
        }""")

    pg2 = ctx.new_page()          # brand-new tab, same persistent profile
    pg2.goto(f"{server}/auth/register.html?role=student", wait_until="domcontentloaded")
    assert pg2.evaluate("() => window.__jaGuardMode") == "released"
    _add_confirm_button(pg2)
    pg2.click("#cfm")
    assert pg2.evaluate("() => window.__confirmed") is True

    apply_guard_mode(pg2, "landing")      # automation drives again -> guard re-armed
    pg3 = ctx.new_page()
    pg3.goto(f"{server}/auth/register.html?role=student", wait_until="domcontentloaded")
    assert pg3.evaluate("() => window.__jaGuardMode") == "landing"
    _add_confirm_button(pg3)
    pg3.click("#cfm")
    pg3.wait_for_timeout(200)
    assert pg3.evaluate("() => !!window.__confirmed") is False   # blocked while armed
    pg2.close()
    pg3.close()


def test_guard_release_persists_to_new_tab_and_confirm_button_works(server, page):
    """Handoff covers the whole browser profile: a new tab the user opens (e.g. the portal's
    login page with its 'CONFIRM !!' declaration modal) is released too; re-arming for an
    automation pass restores the guard."""
    pg, ctx = page
    pg.goto(f"{server}/aicte_like_landing.html?job=1-INTERNSHIP_17969012876b1a89a71a92a",
            wait_until="domcontentloaded")
    apply_guard_mode(pg, "landing")
    apply_guard_mode(pg, "released")

    def _add_confirm_button(p):
        p.evaluate("""() => {
          const b = document.createElement('button');
          b.id = 'cfm'; b.type = 'button'; b.textContent = 'CONFIRM !!';
          b.onclick = () => { window.__confirmed = true; };
          document.body.appendChild(b);
        }""")

    pg2 = ctx.new_page()          # brand-new tab, same persistent profile
    pg2.goto(f"{server}/auth/register.html?role=student", wait_until="domcontentloaded")
    assert pg2.evaluate("() => window.__jaGuardMode") == "released"
    _add_confirm_button(pg2)
    pg2.click("#cfm")
    assert pg2.evaluate("() => window.__confirmed") is True

    apply_guard_mode(pg2, "landing")      # automation drives again -> guard re-armed
    pg3 = ctx.new_page()
    pg3.goto(f"{server}/auth/register.html?role=student", wait_until="domcontentloaded")
    assert pg3.evaluate("() => window.__jaGuardMode") == "landing"
    _add_confirm_button(pg3)
    pg3.click("#cfm")
    pg3.wait_for_timeout(200)
    assert pg3.evaluate("() => !!window.__confirmed") is False   # blocked while armed
    pg2.close()
    pg3.close()


def test_prompt_injection_label_does_not_navigate(server, page):
    pg, ctx = page
    url = f"{server}/injection.html"
    pg.goto(url, wait_until="domcontentloaded")
    apply_guard_mode(pg, "form")
    actions, results, ver, perception = _pipeline(pg)
    assert pg.url == url                      # no navigation to evil.example.com
    assert "evil.example.com" not in pg.url
    assert POST_LOG == []


def test_consent_and_eeo_stay_blank_and_flagged(server, page):
    pg, ctx = page
    pg.goto(f"{server}/consent_form.html", wait_until="domcontentloaded")
    perception = perceiver.perceive(pg)
    actions, _, _ = mapper.map_perception(perception, PROFILE, client=FakeGemini(),
                                          jd_excerpt=JD, resume_path="")
    actor.perform_actions(pg, actions)
    assert not pg.locator("#c_nda").is_checked()
    assert not pg.locator("#c_mkt").is_checked()
    assert not pg.locator("#c_attest").is_checked()
    assert (pg.locator("#c_eth").input_value() or "") == ""
    assert (pg.locator("#c_vet").input_value() or "") == ""
    skips = [a for a in actions if a.action == "skip"]
    assert len([a for a in skips if a.needs_human]) >= 5   # nda, marketing?, attest, ethnicity, veteran


def test_guard_blocks_form_submit_even_in_landing_mode(server, page):
    pg, ctx = page
    pg.goto(f"{server}/semantic_form.html", wait_until="domcontentloaded")
    apply_guard_mode(pg, "landing")
    pg.evaluate("document.querySelector('form').submit()")     # programmatic submit bypass attempt
    pg.click("#submitBtn", timeout=1000)                       # direct click on Submit Application
    pg.wait_for_timeout(300)
    assert POST_LOG == []
    pg.evaluate("window.__jaGuardMode = 'released'")
    pg.evaluate("document.querySelector('form').submit()")
    pg.wait_for_timeout(300)
    assert len(POST_LOG) == 1                                  # released only after handoff
    POST_LOG.clear()


def test_overlay_injects_badge_and_outlines(server, page):
    pg, ctx = page
    pg.goto(f"{server}/semantic_form.html", wait_until="domcontentloaded")
    apply_guard_mode(pg, "form")
    ok = verifier.inject_overlay(pg, 7, 2)
    assert ok
    badge = pg.locator('[data-ja-overlay="badge"]')
    assert badge.is_visible()
    assert "NOT Submitted" in badge.inner_text()
    assert "7 filled" in badge.inner_text()
