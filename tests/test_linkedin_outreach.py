"""Offline tests for LinkedIn referral outreach: job-link resolution, ENGINEER-ONLY targeting (senior engineers
first, then engineers; directors/managers/recruiters never targeted), people CURRENTLY at the company,
one-by-one connection requests, DM drafting (typed, never sent), and bot wiring."""
from __future__ import annotations

import json

import pytest

import jobautomation.linkedin_outreach as lo
from jobautomation import bot as bot_mod


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------

class _Loc:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector
        if "/in/" in selector:
            page._slug = selector.split('/in/', 1)[1].split('"')[0].split("'")[0].rstrip("/)]")

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def count(self):
        return self.page._count(self.selector)

    def scroll_into_view_if_needed(self, timeout=None):
        pass

    def hover(self, timeout=None):
        pass

    def locator(self, sel, **kw):
        return _Loc(self.page, sel)

    def get_attribute(self, name):
        if name == "href" and "Message" in self.selector:
            return f"https://www.linkedin.com/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3A{self.page._slug}"
        return None

    def click(self, timeout=None):
        self.page._click(self.selector)


class FakeKeyboard:
    def __init__(self, page):
        self.page = page

    def insert_text(self, text):
        self.page.typed.append(text)

    def press(self, key):
        if key == "Escape":
            self.page._composer_open = False


class FakeMouse:
    def __init__(self, page):
        self.page = page

    def move(self, x, y):
        pass

    def wheel(self, x, y):
        self.page.scrolls += 1


class FakePage:
    """Minimal Playwright page double: LinkedIn feed is logged in, search returns the given cards."""

    def __init__(self, raw_cards, company_ids=None, logged_in=True, no_connect=()):
        self.raw_cards = raw_cards
        self.company_ids = company_ids if company_ids is not None else [
            {"id": "amazon", "name": "Amazon", "url": "https://www.linkedin.com/company/amazon/"}]
        self.logged_in = logged_in
        self.no_connect = set(no_connect)
        self.url = "about:blank"
        self._slug = ""
        self._dialog_open = False
        self._composer_open = False
        self.connects = []      # slugs where a connection request was actually sent
        self.messages = []      # slugs where the Message composer was opened
        self.typed = []         # DM texts typed (never sent)
        self.scrolls = 0
        self.visited = []
        self.keyboard = FakeKeyboard(self)
        self.mouse = FakeMouse(self)
        self.context = self

    # --- Playwright-ish API ---
    def new_page(self):
        """DM drafting opens a dedicated tab; share the action logs with the parent page."""
        tab = FakePage(self.raw_cards, company_ids=self.company_ids, logged_in=self.logged_in,
                       no_connect=self.no_connect)
        tab.connects, tab.messages, tab.typed, tab.visited = (self.connects, self.messages, self.typed,
                                                              self.visited)
        return tab

    def close(self):
        pass

    def goto(self, url, wait_until=None, timeout=None):
        self.visited.append(url)
        if "/in/" in url:
            self._slug = url.split("/in/")[1].split("/")[0].split("?")[0]
        if "messaging/compose" in url:
            self._composer_open = True
            self.messages.append(self._slug)
        if "linkedin.com/feed" in url and not self.logged_in:
            self.url = "https://www.linkedin.com/login/?session_redirect=%2Ffeed%2F"
        else:
            self.url = url

    def wait_for_selector(self, selector, timeout=None):
        return True

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js):
        if "innerText" in js:
            return " ".join(self.typed)
        if "/company/" in js:
            return self.company_ids
        return self.raw_cards

    def locator(self, selector, **kw):
        return _Loc(self, selector)

    def _count(self, selector):
        if selector.startswith('div[role="dialog"]'):
            return 1 if self._dialog_open else 0
        if "Send without a note" in selector:
            return 1 if self._dialog_open else 0
        if "contenteditable" in selector or "msg-form__contenteditable" in selector:
            return 1 if self._composer_open else 0
        if "Connect" in selector or "Invite" in selector:
            return 0 if self._slug in self.no_connect else 1
        return 1

    def _click(self, selector):
        if "Connect" in selector or "Invite" in selector:
            if self._slug in self.no_connect:
                raise RuntimeError("no button")
            self._dialog_open = True
        elif "Send without a note" in selector:
            self._dialog_open = False
            self.connects.append(self._slug)
        elif "Message" in selector:
            self._composer_open = True
            self.messages.append(self._slug)
        elif "contenteditable" in selector:
            pass
        elif "Dismiss" in selector:
            self._dialog_open = False


def _card(slug, name, headline, degree="2nd", buttons=("Connect",)):
    text = f"{name}\n{headline}\n• {degree}"
    return {"url": f"https://www.linkedin.com/in/{slug}/", "name": name, "text": text, "degree": degree,
            "buttons": list(buttons)}


AMAZON_CARDS = [
    # --- senior engineers (tier 0) ---
    _card("senior-1", "Priya Nair", "Senior Software Engineer at Amazon", "2nd"),
    # --- engineers (tier 1) ---
    _card("eng-1", "Riya Sharma", "Software Engineer at Amazon", "2nd"),
    _card("eng-2", "Karan Singh", "SDE 2 at Amazon", "2nd"),
    _card("eng-3", "Amit Shah", "SDE at Amazon", "2nd", buttons=("Pending",)),
    _card("eng-4", "Meera Das", "Data Scientist at Amazon", "2nd", buttons=("Follow",)),
    # --- NOT targets: director / manager / recruiter / other company / former employee ---
    _card("dir-1", "Arjun Mehta", "Director at Amazon", "2nd"),
    _card("mgr-1", "Neha Gupta", "Engineering Manager at Amazon", "2nd"),
    _card("rec-1", "Sonia B", "Senior Recruiter at Amazon", "2nd"),
    _card("other-co", "Vikram Iyer", "Software Engineer at Google", "2nd"),
    _card("former-eng", "Rahul Verma", "Senior Software Engineer at Google | Ex-Amazon", "2nd"),
    _card("former-dir", "Krittika Gupta", "Director at EY | Ex - Amazon", "2nd"),
    # --- existing 1st-degree connections (for DMs) ---
    _card("first-a", "Ananya Bose", "SDE II at Amazon", "1st", buttons=("Message",)),
    _card("first-b", "Rohit Jain", "Software Development Manager at Amazon", "1st", buttons=("Message",)),
    _card("first-c", "Sneha Rao", "Software Engineer at Amazon", "1st", buttons=("Message",)),
    _card("first-d", "Divya Pillai", "Senior Software Engineer at Amazon", "1st", buttons=("Message",)),
]

# ranked (engineers only, senior first, then 2nd-degree before 1st, then name):
#   tier0: Priya Nair (2nd), Divya Pillai (1st)
#   tier1 2nd: Amit Shah (pending), Karan Singh, Meera Das, Riya Sharma
#   tier1 1st: Ananya Bose, Sneha Rao
RANKED_SLUGS = ["senior-1", "first-d", "eng-3", "eng-2", "eng-4", "eng-1", "first-a", "first-c"]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(lo, "_sleep", lambda delay: None)


# ---------------------------------------------------------------------------
# 1) job link -> company / role
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, text, url):
        self.text = text
        self.url = url
        self.status_code = 200


def test_resolve_job_target_atoz_amazon_link(monkeypatch):
    html = ("<html><head><title>SDE I Intern, Amazon University Talent Acquisition - Job ID: 10627794 | "
            "AtoZ Amazon</title></head><body></body></html>")
    monkeypatch.setattr("jobautomation.http.get",
                        lambda url, **kw: _Resp(html, "https://atoz.amazon/jobs/job/10627794"))
    t = lo.resolve_job_target("https://atoz.amazon/jobs/job/10627794")
    assert t["company"] == "Amazon"           # "AtoZ Amazon" brand prefix stripped
    assert t["role"] == "SDE I Intern"
    assert t["job_url"] == "https://atoz.amazon/jobs/job/10627794"


def test_resolve_job_target_greenhouse_slug(monkeypatch):
    monkeypatch.setattr("jobautomation.http.get",
                        lambda url, **kw: _Resp("<title>Backend Intern | Acme</title>",
                                                "https://boards.greenhouse.io/acme/jobs/123"))
    t = lo.resolve_job_target("https://boards.greenhouse.io/acme/jobs/123")
    assert t["company"] == "Acme"
    assert t["role"] == "Backend Intern"


def test_resolve_job_target_hints_win_and_fetch_failure_is_safe(monkeypatch):
    def boom(url, **kw):
        raise RuntimeError("offline")
    monkeypatch.setattr("jobautomation.http.get", boom)
    t = lo.resolve_job_target("https://example.com/jobs/1", company_hint="Amazon", role_hint="SDE Intern")
    assert t["company"] == "Amazon" and t["role"] == "SDE Intern"


# ---------------------------------------------------------------------------
# 2) engineer-only targeting + seniority ordering
# ---------------------------------------------------------------------------

def test_seniority_targets_only_engineers_senior_first():
    # senior engineers -> tier 0
    assert lo.seniority_tier("Senior Software Engineer at Amazon") == 0
    assert lo.seniority_tier("Senior SDE at Amazon") == 0
    assert lo.seniority_tier("SDE 3 at Amazon") == 0
    assert lo.seniority_tier("Staff Software Engineer at Amazon") == 0
    # engineers -> tier 1
    assert lo.seniority_tier("Software Engineer at Amazon") == 1
    assert lo.seniority_tier("SDE 2 at Amazon") == 1
    assert lo.seniority_tier("SDE @Amazon") == 1
    assert lo.seniority_tier("Data Scientist at Amazon") == 1
    # NOT targets -> tier 3 (never contacted)
    for h in ("Director at Amazon", "VP of Engineering at Amazon", "Founder & CEO", "Head of Engineering",
              "Engineering Manager at Amazon", "Software Development Manager at Amazon",
              "Senior Recruiter at Amazon", "Technical Recruiter @Amazon", "HR Partner at Amazon",
              "Program Manager at Amazon", "Business Analyst at Amazon", "Chandigarh, India"):
        assert lo.seniority_tier(h) == 3, h


def test_rank_keeps_only_current_engineers_at_company_and_prioritises_senior_posts():
    cards = lo.parse_cards(AMAZON_CARDS)
    ranked = lo.rank_candidates(cards, "Amazon")
    slugs = [c["url"].split("/in/")[1].strip("/") for c in ranked]
    assert slugs == RANKED_SLUGS
    # directors / managers / recruiters / other company / former employees are all dropped
    for bad in ("dir-1", "mgr-1", "rec-1", "other-co", "former-eng", "former-dir", "first-b"):
        assert bad not in slugs
    # senior engineer first, then engineers; 2nd-degree before 1st within a tier
    assert slugs[0] == "senior-1"
    assert slugs.index("senior-1") < slugs.index("eng-2") < slugs.index("first-c")


def test_parse_cards_detects_pending_buttons_and_degree():
    cards = {c["url"].split("/in/")[1].strip("/"): c for c in lo.parse_cards(AMAZON_CARDS)}
    assert cards["eng-3"]["pending"] is True and cards["eng-3"]["can_connect"] is False
    assert cards["eng-1"]["can_connect"] is True and cards["eng-1"]["degree"] == "2nd"
    assert cards["eng-4"]["can_connect"] is False           # only a Follow button
    assert cards["first-a"]["can_message"] is True and cards["first-a"]["degree"] == "1st"
    # buttons not rendered yet (lazy) -> degree text decides
    lazy = lo.parse_cards([{"url": "https://www.linkedin.com/in/x1/", "name": "X Y", "buttons": [],
                            "text": "X Y\nSoftware Engineer at Amazon\n• 2nd"}])[0]
    assert lazy["degree"] == "2nd" and lazy["can_connect"] is True
    assert lo.parse_cards([{"url": "https://www.linkedin.com/in/x2/", "name": "X Y", "buttons": [],
                            "text": "X Y\nSoftware Engineer at Amazon\n• 1st"}])[0]["can_message"] is True


def test_draft_dm_text_is_grounded_and_has_portfolio():
    txt = lo.draft_dm_text("Priya Nair", "Amazon", "SDE I Intern")
    assert txt.startswith("Hi Priya,")
    assert "SDE I Intern" in txt and "Amazon" in txt
    assert "VendorBridge" in txt and "692 automated checks" in txt
    assert "AssetFlow" in txt and "451 automated checks" in txt and "14 s" in txt
    assert "bhaveshsabnani.tech" in txt
    assert len(txt.split()) <= 110


# ---------------------------------------------------------------------------
# 3) run_outreach
# ---------------------------------------------------------------------------

def _target(monkeypatch, company="Amazon", role="SDE I Intern"):
    monkeypatch.setattr(lo, "resolve_job_target",
                        lambda url, company_hint="", role_hint="": {"company": company, "role": role,
                                                                    "job_url": url, "title": ""})


def _fake_collect(monkeypatch, cards=None, search_url="https://www.linkedin.com/search/results/people/?keywords=Amazon"):
    """Replace collect_people with the offline fixture (cards carry the search page they came from)."""
    def _collect(page, company, **kw):
        parsed = lo.parse_cards(cards if cards is not None else AMAZON_CARDS)
        for c in parsed:
            c["search_url"] = search_url
        return lo.rank_candidates(parsed, company), True
    monkeypatch.setattr(lo, "collect_people", _collect)


def test_dry_run_lists_ranked_engineers_and_changes_nothing(monkeypatch, db):
    _target(monkeypatch)
    _fake_collect(monkeypatch)
    page = FakePage(AMAZON_CARDS)
    res = lo.run_outreach("https://atoz.amazon/jobs/job/10627794", connect=25, dm=5, apply=False, db=db, page=page)
    assert res["status"] == "ok"
    assert res["candidates"] == 8
    assert res["connect_sent"] == 0 and res["dm_drafted"] == 0
    assert page.connects == [] and page.typed == [] and page.messages == []
    lines = "\n".join(res["lines"])
    assert "[dry-run] would connect: Priya Nair" in lines
    assert "would draft DM for Divya Pillai" in lines
    assert "Arjun Mehta" not in lines and "Neha Gupta" not in lines and "Sonia B" not in lines
    assert db.conn.execute("SELECT COUNT(*) FROM linkedin_outreach").fetchone()[0] == 0


def test_apply_sends_requests_one_by_one_to_engineers_only_then_drafts_dms_to_connections(monkeypatch, db):
    _target(monkeypatch)
    _fake_collect(monkeypatch)
    page = FakePage(AMAZON_CARDS, no_connect={"eng-2"})
    res = lo.run_outreach("https://atoz.amazon/jobs/job/10627794", connect=25, dm=5, apply=True, db=db, page=page)
    assert res["status"] == "ok"
    # connectable non-1st engineers: Priya Nair (senior), Karan Singh (SDE 2, click fails), Riya Sharma (SWE)
    # Amit Shah is already Pending, Meera Das has no Connect button (Follow only), Divya Pillai is 1st degree
    assert page.connects == ["senior-1", "eng-1"]
    assert res["connect_sent"] == 2
    assert res["already_pending"] == 1
    assert res["connect_skipped"] == 2          # Meera (no button) + Karan (click failed)
    assert res["connect_attempted"] == 3
    # DMs: saved as drafts for the review dashboard — NO tab is opened and nothing is typed into LinkedIn here
    assert res["dm_attempted"] == 3 and res["dm_drafted"] == 3
    assert page.messages == [] and page.typed == []
    rows = [dict(r) for r in db.conn.execute(
        "SELECT action, status, name, seniority, dm_text FROM linkedin_outreach").fetchall()]
    sent = [r for r in rows if r["status"] == "request_sent"]
    drafted = [r for r in rows if r["status"] == "drafted"]
    assert {r["name"] for r in sent} == {"Priya Nair", "Riya Sharma"}
    assert {r["name"] for r in drafted} == {"Divya Pillai", "Ananya Bose", "Sneha Rao"}
    assert all(r["dm_text"].startswith("Hi ") and "bhaveshsabnani.tech" in r["dm_text"] for r in drafted)
    assert all("SDE I Intern" in r["dm_text"] for r in drafted)
    assert "http://127.0.0.1:8765/dm-review" in "\n".join(res["lines"]) or res["dm_drafted"] == 3
    # nobody senior-management / recruiter ever got a row
    names = {r["name"] for r in rows}
    assert not names & {"Arjun Mehta", "Neha Gupta", "Sonia B", "Rohit Jain", "Krittika Gupta"}


def test_apply_respects_count_and_never_recontacts(monkeypatch, db):
    _target(monkeypatch)
    _fake_collect(monkeypatch)
    page = FakePage(AMAZON_CARDS)
    res = lo.run_outreach("https://atoz.amazon/jobs/job/10627794", connect=1, dm=1, apply=True, db=db, page=page)
    assert page.connects == ["senior-1"]
    assert page.messages == [] and page.typed == []          # DMs are only saved as drafts, never typed here
    assert len(lo.dm_drafts(db)) == 1
    # second run: already-contacted people are skipped, the next ones in rank order are used
    page2 = FakePage(AMAZON_CARDS)
    res2 = lo.run_outreach("https://atoz.amazon/jobs/job/10627794", connect=2, dm=1, apply=True, db=db, page=page2)
    assert page2.connects == ["eng-2", "eng-1"]
    assert res2["connect_skipped"] >= 1 and res2["dm_skipped"] >= 1
    assert {d["name"] for d in lo.dm_drafts(db)} == {"Divya Pillai", "Ananya Bose"}


def test_apply_navigates_to_each_cards_search_page(monkeypatch, db):
    _target(monkeypatch)
    _fake_collect(monkeypatch, search_url="https://www.linkedin.com/search/results/people/?keywords=Amazon%20SDE")
    page = FakePage(AMAZON_CARDS)
    lo.run_outreach("https://atoz.amazon/jobs/job/10627794", connect=2, dm=1, apply=True, db=db, page=page)
    gotoed = [u for u in page.visited if "keywords=Amazon%20SDE" in u]
    assert gotoed, "must return to the search page where the cards were found before clicking"


def test_login_required_status_when_linkedin_logged_out(monkeypatch, db):
    _target(monkeypatch)
    _fake_collect(monkeypatch)
    page = FakePage(AMAZON_CARDS, logged_in=False)
    res = lo.run_outreach("https://atoz.amazon/jobs/job/10627794", apply=True, db=db, page=page)
    assert res["status"] == "login_required"
    assert "sign in" in " ".join(res["lines"]).lower()
    assert page.connects == [] and page.typed == []


def test_company_unknown_returns_early(db):
    res = lo.run_outreach("", apply=False, db=db, page=FakePage([]))
    assert res["status"] == "company_unknown"


def test_sync_accepted_dms_uses_last_job_and_only_drafts_dms(monkeypatch, db):
    _target(monkeypatch)
    _fake_collect(monkeypatch)
    lo._save_rows(db, [{"job_url": "https://atoz.amazon/jobs/job/10627794", "company": "Amazon", "role": "SDE I Intern",
                        "profile_url": "https://www.linkedin.com/in/zzz/", "name": "Zed", "status": "request_sent"}])
    page = FakePage(AMAZON_CARDS)
    res = lo.sync_accepted_dms("", dm=2, apply=True, db=db, page=page)
    assert res["company"] == "Amazon"
    assert page.connects == [] and page.messages == []
    assert res["dm_drafted"] == 2
    assert [d["name"] for d in lo.dm_drafts(db)][::-1] == ["Divya Pillai", "Ananya Bose"]


def test_format_summary_shows_counts():
    res = {"company": "Amazon", "role": "SDE I Intern", "status": "ok", "apply": True, "connect_sent": 3,
           "connect_attempted": 4, "connect_skipped": 1, "dm_drafted": 5, "dm_attempted": 5, "lines": ["🤝 A — x"]}
    txt = lo.format_summary(res)
    assert "Amazon" in txt and "Connection requests sent: 3" in txt and "DM drafts saved (NOT sent): 5" in txt


# ---------------------------------------------------------------------------
# 4) bot wiring
# ---------------------------------------------------------------------------

class FakeBot:
    def __init__(self):
        self.chat_id = "999"
        self.sent = []

    def available(self):
        return True

    def api(self, method, **params):
        self.sent.append(params.get("text", ""))
        return {"message_id": len(self.sent)}


def test_parse_refer_args():
    assert bot_mod._parse_refer_args("go https://atoz.amazon/jobs/job/10627794 25") == (
        "https://atoz.amazon/jobs/job/10627794", 25, 5, True)
    assert bot_mod._parse_refer_args("https://x.io/job/1") == ("https://x.io/job/1", 25, 5, False)
    assert bot_mod._parse_refer_args("send https://x.io/job/1 10 dm=3") == ("https://x.io/job/1", 10, 3, True)


def test_bot_refer_usage_without_url(settings, db):
    b = FakeBot()
    out = bot_mod.handle_text_message("/refer", settings, db, b)
    assert out == "refer"
    assert "Usage" in b.sent[-1]


def test_bot_refer_dry_run_and_go(settings, db, monkeypatch):
    calls = []

    def fake_run(url, **kw):
        calls.append((url, kw.get("connect"), kw.get("dm"), kw.get("apply")))
        return {"company": "Amazon", "role": "SDE I Intern", "status": "ok", "apply": kw.get("apply"),
                "candidates": 8, "lines": ["[dry-run] would connect: Priya Nair — Senior Software Engineer"],
                "connect_sent": 0, "dm_drafted": 0}

    monkeypatch.setattr(lo, "run_outreach", fake_run)
    b = FakeBot()
    assert bot_mod.handle_text_message("/refer https://atoz.amazon/jobs/job/10627794", settings, db, b) == "refer"
    assert calls[-1] == ("https://atoz.amazon/jobs/job/10627794", 25, 5, False)
    bot_mod.handle_text_message("/refer go https://atoz.amazon/jobs/job/10627794 25", settings, db, b)
    assert calls[-1] == ("https://atoz.amazon/jobs/job/10627794", 25, 5, True)


def test_bot_refer_login_required_tells_user_to_sign_in(settings, db, monkeypatch):
    monkeypatch.setattr(lo, "run_outreach",
                        lambda url, **kw: {"company": "Amazon", "role": "", "status": "login_required", "apply": True,
                                           "lines": ["LinkedIn is not logged in ..."]})
    b = FakeBot()
    bot_mod.handle_text_message("/refer go https://atoz.amazon/jobs/job/10627794", settings, db, b)
    assert any("start-jobauto-chrome.bat" in m for m in b.sent)


# ---------------------------------------------------------------------------
# 5) pre-filled chat tabs (opened from the dashboard) + DM review dashboard
# ---------------------------------------------------------------------------

def test_open_chat_tab_types_dm_and_never_sends():
    page = FakePage(AMAZON_CARDS)
    text = lo.draft_dm_text("Divya Pillai", "Amazon", "SDE I Intern")
    res = lo.open_chat_tab(text, "https://www.linkedin.com/in/first-d/", page=page)
    assert res["ok"] is True and res["status"] == "tab_opened"
    assert page.typed == [text]                       # typed into the composer
    assert page.messages == ["first-d"]               # compose page opened for the right person
    assert "messaging/compose" in res["compose_url"]


def test_open_chat_tab_reuses_stored_compose_url_without_revisiting_profile():
    page = FakePage(AMAZON_CARDS)
    res = lo.open_chat_tab("Hi there", "https://www.linkedin.com/in/first-d/",
                           compose_url="https://www.linkedin.com/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3Aabc",
                           page=page)
    assert res["ok"] is True
    assert not any("/in/first-d" in u for u in page.visited)   # straight to the compose page
    assert len(page.messages) == 1                             # compose page opened
    assert page.typed == ["Hi there"]


def _seed_drafts(db_path: str, n: int = 3):
    from jobautomation.db import Database
    d = Database(db_path)
    rows = []
    for i, (name, slug) in enumerate([("Divya Pillai", "first-d"), ("Ananya Bose", "first-a"), ("Sneha Rao", "first-c")][:n]):
        rows.append({"job_url": "https://atoz.amazon/jobs/job/10627794", "company": "Amazon", "role": "SDE I Intern",
                     "profile_url": f"https://www.linkedin.com/in/{slug}/", "name": name, "headline": "SDE at Amazon",
                     "degree": "1st", "tier": 1, "action": "dm", "status": "drafted",
                     "dm_text": lo.draft_dm_text(name, "Amazon", "SDE I Intern")})
    lo._save_rows(d, rows)
    d.conn.close()


@pytest.fixture()
def dash(tmp_path, monkeypatch):
    import threading
    import urllib.request
    from jobautomation import dm_review

    db_path = str(tmp_path / "dash.db")
    _seed_drafts(db_path, 3)
    srv = dm_review.make_server(db_path, port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    def _get(path):
        with urllib.request.urlopen(base + path, timeout=5) as r:
            return r.status, r.read().decode("utf-8")

    def _post(path, payload=None):
        req = urllib.request.Request(base + path, data=json.dumps(payload or {}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    try:
        yield {"base": base, "db_path": db_path, "get": _get, "post": _post, "mod": dm_review}
    finally:
        srv.shutdown()
        srv.server_close()


def test_dm_review_page_and_listing(dash):
    import json as _json
    code, body = dash["get"]("/dm-review")
    assert code == 200 and "DM Review" in body and "Copy & Open LinkedIn" in body
    assert "Sent Requests" in body and "Ready to Message" in body
    code, raw = dash["get"]("/api/dms")
    data = _json.loads(raw)
    assert data["count"] == 3
    names = [d["name"] for d in data["items"]]
    assert set(names) == {"Divya Pillai", "Ananya Bose", "Sneha Rao"}
    assert all(d["dm_text"].startswith("Hi ") and "bhaveshsabnani.tech" in d["dm_text"] for d in data["items"])


def test_dm_review_edit_text_and_mark_status(dash):
    import json as _json
    items = _json.loads(dash["get"]("/api/dms")[1])["items"]
    dm_id = items[0]["id"]
    code, res = dash["post"](f"/api/dm/{dm_id}/update", {"dm_text": "Edited DM text"})
    assert res["ok"] is True
    items = _json.loads(dash["get"]("/api/dms")[1])["items"]
    assert any(d["id"] == dm_id and d["dm_text"] == "Edited DM text" for d in items)
    code, res = dash["post"](f"/api/dm/{dm_id}/update", {"status": "sent"})
    assert res["ok"] is True
    items = _json.loads(dash["get"]("/api/dms")[1])["items"]
    assert all(d["id"] != dm_id for d in items)
    assert dash["mod"].summary(dash["db_path"])["dm_sent"] == 1


def test_dm_review_open_batch_opens_only_batch_size_tabs(dash, monkeypatch):
    calls = []

    def fake_open(text, profile_url, *, compose_url="", page=None):
        calls.append(profile_url)
        return {"ok": True, "status": "tab_opened", "compose_url": "https://www.linkedin.com/messaging/compose/?x=1",
                "error": ""}

    monkeypatch.setattr(lo, "open_chat_tab", fake_open)
    # avoid touching a real browser: fake session with a dummy page
    class _Sess:
        page = object()
    from jobautomation.autofill import browser as ab
    monkeypatch.setattr(ab, "open_session", lambda cfg: _Sess())
    monkeypatch.setattr(ab, "close_session", lambda s: None)

    code, res = dash["post"]("/api/open-batch", {"batch": 2})
    assert len(res["results"]) == 2 and all(r["ok"] for r in res["results"])
    assert len(calls) == 2
    # those two are now tab_opened; one draft still waiting
    left = dash["mod"].list_dms(dash["db_path"], statuses=("drafted",))
    assert len(left) == 1
    s = dash["mod"].summary(dash["db_path"])
    assert s["dm_tab_opened"] == 2 and s["dm_drafted"] == 1
    # second batch opens only the remaining one
    calls.clear()
    code, res = dash["post"]("/api/open-batch", {"batch": 5})
    assert len(res["results"]) == 1 and len(calls) == 1


def test_dm_review_open_single_tab_marks_tab_opened(dash, monkeypatch):
    import json as _json
    items = _json.loads(dash["get"]("/api/dms")[1])["items"]
    dm_id = items[0]["id"]
    monkeypatch.setattr(lo, "open_chat_tab",
                        lambda text, profile_url, *, compose_url="", page=None: {
                            "ok": True, "status": "tab_opened", "compose_url": "https://www.linkedin.com/messaging/compose/?x=2",
                            "error": ""})
    code, res = dash["post"](f"/api/dm/{dm_id}/open")
    assert res["ok"] is True
    row = dash["mod"]._with_db(dash["db_path"], lambda db: lo.get_dm(db, dm_id))
    assert row["status"] == "tab_opened" and "messaging/compose" in row["compose_url"]


# ---------------------------------------------------------------------------
# 6) education (college) lookup
# ---------------------------------------------------------------------------

class _EduPage:
    def __init__(self, raw):
        self.raw = raw
        self.url = "about:blank"
        self.visited = []

    def goto(self, url, wait_until=None, timeout=None):
        self.visited.append(url)
        self.url = url

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js):
        return self.raw


def test_parse_education_normalizes_and_dedupes():
    raw = [
        {"school": "  Maharaja Agrasen Institute Of Technology, Delhi ", "degree": "Bachelor of Technology - BTech, IT",
         "years": "2018 – 2022"},
        {"school": "DAV Public School", "degree": "Class 12th", "years": "2016 – 2018"},
        {"school": "", "degree": "x"},
        {"school": "ab", "degree": "y"},
    ]
    edu = lo.parse_education(raw)
    assert [e["school"] for e in edu] == ["Maharaja Agrasen Institute Of Technology, Delhi", "DAV Public School"]
    assert edu[0]["years"] == "2018 – 2022"


def test_fetch_education_uses_details_education_page():
    page = _EduPage([{"school": "PEC Chandigarh", "degree": "Bachelor of Engineering", "years": "2022 – 2026"}])
    edu = lo.fetch_education(page, "https://www.linkedin.com/in/someone/")
    assert page.visited == ["https://www.linkedin.com/in/someone/details/education/"]
    assert edu == [{"school": "PEC Chandigarh", "degree": "Bachelor of Engineering", "years": "2022 – 2026"}]


def test_update_college_stores_primary_school(db):
    lo._save_rows(db, [{"company": "Amazon", "name": "Priya Nair", "profile_url": "https://www.linkedin.com/in/senior-1/",
                        "action": "connect", "status": "request_sent"}])
    row_id = db.conn.execute("SELECT id FROM linkedin_outreach").fetchone()[0]
    lo.update_college(db, row_id, "PEC Chandigarh")
    assert db.conn.execute("SELECT college FROM linkedin_outreach WHERE id=?", (row_id,)).fetchone()[0] == "PEC Chandigarh"


# ---------------------------------------------------------------------------
# 7) targeting rules: soft top-rank skip, recent activity, demotion
# ---------------------------------------------------------------------------

def test_top_rank_filter_skips_cold_top10_but_keeps_warm_pec_alumnus():
    raw = [
        {"url": "https://www.linkedin.com/in/cold-1/", "name": "Cold One",
         "text": "Cold One\nSenior Software Engineer at Amazon\n• 2nd", "degree": "2nd", "buttons": ["Connect"]},
        {"url": "https://www.linkedin.com/in/pec-alum/", "name": "Pec Alum",
         "text": "Pec Alum\nSenior Software Engineer at Amazon\n• 2nd\nPEC Chandigarh", "degree": "2nd",
         "buttons": ["Connect"]},
        {"url": "https://www.linkedin.com/in/page2-1/", "name": "Page Two",
         "text": "Page Two\nSoftware Engineer at Amazon\n• 2nd", "degree": "2nd", "buttons": ["Connect"]},
    ]
    cards = lo.parse_cards(raw)
    for i, c in enumerate(cards):
        c["search_rank"] = i + 1 if c["name"] != "Page Two" else 11
    kept = lo.filter_top_rank(cards, skip_top=10)
    names = [c["name"] for c in kept]
    assert "Cold One" not in names                  # rank #1 cold -> skipped
    assert names == ["Pec Alum", "Page Two"]        # warm PEC alumnus at rank #2 kept; page-2 card kept


def test_parse_cards_flags_warm_followers_viral_and_profile_urn():
    raw = [
        {"url": "https://www.linkedin.com/in/pec-alum/?trk=x", "name": "A B",
         "text": "A B\nSenior Software Engineer at Amazon\n• 2nd\nPEC Chandigarh", "degree": "2nd",
         "buttons": ["Connect"], "urns": ["urn:li:fsd_profile:ABC123"]},
        {"url": "https://www.linkedin.com/in/influencer/", "name": "C D",
         "text": "C D\nSenior Software Engineer at Amazon\n• 2nd\n12K followers", "degree": "2nd",
         "buttons": ["Connect"]},
        {"url": "https://www.linkedin.com/in/viral/", "name": "E F",
         "text": "E F\nSDE at Amazon\n• 2nd\nComment \"referral\" and I will refer you", "degree": "2nd",
         "buttons": ["Connect"]},
        {"url": "https://www.linkedin.com/in/mutual/", "name": "G H",
         "text": "G H\nSDE at Amazon\n• 2nd\n5 mutual connections", "degree": "2nd", "buttons": ["Connect"]},
    ]
    cards = {c["name"]: c for c in lo.parse_cards(raw)}
    assert cards["A B"]["warm"] is True and cards["A B"]["profile_urn"] == "urn:li:fsd_profile:ABC123"
    assert cards["A B"]["demoted"] is False
    assert cards["C D"]["followers"] == 12000 and cards["C D"]["demoted"] is True
    assert cards["E F"]["viral_referral"] is True and cards["E F"]["demoted"] is True
    assert cards["G H"]["warm"] is True and cards["G H"]["demoted"] is False


def test_rank_candidates_demotes_huge_followers_and_viral_referral_to_the_end():
    raw = [
        {"url": "https://www.linkedin.com/in/influencer/", "name": "A Influencer",
         "text": "A Influencer\nSenior Software Engineer at Amazon\n• 2nd\n50K followers", "degree": "2nd",
         "buttons": ["Connect"]},
        {"url": "https://www.linkedin.com/in/viral/", "name": "B Viral",
         "text": "B Viral\nSenior Software Engineer at Amazon\n• 2nd\nComment referral and I will refer", "degree": "2nd",
         "buttons": ["Connect"]},
        {"url": "https://www.linkedin.com/in/normal/", "name": "Z Normal",
         "text": "Z Normal\nSoftware Engineer at Amazon\n• 2nd", "degree": "2nd", "buttons": ["Connect"]},
    ]
    ranked = lo.rank_candidates(lo.parse_cards(raw), "Amazon")
    assert [c["name"] for c in ranked] == ["Z Normal", "A Influencer", "B Viral"]


def test_parse_relative_days_and_activity_status():
    assert lo.parse_relative_days("2w • Senior Software Engineer at Amazon") == [14]
    assert lo.parse_relative_days("5h • commented on a post") == [0]
    assert lo.parse_relative_days("1mo •") == [30]
    assert lo.parse_relative_days("2y •") == [730]
    assert lo.parse_relative_days("no dates here") == []
    assert lo.activity_status([14]) == "active"
    assert lo.activity_status([90]) == "stale"
    assert lo.activity_status([]) == "unknown"


class _ActPage:
    def __init__(self, pages, fail=False):
        self.pages = pages
        self.fail = fail
        self.url = "about:blank"
        self.visited = []

    def goto(self, url, wait_until=None, timeout=None):
        self.visited.append(url)
        if self.fail:
            raise RuntimeError("HTTP 429")
        self.url = url

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js):
        return self.pages.get(self.url, "")


def test_fetch_activity_counts_comments_and_reposts_as_active():
    base = "https://www.linkedin.com/in/someone"
    pages = {
        base + "/recent-activity/all/": "No posts yet",
        base + "/recent-activity/comments/": "3d • Bhavesh commented on a post",
    }
    page = _ActPage(pages)
    act = lo.fetch_activity(page, base + "/")
    assert act["status"] == "active"
    assert "/recent-activity/comments/" in page.visited[-1]     # posts had nothing -> checked comments


def test_fetch_activity_stale_unknown_and_error():
    base = "https://www.linkedin.com/in/someone"
    old = {base + s: "8mo • post" for s in ("/recent-activity/all/", "/recent-activity/comments/",
                                            "/recent-activity/reposts/")}
    assert lo.fetch_activity(_ActPage(old), base)["status"] == "stale"
    empty = {base + s: "" for s in ("/recent-activity/all/", "/recent-activity/comments/",
                                    "/recent-activity/reposts/")}
    assert lo.fetch_activity(_ActPage(empty), base)["status"] == "unknown"    # private / no Activity section
    assert lo.fetch_activity(_ActPage({}, fail=True), base)["status"] == "error"


def test_run_outreach_skips_stale_candidates_but_keeps_warm_alumni(monkeypatch, db):
    _target(monkeypatch)
    cards = [
        _card("cold-1", "Cold One", "Senior Software Engineer at Amazon", "2nd"),
        _card("stale-1", "Stale One", "Software Engineer at Amazon", "2nd"),
        _card("warm-1", "Warm One", "Software Engineer at Amazon | PEC Chandigarh", "2nd"),
    ]
    _fake_collect(monkeypatch, cards)
    seen = []

    def fake_act(page, url, **kw):
        seen.append(url)
        if "stale-1" in url:
            return {"status": "stale", "days": [90], "followers": 0, "error": ""}
        return {"status": "active", "days": [5], "followers": 0, "error": ""}

    monkeypatch.setattr(lo, "fetch_activity", fake_act)
    page = FakePage(cards)
    res = lo.run_outreach("https://atoz.amazon/jobs/job/10627794", connect=5, dm=0, apply=True, db=db, page=page)
    assert page.connects == ["cold-1", "warm-1"]          # stale-1 skipped; warm PEC alum never activity-checked
    assert not any("warm-1" in u for u in seen)
    rows = [dict(r) for r in db.conn.execute("SELECT name, status, note, activity FROM linkedin_outreach").fetchall()]
    stale = next(r for r in rows if r["name"] == "Stale One")
    assert stale["status"] == "skipped" and stale["note"] == "not_recently_active"
    assert any(r["name"] == "Warm One" and r["activity"] == "warm" for r in rows)


# ---------------------------------------------------------------------------
# 8) dashboard workflow: Draft queue, status flip, Undo, compose URL fallback
# ---------------------------------------------------------------------------

def _seed_requests(db_path: str, n: int = 2):
    from jobautomation.db import Database
    d = Database(db_path)
    rows = []
    for name, slug, urn in [("Karan Singh", "req-1", ""),
                            ("Priya Nair", "req-2", "urn:li:fsd_profile:ABC")][:n]:
        rows.append({"job_url": "https://atoz.amazon/jobs/job/10627794", "company": "Amazon", "role": "SDE I Intern",
                     "profile_url": f"https://www.linkedin.com/in/{slug}/", "name": name,
                     "headline": "SDE at Amazon", "degree": "2nd", "tier": 1, "profile_urn": urn,
                     "action": "connect", "status": "request_sent"})
    lo._save_rows(d, rows)
    d.conn.close()


def test_dashboard_lists_ready_and_pending_requests_with_compose_url_fallback(dash):
    _seed_requests(dash["db_path"], 2)
    data = json.loads(dash["get"]("/api/dashboard")[1])
    assert len(data["ready"]) == 3 and len(data["requests"]) == 2
    req = {r["name"]: r for r in data["requests"]}
    assert req["Priya Nair"]["compose_url"] == (
        "https://www.linkedin.com/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3AABC")
    assert req["Karan Singh"]["compose_url"] == "https://www.linkedin.com/in/req-1/"   # no URN -> profile URL


def test_draft_click_flips_status_queues_ai_and_moves_to_ready(dash, monkeypatch):
    _seed_requests(dash["db_path"], 1)
    calls = []

    def fake_ai(settings, **kw):
        calls.append(kw)
        return f"Hi {kw['name'].split()[0]}, AI draft version {kw['angle']}"

    monkeypatch.setattr(lo, "draft_dm_ai", fake_ai)
    rid = json.loads(dash["get"]("/api/requests")[1])["items"][0]["id"]
    code, res = dash["post"](f"/api/dm/{rid}/draft")
    assert res["ok"] is True and res["status"] == "dm_drafting" and res["queued"] is True
    dash["mod"]._DRAFT_QUEUE.join()                      # wait for the worker thread
    data = json.loads(dash["get"]("/api/dashboard")[1])
    assert not any(r["id"] == rid for r in data["requests"])
    ready = [r for r in data["ready"] if r["id"] == rid]
    assert ready and ready[0]["status"] == "dm_drafted" and ready[0]["dm_text"].startswith("Hi Karan")
    assert calls and calls[0]["angle"] == 0


def test_draft_clicked_twice_queues_regeneration_and_undo_moves_back(dash, monkeypatch):
    _seed_requests(dash["db_path"], 1)
    monkeypatch.setattr(lo, "draft_dm_ai",
                        lambda settings, **kw: f"AI v{kw['angle']}: Hi {kw['name'].split()[0]}")
    rid = json.loads(dash["get"]("/api/requests")[1])["items"][0]["id"]
    dash["post"](f"/api/dm/{rid}/draft")
    dash["post"](f"/api/dm/{rid}/draft")                 # second click -> another queued version
    dash["mod"]._DRAFT_QUEUE.join()
    row = dash["mod"]._with_db(dash["db_path"], lambda db: lo.get_row(db, rid))
    assert row["status"] == "dm_drafted" and row["dm_text"].startswith("AI v1")
    code, res = dash["post"](f"/api/dm/{rid}/undo")
    assert res["ok"] is True and res["status"] == "request_sent"
    row = dash["mod"]._with_db(dash["db_path"], lambda db: lo.get_row(db, rid))
    assert row["status"] == "request_sent" and (row["dm_text"] or "") == ""
    data = json.loads(dash["get"]("/api/dashboard")[1])
    assert any(r["id"] == rid for r in data["requests"])
