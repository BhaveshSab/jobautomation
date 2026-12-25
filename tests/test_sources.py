"""Parser tests for sources — network fully mocked."""
import jobautomation.sources.boards as boards
import jobautomation.sources.hn as hn
import jobautomation.sources.ats as ats
import jobautomation.sources.rss as rss
import jobautomation.sources.yc as yc


def test_remotive_parses_and_filters(monkeypatch):
    monkeypatch.setattr(boards, "fetch_json", lambda url, params=None, **kw: {
        "jobs": [
            {"title": "Backend Intern (Remote)", "company_name": "Acme",
             "url": "https://remotive.com/remote-jobs/acme-1", "company_url": "https://acme.ai",
             "candidate_required_location": "Worldwide",
             "publication_date": "2999-01-01T00:00:00",
             "description": "Remote NestJS internship. Paid stipend $1500/month.",
             "tags": ["nodejs", "internship"]},
            {"title": "Ancient Internship", "company_name": "OldCo",
             "url": "https://remotive.com/remote-jobs/old-1", "company_url": "https://old.ai",
             "publication_date": "2001-01-01T00:00:00", "description": "old", "tags": []},
        ]})
    leads = boards.fetch_remotive({"search": "intern"}, max_age_days=45)
    assert len(leads) == 1
    assert leads[0].remote is True
    assert leads[0].stipend_signal is True
    assert leads[0].domain == "acme.ai"


def test_hn_who_is_hiring_parses_comments(monkeypatch):
    monkeypatch.setattr(hn, "fetch_json", lambda url, **kw: (
        {"hits": [{"title": "Ask HN: Who is hiring? (December 2026)", "objectID": "999",
                   "created_at_i": 4102444800}]}
        if "search_by_date" in url else
        {"children": [
            {"id": 1, "text": "Acme Corp | Intern | Remote worldwide | $2000/mo stipend | Node, Postgres | apply@acme.ai",
             "created_at": "2026-12-01T00:00:00.000Z"},
            {"id": 2, "text": "x", "created_at": "2026-12-01T00:00:00.000Z"},  # too short -> dropped
        ]}))
    leads = hn.fetch_who_is_hiring(45)
    assert len(leads) == 1
    assert leads[0].contact_email == "apply@acme.ai"
    assert leads[0].remote is True


def test_hn_show_hn_requires_points(monkeypatch):
    monkeypatch.setattr(hn, "fetch_json", lambda url, params=None, **kw: {
        "hits": [{"title": "Show HN: CoolTool", "url": "https://cooltool.dev",
                  "objectID": "1", "points": 99, "created_at": "2026-12-20T00:00:00.000Z",
                  "story_text": "we built a thing"}]})
    leads = hn.fetch_show_hn(min_points=25, lookback_days=10)
    assert leads[0].funded is True
    assert leads[0].domain == "cooltool.dev"


def test_ashby_filters_interns_and_remote(monkeypatch):
    monkeypatch.setattr(ats, "fetch_json", lambda url, **kw: {
        "jobs": [
            {"title": "Backend Engineering Intern", "jobUrl": "https://jobs.ashbyhq.com/acme/1",
             "locationName": "Remote", "isRemote": True, "workplaceType": "Remote",
             "employmentType": "Intern", "descriptionPlain": "NestJS, $25/hr internship",
             "publishedAt": "2026-12-18T00:00:00.000Z"},
            {"title": "Senior Staff Engineer", "jobUrl": "https://jobs.ashbyhq.com/acme/2",
             "locationName": "SF", "isRemote": False, "descriptionPlain": "k8s",
             "publishedAt": "2026-12-18T00:00:00.000Z"},
        ]})
    leads = ats.fetch_ashby("acme", "Acme")
    assert len(leads) == 1
    assert leads[0].remote is True and leads[0].stipend_signal is True


def test_rss_funding_filter_and_domain_extraction(monkeypatch):
    xml = """<?xml version="1.0"?>
    <rss><channel>
      <item><title>Acme raises $10M seed round</title><link>https://news.example/article1</link>
            <description>The startup ...</description><pubDate>Tue, 22 Dec 2026 00:00:00 GMT</pubDate></item>
      <item><title>Acme launches pricing page</title><link>https://news.example/article2</link>
            <description>nothing about money</description><pubDate>Tue, 22 Dec 2026 00:00:00 GMT</pubDate></item>
    </channel></rss>"""
    monkeypatch.setattr(rss, "fetch_text", lambda url, **kw: (
        xml if "feed" in url else '<a href="https://techcrunch.com/x">tc</a><a href="https://acme.ai/">site</a>'))
    leads = rss.fetch_rss([{"name": "TestFeed", "url": "https://feed.test/feed"}], lookback_days=30)
    assert len(leads) == 1
    assert leads[0].domain == "acme.ai"
    assert leads[0].funded is True


def test_yc_maps_batch(monkeypatch):
    monkeypatch.setattr(yc, "fetch_json", lambda url, **kw: [
        {"name": "AcmeAI", "slug": "acmeai", "website": "https://acmeai.com", "batch": "Fall 2026",
         "one_liner": "Agent infra for support teams", "long_description": "Remote-first team",
         "tags": ["AI", "B2B"], "team_size": 6, "location": "Remote"}])
    leads = yc.fetch_yc(["fall-2026"])
    assert leads[0].source == "yc"
    assert leads[0].domain == "acmeai.com"
    assert leads[0].remote is True
