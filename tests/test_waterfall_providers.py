"""Mocked unit tests for Datagma + ZeroBounce waterfall, credit ledgers, safety & doctor."""
import logging

import pytest

import jobautomation.enrich as em
import jobautomation.http as http_mod
from jobautomation import cli, config, review
from jobautomation.enrich import DatagmaClient, Enricher, HunterClient, ZeroBounceClient
from jobautomation.models import Lead
from jobautomation.verify import verify_email, verify_email_detailed


class FakeResp:
    def __init__(self, status_code=200, body=None, headers=None, text=""):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.text = text or ""

    def json(self):
        return self._body


def _settings(settings, **kw):
    settings.hunter_api_key = kw.get("hunter_key", "hunter-test-key-123456")
    settings.datagma_api_key = kw.get("datagma_key", "datagma-test-key-ABCDEF99")
    settings.zerobounce_api_key = kw.get("zb_key", "zb-test-key-9876543210")
    settings.hunter_monthly_cap = kw.get("hunter_cap", 50)
    settings.hunter_verify = True
    settings.datagma_monthly_cap = kw.get("datagma_cap", 90)
    settings.datagma_fallback_on_miss = kw.get("datagma_on_miss", True)
    settings.zerobounce_monthly_cap = kw.get("zb_cap", 95)
    settings.allow_accept_all_send = kw.get("allow_catchall", False)
    settings.allow_mx_only_send = False
    settings.gemini_api_key = ""
    return settings


def _dm_lead(**kw):
    base = dict(company="Acme", domain="acme.ai", company_domain="acme.ai",
                decision_makers=[{"name": "Ada Lovelace", "role": "cto"}],
                site_fetched=True, site_text="We are building infra.")
    base.update(kw)
    return Lead(**base)


# ---------------- 1. Waterfall routing ----------------

def test_hunter_finder_verified_hit_skips_zb_and_hunter_verifier(settings, db, monkeypatch):
    _settings(settings)
    calls = {"zb": 0, "hunter_verify": 0, "dm": 0}

    def fake_get(url, params=None, **kw):
        if "email-finder" in url:
            return FakeResp(200, {"data": {"email": "ada@acme.ai", "position": "CTO",
                                            "verification": {"status": "valid"}}})
        if "email-verifier" in url:
            calls["hunter_verify"] += 1
        raise AssertionError(f"unexpected GET {url}")

    def fake_post(url, **kw):
        calls["zb"] += 1
        return FakeResp(200, {"status": "valid"})

    monkeypatch.setattr(em.http, "get", fake_get)
    monkeypatch.setattr(em.http, "post", fake_post)

    lead = _dm_lead()
    Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "ada@acme.ai"
    assert lead.email_provider == "hunter"
    assert lead.email_verifier == "hunter_finder"
    assert lead.email_verification_status == "valid"
    assert db.hunter_credits_used_this_month("finder") == 1
    assert db.hunter_credits_used_this_month("verify") == 0
    assert db.zerobounce_credits_used_this_month() == 0
    assert db.datagma_credits_used_this_month() == 0
    assert calls["zb"] == 0 and calls["hunter_verify"] == 0


def test_hunter_miss_falls_back_to_datagma_verified_plus_one(settings, db, monkeypatch):
    _settings(settings)
    urls = []

    def fake_get(url, params=None, **kw):
        urls.append(url)
        if "email-finder" in url:
            return FakeResp(200, {"data": {}})  # Hunter miss -> 0 Hunter credits
        if "v6/findEmail" in url:
            assert params["apiId"] == settings.datagma_api_key
            assert params["fullName"] == "Ada Lovelace"
            assert params["company"] == "acme.ai"
            assert params["findEmailV2Step"] == 3
            assert params["findEmailV2Country"] == "General"
            return FakeResp(200, {"email": "ada.lovelace@acme.ai", "status": "Verified",
                                  "mxfound": True, "smtpCheck": True, "cachAll": False})
        raise AssertionError(url)

    monkeypatch.setattr(em.http, "get", fake_get)
    monkeypatch.setattr(em.http, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ZB must not verify Datagma-verified email")))

    lead = _dm_lead()
    Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "ada.lovelace@acme.ai"
    assert lead.email_provider == "datagma"
    assert lead.email_verification_status == "valid"
    assert lead.verify_status == "valid"
    assert db.datagma_credits_used_this_month() == 1
    assert db.hunter_credits_used_this_month("finder") == 0
    assert all("guessformat" not in u for u in urls)


def test_datagma_on_miss_zero_only_runs_after_hunter_cap(settings, db, monkeypatch):
    _settings(settings, datagma_on_miss=False)
    dm_calls = {"n": 0}

    def fake_get(url, params=None, **kw):
        if "email-finder" in url:
            return FakeResp(200, {"data": {}})
        if "v6/findEmail" in url:
            dm_calls["n"] += 1
            return FakeResp(200, {"email": "ada@acme.ai", "status": "Verified"})
        raise AssertionError(url)

    monkeypatch.setattr(em.http, "get", fake_get)
    Enricher(settings, db).enrich(_dm_lead())
    assert dm_calls["n"] == 0  # Hunter missed but monthly cap NOT reached and flag=0

    # Now exhaust Hunter monthly cap -> Datagma must fire even when DATAGMA_FALLBACK_ON_MISS=0
    db.hunter_credit_spend("finder", settings.hunter_monthly_cap)
    lead2 = _dm_lead()
    Enricher(settings, db).enrich(lead2)
    assert dm_calls["n"] == 1
    assert lead2.email_provider == "datagma"


def test_inline_email_uses_zerobounce_first_then_searches_second_contact(settings, db, monkeypatch):
    _settings(settings)
    calls = {"zb": 0, "hunter": 0}

    def fake_post(url, *, data=None, headers=None, **kw):
        calls["zb"] += 1
        assert url.endswith("/v2/validate")
        assert "api_key" not in url
        assert data["api_key"] == settings.zerobounce_api_key
        assert headers["Content-Type"] == "application/x-www-form-urlencoded"
        return FakeResp(200, {"status": "valid", "sub_status": "clean", "mx_found": "true"})

    def fake_get(url, **kw):
        calls["hunter"] += 1
        return FakeResp(200, {"data": {"status": "valid"}})

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)

    lead = _dm_lead(contact_email="founder@acme.ai")
    Enricher(settings, db).enrich(lead)
    assert lead.verify_status == "valid"
    assert lead.email_verifier == "zerobounce"
    assert lead.email_provider == "post_inline"
    assert db.zerobounce_credits_used_this_month() == 1
    # MAX_CONTACTS_PER_COMPANY=2: inline primary is verified by ZeroBounce first (saving Hunter
    # verifier credits), then the finder waterfall looks for a 2nd person at the same company.
    assert calls["zb"] == 1 and calls["hunter"] >= 1

    # With MAX_CONTACTS_PER_COMPANY=1 one inline email is enough -> zero finder calls
    calls["hunter"] = 0
    settings.max_contacts_per_company = 1
    lead2 = _dm_lead(contact_email="founder2@acme.ai")
    Enricher(settings, db).enrich(lead2)
    assert lead2.contact_email == "founder2@acme.ai"
    assert lead2.email_verifier == "zerobounce"
    assert calls["hunter"] == 0


def test_zerobounce_transient_error_falls_back_to_hunter_verifier(settings, db, monkeypatch):
    _settings(settings)
    calls = {"zb": 0, "hv": 0}

    def fake_post(url, **kw):
        calls["zb"] += 1
        return FakeResp(520, {})

    def fake_get(url, params=None, **kw):
        if "email-verifier" in url:
            calls["hv"] += 1
            return FakeResp(200, {"data": {"status": "valid"}})
        raise AssertionError(url)

    monkeypatch.setattr(em.http, "post", fake_post)
    monkeypatch.setattr(em.http, "get", fake_get)
    monkeypatch.setattr("jobautomation.verify.has_mx", lambda email: True)

    st, detail, verifier = Enricher(settings, db)._verify_with_meta("person@acme.ai")
    assert st == "valid" and verifier == "hunter_verifier"
    assert calls == {"zb": 1, "hv": 1}
    assert db.hunter_credits_used_this_month("verify") == 0.5
    assert db.zerobounce_credits_used_this_month() == 0


# ---------------- 2. Datagma contract ----------------

@pytest.mark.parametrize("body,expected_inc", [
    ({"email": "ada@acme.ai", "status": "Verified", "smtpCheck": True, "cachAll": False}, 1),
    ({"email": "", "status": "Not Found"}, 0),
    ({}, 0),
    ({"email": "ada@acme.ai", "status": "Most Probable", "cachAll": True}, 0),
    ({"email": "ada@acme.ai", "status": "Catch All", "cachAll": True}, 0),
])
def test_datagma_credit_accounting(settings, db, monkeypatch, body, expected_inc):
    _settings(settings)
    monkeypatch.setattr(em.http, "get", lambda url, **kw: FakeResp(200, body))
    res = DatagmaClient(settings, db).find_email(full_name="Ada Lovelace", domain="acme.ai")
    assert db.datagma_credits_used_this_month() == expected_inc
    if expected_inc == 0 and body.get("status") in ("Most Probable", "Catch All"):
        assert res["email_verification_status"] == "catch_all"


def test_datagma_most_probable_held_accept_all_in_waterfall(settings, db, monkeypatch):
    _settings(settings)
    settings.datagma_api_key = "dm-key-123456"

    def fake_get(url, params=None, **kw):
        if "email-finder" in url:
            return FakeResp(200, {"data": {}})
        if "v6/findEmail" in url:
            return FakeResp(200, {"email": "ada@acme.ai", "status": "Most Probable", "cachAll": True})
        raise AssertionError(url)

    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _dm_lead()
    Enricher(settings, db).enrich(lead)
    assert lead.status == "held_accept_all"
    assert lead.email_provider == "datagma"
    assert lead.email_verification_status == "catch_all"
    assert lead.verify_status == "catch_all"
    assert db.datagma_credits_used_this_month() == 0


def test_datagma_401_403_disables_for_run_without_retry(settings, db, monkeypatch, caplog):
    _settings(settings)
    calls = {"n": 0}
    secret = settings.datagma_api_key

    def fake_get(url, params=None, **kw):
        calls["n"] += 1
        return FakeResp(403, {"error": f"bad key {secret}"})

    monkeypatch.setattr(em.http, "get", fake_get)
    dm = DatagmaClient(settings, db)
    with caplog.at_level(logging.WARNING):
        assert dm.find_email(full_name="Ada L", domain="acme.ai") is None
        assert dm.available is False
        assert dm.find_email(full_name="Ada L", domain="acme.ai") is None
    assert calls["n"] == 1
    assert dm.disabled is True
    assert secret not in caplog.text


def test_datagma_429_backoff_never_crashes_and_redacts_apiid(settings, db, monkeypatch):
    _settings(settings)
    secret = settings.datagma_api_key
    calls = {"n": 0}

    def fake_get(url, params=None, **kw):
        calls["n"] += 1
        return FakeResp(429, {}, headers={"Retry-After": "1"})

    monkeypatch.setattr(em.http, "get", fake_get)
    dm = DatagmaClient(settings, db)
    assert dm.find_email(full_name="Ada L", domain="acme.ai") is None
    assert calls["n"] == 3  # capped retries, no crash
    assert db.datagma_credits_used_this_month() == 0

    # Redaction helpers strip apiId query param and env key values
    monkeypatch.setenv("DATAGMA_API_KEY", secret)
    s = config.redact_secrets(f"https://gateway.datagma.net/api/ingress/v6/findEmail?apiId={secret}&fullName=X")
    assert secret not in s and "apiId=***" in s
    assert secret not in http_mod._clean_url(f"https://x.test/path?apiId={secret}")


def test_zerobounce_guessformat_never_called(settings, db, monkeypatch):
    _settings(settings)
    seen_urls = []
    monkeypatch.setattr(em.http, "post", lambda url, **kw: (seen_urls.append(url) or FakeResp(200, {"status": "valid", "mx_found": "true"})))
    monkeypatch.setattr(em.http, "get", lambda url, **kw: (seen_urls.append(url) or FakeResp(200, {"data": {}})))
    lead = _dm_lead(contact_email="a@acme.ai")
    Enricher(settings, db).enrich(lead)
    assert seen_urls and all("guessformat" not in u for u in seen_urls)


# ---------------- 3. ZeroBounce contract ----------------

def test_zerobounce_unknown_charges_zero_and_not_sendable(settings, db, monkeypatch):
    _settings(settings)
    monkeypatch.setattr(em.http, "post", lambda url, **kw: FakeResp(200, {"status": "unknown", "mx_found": "true"}))
    lead = _dm_lead(contact_email="maybe@acme.ai")
    Enricher(settings, db).enrich(lead)
    assert db.zerobounce_credits_used_this_month() == 0
    assert lead.verify_status != "valid"
    assert lead.status == "rejected_hard"  # not accepted as sendable


@pytest.mark.parametrize("st", ["invalid", "spamtrap", "abuse", "do_not_mail"])
def test_zerobounce_non_sendable_statuses(settings, db, monkeypatch, st):
    _settings(settings)
    monkeypatch.setattr(em.http, "post", lambda url, **kw: FakeResp(200, {"status": st, "sub_status": "mailbox_not_found"}))
    zb = ZeroBounceClient(settings, db)
    res = zb.validate("bad@acme.ai")
    assert res["email_verification_status"] == st
    assert db.zerobounce_credits_used_this_month() == 1  # non-unknown -> +1
    # And not accepted in waterfall
    lead = _dm_lead(contact_email="bad@acme.ai")
    Enricher(settings, db).enrich(lead)
    assert lead.verify_status not in settings.sendable_verify_statuses


def test_zerobounce_catch_all_held_and_credits_plus_one(settings, db, monkeypatch):
    _settings(settings)
    monkeypatch.setattr(em.http, "post", lambda url, **kw: FakeResp(200, {"status": "catch-all", "catchall_domain": True, "mx_found": "true"}))
    lead = _dm_lead(contact_email="catch@acme.ai")
    Enricher(settings, db).enrich(lead)
    assert lead.status == "held_accept_all"
    assert lead.email_verification_status == "catch_all"
    assert lead.email_verifier == "zerobounce"
    assert db.zerobounce_credits_used_this_month() == 1  # ZB bills non-unknown catch-all; only 'unknown' is free


def test_zerobounce_mx_found_string_false_parsed_false(settings, db, monkeypatch):
    _settings(settings)
    monkeypatch.setattr(em.http, "post", lambda url, **kw: FakeResp(200, {"status": "valid", "mx_found": "false"}))
    zb = ZeroBounceClient(settings, db)
    res = zb.validate("x@acme.ai")
    assert res["mx_found"] is False
    # Even though ZB said valid, verify_email_detailed refuses when mx_found is False
    st, _, _ = verify_email_detailed("x@acme.ai", settings, zerobounce_verifier=lambda e: res)
    assert st == "invalid"


def test_zerobounce_role_based_sub_status_marks_generic_role(settings, db, monkeypatch):
    _settings(settings)
    monkeypatch.setattr(em.http, "post", lambda url, **kw: FakeResp(200, {"status": "valid", "sub_status": "role_based", "mx_found": "true"}))
    lead = _dm_lead(contact_email="custom@acme.ai", contact_role="founder")
    Enricher(settings, db).enrich(lead)
    assert lead.contact_role == "generic"
    assert lead.verify_status == "valid"


def test_zerobounce_getcredits_minus_one_disables_immediately_no_retries(settings, db, monkeypatch):
    _settings(settings)
    calls = {"n": 0}

    def fake_post(url, *, data=None, **kw):
        calls["n"] += 1
        assert url == "https://api.zerobounce.net/v2/getcredits"
        assert "api_key" not in url
        return FakeResp(200, {"Credits": -1})

    monkeypatch.setattr(em.http, "post", fake_post)
    zb = ZeroBounceClient(settings, db)
    assert zb.get_credits() == -1
    assert zb.disabled is True
    assert zb.available is False
    assert zb.get_credits() is None  # never touches network again once disabled
    assert calls["n"] == 1


def test_zerobounce_monthly_cap_enforced(settings, db, monkeypatch):
    _settings(settings, zb_cap=2)
    db.zerobounce_credit_spend(2)
    monkeypatch.setattr(em.http, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not call ZB at cap")))
    zb = ZeroBounceClient(settings, db)
    assert zb.available is False
    assert zb.validate("a@acme.ai") is None


def test_doctor_reports_datagma_and_zerobounce_and_flags_invalid_key(settings, monkeypatch, capsys, tmp_path):
    settings.db_path = str(tmp_path / "doc.db")
    settings.datagma_api_key = "dm-secret-key-123456"
    settings.zerobounce_api_key = "zb-secret-key-123456"
    monkeypatch.setattr("jobautomation.cli.load_settings", lambda: settings)

    get_urls = []

    def fake_get(url, params=None, **kw):
        get_urls.append(url)
        if url.endswith("/v1/mine"):
            assert params == {"apiId": settings.datagma_api_key}
            # Live /v1/mine payload shape: currentCredit is a string and apiId is echoed in body
            return FakeResp(200, {"apiId": settings.datagma_api_key, "currentCredit": "87", "plan": "1"})
        return FakeResp(404, {"code": 5, "message": "Not Found"})

    def fake_post(url, data=None, **kw):
        if url.endswith("/v2/getcredits"):
            return FakeResp(200, {"Credits": -1})
        return FakeResp(200, {})

    monkeypatch.setattr(http_mod, "get", fake_get)
    monkeypatch.setattr(http_mod, "post", fake_post)
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Datagma" in out and "87" in out and "datagma_" in out
    assert "ZeroBounce" in out and "-1" in out and "INVALID API KEY" in out
    assert settings.datagma_api_key not in out and settings.zerobounce_api_key not in out
    assert any(u.endswith("/v1/mine") for u in get_urls)
    assert not any("getCredit" in u for u in get_urls)


def test_card_displays_provider_verifier_and_status(db, settings):
    lid = db.insert_lead(Lead(company="Acme", domain="acme.ai", email_provider="datagma",
                              email_verifier="datagma", email_verification_status="catch_all",
                              verify_status="catch_all", contact_email="ada@acme.ai",
                              subject="s", body="b", status="held_accept_all"))
    row = db.get_lead(lid)
    card = review.render_card(row)
    assert "datagma" in card and "Verifier:" in card and "catch_all" in card


def test_db_migration_adds_email_verifier_preserving_history(tmp_path):
    import sqlite3
    from jobautomation.db import Database, month_key
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY AUTOINCREMENT, company TEXT NOT NULL DEFAULT '', domain TEXT NOT NULL DEFAULT '', verify_status TEXT NOT NULL DEFAULT 'unknown', status TEXT NOT NULL DEFAULT 'new', source TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("INSERT INTO leads (company, domain, verify_status) VALUES ('OldCo', 'oldco.ai', 'accept-all')")
    conn.commit()
    conn.close()

    d = Database(str(path))
    cols = {r["name"] for r in d.conn.execute("PRAGMA table_info(leads)").fetchall()}
    assert "email_verifier" in cols and "email_verification_status" in cols and "email_provider" in cols
    row = d.conn.execute("SELECT * FROM leads").fetchone()
    assert row["company"] == "OldCo" and row["verify_status"] == "catch_all"
    # Reopen again -> idempotent
    d.close()
    d2 = Database(str(path))
    d2.datagma_credit_spend(2)
    d2.zerobounce_credit_spend(1)
    d2.hunter_credit_spend("finder", 3)
    assert d2.datagma_credits_used_this_month() == 2
    assert d2.zerobounce_credits_used_this_month() == 1
    assert d2.hunter_credits_used_this_month("finder") == 3
    assert d2.kv_get(f"datagma_{month_key()}") == "2"
    assert d2.kv_get(f"zerobounce_{month_key()}") == "1"
    assert d2.kv_get(f"hunter_{month_key()}") == "3"
    d2.close()


# ---------------- 4. Hunter 3-key fallback ----------------

def _hunter_three_keys(settings, cap=50):
    _settings(settings, hunter_cap=cap)
    settings.hunter_api_key = "hunter-key-1-aaaaaaaaaaaaaaaa"
    settings.hunter_api_key2 = "hunter-key-2-bbbbbbbbbbbbbbbb"
    settings.hunter_api_key3 = "hunter-key-3-cccccccccccccccc"
    return settings


def test_hunter_key_pool_orders_and_dedupes(settings):
    _settings(settings)
    settings.hunter_api_key = "k1"
    settings.hunter_api_key2 = ""
    settings.hunter_api_key3 = "k3"
    assert settings.hunter_key_pool() == ["k1", "k3"]
    settings.hunter_api_key2 = "k3"
    assert settings.hunter_key_pool() == ["k1", "k3"]  # no duplicates


def test_hunter_key1_cap_reached_falls_back_to_key2_then_key3(settings, db, monkeypatch):
    _hunter_three_keys(settings, cap=1)
    db.hunter_credit_spend("finder", 1, key_slot=1)  # key 1 monthly cap used up
    seen = []

    def fake_get(url, params=None, **kw):
        seen.append(params["api_key"])
        if params["api_key"] == settings.hunter_api_key2:
            return FakeResp(429, {"errors": [{"details": "rate limit"}]})
        if params["api_key"] == settings.hunter_api_key3:
            return FakeResp(200, {"data": {"email": "ada@acme.ai", "position": "CTO",
                                           "verification": {"status": "valid"}}})
        raise AssertionError("key1 must be skipped once at monthly cap")

    monkeypatch.setattr(em.http, "get", fake_get)
    hc = HunterClient(settings, db)
    res = hc.find_email("Ada", "Lovelace", "acme.ai")
    assert res and res["email"] == "ada@acme.ai"
    assert seen == [settings.hunter_api_key2, settings.hunter_api_key3]
    assert db.hunter_credits_used_this_month("finder", key_slot=1) == 1
    assert db.hunter_credits_used_this_month("finder", key_slot=2) == 0
    assert db.hunter_credits_used_this_month("finder", key_slot=3) == 1
    assert hc.key == settings.hunter_api_key3


def test_hunter_key1_credit_error_402_falls_back_to_key2(settings, db, monkeypatch):
    _hunter_three_keys(settings)
    seen = []

    def fake_get(url, params=None, **kw):
        seen.append(params["api_key"])
        if params["api_key"] == settings.hunter_api_key:
            return FakeResp(402, {"errors": [{"details": "No credits left"}]})
        return FakeResp(200, {"data": {"email": "ada@acme.ai", "verification": {"status": "valid"}}})

    monkeypatch.setattr(em.http, "get", fake_get)
    hc = HunterClient(settings, db)
    res = hc.find_email("Ada", "Lovelace", "acme.ai")
    assert res and res["email"] == "ada@acme.ai"
    assert seen == [settings.hunter_api_key, settings.hunter_api_key2]
    assert db.hunter_credits_used_this_month("finder", key_slot=1) == 0
    assert db.hunter_credits_used_this_month("finder", key_slot=2) == 1
    assert settings.hunter_api_key not in hc._disabled_keys  # credit error is not an auth failure


def test_hunter_401_disables_key_for_run_and_backup_takes_over(settings, db, monkeypatch):
    _hunter_three_keys(settings)
    seen = []

    def fake_get(url, params=None, **kw):
        seen.append(params["api_key"])
        if params["api_key"] == settings.hunter_api_key:
            return FakeResp(401, {"errors": [{"details": "bad key"}]})
        return FakeResp(200, {"data": {"email": "ada@acme.ai", "verification": {"status": "valid"}}})

    monkeypatch.setattr(em.http, "get", fake_get)
    hc = HunterClient(settings, db)
    assert hc.find_email("Ada", "Lovelace", "acme.ai")["email"] == "ada@acme.ai"
    assert hc.find_email("Ada", "Lovelace", "acme.ai")["email"] == "ada@acme.ai"
    assert seen == [settings.hunter_api_key, settings.hunter_api_key2, settings.hunter_api_key2]
    assert settings.hunter_api_key in hc._disabled_keys
    assert hc.available is True


def test_hunter_all_keys_exhausted_reports_cap_and_makes_no_call(settings, db, monkeypatch):
    _hunter_three_keys(settings, cap=1)
    for slot in (1, 2, 3):
        db.hunter_credit_spend("finder", 1, key_slot=slot)
    monkeypatch.setattr(em.http, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not call Hunter at cap")))
    hc = HunterClient(settings, db)
    assert hc.finder_cap_reached() is True
    assert hc.find_email("Ada", "Lovelace", "acme.ai") is None


def test_hunter_verify_falls_back_to_backup_key_with_own_ledger(settings, db, monkeypatch):
    _hunter_three_keys(settings)
    seen = []

    def fake_get(url, params=None, **kw):
        seen.append(params["api_key"])
        if params["api_key"] == settings.hunter_api_key:
            return FakeResp(429, {"errors": [{"details": "quota"}]})
        return FakeResp(200, {"data": {"status": "valid"}})

    monkeypatch.setattr(em.http, "get", fake_get)
    hc = HunterClient(settings, db)
    assert hc.verify("ada@acme.ai") == "valid"
    assert seen == [settings.hunter_api_key, settings.hunter_api_key2]
    assert db.hunter_credits_used_this_month("verify", key_slot=1) == 0
    assert db.hunter_credits_used_this_month("verify", key_slot=2) == 0.5


def test_hunter_ledger_slots_are_independent(settings, db):
    _hunter_three_keys(settings)
    db.hunter_credit_spend("finder", 2, key_slot=1)
    db.hunter_credit_spend("finder", 3, key_slot=2)
    db.hunter_credit_spend("finder", 1, key_slot=3)
    assert db.hunter_credits_used_this_month("finder") == 2
    assert db.hunter_credits_used_this_month("finder", key_slot=1) == 2
    assert db.hunter_credits_used_this_month("finder", key_slot=2) == 3
    assert db.hunter_credits_used_this_month("finder", key_slot=3) == 1


def test_hunter_domain_search_rejects_emails_on_other_domains(settings, db, monkeypatch):
    s = _settings(settings)
    s.hunter_domain_search = True
    monkeypatch.setattr(em.http, "get", lambda url, **kw: FakeResp(200, {"data": {"emails": [
        {"value": "johndeo@domain.com", "verification": {"status": "valid"}},
        {"value": "ada@acme.ai", "first_name": "Ada", "last_name": "Lovelace",
         "position": "CTO", "verification": {"status": "valid"}},
    ]}}))
    out = HunterClient(s, db).domain_search("acme.ai", limit=5)
    assert [e["email"] for e in out] == ["ada@acme.ai"]
    assert db.hunter_credits_used_this_month("finder") == 1
