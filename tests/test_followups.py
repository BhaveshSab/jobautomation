from datetime import datetime, timedelta, timezone

import jobautomation.followups as fu
import jobautomation.gmail as gm
from jobautomation import gemini as gmod
from jobautomation.models import Lead


def _sent_lead(db, days_ago):
    sent_at = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
    return db.insert_lead(Lead(company="Acme", domain="acme.ai", contact_email="founder@acme.ai",
                               contact_name="Ada Lovelace", contact_first="Ada",
                               status="sent", sent_at=sent_at, followup_stage=0,
                               subject="Remote Backend Intern", body="Best,\nBhavesh"))


def _clean_thread(monkeypatch):
    monkeypatch.setattr(gm, "inspect_thread_for_lead",
                        lambda s, r: {"checked": True, "reply": False, "bounce": False, "auto_reply": False, "detail": "clean"})
    monkeypatch.setattr(gmod.GeminiClient, "available", property(lambda self: True))
    monkeypatch.setattr(gmod.GeminiClient, "draft_followup",
                        lambda self, prompt, **kw: {"subject": "One different angle", "body": "Hey Ada, one more thing. Best,\nBhavesh"})


def test_stage1_due_after_4_days(settings, db, monkeypatch):
    _sent_lead(db, 5)
    _clean_thread(monkeypatch)
    out = fu.queue_followups(settings, db)
    assert out["created"] == 1
    assert db.pending_followups()[0]["stage"] == 1


def test_reply_auto_stops_followup(settings, db, monkeypatch):
    lid = _sent_lead(db, 6)
    monkeypatch.setattr(gm, "inspect_thread_for_lead",
                        lambda s, r: {"checked": True, "reply": True, "bounce": False, "auto_reply": False, "detail": "human reply"})
    out = fu.queue_followups(settings, db)
    assert out["replied_marked"] == 1 and out["created"] == 0
    assert db.get_lead(lid)["status"] == "replied"


def test_bounce_auto_stops_followup(settings, db, monkeypatch):
    lid = _sent_lead(db, 6)
    monkeypatch.setattr(gm, "inspect_thread_for_lead",
                        lambda s, r: {"checked": True, "reply": False, "bounce": True, "auto_reply": False, "detail": "DSN"})
    out = fu.queue_followups(settings, db)
    assert out["bounced_marked"] == 1 and out["created"] == 0
    assert db.get_lead(lid)["status"] == "bounced"


def test_ooo_deferred_not_marked_replied(settings, db, monkeypatch):
    lid = _sent_lead(db, 6)
    monkeypatch.setattr(gm, "inspect_thread_for_lead",
                        lambda s, r: {"checked": True, "reply": False, "bounce": False, "auto_reply": True, "detail": "Out of office"})
    out = fu.queue_followups(settings, db)
    assert out["auto_deferred"] == 1 and out["created"] == 0
    assert db.get_lead(lid)["status"] == "sent"


def test_unchecked_thread_fails_closed(settings, db, monkeypatch):
    _sent_lead(db, 6)
    monkeypatch.setattr(gm, "inspect_thread_for_lead",
                        lambda s, r: {"checked": False, "reply": False, "bounce": False, "auto_reply": False, "detail": "no auth"})
    out = fu.queue_followups(settings, db)
    assert out["unchecked"] == 1 and out["created"] == 0


def test_not_due_before_4_days(settings, db, monkeypatch):
    _sent_lead(db, 2)
    _clean_thread(monkeypatch)
    assert fu.queue_followups(settings, db)["created"] == 0


def test_stage2_due_after_10_days_from_original_sent_at(settings, db, monkeypatch):
    lid = _sent_lead(db, 12)
    db.update_lead(lid, followup_stage=1)
    _clean_thread(monkeypatch)
    out = fu.queue_followups(settings, db)
    assert out["created"] == 1
    assert db.pending_followups()[0]["stage"] == 2
