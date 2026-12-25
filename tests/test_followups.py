from datetime import datetime, timedelta, timezone

import jobautomation.followups as fu
import jobautomation.gmail as gm
from jobautomation import gemini as gmod
from jobautomation.db import Database, utcnow
from jobautomation.models import Lead


def _sent_lead(db, days_ago):
    sent_at = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
    lid = db.insert_lead(Lead(company="Acme", domain="acme.ai", contact_email="founder@acme.ai",
                              contact_name="Ada Lovelace", contact_first="Ada",
                              status="sent", sent_at=sent_at, followup_stage=0,
                              subject="Remote Backend Intern", body="Best,\nBhavesh"))
    return lid


def test_stage1_due_after_4_days(settings, db, monkeypatch):
    _sent_lead(db, 5)
    monkeypatch.setattr(gm, "has_reply_from", lambda *a, **k: False)
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))
    monkeypatch.setattr(gmod.GeminiClient, "draft_followup",
                        lambda self, prompt, **kw: {"subject": "One different angle", "body": "Hey Ada, one more thing. Best,\nBhavesh"})
    out = fu.queue_followups(settings, db)
    assert out["created"] == 1
    pend = db.pending_followups()
    assert pend[0]["stage"] == 1


def test_reply_auto_stops_followup(settings, db, monkeypatch):
    _sent_lead(db, 6)
    monkeypatch.setattr(gm, "has_reply_from", lambda *a, **k: True)
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))
    out = fu.queue_followups(settings, db)
    assert out["replied_marked"] == 1
    assert out["created"] == 0
    assert db.list_leads(status="replied")


def test_not_due_before_4_days(settings, db, monkeypatch):
    _sent_lead(db, 2)
    monkeypatch.setattr(gm, "has_reply_from", lambda *a, **k: False)
    out = fu.queue_followups(settings, db)
    assert out["created"] == 0


def test_stage2_due_after_10_days(settings, db, monkeypatch):
    lid = _sent_lead(db, 12)
    db.update_lead(lid, followup_stage=1)
    monkeypatch.setattr(gm, "has_reply_from", lambda *a, **k: False)
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))
    monkeypatch.setattr(gmod.GeminiClient, "draft_followup",
                        lambda self, prompt, **kw: {"subject": "Loop closing", "body": "Hey Ada, closing the loop. Best,\nBhavesh"})
    out = fu.queue_followups(settings, db)
    assert out["created"] == 1
    assert db.pending_followups()[0]["stage"] == 2
