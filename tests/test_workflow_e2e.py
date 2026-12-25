"""End-to-end offline workflow checks across cold lanes, manual lanes and CLI surfaces."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from jobautomation import cli
from jobautomation.db import Database
from jobautomation.models import Lead
from jobautomation.sources import bounties, manual_track
from jobautomation import pipeline as pl


def test_policy_lane_rules_on_new_sources(settings):
    now = datetime.now(timezone.utc).isoformat()
    # Non-remote Bluesky job rejected pre-site/pre-credits by REQUIRE_REMOTE=1
    bs_non_remote = Lead(
        company="OnsiteX", domain="onsitex.io", source="bluesky", source_url="https://bsky.app/profile/x/post/1",
        role="Backend Engineer", raw_text="OnsiteX is hiring a Backend Engineer onsite in New York.",
        pub_date=now, first_seen_at=now, remote=False, lane="cold",
    )
    reasons = pl.policy_violations(bs_non_remote, settings)
    assert reasons and any("not marked remote" in r or "onsite" in r for r in reasons)

    # Remote paid HireDoor internship passes local policy gates
    hd_ok = Lead(
        company="PyCo", domain="pyco.io", source="hiredoor", source_url="https://hiredoor.in/jobs/py-1",
        application_link="https://jobs.ashbyhq.com/pyco/1",
        role="Backend Intern", raw_text="Backend Intern at PyCo. Internship, Remote. Location: India. Stipend/Salary: INR 20000 per month",
        pub_date=now, first_seen_at=now, remote=True, intern=True, lane="cold",
    )
    assert pl.policy_violations(hd_ok, settings) == []

    # Anti-scam gig-bait on Bluesky also blocked before credits
    scam = Lead(
        company="BaitCo", domain="bait.example", source="bluesky", source_url="https://bsky.app/profile/y/post/2",
        role="Writer", raw_text="Write articles and earn up to 10k per month from home. Pay registration fee of Rs 500.",
        pub_date=now, first_seen_at=now, remote=True, lane="cold",
    )
    assert any("scam" in r for r in pl.policy_violations(scam, settings))


def test_cli_manual_apply_refresh_and_source_filter(monkeypatch, settings, db, capsys):
    monkeypatch.setenv("JOB_AUTO_DB", ":memory:") if False else None

    class _DBProxy:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, k):
            return getattr(self._real, k)

    # Keep a single in-memory DB across cli._db(settings) calls
    monkeypatch.setattr(cli, "_db", lambda s: db)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(manual_track, "collect_jsearch", lambda s: [])
    monkeypatch.setattr(manual_track, "collect_gmail_digests", lambda *a, **k: [{
        "dedupe_key": "gmail-indeed:jk:xyz", "title": "Remote Python Intern", "company": "IndCo",
        "source": "gmail-indeed", "source_url": "https://mail.google.com/mail/u/0/#inbox/1",
        "application_link": "https://www.indeed.com/viewjob?jk=xyz", "raw_text": "x", "pub_date": "",
    }])

    def fake_gh(url, params=None, headers=None, timeout=None):
        class R:
            status_code = 200

            def json(self):
                return {"items": [{
                    "html_url": "https://github.com/oss/cool/issues/9", "repository_url": "https://api.github.com/repos/oss/cool",
                    "title": "Fix bug — $400 bounty", "body": "$400 TypeScript bounty", "state": "open",
                    "comments": 2, "created_at": datetime.now(timezone.utc).isoformat(),
                }]}
        return R()

    monkeypatch.setattr(bounties.http, "get", fake_gh)
    args = SimpleNamespace(refresh=True, source="", limit=20)
    rc = cli.cmd_manual_apply(args)
    out = capsys.readouterr().out
    assert rc == 0
    assert "gmail-indeed" in out and "Remote Python Intern" in out
    assert "bounty:github" in out and "SHORTLIST" in out
    assert "never cold-emailed" in out.lower() or "NEVER cold-emailed" in out

    # Filter by source bounty hides gmail rows
    args2 = SimpleNamespace(refresh=False, source="bounty", limit=20)
    assert cli.cmd_manual_apply(args2) == 0
    out2 = capsys.readouterr().out
    assert "Fix bug — $400 bounty" in out2 and "Remote Python Intern" not in out2

    # Stats & cold leads count unaffected
    assert db.conn.execute("SELECT COUNT(*) c FROM leads").fetchone()["c"] == 0


def test_run_daily_calls_manual_track_separate_from_cold(monkeypatch, settings, db):
    called = {"manual": 0, "cold": 0}

    def fake_cold(s, db=None):
        called["cold"] += 1
        return []

    def fake_manual(s, d):
        called["manual"] += 1
        d.insert_manual_job(dedupe_key="bounty:test:1", title="[Bounty $100] X", company="a/b", source="bounty:github",
                            source_url="https://github.com/a/b/issues/1", application_link="https://github.com/a/b/issues/1")
        return {"jsearch": 0, "gmail_digest": 0, "bounties": 1, "prepnplaced": 0}

    monkeypatch.setattr(pl, "collect_all", fake_cold)
    monkeypatch.setattr(pl, "run_manual_track", fake_manual)
    out = pl.run_daily(settings, db)
    assert called == {"manual": 1, "cold": 1}
    assert out.get("manual_jobs_added") == 1
    assert db.conn.execute("SELECT COUNT(*) c FROM leads").fetchone()["c"] == 0
    assert db.list_manual_jobs(limit=5)[0]["source"] == "bounty:github"
