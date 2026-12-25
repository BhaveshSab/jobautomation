from jobautomation.models import Lead
from jobautomation.score import score_lead


def test_full_marks():
    lead = Lead(raw_text="remote, worldwide role building NestJS + PostgreSQL RAG agents",
                remote=True, funded=True, stack_hits=["nestjs", "postgresql"],
                contact_role="founder & ceo", intern=True, pub_date="")
    assert score_lead(lead) == 100


def test_zero():
    lead = Lead(raw_text="onsite fashion retail store manager")
    assert score_lead(lead) == 0


def test_remote_only_plus_founder():
    lead = Lead(raw_text="fully remote", remote=True, funded=False,
                stack_hits=[], contact_role="cto", contact_email="cto@acme.ai")
    assert score_lead(lead) == 50


def test_fresh_funding_counts_more_than_stale():
    fresh = Lead(funded=True, pub_date="2999-01-01T00:00:00+00:00", remote=False)
    stale = Lead(funded=True, pub_date="2001-01-01T00:00:00+00:00", remote=False)
    assert score_lead(fresh) > score_lead(stale)
