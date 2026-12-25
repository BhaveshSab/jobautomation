"""Parser tests for sources — network fully mocked."""
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
import time

import jobautomation.sources.boards as boards
import jobautomation.sources.hn as hn
import jobautomation.sources.ats as ats
import jobautomation.sources.rss as rss
import jobautomation.sources.yc as yc


def _recent_iso(days=1) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def test_remotive_parses_and_filters(monkeypatch):
    monkeypatch.setattr(boards, "fetch_json", lambda url, params=None, **kw: {
        "jobs": [
            {"title": "Backend Intern (Remote)", "company_name": "Acme",
             "url": "https://remotive.com/remote-jobs/acme-1", "company_url": "https://acme.ai",
             "candidate_required_location": "Worldwide",
             "publication_date": _recent_iso(1),
             "description": "Remote NestJS internship. Paid stipend $1500/month.",
             "tags": ["nodejs", "internship"]},
            {"title": "Ancient Internship", "company_name": "OldCo",
             "url": "https://remotive.com/remote-jobs/old-1", "company_url": "https://old.ai",
             "publication_date": "2001-01-01T00:00:00", "description": "old", "tags": []},
        ]})
    leads = boards.fetch_remotive({"search": "intern"}, max_age_days=45)
    assert len(leads) == 1
    assert leads[0].remote is True
    assert leads[0].domain == "acme.ai"  # employer domain, never remotive.com
    assert leads[0].application_link == "https://remotive.com/remote-jobs/acme-1"


def test_hn_who_is_hiring_top_level_only(monkeypatch):
    now = datetime.now(timezone.utc).timestamp()
    monkeypatch.setattr(hn, "fetch_json", lambda url, **kw: (
        {"hits": [{"title": "Ask HN: Who is hiring?", "objectID": "999", "created_at_i": int(now - 86400)}]}
        if "search_by_date" in url else
        {"children": [
            {"id": 1, "parent_id": 999, "type": "comment",
             "text": "Acme Corp | Backend Intern | Remote worldwide | $2000/mo stipend | Node, Postgres | apply@acme.ai",
             "created_at": _recent_iso(1)},
            {"id": 2, "parent_id": 1, "type": "comment",  # nested reply -> MUST be skipped
             "text": "OtherCo | Intern | Remote worldwide | paid | dev@otherco.io hiring now come join us",
             "created_at": _recent_iso(1)},
        ]}))
    leads = hn.fetch_who_is_hiring(45)
    assert len(leads) == 1
    assert leads[0].contact_email == "apply@acme.ai"


def test_hn_show_hn_is_launch_not_funding(monkeypatch):
    monkeypatch.setattr(hn, "fetch_json", lambda url, params=None, **kw: {
        "hits": [{"title": "Show HN: CoolTool", "url": "https://cooltool.dev",
                  "objectID": "1", "points": 99, "created_at": _recent_iso(1),
                  "story_text": "we built a thing"}]})
    leads = hn.fetch_show_hn(min_points=25, lookback_days=10)
    assert leads[0].funded is False
    assert leads[0].funding_tier == 0 and leads[0].funding_days_ago is None
    assert leads[0].domain == "cooltool.dev"


def test_ashby_filters_interns_and_senior(monkeypatch):
    monkeypatch.setattr(ats, "fetch_json", lambda url, **kw: {
        "jobs": [
            {"title": "Backend Engineering Intern", "jobUrl": "https://jobs.ashbyhq.com/acme/1",
             "locationName": "Remote", "isRemote": True, "workplaceType": "Remote",
             "employmentType": "Intern", "descriptionPlain": "NestJS, $25/hr internship",
             "publishedAt": _recent_iso(2)},
            {"title": "Senior Staff Engineer", "jobUrl": "https://jobs.ashbyhq.com/acme/2",
             "locationName": "SF", "isRemote": False, "descriptionPlain": "k8s",
             "publishedAt": _recent_iso(2)},
        ]})
    leads = ats.fetch_ashby("acme", "Acme")
    assert len(leads) == 1
    assert leads[0].remote is True and leads[0].stipend_signal is True


def test_rss_funding_filter_and_domain_extraction(monkeypatch):
    xml = f"""<?xml version="1.0"?>
    <rss><channel>
      <item><title>Acme raises $10M seed round</title><link>https://news.example/article1</link>
            <description>The startup ...</description><pubDate>{formatdate(time.time() - 3 * 86400)}</pubDate></item>
      <item><title>Acme launches pricing page</title><link>https://news.example/article2</link>
            <description>nothing about money</description><pubDate>{formatdate(time.time() - 3 * 86400)}</pubDate></item>
    </channel></rss>"""
    monkeypatch.setattr(rss, "fetch_text", lambda url, **kw: (
        xml if "feed.test" in url else '<article><a href="https://acme.ai/">site</a></article>'))
    leads = rss.fetch_rss([{"name": "TestFeed", "url": "https://feed.test/feed"}], lookback_days=30)
    assert len(leads) == 1
    assert leads[0].domain == "acme.ai"
    assert leads[0].funded is True
    assert leads[0].funding_days_ago is not None and leads[0].funding_days_ago <= 4


def test_yc_maps_batch_never_funding_recency(monkeypatch):
    monkeypatch.setattr(yc, "fetch_json", lambda url, **kw: [
        {"name": "AcmeAI", "slug": "acmeai", "website": "https://acmeai.com", "batch": "Fall 2026",
         "one_liner": "Agent infra for support teams", "long_description": "Remote-first team",
         "tags": ["AI", "B2B"], "team_size": 6, "all_locations": ["Remote"], "isHiring": True}])
    leads = yc.fetch_yc(["fall-2026"])
    assert leads[0].source == "yc"
    assert leads[0].domain == "acmeai.com"
    assert leads[0].remote is True
    assert leads[0].funding_days_ago is None and leads[0].funding_tier == 0


def test_himalayas_cursor_geo_titles_and_verbatim_link(monkeypatch):
    calls = []

    def fake_fetch_json(url, params=None, **kw):
        calls.append((url, dict(params or {})))
        assert "offset" not in (params or {})
        assert params["limit"] <= 20
        if url.endswith("/search"):
            if params.get("page", 1) == 1:
                return {"jobs": [
                    {"title": "Backend Intern", "companyName": "GoodCo",
                     "guid": "https://himalayas.app/jobs/1",
                     "applicationLink": "https://goodco.com/apply?src=himalayas&utm=x",
                     "locationRestrictions": ["India"], "timezoneRestrictions": [5.5],
                     "pubDate": int(time.time()), "description": "<p>Remote internship</p>"},
                    {"title": "Senior Backend Engineer", "companyName": "SeniorCo",
                     "guid": "https://himalayas.app/jobs/2", "pubDate": int(time.time())},
                    {"title": "US Only Intern", "companyName": "USCo",
                     "guid": "https://himalayas.app/jobs/3",
                     "locationRestrictions": ["United States"], "pubDate": int(time.time())},
                    {"title": "CET Intern", "companyName": "EurCo",
                     "guid": "https://himalayas.app/jobs/4",
                     "timezoneRestrictions": ["UTC+02:00"], "pubDate": int(time.time())},
                ], "nextCursor": ""}
            return {"jobs": []}
        # /jobs/api cursor endpoint
        if not params.get("cursor"):
            return {"jobs": [{"title": "Senior Engineer", "companyName": "CursorCo",
                              "guid": "https://himalayas.app/jobs/c1",
                              "pubDate": int(time.time())}], "nextCursor": "CURSOR_PAGE_2"}
        return {"jobs": [], "nextCursor": ""}

    monkeypatch.setattr(boards, "fetch_json", fake_fetch_json)
    leads = boards.fetch_himalayas({"limit": 50, "offset": 100}, max_age_days=30)
    # Timezone mandates (UTC+02:00) no longer filter out at collection — AI categorizes downstream.
    assert len(leads) == 2
    assert leads[0].application_link == "https://goodco.com/apply?src=himalayas&utm=x"
    assert any(l.company == "EurCo" for l in leads)
    assert leads[0].pub_date_is_updated is True
    cursor_calls = [p for u, p in calls if u.endswith("/jobs/api") and p.get("cursor") == "CURSOR_PAGE_2"]
    assert len(cursor_calls) == 1
