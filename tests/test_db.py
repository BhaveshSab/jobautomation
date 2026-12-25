from jobautomation.models import Lead
from jobautomation.db import Database


def test_insert_dedupe_helpers_and_cooldown():
    d = Database(":memory:")
    lid = d.insert_lead(Lead(company="Acme", domain="acme.ai", contact_email="a@acme.ai",
                             status="rejected_hard"))
    assert lid is not None
    assert d.domain_seen("acme.ai")
    assert d.lead_exists("acme.ai", "a@acme.ai")
    # Rejected rows never put a company on outreach cooldown
    on_cd, _ = d.is_company_on_cooldown("acme.ai", 90)
    assert on_cd is False
    # Multiple contacts at same company allowed now (legacy unique index dropped)
    lid2 = d.insert_lead(Lead(company="Acme", domain="acme.ai", contact_email="b@acme.ai", status="drafted"))
    assert lid2 is not None
    on_cd, _ = d.is_company_on_cooldown("acme.ai", 90)
    assert on_cd is True
    d.close()


def test_status_transitions_and_counts():
    d = Database(":memory:")
    lid = d.insert_lead(Lead(company="Acme", domain="acme.ai", contact_email="a@acme.ai",
                             status="pending_approval", subject="hi"))
    d.update_lead(lid, status="sent", sent_at="2999-01-01T00:00:00+00:00")
    row = d.get_lead(lid)
    assert row["status"] == "sent"
    assert d.sends_made_today() == 0
    assert d.counts_by_status().get("sent") == 1
    d.close()


def test_drafts_today_counter():
    d = Database(":memory:")
    d.insert_lead(Lead(company="A", domain="a.ai", contact_email="a@a.ai",
                       status="pending_approval", subject="s"))
    d.insert_lead(Lead(company="B", domain="b.ai", contact_email="b@b.ai",
                       status="skipped", subject="s"))
    assert d.drafts_made_today() == 2
    d.close()


def test_hunter_credit_ledger():
    d = Database(":memory:")
    assert d.hunter_credits_used_this_month("finder") == 0
    d.hunter_credit_spend("finder", 2)
    d.hunter_credit_spend("finder", 3)
    assert d.hunter_credits_used_this_month("finder") == 5
    d.hunter_credit_spend("verify", 0.5)
    assert d.hunter_credits_used_this_month("verify") == 0.5
    d.close()


def test_followups_flow():
    d = Database(":memory:")
    lid = d.insert_lead(Lead(company="Acme", domain="acme.ai", contact_email="a@acme.ai",
                             status="sent", sent_at="2026-12-20T00:00:00+00:00", followup_stage=0))
    due = d.followups_due()
    assert [r["id"] for r in due] == [lid]
    fid = d.insert_followup(lid, 1, "Following up", "hey — different angle")
    pend = d.pending_followups()
    assert pend[0]["id"] == fid and pend[0]["company"] == "Acme"
    d.update_followup(fid, status="sent", sent_at="2026-12-25T00:00:00+00:00")
    d.update_lead(lid, followup_stage=1)
    assert d.pending_followups() == []
    # Original sent_at must not be overwritten by updating followup_stage
    assert d.get_lead(lid)["sent_at"] == "2026-12-20T00:00:00+00:00"
    d.close()
