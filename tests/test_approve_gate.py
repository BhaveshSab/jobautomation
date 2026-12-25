"""The user's hard rule: verified email + human tap before anything sends."""
import time
import pytest

import jobautomation.gmail as gm
from jobautomation.db import Database, utcnow
from jobautomation.models import Lead
from jobautomation import review


def _pending_lead(db, verify_status, send_mode):
    settings_kwargs = dict(send_mode=send_mode, send_delay_seconds=0, allow_mx_only_send=False)
    lid = db.insert_lead(Lead(company="Acme", domain="acme.ai", source="remotive",
                              contact_email="founder@acme.ai", contact_name="Ada L",
                              contact_first="Ada", subject="Remote Backend Intern", body="Best,\nBhavesh",
                              verify_status=verify_status, status="pending_approval",
                              resume_track="ai", score=80))
    return lid


def test_mx_only_blocked_in_strict_send(settings, db, monkeypatch, tmp_path):
    settings.send_mode = "send"
    lid = _pending_lead(db, "mx_ok", "send")
    called = {"n": 0}
    monkeypatch.setattr(gm, "send_or_draft", lambda *a, **k: called.__setitem__("n", called["n"] + 1) or {"mode": "sent", "id": "1", "threadId": "t"})
    ok, msg = review.approve_lead(lid, settings, db)
    assert ok is False
    assert "NOT sending" in msg
    assert called["n"] == 0  # gmail never even called


def test_valid_email_sends_in_send_mode(settings, db, monkeypatch, tmp_path):
    settings.send_mode = "send"
    settings.ai_resume_path = str(tmp_path / "missing.pdf")  # missing → sent WITHOUT attachment, warned
    lid = _pending_lead(db, "valid", "send")
    monkeypatch.setattr(gm, "send_or_draft", lambda *a, **k: {"mode": "sent", "id": "1", "threadId": "t"})
    ok, msg = review.approve_lead(lid, settings, db)
    assert ok is True and "WITHOUT attachment" in msg
    assert db.get_lead(lid)["status"] == "sent"


def test_draft_mode_saves_gmail_draft(settings, db, monkeypatch, tmp_path):
    settings.send_mode = "draft"
    settings.ai_resume_path = str(tmp_path / "missing.pdf")
    lid = _pending_lead(db, "mx_ok", "draft")  # drafts allowed even without full verify
    monkeypatch.setattr(gm, "send_or_draft", lambda *a, **k: {"mode": "draft", "id": "d1", "threadId": "t"})
    ok, msg = review.approve_lead(lid, settings, db)
    assert ok is True
    assert db.get_lead(lid)["status"] == "gmail_draft"


def test_mime_built_with_attachment(tmp_path):
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    msg = gm._build_mime("a@b.co", "Subject here", "body text", str(pdf))
    payload = msg.as_string()
    assert "Subject: Subject here" in payload
    assert "r.pdf" in payload
