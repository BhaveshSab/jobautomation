"""Mocked tests for the Snov.io and Tomba.io fallback email-finder providers.

No live API calls: all HTTP is monkeypatched on jobautomation.enrich.http.
Snov response shapes follow the v2 API docs (rows[] start body, data[].result[] with smtp_status,
domain-search/domain-emails + prospects/search-emails chain). Tomba shapes follow /v1 docs.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

import pytest

import jobautomation.enrich as em
from jobautomation import cli
from jobautomation.config import redact_secrets
from jobautomation.db import ist_today
from jobautomation.enrich import Enricher, SnovClient, TombaClient
from jobautomation.models import Lead


class FakeResp:
    def __init__(self, status_code=200, body=None, headers=None, text=""):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.text = text or ""

    def json(self):
        return self._body


def _cfg(settings, **kw):
    settings.hunter_api_key = kw.get("hunter_key", "")
    settings.datagma_api_key = kw.get("datagma_key", "")
    settings.zerobounce_api_key = kw.get("zb_key", "")
    settings.hunter_monthly_cap = 50
    settings.hunter_verify = False
    settings.datagma_monthly_cap = 90
    settings.datagma_fallback_on_miss = True
    settings.zerobounce_monthly_cap = 95
    settings.allow_accept_all_send = False
    settings.allow_mx_only_send = False
    settings.gemini_api_key = ""
    settings.gemini_api_key2 = ""
    settings.gemini_api_key3 = ""
    settings.snov_client_id = kw.get("snov_id", "")
    settings.snov_client_secret = kw.get("snov_secret", "")
    settings.snov_daily_cap = kw.get("snov_cap", 5)
    settings.tomba_api_key = kw.get("tomba_key", "")
    settings.tomba_secret_key = kw.get("tomba_secret", "")
    settings.tomba_daily_cap = kw.get("tomba_cap", 2)
    settings.tomba_timeout_seconds = 180
    settings.max_contacts_per_company = kw.get("max_contacts", 2)
    return settings


def _lead(**kw):
    base = dict(company="Acme", domain="acme.ai", company_domain="acme.ai", site_fetched=True,
                site_text="We are building infra.", raw_text="Acme is a startup.")
    base.update(kw)
    return Lead(**base)


def _snov(**kw):
    return dict(snov_id="snov-client-id-123456", snov_secret="snov-client-secret-654321", **kw)


def _tomba(**kw):
    return dict(tomba_key="tomba-key-1234567890", tomba_secret="tomba-secret-1234567890", **kw)


def _snov_name_result(email="ada@acme.ai", smtp="valid", people="Ada Lovelace", **extra):
    item = {"email": email, "smtp_status": smtp, **extra}
    return {"status": "completed", "data": [{"people": people, "result": [item]}]}


# ---------------- Snov.io: token caching / refresh + async start -> result ----------------

def test_snov_token_cached_and_async_start_poll(settings, db, monkeypatch):
    _cfg(settings, **_snov())
    calls = {"token": 0, "start": 0, "result": 0}
    auth_headers = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            calls["token"] += 1
            assert json["grant_type"] == "client_credentials"
            assert json["client_id"] == settings.snov_client_id
            assert json["client_secret"] == settings.snov_client_secret
            return FakeResp(200, {"access_token": f"tok-{calls['token']}", "token_type": "Bearer", "expires_in": 3600})
        if url.endswith("/v2/emails-by-domain-by-name/start"):
            calls["start"] += 1
            auth_headers.append((headers or {}).get("Authorization"))
            assert json == {"rows": [{"first_name": "Ada", "last_name": "Lovelace", "domain": "acme.ai"}]}
            return FakeResp(200, {"data": {"task_hash": "task-1"}, "meta": {"rows": json["rows"]}})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        if url.endswith("/v2/emails-by-domain-by-name/result"):
            calls["result"] += 1
            assert params["task_hash"] == "task-1"
            auth_headers.append((headers or {}).get("Authorization"))
            if calls["result"] == 1:
                return FakeResp(200, {"status": "in_progress", "data": []})
            return FakeResp(200, _snov_name_result())
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    hc = SnovClient(settings, db)
    hits = hc.find_by_name("Ada", "Lovelace", "acme.ai")
    assert len(hits) == 1
    assert hits[0]["email"] == "ada@acme.ai"
    assert hits[0]["verification_status"] == "valid"
    assert hits[0]["name"] == "Ada Lovelace"
    assert calls == {"token": 1, "start": 1, "result": 2}
    assert auth_headers == ["Bearer tok-1", "Bearer tok-1", "Bearer tok-1"]
    assert db.snov_daily_used() == 1

    # Second lookup reuses the in-memory cached token (~3500s TTL)
    hits2 = hc.find_by_name("Ada", "Lovelace", "acme.ai")
    assert len(hits2) == 1
    assert calls["token"] == 1

    # Expired token -> refresh
    hc._token_expires_at = 0.0
    hc.find_by_name("Ada", "Lovelace", "acme.ai")
    assert calls["token"] == 2


def test_snov_401_refreshes_token_once_and_retries(settings, db, monkeypatch):
    _cfg(settings, **_snov())
    state = {"token": 0, "start": 0}

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            state["token"] += 1
            return FakeResp(200, {"access_token": f"tok-{state['token']}", "expires_in": 3600})
        if url.endswith("/v2/emails-by-domain-by-name/start"):
            state["start"] += 1
            if state["start"] == 1:
                assert headers["Authorization"] == "Bearer tok-1"
                return FakeResp(401, {"error": "expired"})
            assert headers["Authorization"] == "Bearer tok-2"
            return FakeResp(200, {"data": {"task_hash": "t2"}})
        raise AssertionError(url)

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        assert headers["Authorization"] == "Bearer tok-2"
        return FakeResp(200, _snov_name_result())

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    hc = SnovClient(settings, db)
    hits = hc.find_by_name("Ada", "Lovelace", "acme.ai")
    assert [h["email"] for h in hits] == ["ada@acme.ai"]
    assert state["token"] == 2
    assert state["start"] == 2
    assert hc.disabled is False


def test_snov_429_backs_off_once_and_empty_results_are_graceful(settings, db, monkeypatch):
    _cfg(settings, **_snov())
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    state = {"start": 0}

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/emails-by-domain-by-name/start"):
            state["start"] += 1
            if state["start"] == 1:
                return FakeResp(429, {"error": "rate limit"}, headers={"Retry-After": "1"})
            return FakeResp(200, {"data": {"task_hash": "t-ok"}})
        raise AssertionError(url)

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        return FakeResp(200, {"status": "completed", "data": []})  # empty result

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    hc = SnovClient(settings, db)
    assert hc.find_by_name("Ada", "Lovelace", "acme.ai") == []
    assert state["start"] == 2
    assert 1.0 in sleeps  # Retry-After honored
    assert db.snov_daily_used() == 0  # empty result consumes no credit
    assert hc.disabled is False


def test_snov_not_enough_credits_disables_for_run(settings, db, monkeypatch):
    _cfg(settings, **_snov())

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/emails-by-domain-by-name/start"):
            return FakeResp(200, {"data": {"task_hash": "t1"}})
        raise AssertionError(url)

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        return FakeResp(200, {"status": "not_enough_credits", "data": []})

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    hc = SnovClient(settings, db)
    assert hc.find_by_name("Ada", "Lovelace", "acme.ai") == []
    assert hc.disabled is True
    assert hc.available is False


def test_snov_domain_emails_search_when_no_name_known_and_skips_role_mailboxes(settings, db, monkeypatch):
    _cfg(settings, **_snov())
    seen = {"name_start": 0, "emails_start": 0, "emails_result": 0}
    verified = []

    def fake_verify(self, email):
        verified.append(email)
        return "valid", "zerobounce valid", "zerobounce"

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/emails-by-domain-by-name/start"):
            seen["name_start"] += 1
            return FakeResp(200, {"data": {"task_hash": "x"}})
        if url.endswith("/v2/domain-search/domain-emails/start"):
            seen["emails_start"] += 1
            assert json["domain"] == "acme.ai"
            return FakeResp(200, {"data": [], "meta": {"task_hash": "de-1"}})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        if "/v2/domain-search/domain-emails/result/de-1" in url:
            seen["emails_result"] += 1
            return FakeResp(200, {"status": "completed", "data": [{"email": "info@acme.ai"}, {"email": "ada@acme.ai"}]})
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(em.Enricher, "_verify_with_meta", fake_verify)
    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _lead()  # no named people known -> domain search path
    Enricher(settings, db).enrich(lead)
    assert seen == {"name_start": 0, "emails_start": 1, "emails_result": 1}
    assert verified == ["ada@acme.ai"]  # info@ role mailbox skipped BEFORE verification
    assert lead.contact_email == "ada@acme.ai"
    assert lead.email_provider == "snov"
    assert lead.email_verifier == "zerobounce"  # unverified domain-email verified via existing chain
    assert lead.verify_status == "valid"
    assert lead.status == "enriched"
    assert db.snov_daily_used() == 1


def test_snov_prospects_chain_when_domain_emails_empty(settings, db, monkeypatch):
    _cfg(settings, **_snov())
    called = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        called.append(("POST", url))
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/domain-search/domain-emails/start"):
            return FakeResp(200, {"data": [], "meta": {"task_hash": "de-1"}})
        if url.endswith("/v2/domain-search/prospects/start"):
            return FakeResp(200, {"data": [], "meta": {"task_hash": "pros-1"}})
        if "/search-emails/start/" in url:
            return FakeResp(200, {"data": {"task_hash": "se-1"}})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        called.append(("GET", url))
        if "/domain-emails/result/de-1" in url:
            return FakeResp(200, {"status": "completed", "data": []})
        if "/prospects/result/pros-1" in url:
            return FakeResp(200, {"status": "completed", "data": [
                {"first_name": "Ada", "last_name": "Lovelace", "position": "Co-Founder",
                 "search_emails_start": "https://api.snov.io/v2/domain-search/prospects/search-emails/start/ph-1"},
            ]})
        if "/prospects/search-emails/result/se-1" in url:
            return FakeResp(200, {"status": "completed", "data": {"emails": [
                {"email": "ada@acme.ai", "smtp_status": "valid"}]}})
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    hits = SnovClient(settings, db).domain_search("acme.ai", limit=2)
    assert len(hits) == 1
    assert hits[0]["email"] == "ada@acme.ai"
    assert hits[0]["first"] == "Ada" and hits[0]["position"] == "Co-Founder"
    assert hits[0]["verification_status"] == "valid"
    assert any("prospects/start" in u for _, u in called)
    assert any("search-emails/result/se-1" in u for _, u in called)
    assert db.snov_daily_used() == 1


# ---------------- Tomba.io: header auth, api_key_expired breaker, 429 Retry-After ----------------

def test_tomba_uses_header_auth_and_long_timeout(settings, db, monkeypatch):
    _cfg(settings, **_tomba())
    seen = {"called": False}

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        assert url == "https://api.tomba.io/v1/email-finder"
        assert headers["X-Tomba-Key"] == settings.tomba_api_key
        assert headers["X-Tomba-Secret"] == settings.tomba_secret_key
        assert "api_key" not in url and "api_key" not in (params or {})
        assert params == {"domain": "acme.ai", "first_name": "Ada", "last_name": "Lovelace"}
        assert timeout is not None and timeout >= 180
        seen["called"] = True
        return FakeResp(200, {"data": {"email": "ada@acme.ai", "first_name": "Ada", "last_name": "Lovelace",
                                       "full_name": "Ada Lovelace", "position": "CTO", "type": "personal",
                                       "score": 96, "accept_all": False,
                                       "verification": {"status": "valid"}}})

    monkeypatch.setattr(em.http, "get", fake_get)
    monkeypatch.setattr(em.http, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Tomba must not POST")))
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert seen["called"]
    assert lead.contact_email == "ada@acme.ai"
    assert lead.email_provider == "tomba"
    assert lead.email_verifier == "tomba"
    assert lead.verify_status == "valid"
    assert lead.status == "enriched"
    assert db.tomba_daily_used() == 1


def test_tomba_api_key_expired_disables_for_run_without_retry(settings, db, monkeypatch, caplog):
    _cfg(settings, **_tomba())
    calls = {"n": 0}

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        calls["n"] += 1
        return FakeResp(400, {"errors": [{"type": "api_key_expired", "message": "API key expired"}]})

    monkeypatch.setattr(em.http, "get", fake_get)
    tc = TombaClient(settings, db)
    with caplog.at_level(logging.WARNING):
        assert tc.find_email("Ada", "Lovelace", "acme.ai") is None
        assert tc.disabled is True
        assert tc.available is False
        assert tc.find_email("Ada", "Lovelace", "acme.ai") is None  # circuit breaker: no second HTTP call
    assert calls["n"] == 1
    assert "https://app.tomba.io/api" in caplog.text
    assert settings.tomba_secret_key not in caplog.text


def test_tomba_first_429_trips_daily_breaker(settings, db, monkeypatch):
    _cfg(settings, **_tomba())
    calls = {"n": 0}

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        calls["n"] += 1
        return FakeResp(429, {"error": "too many requests"}, headers={"Retry-After": "3"})

    monkeypatch.setattr(em.http, "get", fake_get)
    tc = TombaClient(settings, db)
    assert tc.find_email("Ada", "Lovelace", "acme.ai") is None
    assert calls["n"] == 1  # no retries after the first 429
    assert db.tomba_daily_used() == 0
    assert db.tomba_breaker_active() is True
    assert tc.skip_reason() == "daily_breaker"
    # A new client the same day also skips Tomba (persisted daily breaker)
    tc2 = TombaClient(settings, db)
    assert tc2.find_email("Ada", "Lovelace", "acme.ai") is None
    assert calls["n"] == 1


def test_tomba_persistent_429_gives_up_gracefully(settings, db, monkeypatch):
    _cfg(settings, **_tomba())
    calls = {"n": 0}

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        calls["n"] += 1
        return FakeResp(429, {}, headers={"Retry-After": "2"})

    monkeypatch.setattr(em.http, "get", fake_get)
    tc = TombaClient(settings, db)
    assert tc.find_email("Ada", "Lovelace", "acme.ai") is None
    assert calls["n"] == 1
    assert db.tomba_daily_used() == 0
    assert tc.disabled is False  # rate limit is not a dead key
    assert db.tomba_breaker_active() is True


def test_tomba_skips_blank_or_bad_domain_without_http(settings, db, monkeypatch):
    _cfg(settings, **_tomba())
    def boom(*a, **k):
        raise AssertionError("bad/blank domain must not call Tomba")
    monkeypatch.setattr(em.http, "get", boom)
    tc = TombaClient(settings, db)
    for bad in ("", "   ", "localhost", "gmail.com", "linkedin.com"):
        assert tc.find_email("Ada", "Lovelace", bad) is None
        assert tc.domain_search(bad) == []


def test_tomba_domain_search_only_when_no_named_founder(settings, db, monkeypatch):
    _cfg(settings, **_tomba())

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        assert url == "https://api.tomba.io/v1/domain-search"
        assert params == {"domain": "acme.ai", "limit": 2}
        return FakeResp(200, {"data": {"emails": [
            {"email": "hello@acme.ai", "first_name": "Hello", "type": "generic"},
            {"email": "ada@acme.ai", "first_name": "Ada", "last_name": "Lovelace",
             "position": "Founder", "type": "personal", "verification": {"status": "valid"}},
        ]}})

    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _lead()  # no named founder known -> Domain Search
    Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "ada@acme.ai"  # hello@ role mailbox skipped
    assert lead.email_provider == "tomba"
    assert lead.verify_status == "valid"
    assert lead.status == "enriched"


def test_tomba_generic_type_and_accept_all_are_not_verified(settings, db, monkeypatch):
    _cfg(settings, **_tomba())

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        assert url == "https://api.tomba.io/v1/email-finder"
        if params.get("first_name") == "Ada":
            return FakeResp(200, {"data": {"email": "sales@acme.ai", "first_name": "Ada", "type": "generic",
                                           "verification": {"status": "valid"}}})
        return FakeResp(200, {"data": {"email": "grace@acme.ai", "first_name": "Grace", "last_name": "Hopper",
                                       "type": "personal", "accept_all": True,
                                       "verification": {"status": "accept_all"}}})

    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"},
                                  {"name": "Grace Hopper", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert not lead.contact_email or lead.verify_status != "valid"
    assert lead.verify_status in ("catch_all", "unknown", "")
    assert lead.email_provider != "tomba" or lead.verify_status == "catch_all"
    assert lead.status == "held_accept_all"


# ---------------- Waterfall ordering, MAX_CONTACTS_PER_COMPANY, caps, keys ----------------

def test_waterfall_runs_snov_then_tomba_when_under_max(settings, db, monkeypatch):
    _cfg(settings, **_snov(**_tomba(max_contacts=2)))
    order = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/emails-by-domain-by-name/start"):
            order.append("snov")
            return FakeResp(200, {"data": {"task_hash": "t1"}})
        raise AssertionError(url)

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        if "/v2/emails-by-domain-by-name/result" in url:
            return FakeResp(200, _snov_name_result())
        if "api.tomba.io/v1/email-finder" in url:
            order.append("tomba")
            return FakeResp(200, {"data": {"email": "grace@acme.ai", "first_name": "Grace", "last_name": "Hopper",
                                           "position": "CTO", "type": "personal",
                                           "verification": {"status": "valid"}}})
        raise AssertionError(url)

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert order == ["snov", "tomba"]
    assert lead.contact_email == "ada@acme.ai"
    assert lead.email_provider == "snov"
    extra = [d for d in lead.decision_makers if d.get("email") == "grace@acme.ai"]
    assert extra and extra[0]["email_provider"] == "tomba" and extra[0]["verified"] is True
    assert db.snov_daily_used() == 1 and db.tomba_daily_used() == 1


def test_waterfall_stops_tomba_when_snov_reaches_max_contacts(settings, db, monkeypatch):
    _cfg(settings, **_snov(**_tomba(max_contacts=2)))
    called = {"tomba": 0}

    def fake_verify(self, email):
        return "valid", "zerobounce valid", "zerobounce"

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/domain-search/domain-emails/start"):
            return FakeResp(200, {"data": [], "meta": {"task_hash": "de-1"}})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        if "api.tomba.io" in url:
            called["tomba"] += 1
            raise AssertionError("Tomba must not be called once MAX_CONTACTS_PER_COMPANY is reached")
        if "/v2/domain-search/domain-emails/result/de-1" in url:
            return FakeResp(200, {"status": "completed", "data": [
                {"email": "ada@acme.ai"}, {"email": "grace@acme.ai"}, {"email": "alan@acme.ai"}]})
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(em.Enricher, "_verify_with_meta", fake_verify)
    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _lead()
    Enricher(settings, db).enrich(lead)
    assert called["tomba"] == 0
    assert lead.contact_email == "ada@acme.ai"
    assert lead.email_provider == "snov"
    assert lead.status == "enriched"
    extra = [d for d in lead.decision_makers if d.get("email") and d.get("verified")]
    assert [d["email"] for d in extra] == ["grace@acme.ai"]
    assert extra[0]["email_provider"] == "snov"
    assert len(extra) + 1 == 2  # MAX_CONTACTS_PER_COMPANY


def test_waterfall_skips_snov_and_tomba_when_company_already_has_max_contacts(settings, db, monkeypatch):
    _cfg(settings, **_snov(**_tomba(max_contacts=2)))
    for em_addr in ("ada@acme.ai", "grace@acme.ai"):
        db.insert_lead(Lead(company="Acme", domain="acme.ai", company_domain="acme.ai",
                            contact_email=em_addr, verify_status="valid", status="enriched",
                            subject="s", body="b"))
    monkeypatch.setattr(em.http, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Snov must not be called")))
    monkeypatch.setattr(em.http, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no provider should be called")))
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert lead.status == "rejected_hard"
    assert not lead.contact_email


def test_providers_skip_when_keys_unset(settings, db, monkeypatch):
    _cfg(settings)  # no credentials
    assert SnovClient(settings, db).available is False
    assert TombaClient(settings, db).available is False
    monkeypatch.setattr(em.http, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no POST")))
    monkeypatch.setattr(em.http, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no GET")))
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert lead.status == "rejected_hard"
    assert not lead.contact_email


def test_provider_skipped_when_daily_cap_reached(settings, db, monkeypatch):
    _cfg(settings, **_snov(snov_cap=1, **_tomba(tomba_cap=2, max_contacts=2)))
    db.snov_daily_spend(1)  # Snov daily cap reached -> skipped, Tomba still allowed
    called = {"snov": 0, "tomba": 0}

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            called["snov"] += 1
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        raise AssertionError(url)

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        if "api.tomba.io/v1/email-finder" in url:
            called["tomba"] += 1
            return FakeResp(200, {"data": {"email": "ada@acme.ai", "first_name": "Ada", "last_name": "Lovelace",
                                           "position": "CTO", "type": "personal",
                                           "verification": {"status": "valid"}}})
        raise AssertionError(url)

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    assert SnovClient(settings, db).available is False
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert called == {"snov": 0, "tomba": 1}
    assert lead.email_provider == "tomba"
    assert lead.status == "enriched"
    assert db.tomba_daily_used() == 1


def test_tomba_skipped_when_daily_cap_reached_while_snov_runs(settings, db, monkeypatch):
    _cfg(settings, **_snov(**_tomba(tomba_cap=1, max_contacts=2)))
    db.tomba_daily_spend(1)  # Tomba daily cap reached -> skipped
    called = {"snov": 0, "tomba": 0}

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/emails-by-domain-by-name/start"):
            called["snov"] += 1
            return FakeResp(200, {"data": {"task_hash": "t1"}})
        raise AssertionError(url)

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        if "api.tomba.io" in url:
            called["tomba"] += 1
            raise AssertionError("Tomba must not be called at daily cap")
        if "/v2/emails-by-domain-by-name/result" in url:
            return FakeResp(200, _snov_name_result())
        raise AssertionError(url)

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    assert TombaClient(settings, db).available is False
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert called == {"snov": 1, "tomba": 0}
    assert lead.email_provider == "snov"
    assert lead.status == "enriched"


def test_snov_catch_all_is_not_verified_and_tomba_can_take_over(settings, db, monkeypatch):
    _cfg(settings, **_snov(**_tomba(max_contacts=2)))

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/emails-by-domain-by-name/start"):
            return FakeResp(200, {"data": {"task_hash": "t1"}})
        raise AssertionError(url)

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        if "/v2/emails-by-domain-by-name/result" in url:
            return FakeResp(200, _snov_name_result(smtp="unknown", unknown_status_reason="Catchall"))
        if "api.tomba.io/v1/email-finder" in url:
            return FakeResp(200, {"data": {"email": "grace@acme.ai", "first_name": "Grace", "last_name": "Hopper",
                                           "position": "CTO", "type": "personal",
                                           "verification": {"status": "valid"}}})
        raise AssertionError(url)

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    # Snov catch_all never counted as a verified contact -> Tomba ran and won with a verified one
    assert lead.contact_email == "grace@acme.ai"
    assert lead.email_provider == "tomba"
    assert lead.verify_status == "valid"
    assert lead.status == "enriched"


def test_snov_only_role_mailbox_is_rejected(settings, db, monkeypatch):
    _cfg(settings, **_snov())

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/domain-search/domain-emails/start"):
            return FakeResp(200, {"data": [], "meta": {"task_hash": "de-1"}})
        raise AssertionError(url)

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        return FakeResp(200, {"status": "completed", "data": [{"email": "info@acme.ai"}]})

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _lead()
    Enricher(settings, db).enrich(lead)
    assert not lead.contact_email
    assert lead.status == "rejected_hard"


# ---------------- IST daily ledger, redaction, doctor ----------------

def test_ist_daily_ledgers_use_ist_date(db, settings):
    expected = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
    assert ist_today() == expected
    db.snov_daily_spend(2)
    db.tomba_daily_spend(1)
    assert db.snov_daily_used() == 2
    assert db.tomba_daily_used() == 1
    assert db.kv_get(f"snov_{expected}") == "2"
    assert db.kv_get(f"tomba_{expected}") == "1"


def test_redact_secrets_masks_snov_and_tomba(monkeypatch):
    monkeypatch.setenv("SNOV_CLIENT_SECRET", "snov-secret-value-123")
    monkeypatch.setenv("TOMBA_SECRET_KEY", "tomba-secret-value-456")
    out = redact_secrets("failed with snov-secret-value-123 and tomba-secret-value-456")
    assert "snov-secret-value-123" not in out
    assert "tomba-secret-value-456" not in out


def test_doctor_reports_snov_and_tomba_cleanly_when_unset(settings, monkeypatch, capsys, tmp_path):
    settings.db_path = str(tmp_path / "doc.db")
    monkeypatch.setattr("jobautomation.cli.load_settings", lambda: settings)
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Snov.io finder" in out and "not set" in out
    assert "Tomba.io finder" in out and "not set" in out
    assert "MAX_CONTACTS_PER_COMPANY=2" in out


def test_doctor_reports_snov_and_tomba_enabled_without_printing_secrets(settings, monkeypatch, capsys, tmp_path):
    settings.db_path = str(tmp_path / "doc.db")
    settings.snov_client_id = "snov-client-id-123456"
    settings.snov_client_secret = "snov-client-secret-654321"
    settings.tomba_api_key = "tomba-key-1234567890"
    settings.tomba_secret_key = "tomba-secret-1234567890"
    monkeypatch.setattr("jobautomation.cli.load_settings", lambda: settings)
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Snov.io finder: SNOV_CLIENT_ID + SNOV_CLIENT_SECRET set" in out
    assert "Tomba.io finder: TOMBA_API_KEY + TOMBA_SECRET_KEY set" in out
    assert "snov-client-secret-654321" not in out
    assert "tomba-secret-1234567890" not in out
