from jobautomation.models import Lead
from jobautomation.score import score_lead


def test_full_marks():
    lead = Lead(raw_text="remote worldwide role building NestJS PostgreSQL RAG agents",
                remote=True, work_mode="remote", remote_india_eligible=True,
                funded=True, funding_days_ago=5, funding_stage="seed",
                stack_hits=["nestjs", "postgresql", "redis"], pay_status="paid",
                contact_role="founder & ceo", contact_email="ada@acme.ai", intern=True)
    assert score_lead(lead) == 100


def test_zero():
    lead = Lead(raw_text="onsite fashion retail store manager", work_mode="onsite")
    assert score_lead(lead) == 0


def test_remote_plus_cto():
    lead = Lead(raw_text="fully remote", work_mode="remote", contact_role="cto", contact_email="cto@acme.ai")
    assert score_lead(lead) == 40  # 25 remote + 15 CTO


def test_generic_mailbox_gets_zero_dm_points():
    lead = Lead(raw_text="remote backend role", work_mode="remote", contact_role="founder",
                contact_email="info@acme.ai")
    assert score_lead(lead) == 25  # generic info@ never gets decision-maker bonus


def test_fresh_funding_counts_more_than_stale_and_yc_batch_is_tier0():
    fresh = Lead(source="rss:tc", funded=True, funding_days_ago=7, funding_stage="seed")
    stale = Lead(source="rss:tc", funded=True, funding_days_ago=120, funding_stage="seed")
    assert score_lead(fresh) > score_lead(stale)
    assert fresh.funding_tier == 3 and stale.funding_tier == 0

    yc_old = Lead(source="yc", funded=True, pub_date="2026-12-20T00:00:00+00:00")
    assert score_lead(yc_old) == 0 and yc_old.funding_tier == 0
