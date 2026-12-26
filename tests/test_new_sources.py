"""Offline tests for ATS slug discovery, GullyHire MCP parsing, new Gmail alert providers and weekly reminders."""
import base64

from jobautomation import ats_discovery
from jobautomation.sources import gullyhire, manual_track


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode()


def test_extract_ats_slug_from_urls():
    assert ats_discovery.extract_ats_slug(
        "https://jobs.ashbyhq.com/interview-kickstart/129ad76d-c5fd-4190-a5d9-688cafbe1916/application"
    ) == ("ashby", "interview-kickstart")
    assert ats_discovery.extract_ats_slug("https://job-boards.greenhouse.io/acme/jobs/123") == ("greenhouse", "acme")
    assert ats_discovery.extract_ats_slug("https://boards.greenhouse.io/embed/job_board?for=stripe") == ("greenhouse", "stripe")
    assert ats_discovery.extract_ats_slug("https://jobs.lever.co/foo/abc") == ("lever", "foo")
    assert ats_discovery.extract_ats_slug("https://example.com/careers") is None


def test_harvest_slugs_from_alert_links(db):
    added = ats_discovery.harvest_slugs_from_urls(
        ["https://job-boards.greenhouse.io/acme/jobs/1", "https://jobs.ashbyhq.com/linear/abc"], db,
        source="gmail-test")
    assert added == 2
    pairs = db.known_ats_pairs()
    assert ("greenhouse", "acme") in pairs and ("ashby", "linear") in pairs
    assert ats_discovery.harvest_slugs_from_urls(["https://job-boards.greenhouse.io/acme/jobs/2"], db) == 0


def test_new_gmail_providers_and_digest_parsing():
    assert manual_track._provider_for_message("no-reply@cutshort.io", "Internships", True, []) == "gmail-cutshort"
    assert manual_track._provider_for_message("alerts@hiring.cafe", "Jobs", True, []) == "gmail-hiringcafe"
    assert manual_track._provider_for_message("hello@hirehire.in", "Jobs", True, []) == "gmail-hirehire"
    assert manual_track._provider_for_message("noreply@monsterindia.com", "Jobs", True, []) == "gmail-monster"

    cases = [
        ("alerts@cutshort.io", '<a href="https://cutshort.io/jobs/backend-intern-acme">Backend Intern at Acme</a>', "gmail-cutshort"),
        ("alerts@hiring.cafe", '<a href="https://hiring.cafe/job/123">AI Intern at Beta Labs</a>', "gmail-hiringcafe"),
        ("hello@hirehire.in", '<a href="https://www.hirehire.in/jobs/456">Full Stack Intern at Delta</a>', "gmail-hirehire"),
        ("noreply@monsterindia.com", '<a href="https://www.monsterindia.com/job-openings/789">Software Intern at Epsilon</a>', "gmail-monster"),
        ("donotreply@jobalert.indeed.com", '<a href="https://www.indeed.com/viewjob?jk=abc123">Data Intern at Gamma</a>', "gmail-indeed"),
    ]
    for sender, html, expected in cases:
        msg = {
            "internalDate": "1766700000000",
            "snippet": "new intern roles",
            "payload": {
                "headers": [{"name": "Subject", "value": "Daily job alerts"},
                            {"name": "From", "value": sender}],
                "body": {"data": _b64(html)},
                "parts": [],
            },
        }
        rows, _ = manual_track._parse_digest_message(msg, "mid1", True, max_jobs_per_msg=10)
        assert rows and rows[0]["source"] == expected, (sender, rows[0]["source"] if rows else None)


def test_gullyhire_job_to_lead_mapping():
    lead = gullyhire._job_to_lead({
        "id": "is-1", "title": "Backend Development Internship", "company": "Acme AI",
        "company_type": "startup", "remote": True, "level": "Intern", "category": "Engineering",
        "pay": "₹15K INR / monthly", "skills": ["Python", "FastAPI"], "posted": "2026-12-26",
        "page": "https://gullyhire.in/company/acme-ai",
        "apply_url": "https://internshala.com/internship/detail/xyz",
    }, "remote")
    assert lead is not None
    assert lead.source == "gullyhire" and lead.company == "Acme AI"
    assert lead.application_link == "https://internshala.com/internship/detail/xyz"
    assert lead.remote and lead.stipend_signal and lead.intern
    assert "Python" in lead.stack_hits and "FastAPI" in lead.stack_hits


def test_manual_reminders_rightfit_and_peakxv():
    rf = manual_track.collect_rightfit_reminder()
    assert rf and rf[0]["source"] == "rightfit" and "manual" in rf[0]["raw_text"].lower()
    assert "never" in rf[0]["raw_text"].lower()
    px = manual_track.collect_peakxv_reminder()
    assert px and "careers.peakxv.com/jobs?remoteOnly=true&postedSince=P7D" in px[0]["application_link"]
