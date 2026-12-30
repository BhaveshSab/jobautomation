"""JSearch sniper: hard caps + MNC/onsite/Summer-2027 filters (http mocked)."""
from __future__ import annotations

import re
from jobautomation.sources import jsearch

JOBS = [
    {"job_title": "Software Engineer Intern (Summer 2027)", "employer_name": "Infosys",
     "job_description": "Summer 2027 internship for pre-final year students. Onsite, Bengaluru.",
     "job_apply_link": "https://careers.infosys.com/apply/1", "job_is_remote": False,
     "job_city": "Bengaluru", "job_state": "KA", "job_country": "in",
     "job_posted_at_datetime_utc": "2026-12-01T00:00:00.000Z"},
    {"job_title": "Backend Engineer Intern", "employer_name": "Acme TinyStartup",
     "job_description": "Remote internship, work from anywhere.", "job_apply_link": "https://tiny.example/1",
     "job_is_remote": True, "job_city": None, "job_posted_at_datetime_utc": "2026-12-01T00:00:00.000Z"},
    {"job_title": "Backend Engineer Intern — Summer 2027", "employer_name": "Random Startup XYZ",
     "job_description": "Onsite Summer 2027, Hyderabad.", "job_apply_link": "https://xyz.example/2",
     "job_is_remote": False, "job_city": "Hyderabad", "job_posted_at_datetime_utc": "2026-12-01T00:00:00.000Z"},
    {"job_title": "Senior Engineer", "employer_name": "Google",
     "job_description": "Summer 2027 internship program.", "job_apply_link": "https://google.example/3",
     "job_is_remote": False, "job_city": "Hyderabad", "job_posted_at_datetime_utc": "2026-12-01T00:00:00.000Z"},
    {"job_title": "SDE Intern", "employer_name": "TCS",
     "job_description": "Software intern role. Onsite Mumbai.", "job_apply_link": "https://tcs.example/4",
     "job_is_remote": False, "job_city": "Mumbai", "job_posted_at_datetime_utc": "2026-12-01T00:00:00.000Z"},
]


class _Resp:
    def __init__(self, payload, code=200):
        self._p, self.status_code = payload, code

    def json(self):
        return self._p


class _DB:
    def __init__(self):
        self.kv = {}

    def kv_get(self, k, default="0"):
        return self.kv.get(k, default)

    def kv_incr(self, k, by=1.0):
        self.kv[k] = float(self.kv.get(k, 0.0)) + float(by)


def _fake_get(payload, code=200):
    def _get(url, **kwargs):
        return _Resp(payload, code)
    return _get


def test_sniper_filters_and_caps(tmp_path):
    db = _DB()
    leads = jsearch.fetch_jsearch_sniper(
        {"query": "software engineer intern", "country": "in"}, db=db,
        api_key="x" * 16, http_get=_fake_get({"status": "OK", "data": {"jobs": JOBS, "cursor": None}}))
    # keeps only MNC + onsite + intern + 2027/summer signal: Infosys (kept), TCS (no 2027/summer text → dropped)
    names = [l.company for l in leads]
    assert "Infosys" in names
    assert "TCS" not in names          # no Summer-2027/2027 signal in title/desc
    assert "Google" not in names       # senior title
    assert "Acme TinyStartup" not in names   # remote
    assert "Random Startup XYZ" not in names  # not MNC
    assert leads[0].remote is False and leads[0].intern is True


def test_sniper_list_shaped_data_supported():
    db = _DB()
    leads = jsearch.fetch_jsearch_sniper(
        {"query": "software engineer intern"}, db=db, api_key="x" * 16,
        http_get=_fake_get({"status": "OK", "data": JOBS}))
    assert any(l.company == "Infosys" for l in leads)


def test_sniper_daily_cap_blocks_calls():
    db = _DB()
    for _ in range(6):
        jsearch.fetch_jsearch_sniper({"daily_cap": 6}, db=db, api_key="x" * 16,
                                      http_get=_fake_get({"status": "OK", "data": []}))
    def _boom(url, **kw):
        raise AssertionError("daily cap must block the HTTP call")
    assert jsearch.fetch_jsearch_sniper({"daily_cap": 6}, db=db, api_key="x" * 16, http_get=_boom) == []


def test_sniper_blank_key_skips():
    assert jsearch.fetch_jsearch_sniper({}, db=None, api_key="", http_get=lambda *a, **k: None) == []


def test_sniper_http_error_counts_the_call_but_returns_empty():
    db = _DB()
    leads = jsearch.fetch_jsearch_sniper({}, db=db, api_key="x" * 16,
                                         http_get=_fake_get({}, 429))
    assert leads == []
    assert jsearch.usage_today(db) == 1
