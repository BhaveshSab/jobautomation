"""Mocked tests for SalesQL MCP (finder #5 + verifier #2), Reoon Power-Mode verifier (#3) and strict fail-through.

No live API calls: all HTTP is monkeypatched on jobautomation.enrich.http / jobautomation.http.
SalesQL is simulated by a tiny in-process Streamable-HTTP JSON-RPC server double (`FakeMCP`).
"""
import json
import json as _jsonlib
import logging
import sqlite3
from types import SimpleNamespace

import pytest

import jobautomation.enrich as em
import jobautomation.http as http_mod
from jobautomation import cli, config, db as db_mod, review
from jobautomation.config import redact_secrets
from jobautomation.db import ist_today, utcnow
from jobautomation.enrich import (
    Enricher, ReoonClient, SalesQLMCPClient, map_reoon_status,
)
from jobautomation.models import Lead
from jobautomation.verify import verify_email_detailed


class FakeResp:
    def __init__(self, status_code=200, body=None, headers=None, text=""):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.text = text or ""

    def json(self):
        return self._body


SALESQL_TOOLS = [
    {"name": "search_organizations", "inputSchema": {"type": "object", "properties": {
        "company_domain": {"type": "string"}, "company_name": {"type": "string"}}}},
    {"name": "search_people", "inputSchema": {"type": "object", "properties": {
        "company_domain": {"type": "string"}, "organization_name": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "enrich_person", "inputSchema": {"type": "object", "properties": {
        "linkedinUrl": {"type": "string"}, "fullName": {"type": "string"}, "company_domain": {"type": "string"}}}},
    {"name": "verify_email", "inputSchema": {"type": "object", "properties": {"email": {"type": "string"}}}},
    {"name": "get_account_status", "inputSchema": {"type": "object", "properties": {}}},
]


class FakeMCP:
    """In-process SalesQL MCP server double (Streamable HTTP JSON-RPC 2.0)."""

    def __init__(self, handlers=None, account=None, tools=None, init_sse=False, session_id="sess-1"):
        self.handlers = handlers or {}
        self.account = account if account is not None else {
            "plan": "Free", "enrichment_credits": 50, "verification_credits": 100}
        self.tools = tools if tools is not None else SALESQL_TOOLS
        self.init_sse = init_sse
        self.session_id = session_id
        self.messages = []
        self.http_calls = 0

    def tool_calls(self, name=None):
        return [p for m, p in self.messages if m == "tools/call" and (name is None or p.get("name") == name)]

    def post(self, url, *, json=None, headers=None, timeout=None, **kw):
        self.http_calls += 1
        assert url == "https://mcp.salesql.com/mcp"
        assert (headers or {}).get("Authorization", "").startswith("Bearer ")
        msg = json or {}
        method = msg.get("method")
        self.messages.append((method, msg.get("params")))
        if method == "initialize":
            body = {"jsonrpc": "2.0", "id": msg.get("id"), "result": {
                "protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                "serverInfo": {"name": "salesql", "version": "1"}}}
            if self.init_sse:
                text = "event: message\ndata: " + _jsonlib.dumps(body) + "\n\n"
                return FakeResp(200, {}, headers={"content-type": "text/event-stream", "mcp-session-id": self.session_id}, text=text)
            return FakeResp(200, body, headers={"mcp-session-id": self.session_id})
        if method == "notifications/initialized":
            assert "id" not in msg
            return FakeResp(202, {})
        if method == "tools/list":
            return FakeResp(200, {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"tools": self.tools}})
        if method == "tools/call":
            name = (msg.get("params") or {}).get("name")
            args = (msg.get("params") or {}).get("arguments") or {}
            if name == "get_account_status" and "get_account_status" not in self.handlers:
                payload = self.account
            else:
                h = self.handlers.get(name)
                if h is None:
                    return FakeResp(200, {"jsonrpc": "2.0", "id": msg.get("id"), "result": {
                        "isError": True, "content": [{"type": "text", "text": f"unknown tool {name}"}]}})
                payload = h(args)
            if isinstance(payload, Exception):
                raise payload
            if isinstance(payload, dict) and payload.get("__error__"):
                return FakeResp(200, {"jsonrpc": "2.0", "id": msg.get("id"), "result": {
                    "isError": True, "content": [{"type": "text", "text": str(payload["__error__"])}]}})
            if isinstance(payload, dict):
                result = {"structuredContent": payload, "content": [{"type": "text", "text": _jsonlib.dumps(payload)}]}
            else:
                result = {"content": [{"type": "text", "text": _jsonlib.dumps(payload)}]}
            return FakeResp(200, {"jsonrpc": "2.0", "id": msg.get("id"), "result": result})
        raise AssertionError(f"unexpected MCP method {method}")


def _cfg(settings, **kw):
    settings.hunter_api_key = kw.get("hunter_key", "")
    settings.hunter_api_key2 = ""
    settings.hunter_api_key3 = ""
    settings.hunter_monthly_cap = 50
    settings.hunter_verify = kw.get("hunter_verify", False)
    settings.datagma_api_key = kw.get("datagma_key", "")
    settings.datagma_monthly_cap = 90
    settings.datagma_fallback_on_miss = True
    settings.zerobounce_api_key = kw.get("zb_key", "")
    settings.zerobounce_monthly_cap = 95
    settings.snov_client_id = kw.get("snov_id", "")
    settings.snov_client_secret = kw.get("snov_secret", "")
    settings.snov_daily_cap = kw.get("snov_cap", 5)
    settings.tomba_api_key = kw.get("tomba_key", "")
    settings.tomba_secret_key = kw.get("tomba_secret", "")
    settings.tomba_daily_cap = kw.get("tomba_cap", 2)
    settings.tomba_timeout_seconds = 180
    settings.salesql_mcp_key = kw.get("salesql_key", "")
    settings.salesql_mcp_url = "https://mcp.salesql.com/mcp"
    settings.salesql_daily_cap = kw.get("salesql_cap", 5)
    settings.salesql_verify_daily_cap = kw.get("salesql_verify_cap", 10)
    settings.reoon_api_key = kw.get("reoon_key", "")
    settings.reoon_daily_cap = kw.get("reoon_cap", 20)
    settings.reoon_timeout_seconds = kw.get("reoon_timeout", 120)
    settings.finder_waterfall_order = kw.get("finder_order", "hunter,datagma,snov,tomba,salesql")
    settings.verifier_waterfall_order = kw.get("verifier_order", "zerobounce,salesql_verify,reoon")
    settings.allow_accept_all_send = False
    settings.allow_mx_only_send = False
    settings.max_contacts_per_company = kw.get("max_contacts", 2)
    settings.email_verification_cache_days = 30
    settings.gemini_api_key = ""
    settings.gemini_api_key2 = ""
    settings.gemini_api_key3 = ""
    return settings


def _lead(**kw):
    base = dict(company="Acme", domain="acme.ai", company_domain="acme.ai", site_fetched=True,
                site_text="We are building infra.", raw_text="Acme is a startup.")
    base.update(kw)
    return Lead(**base)


def _no_get(url, **kw):
    raise AssertionError(f"unexpected GET {url}")


def _no_post(url, **kw):
    raise AssertionError(f"unexpected POST {url}")


# =====================================================================================
# 1. FULL FINDER FAIL-THROUGH: Hunter 500 -> Datagma timeout -> Snov 429 -> Tomba expired -> SalesQL fills
# =====================================================================================

def test_full_finder_failthrough_then_salesql_fills_and_verifier_chain(settings, db, monkeypatch, caplog):
    sq_key = "salesql-secret-key-abcdef123456"
    _cfg(settings, hunter_key="hunter-key-123456", datagma_key="datagma-key-123456",
         snov_id="snov-id-123456", snov_secret="snov-secret-123456",
         tomba_key="tomba-key-123456", tomba_secret="tomba-secret-123456",
         salesql_key=sq_key, zb_key="zb-key-123456", reoon_key="reoon-key-123456")
    mcp = FakeMCP(handlers={
        "search_organizations": lambda a: {"organizations": [{"name": "Acme", "domain": "acme.ai"}]},
        "search_people": lambda a: {"people": [
            {"full_name": "Ada Lovelace", "title": "CTO", "linkedin_url": "https://linkedin.com/in/ada"},
            {"full_name": "Grace Hopper", "title": "CEO", "linkedin_url": "https://linkedin.com/in/grace"},
        ]},
        "enrich_person": lambda a: ({"person": {"email": "ada@acme.ai"}}
                                    if "ada" in (a.get("linkedinUrl") or "") else {"person": {}}),
        "verify_email": lambda a: TimeoutError("read timed out"),
    })
    seen = {"hunter": 0, "datagma": 0, "snov_start": 0, "tomba": 0, "zb": 0, "reoon": 0}
    sleeps = []
    monkeypatch.setattr(em.time, "sleep", lambda s: sleeps.append(s))

    def fake_get(url, *, params=None, headers=None, timeout=None, **kw):
        if "api.hunter.io" in url:
            seen["hunter"] += 1
            return FakeResp(500, {"errors": [{"id": "internal"}]})
        if "gateway.datagma.net" in url:
            seen["datagma"] += 1
            raise TimeoutError("datagma timeout")
        if "api.tomba.io" in url:
            seen["tomba"] += 1
            return FakeResp(400, {"errors": [{"type": "api_key_expired", "message": "API key expired"}]})
        if "emailverifier.reoon.com" in url and url.endswith("/check-account-balance/"):
            return FakeResp(200, {"api_status": "success", "remaining_daily_credits": 19, "remaining_instant_credits": 0})
        if "emailverifier.reoon.com" in url and url.endswith("/verify"):
            seen["reoon"] += 1
            assert params["mode"] == "power" and params["email"] == "ada@acme.ai"
            return FakeResp(200, {"status": "safe", "overall_score": 99, "mx_accepts_mail": True,
                                  "verification_mode": "power"})
        if "email-verifier" in url:
            raise AssertionError("Hunter Verifier must not be called")
        raise AssertionError(f"unexpected GET {url}")

    def fake_post(url, *, json=None, data=None, headers=None, timeout=None, **kw):
        if "mcp.salesql.com" in url:
            return mcp.post(url, json=json, headers=headers, timeout=timeout)
        if url.endswith("/v1/oauth/access_token"):
            return FakeResp(200, {"access_token": "snov-token", "expires_in": 3600})
        if url.endswith("/v2/emails-by-domain-by-name/start"):
            seen["snov_start"] += 1
            return FakeResp(429, {"error": "rate limited"}, headers={"Retry-After": "1"})
        if url.endswith("/v2/validate"):
            seen["zb"] += 1
            return FakeResp(200, {"status": "unknown", "mx_found": "true"})
        raise AssertionError(f"unexpected POST {url}")

    monkeypatch.setattr(em.http, "get", fake_get)
    monkeypatch.setattr(em.http, "post", fake_post)

    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    with caplog.at_level(logging.DEBUG):
        Enricher(settings, db).enrich(lead)

    assert lead.contact_email == "ada@acme.ai"
    assert lead.email_provider == "salesql"
    assert lead.email_verifier == "reoon"
    assert lead.verify_status == "valid" and lead.status == "enriched"
    assert seen["hunter"] == 1 and seen["datagma"] == 3 and seen["snov_start"] == 2
    assert seen["tomba"] == 1 and seen["zb"] == 1 and seen["reoon"] == 1
    assert [(a["provider"], a["outcome"]) for a in lead.finder_attempts] == [
        ("hunter", "error"), ("datagma", "error"), ("snov", "error"), ("tomba", "error"), ("salesql", "accepted")]
    assert lead.finder_attempts[0]["error_code_or_reason"] == "http_500"
    assert lead.finder_attempts[1]["error_code_or_reason"] == "timeout"
    assert lead.finder_attempts[2]["error_code_or_reason"] == "http_429"
    assert lead.finder_attempts[3]["error_code_or_reason"] == "api_key_expired"
    assert [(a["provider"], a["outcome"]) for a in lead.verifier_attempts] == [
        ("zerobounce", "unknown"), ("salesql_verify", "error"), ("reoon", "accepted")]
    assert db.salesql_daily_used() == 1        # Ada returned an email; Grace no-match = 0 credits
    assert db.salesql_verify_daily_used() == 0  # verify_email timed out -> no credit
    assert db.reoon_daily_used() == 1
    assert db.zerobounce_credits_used_this_month() == 0
    assert db.tomba_daily_used() == 0
    assert sq_key not in caplog.text
    assert sq_key not in json.dumps(lead.finder_attempts)
    assert "***" not in json.dumps(lead.finder_attempts)  # no bearer/key fragments stored


def test_custom_finder_order_is_respected(settings, db, monkeypatch):
    _cfg(settings, hunter_key="hunter-key-123456", datagma_key="datagma-key-123456",
         finder_order="datagma,hunter")
    order = []

    def fake_get(url, *, params=None, **kw):
        if "gateway.datagma.net" in url:
            order.append("datagma")
            return FakeResp(200, {"email": "ada@acme.ai", "status": "Verified", "mxfound": True})
        if "api.hunter.io" in url:
            order.append("hunter")
            return FakeResp(200, {"data": {}})
        raise AssertionError(url)

    monkeypatch.setattr(em.http, "get", fake_get)
    monkeypatch.setattr(em.http, "post", _no_post)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert order == ["datagma", "hunter"]  # Datagma fills contact #1; Hunter is still attempted for contact #2
    assert lead.contact_email == "ada@acme.ai" and lead.email_provider == "datagma"


# =====================================================================================
# 2. EARLY STOP AT MAX_CONTACTS_PER_COMPANY (2; 1 on linkedin_post)
# =====================================================================================

def test_waterfall_stops_when_max_contacts_filled_across_providers(settings, db, monkeypatch):
    _cfg(settings, hunter_key="hunter-key-123456", datagma_key="datagma-key-123456",
         snov_id="snov-id-123456", snov_secret="snov-secret-123456",
         tomba_key="tomba-key-123456", tomba_secret="tomba-secret-123456",
         salesql_key="salesql-secret-key-abcdef123456")
    calls = []

    def fake_get(url, *, params=None, **kw):
        calls.append(url)
        if "api.hunter.io" in url:
            if params.get("first_name") == "Ada":
                return FakeResp(200, {"data": {"email": "ada@acme.ai", "position": "CTO",
                                               "verification": {"status": "valid"}}})
            return FakeResp(200, {"data": {}})
        if "gateway.datagma.net" in url:
            if params.get("fullName") == "Grace Hopper":
                return FakeResp(200, {"email": "grace@acme.ai", "status": "Verified", "mxfound": True})
            return FakeResp(200, {"email": "", "status": "Not Found"})
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(em.http, "get", fake_get)
    monkeypatch.setattr(em.http, "post", _no_post)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"},
                                  {"name": "Grace Hopper", "role": "ceo"}])
    Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "ada@acme.ai" and lead.email_provider == "hunter"
    extra = [d for d in lead.decision_makers if d.get("email") == "grace@acme.ai"]
    assert extra and extra[0]["email_provider"] == "datagma" and extra[0]["verified"] is True
    assert [(a["provider"], a["outcome"]) for a in lead.finder_attempts] == [
        ("hunter", "accepted"), ("datagma", "accepted")]
    assert not any("snov" in u or "tomba" in u or "salesql" in u for u in calls)
    assert db.hunter_credits_used_this_month("finder") == 1
    assert db.datagma_credits_used_this_month() == 1
    assert db.snov_daily_used() == 0 and db.tomba_daily_used() == 0 and db.salesql_daily_used() == 0


def test_linkedin_post_lane_collects_only_one_contact(settings, db, monkeypatch):
    _cfg(settings, hunter_key="hunter-key-123456", datagma_key="datagma-key-123456")
    calls = []

    def fake_get(url, *, params=None, **kw):
        calls.append(url)
        if "api.hunter.io" in url:
            return FakeResp(200, {"data": {"email": "ada@acme.ai", "position": "CTO",
                                           "verification": {"status": "valid"}}})
        raise AssertionError(f"Datagma must not be called on linkedin_post lane: {url}")

    monkeypatch.setattr(em.http, "get", fake_get)
    monkeypatch.setattr(em.http, "post", _no_post)
    lead = _lead(source="linkedin", lane="paste", decision_makers=[
        {"name": "Ada Lovelace", "role": "cto"}, {"name": "Grace Hopper", "role": "operations"}])
    Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "ada@acme.ai"
    assert [a["provider"] for a in lead.finder_attempts] == ["hunter"]
    assert not any("datagma" in u for u in calls)


# =====================================================================================
# 3. SALESQL MCP SPECIFICS
# =====================================================================================

def test_salesql_handshake_schema_args_ranking_and_once_per_run(settings, db, monkeypatch, caplog):
    sq_key = "salesql-secret-key-abcdef123456"
    _cfg(settings, salesql_key=sq_key)
    mcp = FakeMCP(init_sse=True, handlers={
        "search_organizations": lambda a: {"organizations": [
            {"name": "Acme" if "acme" in (a.get("company_domain") or "") else "Beta"}]},
        "search_people": lambda a: ({"people": [
            {"full_name": "Ada Lovelace", "title": "CTO", "linkedin_url": "https://linkedin.com/in/ada"},
            {"full_name": "Grace Hopper", "title": "CEO", "linkedin_url": "https://linkedin.com/in/grace"},
        ]} if "acme" in (a.get("company_domain") or "") else {"people": [
            {"full_name": "Alan Turing", "title": "CTO", "linkedin_url": "https://linkedin.com/in/alan"}]}),
        "enrich_person": lambda a: (
            {"person": {"email": "ada@acme.ai", "email_status": "valid"}} if "ada" in (a.get("linkedinUrl") or "") else
            {"person": {"email": "alan@beta.ai", "email_status": "valid"}} if "alan" in (a.get("linkedinUrl") or "") else
            {"person": {}}),
    })
    monkeypatch.setattr(em.http, "post", lambda url, **kw: mcp.post(url, **kw))
    monkeypatch.setattr(em.http, "get", _no_get)

    enricher = Enricher(settings, db)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto",
                                   "linkedin_url": "https://linkedin.com/in/ada"}])
    with caplog.at_level(logging.DEBUG):
        enricher.enrich(lead)

    assert lead.contact_email == "ada@acme.ai"
    assert lead.email_provider == "salesql" and lead.email_verifier == "salesql"
    assert lead.verify_status == "valid" and lead.status == "enriched"
    assert lead.finder_attempts == [{"provider": "salesql", "outcome": "accepted",
                                     "error_code_or_reason": "1_contact(s)"}]
    methods = [m for m, _ in mcp.messages]
    assert methods.count("initialize") == 1 and methods.count("notifications/initialized") == 1
    assert methods.count("tools/list") == 1
    assert len(mcp.tool_calls("get_account_status")) == 1
    assert len(mcp.tool_calls("search_organizations")) == 1
    assert len(mcp.tool_calls("search_people")) == 1
    assert mcp.tool_calls()[0]["name"] == "get_account_status"  # free status check before any spend
    # tool args follow inputSchema names (camelCase linkedinUrl / fullName), CTO ranked ahead of CEO
    enrich_calls = mcp.tool_calls("enrich_person")
    assert len(enrich_calls) == 2
    assert enrich_calls[0]["arguments"]["linkedinUrl"] == "https://linkedin.com/in/ada"
    assert "linkedin_url" not in enrich_calls[0]["arguments"]
    assert enrich_calls[1]["arguments"]["linkedinUrl"] == "https://linkedin.com/in/grace"
    sp_args = mcp.tool_calls("search_people")[0]["arguments"]
    assert sp_args["company_domain"] == "acme.ai" and sp_args["organization_name"] == "Acme"
    assert db.salesql_daily_used() == 1  # Grace returned no email -> 0 credits
    assert db.salesql_verify_daily_used() == 0
    assert sq_key not in caplog.text and sq_key not in json.dumps(lead.finder_attempts)

    # Second lead on the SAME Enricher: initialize/tools/list/get_account_status are once-per-run
    lead2 = _lead(company="Beta", domain="beta.ai", company_domain="beta.ai",
                  decision_makers=[{"name": "Alan Turing", "role": "cto"}])
    enricher.enrich(lead2)
    assert lead2.contact_email == "alan@beta.ai" and lead2.email_provider == "salesql"
    methods2 = [m for m, _ in mcp.messages]
    assert methods2.count("initialize") == 1 and methods2.count("tools/list") == 1
    assert len(mcp.tool_calls("get_account_status")) == 1
    assert db.salesql_daily_used() == 2


def test_salesql_balance_zero_disables_enrichment_but_not_verification(settings, db, monkeypatch):
    _cfg(settings, salesql_key="salesql-secret-key-abcdef123456")
    mcp = FakeMCP(account={"plan": "Free", "enrichment_credits": 0, "verification_credits": 100}, handlers={
        "search_organizations": lambda a: {"organizations": [{"name": "Acme"}]},
        "search_people": lambda a: {"people": [{"full_name": "Ada Lovelace", "title": "CTO"}]},
        "verify_email": lambda a: {"email": a["email"], "status": "valid"},
    })
    monkeypatch.setattr(em.http, "post", lambda url, **kw: mcp.post(url, **kw))
    monkeypatch.setattr(em.http, "get", _no_get)

    # Finder: enrichment balance is 0 -> SalesQL skipped without any search/enrich call
    enricher = Enricher(settings, db)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    enricher.enrich(lead)
    assert lead.status == "rejected_hard"
    assert lead.finder_attempts == [{"provider": "salesql", "outcome": "skipped",
                                     "error_code_or_reason": "balance_zero"}]
    assert len(mcp.tool_calls("search_organizations")) == 0
    assert len(mcp.tool_calls("enrich_person")) == 0
    assert db.salesql_daily_used() == 0

    # Verifier: verification pool still works on the same run
    lead2 = _lead(contact_email="ada@acme.ai")
    enricher.enrich(lead2)
    assert lead2.verify_status == "valid" and lead2.email_verifier == "salesql"
    assert len(mcp.tool_calls("verify_email")) == 1
    assert db.salesql_verify_daily_used() == 1 and db.salesql_daily_used() == 0


def test_salesql_balance_zero_disables_verification_but_not_enrichment(settings, db, monkeypatch):
    _cfg(settings, salesql_key="salesql-secret-key-abcdef123456")
    mcp = FakeMCP(account={"plan": "Free", "enrichment_credits": 50, "verification_credits": 0}, handlers={
        "search_organizations": lambda a: {"organizations": [{"name": "Acme"}]},
        "search_people": lambda a: ({"people": [{"name": "Ada Lovelace", "title": "CTO",
                                                "linkedin_url": "https://linkedin.com/in/ada"}]}
                                    if "acme" in (a.get("company_domain") or "") else {"people": []}),
        "enrich_person": lambda a: {"person": {"email": "ada@acme.ai", "email_status": "valid"}},
    })
    monkeypatch.setattr(em.http, "post", lambda url, **kw: mcp.post(url, **kw))
    monkeypatch.setattr(em.http, "get", _no_get)
    monkeypatch.setattr("jobautomation.verify.has_mx", lambda email: True)

    # Finder still works (enrichment pool has credits)
    enricher = Enricher(settings, db)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    enricher.enrich(lead)
    assert lead.contact_email == "ada@acme.ai" and lead.email_provider == "salesql"
    assert db.salesql_daily_used() == 1

    # Verifier: SalesQL verify skipped (balance_zero), falls through to legacy mx_only tail (not sendable)
    lead2 = _lead(company="Nomatch", domain="nomatch.ai", company_domain="nomatch.ai",
                  contact_email="other@nomatch.ai")
    enricher.enrich(lead2)
    assert lead2.verify_status != "valid" and lead2.status == "rejected_hard"
    assert any(a == {"provider": "salesql_verify", "outcome": "skipped",
                     "error_code_or_reason": "balance_zero"} for a in lead2.verifier_attempts)
    assert any(a["provider"] == "mx_only" and a["error_code_or_reason"] == "mx_only" for a in lead2.verifier_attempts)
    assert len(mcp.tool_calls("verify_email")) == 0
    assert db.salesql_verify_daily_used() == 0


def test_salesql_missing_scope_trips_run_level_breaker(settings, db, monkeypatch, caplog):
    sq_key = "salesql-secret-key-abcdef123456"
    _cfg(settings, salesql_key=sq_key)
    mcp = FakeMCP(handlers={
        "search_organizations": lambda a: {"organizations": [{"name": "Acme"}]},
        "search_people": lambda a: {"__error__": "This MCP key lacks a required scope: enrich:emails"},
    })
    monkeypatch.setattr(em.http, "post", lambda url, **kw: mcp.post(url, **kw))
    monkeypatch.setattr(em.http, "get", _no_get)

    with caplog.at_level(logging.WARNING):
        sq = SalesQLMCPClient(settings, db)
        assert sq.ensure_ready() is True
        assert sq.disabled is False
        _, err0 = sq.search_organizations("acme.ai", "Acme")
        assert err0 == ""
        _, err = sq.search_people("acme.ai", "Acme", "Acme")
        assert err == "missing_scope:enrich:emails"
        assert sq.disabled is True and sq.breaker_reason == "missing_scope:enrich:emails"
        n = mcp.http_calls
        _, err2 = sq.enrich_person(linkedin_url="https://linkedin.com/in/ada", name="Ada Lovelace", domain="acme.ai")
        assert err2.startswith("circuit_open") and mcp.http_calls == n  # no further HTTP
        assert "missing_scope:enrich:emails" in caplog.text
        assert sq_key not in caplog.text

    # Same failure surfaced in the lead audit trail by the Enricher waterfall
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert lead.finder_attempts == [{"provider": "salesql", "outcome": "error",
                                     "error_code_or_reason": "missing_scope:enrich:emails"}]
    assert lead.status == "rejected_hard"


def test_salesql_skips_role_mailbox_and_credits_only_when_email_returned(settings, db, monkeypatch):
    _cfg(settings, salesql_key="salesql-secret-key-abcdef123456")
    mcp = FakeMCP(handlers={
        "search_organizations": lambda a: {"organizations": [{"name": "Acme"}]},
        "search_people": lambda a: {"people": [
            {"full_name": "Ada Lovelace", "title": "CTO", "linkedin_url": "https://linkedin.com/in/ada"}]},
        "enrich_person": lambda a: {"person": {"email": "info@acme.ai", "email_status": "valid"}},
    })
    monkeypatch.setattr(em.http, "post", lambda url, **kw: mcp.post(url, **kw))
    monkeypatch.setattr(em.http, "get", _no_get)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "" and lead.status != "enriched"
    assert lead.finder_attempts == [{"provider": "salesql", "outcome": "rejected",
                                     "error_code_or_reason": "role_or_unverified_or_invalid"}]
    assert db.salesql_daily_used() == 1  # email returned -> 1 credit even though role mailbox skipped


def test_salesql_cache_by_linkedin_url_prevents_double_spend(settings, db, monkeypatch):
    _cfg(settings, salesql_key="salesql-secret-key-abcdef123456")
    db.insert_lead(Lead(
        company="Acme", domain="acme.ai", company_domain="acme.ai",
        contact_email="ada@acme.ai", contact_name="Ada Lovelace", contact_role="cto",
        verify_status="valid", status="enriched", verified_at=utcnow(),
        email_provider="salesql", email_verifier="reoon",
        decision_makers=[{"name": "Grace Hopper", "role": "ceo", "first": "Grace", "last": "Hopper",
                          "email": "grace@acme.ai", "email_provider": "salesql", "email_verifier": "reoon",
                          "verify_status": "valid", "verified": True,
                          "linkedin_url": "https://linkedin.com/in/grace"}]))
    mcp = FakeMCP(handlers={
        "search_organizations": lambda a: {"organizations": [{"name": "Acme"}]},
        "search_people": lambda a: {"people": [
            {"full_name": "Grace Hopper", "title": "CEO", "linkedin_url": "https://linkedin.com/in/grace"}]},
        "enrich_person": lambda a: (_ for _ in ()).throw(AssertionError("enrich_person must not be called on cache hit")),
    })
    monkeypatch.setattr(em.http, "post", lambda url, **kw: mcp.post(url, **kw))
    monkeypatch.setattr(em.http, "get", _no_get)
    lead = _lead(decision_makers=[{"name": "Grace Hopper", "role": "ceo",
                                   "linkedin_url": "https://linkedin.com/in/grace"}])
    Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "grace@acme.ai"
    assert lead.email_provider == "salesql" and lead.email_verifier == "reoon"
    assert lead.verify_detail.startswith("salesql cache hit")
    assert db.salesql_daily_used() == 0
    assert lead.finder_attempts == [{"provider": "salesql", "outcome": "cache_hit",
                                     "error_code_or_reason": "cached_verified"}]
    assert len(mcp.tool_calls("enrich_person")) == 0


def test_salesql_cache_by_name_and_domain_prevents_double_spend(settings, db, monkeypatch):
    _cfg(settings, salesql_key="salesql-secret-key-abcdef123456")
    db.insert_lead(Lead(company="Acme", domain="acme.ai", company_domain="acme.ai",
                        contact_email="ada@acme.ai", contact_name="Ada Lovelace", contact_role="cto",
                        verify_status="valid", status="enriched", verified_at=utcnow(),
                        email_provider="salesql", email_verifier="reoon"))
    mcp = FakeMCP(handlers={
        "search_organizations": lambda a: {"organizations": [{"name": "Acme"}]},
        "search_people": lambda a: {"people": [{"name": "Ada Lovelace", "title": "CTO"}]},
        "enrich_person": lambda a: (_ for _ in ()).throw(AssertionError("enrich_person must not be called on cache hit")),
    })
    monkeypatch.setattr(em.http, "post", lambda url, **kw: mcp.post(url, **kw))
    monkeypatch.setattr(em.http, "get", _no_get)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "ada@acme.ai"
    assert db.salesql_daily_used() == 0
    assert lead.finder_attempts[-1]["outcome"] == "cache_hit"
    assert len(mcp.tool_calls("enrich_person")) == 0


# =====================================================================================
# 4. VERIFIER FAIL-THROUGH: ZeroBounce unknown/429 -> SalesQL timeout -> Reoon safe/invalid/catch_all
# =====================================================================================

def test_verifier_failthrough_zerobounce_unknown_salesql_timeout_reoon_safe(settings):
    _cfg(settings)
    calls = {"reoon": 0, "salesql": 0}
    sink = []
    st, det, lab = verify_email_detailed(
        "ada@acme.ai", settings,
        zerobounce_verifier=lambda e: {"status": "unknown", "mx_found": "true"},
        salesql_verifier=lambda e: (calls.__setitem__("salesql", calls["salesql"] + 1) or
                                    {"status": "unknown", "error": "TimeoutError"}),
        reoon_verifier=lambda e: (calls.__setitem__("reoon", calls["reoon"] + 1) or
                                  {"status": "valid", "raw_status": "safe", "detail": "reoon:safe (power, score=99)"}),
        attempt_sink=sink)
    assert st == "valid" and lab == "reoon" and "reoon:safe" in det
    assert calls == {"salesql": 1, "reoon": 1}
    assert [(a["provider"], a["outcome"]) for a in sink] == [
        ("zerobounce", "unknown"), ("salesql_verify", "error"), ("reoon", "accepted")]
    assert sink[1]["error_code_or_reason"] == "TimeoutError"
    assert sink[2]["error_code_or_reason"] == "safe"


def test_verifier_failthrough_zerobounce_429_salesql_invalid_stops_before_reoon(settings):
    _cfg(settings)
    calls = {"reoon": 0}
    sink = []
    st, det, lab = verify_email_detailed(
        "bad@acme.ai", settings,
        zerobounce_verifier=lambda e: None,  # e.g. HTTP 429 -> client returns None
        salesql_verifier=lambda e: {"status": "invalid", "raw_status": "undeliverable", "detail": "salesql:undeliverable"},
        reoon_verifier=lambda e: (calls.__setitem__("reoon", calls["reoon"] + 1) or {"status": "valid"}),
        attempt_sink=sink)
    assert st == "invalid" and lab == "salesql"
    assert calls["reoon"] == 0  # definitive bad stops immediately
    assert [(a["provider"], a["outcome"]) for a in sink] == [("zerobounce", "error"), ("salesql_verify", "rejected")]


def test_reoon_catch_all_marks_and_stops(settings):
    _cfg(settings)
    calls = {"after": 0}
    sink = []
    st, det, lab = verify_email_detailed(
        "catch@acme.ai", settings,
        zerobounce_verifier=lambda e: {"status": "unknown"},
        salesql_verifier=lambda e: {"status": "unknown"},
        reoon_verifier=lambda e: {"status": "catch_all", "raw_status": "catch_all",
                                  "detail": "reoon:catch_all (power, score=70)"},
        attempt_sink=sink)
    assert st == "catch_all" and lab == "reoon"
    assert calls["after"] == 0
    assert sink[-1] == {"provider": "reoon", "outcome": "catch_all", "error_code_or_reason": "catch_all"}


def test_short_circuit_on_definitive_zerobounce_verdicts(settings):
    _cfg(settings)
    calls = {"salesql": 0, "reoon": 0}

    def sq(e):
        calls["salesql"] += 1
        return {"status": "valid"}

    def rn(e):
        calls["reoon"] += 1
        return {"status": "valid"}

    for body, expected in (
        ({"status": "valid", "mx_found": "true"}, "valid"),
        ({"status": "invalid", "sub_status": "mailbox_not_found"}, "invalid"),
        ({"status": "spamtrap"}, "spamtrap"),
        ({"status": "catch-all", "catchall_domain": True}, "catch_all"),
    ):
        sink = []
        st, _, lab = verify_email_detailed("x@acme.ai", settings, zerobounce_verifier=lambda e, b=body: b,
                                           salesql_verifier=sq, reoon_verifier=rn, attempt_sink=sink)
        assert st == expected and lab == "zerobounce"
        assert len(sink) == 1  # later verifiers never recorded/attempted
    assert calls == {"salesql": 0, "reoon": 0}


def test_salesql_valid_stops_before_reoon(settings):
    _cfg(settings)
    calls = {"reoon": 0}
    st, det, lab = verify_email_detailed(
        "ok@acme.ai", settings,
        zerobounce_verifier=lambda e: {"status": "unknown"},
        salesql_verifier=lambda e: {"status": "valid", "raw_status": "valid", "detail": "salesql:valid (valid)"},
        reoon_verifier=lambda e: (calls.__setitem__("reoon", calls["reoon"] + 1) or {"status": "valid"}))
    assert st == "valid" and lab == "salesql" and calls["reoon"] == 0


# =====================================================================================
# 5. REOON CLIENT: Power Mode only, mapping, credits, balance, cap, redaction, timeout/concurrency
# =====================================================================================

@pytest.mark.parametrize("raw,kwargs,expected", [
    ("safe", {}, "valid"),
    ("invalid", {}, "invalid"),
    ("disabled", {}, "invalid"),
    ("disposable", {}, "invalid"),
    ("inbox_full", {}, "invalid"),
    ("spamtrap", {}, "invalid"),
    ("catch_all", {}, "catch_all"),
    ("role_account", {}, "invalid"),
    ("safe", {"mx_accepts_mail": False}, "invalid"),
    ("catch_all", {"mx_accepts_mail": False}, "invalid"),
    ("unknown", {}, "unknown"),
])
def test_map_reoon_status(raw, kwargs, expected):
    st, detail = map_reoon_status(raw, **kwargs)
    assert st == expected
    assert "reoon:" in detail and "(power" in detail


def test_reoon_power_mode_only_credit_rules_and_balance_check(settings, db, monkeypatch):
    _cfg(settings, reoon_key="reoon-secret-key-123456")
    seen_params = []
    state = {"status": "safe"}

    def fake_get(url, *, params=None, **kw):
        if url.endswith("/check-account-balance/"):
            assert params == {"key": settings.reoon_api_key}
            return FakeResp(200, {"api_status": "success", "remaining_daily_credits": 20, "remaining_instant_credits": 5})
        assert url.endswith("/api/v1/verify")
        seen_params.append(dict(params))
        assert "quick" not in json.dumps(params).lower()
        return FakeResp(200, {"status": state["status"], "overall_score": 98, "mx_accepts_mail": True,
                              "is_role_account": False, "is_catch_all": False, "verification_mode": "power"})

    monkeypatch.setattr(em.http, "get", fake_get)
    rc = ReoonClient(settings, db)
    res = rc.verify("ada@acme.ai")
    assert res["status"] == "valid" and res["credit_charged"] == 1
    assert res["detail"] == "reoon:safe (power, score=98)"
    assert seen_params[0]["mode"] == "power" and seen_params[0]["email"] == "ada@acme.ai"
    assert db.reoon_daily_used() == 1

    # unknown costs 0 credits
    state["status"] = "unknown"
    res = rc.verify("maybe@acme.ai")
    assert res["status"] == "unknown" and res["credit_charged"] == 0
    assert db.reoon_daily_used() == 1

    # invalid costs 1 credit (non-unknown)
    state["status"] = "invalid"
    res = rc.verify("bad@acme.ai")
    assert res["status"] == "invalid" and res["credit_charged"] == 1
    assert db.reoon_daily_used() == 2
    assert all(p["mode"] == "power" for p in seen_params)


def test_reoon_balance_zero_skips_without_verify_call(settings, db, monkeypatch):
    _cfg(settings, reoon_key="reoon-secret-key-123456")
    calls = {"verify": 0}

    def fake_get(url, *, params=None, **kw):
        if url.endswith("/check-account-balance/"):
            return FakeResp(200, {"api_status": "success", "remaining_daily_credits": 0, "remaining_instant_credits": 0})
        calls["verify"] += 1
        return FakeResp(200, {"status": "safe"})

    monkeypatch.setattr(em.http, "get", fake_get)
    rc = ReoonClient(settings, db)
    res = rc.verify("ada@acme.ai")
    assert res["status"] == "unknown" and res["error"] == "balance_zero"
    assert rc.disabled is True and rc.available is False
    assert calls["verify"] == 0 and db.reoon_daily_used() == 0


def test_reoon_daily_cap_and_timeout_concurrency(settings, db, monkeypatch):
    _cfg(settings, reoon_key="reoon-secret-key-123456", reoon_cap=1, reoon_timeout=30)
    timeouts = []

    def fake_get(url, *, params=None, timeout=None, **kw):
        if url.endswith("/check-account-balance/"):
            return FakeResp(200, {"api_status": "success", "remaining_daily_credits": 10, "remaining_instant_credits": 10})
        timeouts.append(timeout)
        return FakeResp(200, {"status": "safe", "overall_score": 99, "mx_accepts_mail": True})

    monkeypatch.setattr(em.http, "get", fake_get)
    rc = ReoonClient(settings, db)
    assert rc.timeout >= 90  # clamped to >= 90s even when configured lower
    assert timeouts == [] and rc.verify("a@acme.ai")["status"] == "valid"
    assert all(t is not None and t >= 90 for t in timeouts)
    assert 1 <= getattr(rc._sem, "_value", 5) <= 5
    res2 = rc.verify("b@acme.ai")
    assert res2["error"] == "daily_cap" and res2["status"] == "unknown"
    assert db.reoon_daily_used() == 1 and len(timeouts) == 1


def test_reoon_redacts_key_in_logs_errors_and_details(settings, db, monkeypatch, caplog):
    key = "reoon-super-secret-key-987654321"
    _cfg(settings, reoon_key=key)

    def fake_get(url, *, params=None, **kw):
        if url.endswith("/check-account-balance/"):
            return FakeResp(200, {"api_status": "success", "remaining_daily_credits": 10, "remaining_instant_credits": 10})
        raise RuntimeError(f"boom GET {url}?email=a@acme.ai&key={key}&mode=power")

    monkeypatch.setattr(em.http, "get", fake_get)
    with caplog.at_level(logging.DEBUG):
        res = ReoonClient(settings, db).verify("a@acme.ai")
    assert res["status"] == "unknown" and res["error"]
    assert key not in caplog.text and key not in json.dumps(res)
    red = redact_secrets(f"https://emailverifier.reoon.com/api/v1/verify?email=a@acme.ai&key={key}&mode=power")
    assert key not in red and "key=***" in red and "mode=power" in red
    assert redact_secrets("Authorization: Bearer abcdef1234567890") == "Authorization: Bearer ***"
    assert "SALESQL_MCP_KEY" in config._SECRET_ENV_KEYS and "REOON_API_KEY" in config._SECRET_ENV_KEYS


def test_enricher_reoon_fallback_after_zerobounce_429_and_salesql_timeout(settings, db, monkeypatch):
    _cfg(settings, zb_key="zb-key-123456", reoon_key="reoon-secret-key-123456",
         salesql_key="salesql-secret-key-abcdef123456")
    mcp = FakeMCP(handlers={"verify_email": lambda a: TimeoutError("read timed out")})
    monkeypatch.setattr(em.http, "post", lambda url, **kw: (
        mcp.post(url, **kw) if "mcp.salesql.com" in url else FakeResp(429, {"error": "rate limit"})))

    def fake_get(url, *, params=None, **kw):
        if url.endswith("/check-account-balance/"):
            return FakeResp(200, {"api_status": "success", "remaining_daily_credits": 15, "remaining_instant_credits": 0})
        assert url.endswith("/verify") and params["mode"] == "power"
        return FakeResp(200, {"status": "safe", "overall_score": 97, "mx_accepts_mail": True})

    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _lead(contact_email="ada@acme.ai")
    Enricher(settings, db).enrich(lead)
    assert lead.verify_status == "valid" and lead.email_verifier == "reoon"
    assert [(a["provider"], a["outcome"]) for a in lead.verifier_attempts] == [
        ("zerobounce", "error"), ("salesql_verify", "error"), ("reoon", "accepted")]
    assert db.zerobounce_credits_used_this_month() == 0
    assert db.salesql_verify_daily_used() == 0
    assert db.reoon_daily_used() == 1


# =====================================================================================
# 6. CACHE & ATTEMPTS PERSISTENCE, MIGRATIONS, CARD DISPLAY
# =====================================================================================

def test_attempts_and_verifier_cache_persist_and_render_on_card(settings, db, monkeypatch):
    sq_key = "salesql-secret-key-abcdef123456"
    _cfg(settings, salesql_key=sq_key, reoon_key="reoon-secret-key-123456")
    mcp = FakeMCP(handlers={
        "search_organizations": lambda a: {"organizations": [{"name": "Acme"}]},
        "search_people": lambda a: {"people": [{"name": "Ada Lovelace", "title": "CTO",
                                                "linkedin_url": "https://linkedin.com/in/ada"}]},
        "enrich_person": lambda a: {"person": {"email": "ada@acme.ai"}},
        "verify_email": lambda a: {"status": "unknown"},  # SalesQL unknown -> falls through to Reoon
    })
    monkeypatch.setattr(em.http, "post", lambda url, **kw: mcp.post(url, **kw))

    def fake_get(url, *, params=None, **kw):
        if url.endswith("/check-account-balance/"):
            return FakeResp(200, {"api_status": "success", "remaining_daily_credits": 18, "remaining_instant_credits": 0})
        return FakeResp(200, {"status": "safe", "overall_score": 99, "mx_accepts_mail": True})

    monkeypatch.setattr(em.http, "get", fake_get)
    lead = _lead(decision_makers=[{"name": "Ada Lovelace", "role": "cto"}])
    Enricher(settings, db).enrich(lead)
    assert lead.contact_email == "ada@acme.ai" and lead.email_verifier == "reoon"
    assert [(a["provider"], a["outcome"]) for a in lead.verifier_attempts] == [
        ("salesql_verify", "unknown"), ("reoon", "accepted")]
    assert db.salesql_verify_daily_used() == 1  # unknown still costs 1 SalesQL verification credit
    assert db.reoon_daily_used() == 1

    lid = db.insert_lead(lead)
    row = db.get_lead(lid)
    assert json.loads(row["finder_attempts"]) == lead.finder_attempts
    assert json.loads(row["verifier_attempts"]) == lead.verifier_attempts
    card = review.render_card(row)
    assert "Finder trail: salesql:accepted(1_contact(s))" in card
    assert "Verifier trail: salesql_verify:unknown(unknown) -> reoon:accepted(safe)" in card
    assert sq_key not in card

    # Verifier cache: same address on a new lead uses SQLite cache (0 credits, no HTTP)
    lead2 = _lead(contact_email="ada@acme.ai")
    monkeypatch.setattr(em.http, "post", _no_post)
    monkeypatch.setattr(em.http, "get", _no_get)
    Enricher(settings, db).enrich(lead2)
    assert lead2.verify_status == "valid"
    assert lead2.verifier_attempts == [{"provider": "reoon", "outcome": "cache_hit",
                                        "error_code_or_reason": "recent_verification_cache"}]
    assert db.salesql_verify_daily_used() == 1 and db.reoon_daily_used() == 1


def test_db_migration_adds_attempt_columns_preserving_history(tmp_path):
    old_schema = db_mod.SCHEMA.replace(",\n  finder_attempts TEXT NOT NULL DEFAULT '[]'", "") \
                               .replace(",\n  verifier_attempts TEXT NOT NULL DEFAULT '[]'", "")
    path = tmp_path / "old.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(old_schema)
    conn.execute("INSERT INTO leads(company, domain, contact_email, verify_status, status) VALUES (?,?,?,?,?)",
                 ("OldCo", "oldco.ai", "old@oldco.ai", "valid", "enriched"))
    conn.commit()
    conn.close()

    d = db_mod.Database(str(path))
    cols = {r["name"] for r in d.conn.execute("PRAGMA table_info(leads)").fetchall()}
    assert "finder_attempts" in cols and "verifier_attempts" in cols
    row = d.conn.execute("SELECT company, finder_attempts, verifier_attempts FROM leads").fetchone()
    assert row["company"] == "OldCo"
    assert row["finder_attempts"] == "[]" and row["verifier_attempts"] == "[]"
    # Daily ledgers use IST date keys
    assert d.salesql_daily_used() == 0 and d.reoon_daily_used() == 0
    d.salesql_daily_spend(1)
    d.salesql_verify_daily_spend(2)
    d.reoon_daily_spend(3)
    assert d.kv_get(f"salesql_{ist_today()}") == "1"
    assert d.kv_get(f"salesql_verify_{ist_today()}") == "2"
    assert d.kv_get(f"reoon_{ist_today()}") == "3"
    d.close()


# =====================================================================================
# 7. CONFIG ORDER + DOCTOR WHEN UNSET
# =====================================================================================

def test_config_waterfall_order_defaults_and_overrides(monkeypatch):
    for k in ("FINDER_WATERFALL_ORDER", "VERIFIER_WATERFALL_ORDER"):
        monkeypatch.delenv(k, raising=False)
    s = config.Settings()
    assert s.finder_order == ["hunter", "datagma", "snov", "tomba", "salesql"]
    assert s.verifier_order == ["myemailverifier", "quickemailverification", "zerobounce", "salesql_verify", "reoon", "verifalia"]
    assert s.salesql_mcp_url == "https://mcp.salesql.com/mcp"
    assert s.salesql_daily_cap == 5 and s.salesql_verify_daily_cap == 10
    assert s.reoon_daily_cap == 20 and s.reoon_timeout_seconds >= 90
    assert s.max_contacts_per_company in (1, 2)
    monkeypatch.setenv("FINDER_WATERFALL_ORDER", "salesql, tomba ,bogus,snov")
    monkeypatch.setenv("VERIFIER_WATERFALL_ORDER", "reoon,salesql,zerobounce,unknown")
    s2 = config.Settings()
    assert s2.finder_order == ["salesql", "tomba", "snov"]
    assert s2.verifier_order == ["reoon", "salesql_verify", "zerobounce"]


def test_doctor_reports_salesql_and_reoon_cleanly_when_unset(settings, monkeypatch, capsys, tmp_path):
    _cfg(settings)  # no salesql / reoon / snov / tomba / hunter / datagma / zb keys
    settings.db_path = str(tmp_path / "doc.db")
    monkeypatch.setattr("jobautomation.cli.load_settings", lambda: settings)
    monkeypatch.setattr(http_mod, "get", _no_get)
    monkeypatch.setattr(http_mod, "post", _no_post)
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "[-] SalesQL MCP: SALESQL_MCP_KEY not set" in out
    assert "[-] Reoon verifier: REOON_API_KEY not set" in out
    assert "salesql_" in out and "salesql_verify_" in out and "reoon_" in out
    assert "Waterfall order: finders=hunter,datagma,snov,tomba,salesql | verifiers=zerobounce,salesql_verify,reoon" in out


def test_doctor_reports_salesql_and_reoon_when_configured(settings, monkeypatch, capsys, tmp_path):
    _cfg(settings, salesql_key="salesql-secret-key-abcdef123456", reoon_key="reoon-secret-key-123456")
    settings.db_path = str(tmp_path / "doc2.db")
    monkeypatch.setattr("jobautomation.cli.load_settings", lambda: settings)

    def fake_get(url, *, params=None, **kw):
        if "reoon" in url:
            assert params == {"key": settings.reoon_api_key}
            return FakeResp(200, {"api_status": "success", "remaining_daily_credits": 20, "remaining_instant_credits": 5})
        raise AssertionError(url)

    monkeypatch.setattr(http_mod, "get", fake_get)
    monkeypatch.setattr(http_mod, "post", _no_post)
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "SalesQL MCP: SALESQL_MCP_KEY set" in out
    assert "Reoon verifier: REOON_API_KEY set" in out and "daily=20 instant=5" in out
    assert settings.salesql_mcp_key not in out and settings.reoon_api_key not in out
