"""Offline mocked tests for the multi-lane source expansion (no real network; conftest blocks sockets)."""
from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest

from jobautomation import config
from jobautomation.db import Database
from jobautomation.sources import ats, bluesky, boards, bounties, manual_track, rss
from jobautomation import pipeline as pl


def _iso(days_ago: float = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")


def _atom_xml(posts: list[tuple[str, str, str]]) -> str:
    entries = []
    for pid, title, link in posts:
        content = f'<p>Tagline for {title}</p><p><a href="https://www.producthunt.com/r/p/{pid}">Link</a></p>'
        entries.append(
            f"<entry><id>tag:ph,{pid}</id><published>{_iso(1)}</published>"
            f"<link rel='alternate' type='text/html' href='{link}'/>"
            f"<title>{title}</title><content type='html'>{content}</content></entry>"
        )
    return f'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">{"".join(entries)}</feed>'


def test_ph_category_slug_verified_and_no_403_product_scrape(monkeypatch):
    base_posts = [(str(i), f"Prod{i}", f"https://www.producthunt.com/products/prod{i}") for i in range(20)]
    ai_posts = base_posts[:8] + [(str(100 + i), f"AIProd{i}", f"https://www.producthunt.com/products/aiprod{i}") for i in range(12)]
    xml_base = _atom_xml(base_posts)
    xml_ai = _atom_xml(ai_posts)
    calls: list[str] = []

    def fake_fetch_text(url, **kw):
        calls.append(url)
        if url == rss.PH_BASE_FEED:
            return xml_base
        if "artificial-intelligence" in url:
            return xml_ai
        if "bogus-slug" in url:
            return xml_base  # Product Hunt silently returns fallback feed for invalid category slugs
        return "<article>should never fetch PH product page</article>"

    monkeypatch.setattr(rss, "fetch_text", fake_fetch_text)
    source_ok: dict[str, bool] = {}
    leads = rss.fetch_rss([
        {"name": "PH AI", "url": "https://www.producthunt.com/feed?category=artificial-intelligence", "kind": "launch"},
        {"name": "PH Bogus", "url": "https://www.producthunt.com/feed?category=bogus-slug", "kind": "launch"},
    ], lookback_days=7, max_articles=20, source_ok=source_ok)

    assert source_ok.get("launch:PH Bogus") is False  # invalid slug detected and skipped
    assert all(l.source == "launch:PH AI" for l in leads)
    assert len(leads) == 20
    assert not any("/products/" in u and u != leads[0].source_url for u in calls), f"PH product page scraped: {calls}"
    # Never fetch item["link"] (producthunt.com/products/...) — only the two feed URLs are fetched
    assert all(u.endswith("producthunt.com/feed") or "category=" in u for u in calls), calls
    l0 = leads[0]
    assert l0.funded is False and l0.funding_tier == 0 and l0.funding_stage == "none"
    assert l0.domain == ""  # producthunt.com / producthunt.com/r/ NEVER treated as company domain
    assert l0.work_mode == "unclear" and l0.lane == "cold"


def test_rss_bare_ampersand_fallback(monkeypatch):
    bad_xml = (
        f"<?xml version='1.0'?><rss version='2.0'><channel>"
        f"<item><title>Acme raises $4M seed round</title><link>https://news.test/a1</link>"
        f"<description>Acme & Co raised a seed round &amp; more</description><pubDate>{_iso(1)}</pubDate></item>"
        f"</channel></rss>"
    ).replace("pubDate><", "pubDate><")  # raw & in title/desc is invalid XML -> parser sanitizes
    bad_xml = bad_xml.replace("Acme & Co", "Acme &amp; Co")  # keep title clean; test bare & via link query
    bad_xml = bad_xml.replace("https://news.test/a1", "https://news.test/a1?a=1&b=2")

    def fake_ft(url, **kw):
        if url == "https://news.test/a1?a=1&b=2":
            return '<article><a href="https://acmeco.ai/">site</a></article>'
        return bad_xml

    monkeypatch.setattr(rss, "fetch_text", fake_ft)
    items = rss._items(bad_xml)
    assert len(items) == 1 and "b=2" in items[0]["link"]


def test_bluesky_unauth_until_keyset_never_cursor(monkeypatch, settings):
    settings.bluesky_handle = ""
    settings.bluesky_app_password = ""
    calls: list[tuple[str, dict]] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, dict(params or {})))
        q_n = len([c for c in calls if c[1].get("q") == params["q"]])

        class R:
            status_code = 200

            def json(self_inner):
                if q_n == 1:
                    return {"posts": [
                        {"uri": f"at://did:plc:abc/app.bsky.feed.post/r{i}", "cid": "c",
                         "author": {"handle": "poster.bsky.social", "displayName": "Poster"},
                         "indexedAt": _iso(1),
                         "record": {"createdAt": (datetime.now(timezone.utc) - timedelta(days=1, seconds=10 * (3 - i))).isoformat(),
                                    "text": f"AcmeAI is hiring a Backend Intern remote. Details https://acmeai.com/careers #{i}"}}
                        for i in range(3)
                    ], "cursor": "MUST_NOT_BE_USED_UNAUTH"}
                # page 2: return empty so loop stops cleanly
                return {"posts": [], "cursor": ""}
        return R()

    monkeypatch.setattr(bluesky.http, "get", fake_get)
    leads = bluesky.fetch_bluesky(settings, {"enabled": True, "queries": ["hiring intern remote"], "pages": 3, "limit": 10})
    assert len(leads) == 3
    assert len(calls) == 2  # stopped after page 2 had 0 new posts
    assert all("api.bsky.app/xrpc/app.bsky.feed.searchPosts" in u for u, _ in calls)
    assert all("cursor" not in p for _, p in calls), f"cursor sent unauthenticated: {calls}"
    assert "until" in calls[1][1], "page 2 must use until keyset paging"
    l0 = leads[0]
    assert l0.source == "bluesky" and l0.lane == "cold" and l0.remote is True
    assert l0.domain == "acmeai.com"  # never bsky.app
    assert l0.source_url.startswith("https://bsky.app/profile/poster.bsky.social/post/")


def test_bluesky_auth_session_cursor_and_secret_safety(monkeypatch, settings, caplog):
    monkeypatch.setenv("BLUESKY_APP_PASSWORD", "app-pass-SECRET-999")
    settings.bluesky_handle = "me.bsky.social"
    settings.bluesky_app_password = "app-pass-SECRET-999"
    get_calls: list[tuple[str, dict, dict]] = []
    post_calls: list[dict] = []

    def fake_post(url, json=None, timeout=None):
        post_calls.append({"url": url, "json": json})

        class R:
            status_code = 200

            def json(self):
                return {"accessJwt": "jwt-TOKEN-secret"}
        return R()

    def fake_get(url, params=None, headers=None, timeout=None):
        get_calls.append((url, dict(params or {}), dict(headers or {})))

        class R:
            status_code = 200

            def json(self):
                cur = params.get("cursor")
                txt = "StartupZ is hiring a Frontend Intern (remote) https://startupz.io/jobs"
                n = "b" if cur == "PAGE2" else "a"
                return {"posts": [{"uri": f"at://did:plc:x/app.bsky.feed.post/{n}",
                                   "author": {"handle": "a.bsky.social"}, "indexedAt": _iso(1),
                                   "record": {"createdAt": _iso(1), "text": txt}}],
                        "cursor": "PAGE2" if not cur else ""}
        return R()

    monkeypatch.setattr(bluesky.http, "post", fake_post)
    monkeypatch.setattr(bluesky.http, "get", fake_get)
    import logging
    with caplog.at_level(logging.DEBUG):
        leads = bluesky.fetch_bluesky(settings, {"enabled": True, "queries": ["hiring intern remote"], "pages": 2})
    assert post_calls and "bsky.social" in post_calls[0]["url"]
    assert all("bsky.social/xrpc/app.bsky.feed.searchPosts" in u for u, _, _ in get_calls)
    assert all(h.get("Authorization") == "Bearer jwt-TOKEN-secret" for _, _, h in get_calls)
    assert get_calls[1][1].get("cursor") == "PAGE2"
    assert len(leads) == 2
    assert "app-pass-SECRET-999" not in caplog.text and "jwt-TOKEN-secret" not in caplog.text
    assert config.redact_secrets("pw app-pass-SECRET-999") == "pw ***"  # _SECRET_ENV_KEYS covers env-set values


def test_secret_env_redaction_covers_bluesky_and_github(monkeypatch):
    monkeypatch.setenv("BLUESKY_APP_PASSWORD", "topsecret-bluesky-pw")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_supersecret123")
    red = config.redact_secrets("x topsecret-bluesky-pw y ghp_supersecret123")
    assert "topsecret-bluesky-pw" not in red and "ghp_supersecret123" not in red


def test_jobicy_hourly_guard_intern_filter_and_zero_salary(monkeypatch, db):
    payload = {"jobs": [
        {"jobTitle": "Account Executive (Underwriter)", "jobType": ["Full-Time"], "jobTypeSlugs": ["full-time"],
         "jobLevel": "junior", "jobGeo": "Worldwide", "jobDescription": "Sales role", "companyName": "SalesCo",
         "url": "https://jobicy.com/jobs/1", "pubDate": _iso(1)},
        {"jobTitle": "Backend Intern", "jobType": ["Internship"], "jobTypeSlugs": ["internship"],
         "jobLevel": "junior", "jobGeo": "Worldwide", "jobDescription": "Python Django role", "companyName": "PyCo",
         "companyUrl": "https://pyco.io", "annualSalaryMin": 0, "url": "https://jobicy.com/jobs/2", "pubDate": _iso(1)},
        {"jobTitle": "Senior Python Intern Engineer", "jobType": ["Internship"], "jobTypeSlugs": ["internship"],
         "jobLevel": "senior", "jobGeo": "Worldwide", "jobDescription": "x", "companyName": "SnCo",
         "url": "https://jobicy.com/jobs/3", "pubDate": _iso(1)},
    ]}
    calls = []

    def fake_fj(url, params=None, timeout=None, headers=None):
        calls.append(url)
        return payload

    monkeypatch.setattr(boards, "fetch_json", fake_fj)
    leads = boards.fetch_jobicy({"count": 100, "tag": "internship"}, max_age_days=14, db=db)
    assert len(calls) == 1
    assert len(leads) == 1 and leads[0].role == "Backend Intern"
    assert leads[0].source == "jobicy" and leads[0].source_url == "https://jobicy.com/jobs/2"
    assert leads[0].stipend_signal is False and "Salary:" not in leads[0].raw_text

    again = boards.fetch_jobicy({"count": 100, "tag": "internship"}, max_age_days=14, db=db)
    assert again == [] and len(calls) == 1  # 1-hour poll guard blocks HTTP call


def test_remotive_daily_cap_and_interval_guard(monkeypatch, db):
    monkeypatch.setattr(boards, "fetch_json", lambda *a, **k: {"jobs": [
        {"title": "Backend Intern", "company_name": "RemCo", "company_url": "https://remco.dev",
         "url": "https://remotive.com/remote-jobs/remco-1", "publication_date": _iso(1),
         "description": "Python intern role", "candidate_required_location": "Worldwide"},
    ]})
    leads1 = boards.fetch_remotive({"search": "intern"}, max_age_days=30, db=db, max_daily_calls=4, min_interval_seconds=31)
    assert len(leads1) == 1 and leads1[0].source_url == "https://remotive.com/remote-jobs/remco-1"
    # Second immediate call blocked by 31s interval guard
    leads2 = boards.fetch_remotive({"search": "intern"}, max_age_days=30, db=db, max_daily_calls=4, min_interval_seconds=31)
    assert leads2 == []

    # Cap at 4/day blocks HTTP entirely
    monkeypatch.setattr(boards, "fetch_json", lambda *a, **k: pytest.fail("HTTP must not happen once daily cap reached"))
    db.kv_set(f"remotive_calls_{datetime.now(timezone.utc).date().isoformat()}", "4")
    assert boards.fetch_remotive({}, db=db, max_daily_calls=4, min_interval_seconds=0) == []


def test_remoteok_slice_legal_and_zero_salary(monkeypatch):
    payload = [
        {"legal": "Please credit RemoteOK", "last_updated": 123},
        {"position": "Python Intern", "company": "ZeroCo", "salary_min": 0, "salary_max": 0,
         "tags": ["intern"], "location": "Worldwide", "date": _iso(1),
         "description": '<p>Internship</p><a href="https://zeroco.dev/careers">Apply on company site</a>',
         "url": "https://remoteok.com/remote-jobs/101", "apply_url": "https://zeroco.dev/apply"},
        {"position": "Paid Data Intern", "company": "PaidCo", "salary_min": 36000, "salary_max": 48000,
         "tags": ["intern"], "location": "Worldwide", "date": _iso(1),
         "description": '<p>Data internship</p><a href="https://paidco.ai/">home</a>',
         "url": "https://remoteok.com/remote-jobs/102", "apply_url": "https://paidco.ai/apply"},
    ]
    monkeypatch.setattr(boards, "fetch_json", lambda *a, **k: payload)
    leads = boards.fetch_remoteok(["intern"], max_age_days=30)
    assert len(leads) == 2
    assert all("remoteok.com" not in (l.domain or "") for l in leads)
    z = next(l for l in leads if l.company == "ZeroCo")
    p = next(l for l in leads if l.company == "PaidCo")
    assert z.stipend_signal is False and "$0" not in z.raw_text
    assert p.stipend_signal is True
    assert z.source_url == "https://remoteok.com/remote-jobs/101" and z.application_link == "https://zeroco.dev/apply"


def test_arbeitnow_url_verbatim(monkeypatch):
    monkeypatch.setattr(boards, "fetch_json", lambda *a, **k: {"data": [
        {"title": "Junior Python Engineer", "remote": True, "location": "Worldwide",
         "description": "intern / entry level role", "created_at": _iso(1),
         "company_name": "ArbCo", "url": "https://www.arbeitnow.com/jobs/arbco-xyz?ref=job-board"},
    ]})
    leads = boards.fetch_arbeitnow(pages=1, max_age_days=30)
    assert len(leads) == 1
    assert leads[0].application_link == "https://www.arbeitnow.com/jobs/arbco-xyz?ref=job-board"
    assert leads[0].source_url == "https://www.arbeitnow.com/jobs/arbco-xyz?ref=job-board"


def test_weworkremotely_rss_urls_attribution_and_domain(monkeypatch):
    xml = f"""<?xml version="1.0"?><rss version="2.0"><channel>
      <item><title>Acme Labs: Backend Intern</title><link>https://weworkremotely.com/remote-jobs/acme-backend-intern?utm_source=rss&amp;utm_campaign=x</link>
        <pubDate>Tue, 23 Dec 2026 10:00:00 +0000</pubDate>
        <description><p><strong>URL:</strong> <a href="https://acme-labs.io/">https://acme-labs.io</a></p><p>Remote internship for India/worldwide, $20/hr</p></description></item>
      <item><title>BigCo: Senior React Developer</title><link>https://weworkremotely.com/remote-jobs/bigco-senior</link>
        <pubDate>Tue, 23 Dec 2026 10:00:00 +0000</pubDate><description><p>Senior full-time role</p></description></item>
    </channel></rss>"""
    seen_urls = []

    def fake_ft(url, **kw):
        seen_urls.append(url)
        return xml

    monkeypatch.setattr(boards, "fetch_text", fake_ft)
    urls = ["https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss"]
    leads = boards.fetch_weworkremotely({"urls": urls, "entry_only": True}, max_age_days=45)
    assert seen_urls == urls
    assert len(leads) == 1
    l0 = leads[0]
    assert l0.company == "Acme Labs" and l0.role == "Backend Intern"
    assert l0.domain == "acme-labs.io"
    assert l0.source == "weworkremotely" and l0.source_url == l0.application_link and "utm_source=rss" in l0.source_url
    # Ensure URL with '&amp;' decoded properly inside domain extraction and link verbatim parsed from XML
    assert "&" in l0.source_url


def test_hiredoor_public_html_rsc_filtering(monkeypatch):
    items = [
        {"id": "11111111-1111-1111-1111-111111111111", "slug": "be-intern-1", "title": "Backend Python Intern",
         "company": "PyStartup", "jobType": "Internship", "workMode": "Remote", "remote": True,
         "location": "Remote (India)", "postedAt": _iso(2), "salary": "₹20,000/month", "payMin": 20000, "payMax": 20000,
         "status": "active", "category": "Engineering", "vertical": "tech", "skills": ["Python", "Django"],
         "companyWebsite": "https://pystartup.in/", "applicationLink": "https://jobs.lever.co/pystartup/123"},
        {"id": "22222222-2222-2222-2222-222222222222", "slug": "fulltime-be", "title": "Backend Engineer",
         "company": "FullTimeCo", "jobType": "Full-time", "workMode": "Remote", "remote": True,
         "location": "Remote", "postedAt": _iso(2), "salary": "₹10L", "status": "active",
         "category": "Engineering", "vertical": "tech", "applicationLink": "https://fulltime.co/jobs/1"},
        {"id": "33333333-3333-3333-3333-333333333333", "slug": "colorist", "title": "Trainee DI Colorist",
         "company": "MediaCo", "jobType": "Internship", "workMode": "Remote", "remote": True,
         "location": "Mumbai", "postedAt": _iso(2), "salary": "Not Disclosed", "status": "active",
         "category": "Product & Design", "vertical": "non-tech", "applicationLink": "https://unstop.com/jobs/1"},
        {"id": "44444444-4444-4444-4444-444444444444", "slug": "onsite-int", "title": "Python Intern Onsite",
         "company": "OnsiteCo", "jobType": "Internship", "workMode": "On-site", "remote": False,
         "location": "Bangalore", "postedAt": _iso(2), "status": "active",
         "category": "Engineering", "vertical": "tech", "applicationLink": "https://unstop.com/jobs/2"},
    ]
    # Simulate Next.js RSC HTML escaping of embedded JSON string
    import re as _re
    embedded = "".join("self.__next_f.push([1," + json.dumps(json.dumps(j)) + "]);" for j in items)
    urls_seen = []

    def fake_ft(url, params=None, timeout=None, **kw):
        urls_seen.append((url, params))
        return f"<html><script>{embedded}</script></html>"

    monkeypatch.setattr(boards, "fetch_text", fake_ft)
    leads = boards.fetch_hiredoor({"pages": 2, "internships_only": True, "tech_only": True}, max_age_days=30)
    assert all("/api/" not in u for u, _ in urls_seen)  # never uses robots-disallowed /api/ endpoints
    assert all(u.endswith("/jobs/remote") for u, _ in urls_seen)
    assert len(leads) == 1
    l0 = leads[0]
    assert l0.company == "PyStartup" and l0.domain == "pystartup.in"
    assert l0.application_link == "https://jobs.lever.co/pystartup/123"  # verbatim applicationLink
    assert l0.stipend_signal is True and l0.remote is True and l0.intern is True


def test_bonus_ats_recruitee_workable_smartrecruiters(monkeypatch):
    called_urls: list[str] = []

    def fake_fj(url, params=None, timeout=None, headers=None):
        called_urls.append(url)
        if "futureworks.recruitee.com" in url:
            return {"offers": [
                {"title": "Frontend Intern", "status": "published", "remote": True, "employment_type_code": "internship",
                 "description": "<p>Remote React internship</p>", "published_at": "2026-12-20 09:00:00 UTC",
                 "careers_url": "https://acme.recruitee.com/o/fe-intern", "careers_apply_url": "https://acme.recruitee.com/o/fe-intern/apply"},
                {"title": "Senior Architect", "status": "published", "remote": True, "description": "Senior role"},
            ]}
        if "widget/accounts/pricelabs" in url:
            return {"name": "PriceLabs", "jobs": [
                {"title": "Data Intern", "shortcode": "ABC123", "telecommuting": True, "employment_type": "Intern",
                 "published_on": "2026-12-21", "description": "<p>Data internship</p>", "country": "India",
                 "url": "https://apply.workable.com/j/ABC123", "application_url": "https://apply.workable.com/j/ABC123/apply"},
                {"title": "Senior Ops Lead", "telecommuting": True, "experience": "Senior level", "description": "ops"},
            ]}
        if "api.smartrecruiters.com/v1/companies/SmartRecruiters/postings" in url and params is None:
            # detail URL (no params dict)
            return {"jobAd": {"sections": {"jobDescription": {"text": "<p>Remote Python internship role</p>"}}}}
        if "api.smartrecruiters.com" in url:
            return {"content": [
                {"id": "sr1", "name": "Python Intern", "releasedDate": _iso(2), "location": {"country": "in", "remote": True},
                 "ref": "https://jobs.smartrecruiters.com/SmartRecruiters/sr1"},
                {"id": "sr2", "name": "Director of Engineering", "releasedDate": _iso(2), "location": {"remote": True}},
            ]}
        return None

    monkeypatch.setattr(ats, "fetch_json", fake_fj)
    rc = ats.fetch_recruitee("futureworks", "Acme", domain="acme.io")
    assert called_urls[0] == "https://futureworks.recruitee.com/api/offers"  # NO trailing slash
    assert len(rc) == 1 and rc[0].domain == "acme.io" and rc[0].remote is True and rc[0].pub_date.startswith("2026-12-20")

    wk = ats.fetch_workable("pricelabs", "PriceLabs", domain="pricelabs.co")
    assert len(wk) == 1 and wk[0].role == "Data Intern" and wk[0].remote is True and wk[0].domain == "pricelabs.co"

    called_urls.clear()
    sr = ats.fetch_smartrecruiters("SmartRecruiters", "SmartRecruiters", domain="smartrecruiters.com")
    assert len(sr) == 1 and sr[0].domain == "smartrecruiters.com"
    detail_calls = [u for u in called_urls if u.endswith("/sr1")]
    assert len(detail_calls) == 1 and not any(u.endswith("/sr2") for u in called_urls)  # detail fetched only for intern title
    assert sr[0].source.startswith("ats:smartrecruiters:")


def test_bonus_ats_watchlist_dispatch(monkeypatch):
    monkeypatch.setattr(ats, "fetch_recruitee", lambda s, n, d="": [])
    monkeypatch.setattr(ats, "fetch_workable", lambda s, n, d="": [])
    monkeypatch.setattr(ats, "fetch_smartrecruiters", lambda s, n, d="": [])
    out = ats.fetch_watchlist([
        {"name": "A", "ats": "recruitee", "slug": "a"},
        {"name": "B", "ats": "workable", "slug": "b"},
        {"name": "C", "ats": "smartrecruiters", "slug": "c"},
        {"name": "D", "ats": "unknown_ats", "slug": "d"},
    ])
    assert out == []  # unknown ats skipped cleanly without raising


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode().rstrip("=")


def test_gmail_outreach_alerts_label_parsing_and_isolation(monkeypatch, settings, db, tmp_path):
    tok_file = tmp_path / "token.json"
    tok_file.write_text("{}")
    settings.gmail_token = str(tok_file)

    from jobautomation import gmail
    monkeypatch.setattr(gmail, "_access_token", lambda s: "fake-access-token")

    import requests

    indeed_html = (
        '<html><body><table>'
        '<tr><td><a href="https://www.indeed.com/viewjob?jk=abc123&utm_source=alerts">Backend Python Intern at PyLabs</a></td></tr>'
        '<tr><td><a href="https://www.indeed.com/viewjob?jk=def456">Data Intern Remote</a></td></tr>'
        '<tr><td><a href="https://www.indeed.com/unsubscribe?token=xyz">Unsubscribe</a></td></tr>'
        '</table></body></html>'
    )
    wellfound_html = (
        '<html><body>'
        '<a href="https://wellfound.com/jobs/12345-backend-intern?trk=aaa">Backend Intern at RocketAI</a>'
        '<a href="https://wellfound.com/jobs/12345-backend-intern?trk=bbb">View job</a>'
        '</body></html>'
    )

    def _msg(mid, subj, sender, html_body):
        return {
            "id": mid, "internalDate": str(int((datetime.now(timezone.utc).timestamp() - 3600) * 1000)),
            "snippet": subj,
            "payload": {
                "headers": [{"name": "Subject", "value": subj}, {"name": "From", "value": sender}],
                "parts": [{"mimeType": "text/html", "body": {"data": _b64(html_body)}}],
            },
        }

    msgs = {
        "m_in": _msg("m_in", "Indeed Job Alerts - Remote Internships", "Indeed <alerts@indeed.com>", indeed_html),
        "m_wf": _msg("m_wf", "Wellfound Alerts", "Wellfound <alerts@wellfound.com>", wellfound_html),
    }
    list_calls: list[dict] = []

    class FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

    def fake_requests_get(url, headers=None, params=None, timeout=None):
        if url.endswith("/labels"):
            return FakeResp(200, {"labels": [{"id": "Label_Alerts", "name": "Outreach/Alerts"}]})
        if url.endswith("/messages"):
            list_calls.append(dict(params or {}))
            return FakeResp(200, {"messages": [{"id": "m_in"}, {"id": "m_wf"}]})
        if url.endswith("/messages/m_in"):
            return FakeResp(200, msgs["m_in"])
        if url.endswith("/messages/m_wf"):
            return FakeResp(200, msgs["m_wf"])
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(requests, "get", fake_requests_get)
    rows = manual_track.collect_gmail_digests(settings, db=db)
    assert list_calls and list_calls[0].get("labelIds") == "Label_Alerts"

    # Unsubscribe never captured; Indeed 2 jobs deduped by jk; Wellfound same job in 2 links deduped by fingerprint
    assert len(rows) == 3, [r["dedupe_key"] for r in rows]
    assert not any("unsubscribe" in r["application_link"].lower() for r in rows)
    in_rows = [r for r in rows if r["source"] == "gmail-indeed"]
    assert len(in_rows) == 2 and all("jk=" in r["application_link"] for r in in_rows)
    wf = [r for r in rows if r["source"] == "gmail-wellfound"][0]
    assert wf["application_link"] == "https://wellfound.com/jobs/12345-backend-intern?trk=aaa"  # verbatim link
    assert wf["company"] == "RocketAI"

    # Incremental watermark stored and reused as after: query on next run
    assert db.kv_get("gmail_digest:last_internal_ms", "") != ""
    list_calls.clear()
    manual_track.collect_gmail_digests(settings, db=db)
    assert "after:" in list_calls[0].get("q", "")

    # Persist via run_manual_track -> manual_jobs ONLY, 0 cold leads, 0 finder/verifier credits
    monkeypatch.setattr(manual_track, "collect_jsearch", lambda s: [])
    monkeypatch.setattr(manual_track, "collect_gmail_digests", lambda s, **kw: rows)
    monkeypatch.setattr(bounties, "collect_bounty_shortlist", lambda *a, **k: [])
    counts = manual_track.run_manual_track(settings, db)
    assert counts["gmail_digest"] == 3
    assert db.conn.execute("SELECT COUNT(*) c FROM leads").fetchone()["c"] == 0
    assert db.hunter_credits_used_this_month() == 0 and db.datagma_credits_used_this_month() == 0 and db.zerobounce_credits_used_this_month() == 0


def test_gmail_label_fallback_query(monkeypatch, settings, tmp_path):
    tok_file = tmp_path / "token.json"
    tok_file.write_text("{}")
    settings.gmail_token = str(tok_file)
    from jobautomation import gmail
    monkeypatch.setattr(gmail, "_access_token", lambda s: "fake-token")

    import requests
    list_params: list[dict] = []

    class FakeResp:
        status_code = 200

        def __init__(self, data):
            self._d = data

        def json(self):
            return self._d

    def fake_get(url, headers=None, params=None, timeout=None):
        if url.endswith("/labels"):
            return FakeResp({"labels": [{"id": "Other", "name": "Promotions"}]})
        list_params.append(dict(params or {}))
        return FakeResp({"messages": []})

    monkeypatch.setattr(requests, "get", fake_get)
    assert manual_track.collect_gmail_digests(settings) == []
    assert "labelIds" not in list_params[0]
    assert "indeed.com" in list_params[0]["q"] and "wellfound.com" in list_params[0]["q"]


def test_bounty_shortlist_only_never_cold_or_write(monkeypatch, settings, db):
    posts_made = []
    get_urls = []
    now_iso = datetime.now(timezone.utc).isoformat()

    def fake_get(url, params=None, headers=None, timeout=None):
        get_urls.append(url)

        class R:
            status_code = 200

            def json(self):
                return {"items": [
                    {"html_url": "https://github.com/acme/ts-lib/issues/10", "repository_url": "https://api.github.com/repos/acme/ts-lib",
                     "title": "[Bounty $600] Fix HTTP2 ceiling", "body": "Bounty via Algora (algora.io) for TypeScript issue",
                     "state": "open", "comments": 2, "created_at": now_iso},
                    {"html_url": "https://github.com/acme/py-lib/issues/11", "repository_url": "https://api.github.com/repos/acme/py-lib",
                     "title": "Fix parser — $250 bounty", "body": "Python bug bounty", "state": "open", "comments": 1,
                     "created_at": now_iso},
                    {"html_url": "https://github.com/acme/spam/issues/12", "title": "High competition bounty $900",
                     "body": "$900", "state": "open", "comments": 40, "created_at": now_iso},
                    {"html_url": "https://github.com/acme/tiny/issues/13", "title": "Tiny bounty $10", "body": "$10",
                     "state": "open", "comments": 0, "created_at": now_iso},
                    {"html_url": "https://github.com/acme/pr/issues/14", "title": "PR not issue $500", "body": "$500",
                     "state": "open", "comments": 1, "created_at": now_iso, "pull_request": {"url": "..."}},
                    {"html_url": "https://github.com/farm/bounty-plaza/issues/15", "repository_url": "https://api.github.com/repos/farm/bounty-plaza",
                     "title": "[BOUNTY $50] realorg/realrepo#99 — repost mirror", "body": "$50 bounty mirror",
                     "state": "open", "comments": 0, "created_at": now_iso},
                ]}
        return R()

    monkeypatch.setattr(bounties.http, "get", fake_get)
    monkeypatch.setattr(bounties.http, "post", lambda *a, **k: posts_made.append(1))

    items = bounties.collect_bounty_shortlist(settings, {"enabled": True, "queries": ["q1"], "max_comments": 8, "min_amount_usd": 50}, db=db)
    assert not posts_made  # never any write HTTP calls
    assert all("api.github.com/search/issues" in u for u in get_urls)
    urls = [i["application_link"] for i in items]
    assert "https://github.com/acme/ts-lib/issues/10" in urls and "https://github.com/acme/py-lib/issues/11" in urls
    assert not any("spam" in u or "tiny" in u or "/pr/" in u or "bounty-plaza" in u for u in urls)
    assert bounties._is_cross_repo_repost("Fix thing in ts-lib#12 $200", "acme/ts-lib") is False
    algora_row = next(i for i in items if i["company"] == "acme/ts-lib")
    assert algora_row["source"] == "bounty:algora" and "$600" in algora_row["title"]
    assert "SHORTLIST ONLY" in algora_row["raw_text"]

    # Persist into manual_jobs via run_manual_track: leads table stays 0, ledgers stay 0
    db.kv_set("bounty:last_poll", "")  # reset poll guard so manual-track fetch is allowed
    monkeypatch.setattr(manual_track, "collect_jsearch", lambda s: [])
    monkeypatch.setattr(manual_track, "collect_gmail_digests", lambda *a, **k: [])
    out = manual_track.run_manual_track(settings, db, cfg={"bounties": {"enabled": True, "queries": ["q1"]}, "prepnplaced_reminder": True})
    assert out["bounties"] == 2 and out["prepnplaced"] == 1
    assert db.conn.execute("SELECT COUNT(*) c FROM leads").fetchone()["c"] == 0
    mj = db.list_manual_jobs(limit=20)
    assert all(r["source"] != "bounty" for r in mj)
    assert any(r["source"] == "prepnplaced" for r in mj)

    # Second run inside 15-min interval guard -> no additional GitHub search requests, no duplicate rows
    get_urls.clear()
    out2 = manual_track.run_manual_track(settings, db, cfg={"bounties": {"enabled": True, "queries": ["q1"]}, "prepnplaced_reminder": True})
    assert out2["bounties"] == 0 and out2["prepnplaced"] == 0 and get_urls == []


def test_pipeline_lane_classification_includes_new_sources():
    for s in ("hiredoor", "weworkremotely", "bluesky", "jobicy", "remotive", "remoteok", "arbeitnow"):
        assert pl.is_job_board_lane(s) is True
        assert pl.is_job_like(s) is True
    assert pl.is_startup_cold_pitch(type("L", (), {"source": "launch:PH AI"})()) is True
