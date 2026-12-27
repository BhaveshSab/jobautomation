"""Offline tests for 3-key Gemini routing/failover, .md truth rules, tech-page fetch, and auto-sent follow-ups."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import jobautomation.followups as fu
import jobautomation.gmail as gm
from jobautomation import gemini as gmod
from jobautomation.config import redact_secrets
from jobautomation.enrich import _pick_technical_page_url
from jobautomation.models import Lead
from jobautomation.pipeline import DraftValidationError, validate_draft


class _FakeResp:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text
        self.headers = {}

    def json(self):
        return self._payload


def _ok_body(obj):
    return {"candidates": [{"content": {"parts": [{"thought": True, "text": "thinking..."}, {"text": json.dumps(obj)}]}}]}


def _settings_for_keys(**kw):
    base = dict(
        gemini_api_key="AIzaKEYONE1111111111111111",
        gemini_api_key2="AIzaKEYTWO2222222222222222",
        gemini_api_key3="AIzaKEYTHREE33333333333333",
        gemini_model="gemini-3.5-flash-lite",
        gemini_model_fallbacks=["gemini-3.5-flash"],
        gemini_fallback_list=["gemini-3.5-flash"],
        gemini_draft_model="gemini-3.8-flash",
        gemini_draft_fallback_list=["gemini-3.5-flash"],
        gemini_min_interval_seconds=0,
        gemini_timeout_seconds=20,
    )
    base.update(kw)
    s = SimpleNamespace(**base)
    s.high_volume_key_pool = lambda: list(dict.fromkeys(k for k in (s.gemini_api_key, s.gemini_api_key2, s.gemini_api_key3) if k))
    s.draft_key_pool = lambda: list(dict.fromkeys(k for k in (s.gemini_api_key3, s.gemini_api_key, s.gemini_api_key2) if k))
    return s


# ---------------- 1) Multi-key Gemini routing & failover ----------------
def test_high_volume_alternates_between_key1_and_key2(monkeypatch):
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append((url, headers["x-goog-api-key"]))
        return _FakeResp(200, _ok_body({"ok": True}))

    monkeypatch.setattr(gmod.http, "post", fake_post)
    g = gmod.GeminiClient(_settings_for_keys())
    assert g.generate_json("classify 1") == {"ok": True}
    assert g.generate_json("classify 2") == {"ok": True}
    keys_used = [c[1] for c in calls]
    assert keys_used == [g.keys_high[0], g.keys_high[1]]
    assert "gemini-3.5-flash-lite" in calls[0][0]


def test_draft_uses_key3_then_falls_back_on_429(monkeypatch):
    s = _settings_for_keys()
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        k = headers["x-goog-api-key"]
        calls.append((url, k))
        if k == s.gemini_api_key3:
            return _FakeResp(429, {"error": {"message": "quota"}})
        return _FakeResp(200, _ok_body({"subject": "Hi", "body": "b"}))

    monkeypatch.setattr(gmod.http, "post", fake_post)
    g = gmod.GeminiClient(s)
    out = g.draft_email("write email")
    assert out["subject"] == "Hi"
    # First two calls hit KEY3 on primary draft model and draft fallback model? KEY3 429s on first model -> tries KEY1 on same model.
    assert calls[0][1] == s.gemini_api_key3 and "gemini-3.8-flash" in calls[0][0]
    assert calls[1][1] == s.gemini_api_key  # fell back to KEY 1 on the SAME model


def test_bad_key_403_disabled_and_secret_redacted(monkeypatch):
    s = _settings_for_keys()
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        k = headers["x-goog-api-key"]
        calls.append(k)
        if k == s.gemini_api_key3:
            return _FakeResp(403, text="forbidden")
        return _FakeResp(200, _ok_body({"subject": "x", "body": "y"}))

    monkeypatch.setattr(gmod.http, "post", fake_post)
    g = gmod.GeminiClient(s)
    assert g.draft_email("p")["body"] == "y"
    # Subsequent draft call must NOT hit the bad key3 again
    calls.clear()
    g.draft_email("p2")
    assert s.gemini_api_key3 not in calls
    secret = s.gemini_api_key3
    assert secret not in redact_secrets(f"failed for key {secret}")
    assert redact_secrets(f"bad {s.gemini_api_key2}") == "bad ***"


def test_timeout_falls_back_to_next_model_without_printing_keys(monkeypatch):
    s = _settings_for_keys()
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append(url)
        if "gemini-3.8-flash" in url:
            raise RuntimeError("ReadTimeout")
        return _FakeResp(200, _ok_body({"ok": True, "model_url": url}))

    monkeypatch.setattr(gmod.http, "post", fake_post)
    g = gmod.GeminiClient(s)
    out = g.draft_email("p")
    assert out["ok"] is True
    assert any("gemini-3.8-flash" in u for u in calls)
    assert "gemini-4-hydrogen" in out["model_url"]  # 4-hydrogen is inserted right after custom draft_model


# ---------------- 2) Technical page selection ----------------
def test_technical_link_priority_prefers_docs_over_blog_careers():
    html = (
        '<a href="/blog">Blog</a> <a href="/careers">Careers</a> '
        '<a href="https://bhaveshsabnani.tech">Self</a> <a href="/docs/api">Docs</a> '
        '<a href="/changelog">Changelog</a>'
    )
    assert _pick_technical_page_url(html, "https://acme.io").endswith("/docs/api")
    html2 = '<a href="/blog">Blog</a> <a href="https://github.com/AcmeHQ/core">Repo</a>'
    assert _pick_technical_page_url(html2, "https://acme.io") == "https://github.com/AcmeHQ/core"


# ---------------- 3) Validation & profile rules ----------------
def test_linkedin_subject_and_word_rules():
    body = (
        "Hi Krish,\n\n"
        "Your post about handling concurrent AI tool calls without stray clicks is a sharp problem.\n"
        "In Cuebolt I built intent/UI fencing that blocked 3 queued clicks with 0 stray clicks and 929 ms p95 time-to-first-command. "
        "For your backend stack, I also built AssetFlow in NestJS with Postgres and 451 automated tests: "
        "https://github.com/BhaveshSab/assetflow (Demo video available here).\n"
        "The problem I like solving most is keeping concurrent state consistent under retries, like enforcing row-locked "
        "double-entry ledgers with signed webhook settlement so two workers never double-spend.\n"
        "Resume PDF attached as requested, and my work is at https://bhaveshsabnani.tech.\n"
        "Bhavesh Sabnani"
    )
    p = {"fit": "backend", "subject": "Backend Intern | Node, Postgres (Bhavesh)", "body": body, "resume_track": "backend"}
    assert validate_draft(p, is_linkedin=True)["resume_track"] == "backend"
    with pytest.raises(DraftValidationError):
        validate_draft(dict(p, subject="Backend Intern — AuditLens"))
    with pytest.raises(DraftValidationError):
        validate_draft(dict(p, subject="Backend Intern | Node, Postgres, FastAPI, Docker, Redis (Bhavesh)"))  # >50 chars


# ---------------- 4) Auto-send follow-ups (NO drafts, NO approval tap) ----------------
def _sent_lead(db, days_ago, **kw):
    sent_iso = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
    defaults = dict(company="Acme", domain="acme.ai", contact_email="ada@acme.ai",
                    contact_name="Ada Lovelace", contact_first="Ada", verify_status="valid",
                    status="sent", sent_at=sent_iso, followup_stage=0,
                    subject="Backend intern: Postgres ledger", body="Hi Ada,\nBody.\nBhavesh",
                    gmail_thread_id="thread-123", gmail_message_id="gmsg-1")
    defaults.update(kw)
    return db.insert_lead(Lead(**defaults))


def _stub_fu_gemini(monkeypatch):
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))
    monkeypatch.setattr(gmod.GeminiClient, "draft_followup",
                        lambda self, prompt, **kw: {
                            "subject": "ignored",
                            "body": ("Hi Ada, quick follow-up on the Postgres ledger sync role. I would still love to help "
                                     "with webhook idempotency as a remote intern. Happy to share my resume if useful.\nBhavesh"),
                        })


def test_followups_auto_send_in_thread_without_drafts(settings, db, monkeypatch):
    settings.followup_auto_send = True
    sent_at_before = _sent_lead(db, 5)
    lid = sent_at_before
    row0 = db.get_lead(lid)
    monkeypatch.setattr(gm, "inspect_thread_for_lead",
                        lambda s, r: {"checked": True, "reply": False, "bounce": False, "auto_reply": False,
                                      "detail": "clean", "thread_id": "thread-123", "rfc_message_id": "<m1@mail>"})
    _stub_fu_gemini(monkeypatch)
    sent_calls = []
    monkeypatch.setattr(gm, "send_or_draft", lambda s, **kw: (sent_calls.append(kw) or {"mode": "sent", "id": "m2", "threadId": "thread-123"}))
    monkeypatch.setattr(fu, "_send_telegram_note", lambda s, t: None)

    out = fu.auto_send_followups(settings, db, notify=False)
    assert out["sent"] == 1
    assert db.pending_followups() == []  # nothing left pending approval
    assert sent_calls[0]["force_send"] is True and sent_calls[0]["attachment_path"] is None
    assert sent_calls[0]["thread_id"] == "thread-123" and sent_calls[0]["in_reply_to"] == "<m1@mail>"
    assert sent_calls[0]["subject"].startswith("Re: ")
    r = db.get_lead(lid)
    assert r["followup_stage"] == 1
    assert r["sent_at"] == row0["sent_at"]  # original sent_at never overwritten


def test_auto_followups_fail_closed_on_unchecked_thread(settings, db, monkeypatch):
    _sent_lead(db, 6)
    monkeypatch.setattr(gm, "inspect_thread_for_lead",
                        lambda s, r: {"checked": False, "reply": False, "bounce": False, "auto_reply": False, "detail": "auth missing"})
    _stub_fu_gemini(monkeypatch)
    called = []
    monkeypatch.setattr(gm, "send_or_draft", lambda *a, **k: called.append(1))
    out = fu.auto_send_followups(settings, db)
    assert out["sent"] == 0 and out["unchecked"] == 1 and called == []


def test_auto_followups_stop_on_reply_and_bounce(settings, db, monkeypatch):
    lid1 = _sent_lead(db, 5)
    lid2 = _sent_lead(db, 5, contact_email="b@acme.ai", company="Beta")
    monkeypatch.setattr(gm, "inspect_thread_for_lead",
                        lambda s, r: {"checked": True, "reply": r["id"] == lid1, "bounce": r["id"] == lid2,
                                      "auto_reply": False, "detail": "x"})
    _stub_fu_gemini(monkeypatch)
    monkeypatch.setattr(gm, "send_or_draft", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not send")))
    out = fu.auto_send_followups(settings, db)
    assert out["sent"] == 0 and out["replied_marked"] == 1 and out["bounced_marked"] == 1


def test_maybe_auto_send_respects_interval_and_flag(settings, db, monkeypatch):
    settings.followup_auto_send = False
    assert fu.maybe_auto_send_followups(settings, db) is None
    settings.followup_auto_send = True
    calls = []
    monkeypatch.setattr(fu, "auto_send_followups", lambda s, d, **kw: (calls.append(1) or {"sent": 0}))
    fu.maybe_auto_send_followups(settings, db)
    fu.maybe_auto_send_followups(settings, db)  # within interval -> skipped
    assert len(calls) == 1
