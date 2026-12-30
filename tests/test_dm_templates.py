"""LinkedIn DM template versions on the DM review dashboard.

Six ready-to-send versions (connection note, full cold DM, low-friction ask, alumni, hiring manager/recruiter,
gentle follow-up) are rendered by dm_templates.py with every detail filled from the outreach row + cached
career page + profile, exposed via GET /api/dm/<id>/template?version=<key> and selectable per card in the page.
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from jobautomation import dm_templates as t
from jobautomation import linkedin_outreach as lo
from jobautomation.profile import load_profile

ROW = {
    "id": 7, "name": "Divya Pillai", "company": "Amazon", "role": "SDE I Intern",
    "headline": "SDE at Amazon", "job_url": "https://atoz.amazon/jobs/job/10627794",
    "college": "Punjab Engineering College", "status": "drafted", "note": "",
}
JOB = {
    "job_url": "https://atoz.amazon/jobs/job/10627794", "company": "Amazon", "role": "SDE I Intern",
    "title": "SDE I Intern, Amazon University Talent Acquisition - Job ID: 10627794 | AtoZ",
    "excerpt": "You will build backend services on AWS with mentors and managers.",
}


@pytest.fixture(scope="module")
def prof():
    return load_profile()


def test_six_versions_in_order_with_labels():
    keys = [v["key"] for v in t.VERSIONS]
    assert keys == ["connect_note", "full_cold", "low_friction", "alumni", "hiring_manager", "followup"]
    assert all(v["label"] and v["hint"] for v in t.VERSIONS)
    assert t.VERSION_KEYS == tuple(keys)


def test_all_versions_fill_every_detail_and_leave_no_placeholders(prof):
    out = t.render_all(ROW, job=JOB, profile=prof)
    assert [o["key"] for o in out] == list(t.VERSION_KEYS)
    for item in out:
        text = item["text"]
        assert "[" not in text and "]" not in text, item["key"]          # no [Placeholders] left behind
        assert "Divya" in text, item["key"]                              # first name
        assert "Amazon" in text, item["key"]                             # company
        assert "SDE I Intern" in text, item["key"]                       # role title
        assert "10627794" in text, item["key"]                           # job id from URL/title
        if item["key"] in ("full_cold", "alumni", "hiring_manager"):     # these versions carry the full job link
            assert "https://atoz.amazon/jobs/job/10627794" in text, item["key"]
        if item["key"] in ("full_cold", "alumni"):                       # versions with the Name & Email line
            assert "Bhavesh Sabnani" in text, item["key"]
    by = {o["key"]: o["text"] for o in out}
    # connection note fits LinkedIn's 300-char limit
    assert len(by["connect_note"]) <= t.CONNECT_NOTE_MAX
    assert by["connect_note"].startswith("Hi Divya, saw you're on the engineering team at Amazon.")
    # full cold DM carries every referral detail in one place
    full = by["full_cold"]
    for needle in ("Role: SDE I Intern", "Job ID: 10627794", "Job Link: https://atoz.amazon/jobs/job/10627794",
                   "Full Name: Bhavesh Sabnani", "Email: bhavesh.sabnani2005@gmail.com",
                   "Phone: +91 9664320613", "Resume: https://bhaveshsabnani.tech",
                   "GitHub: https://github.com/BhaveshSab", "Fit summary: I work mainly in"):
        assert needle in full, needle
    assert "referring me" in full and "thanks either way" in full
    # low-friction: short ask with primary stack + one concrete project highlight
    assert "My background is mainly" in by["low_friction"] and "692 automated checks" in by["low_friction"]
    # alumni: shared college + one-place details
    assert "fellow PEC Chandigarh alum here" in by["alumni"]
    assert "- Job ID & Link: 10627794 | https://atoz.amazon/jobs/job/10627794" in by["alumni"]
    assert "- Name & Email: Bhavesh Sabnani | bhavesh.sabnani2005@gmail.com" in by["alumni"]
    # hiring manager: two JD-matched bullets, not a referral ask
    assert "I've already submitted my application via the careers portal" in by["hiring_manager"]
    assert by["hiring_manager"].count("\n- ") == 2 and "refer" not in by["hiring_manager"].lower()
    assert "Resume: https://bhaveshsabnani.tech | GitHub: https://github.com/BhaveshSab" in by["hiring_manager"]
    # follow-up: role + job id + company
    assert "still very interested in the SDE I Intern role (Job ID: 10627794) at Amazon" in by["followup"]


def test_unknown_version_raises_keyerror(prof):
    with pytest.raises(KeyError):
        t.render_version("nope", ROW, job=JOB, profile=prof)


def test_job_id_extraction_from_urls_and_text():
    assert t.extract_job_id("https://atoz.amazon/jobs/job/10627794") == "10627794"
    assert t.extract_job_id("https://boards.greenhouse.io/acme/jobs/12345?gh_src=abc") == "12345"
    assert t.extract_job_id("https://careers.acme.com/apply?jobId=98765") == "98765"
    assert t.extract_job_id("https://jobs.lever.co/acme/abc", "Requisition ID: R-12345") == "R-12345"
    assert t.extract_job_id("Senior Backend Intern - Job ID: 55512 | Acme Careers") == "55512"
    assert t.extract_job_id("https://acme.com/careers", "no id here") == ""


def test_role_kind_and_team_derivation():
    # explicit role wins: an AWS-mentioning JD excerpt must not flip "SDE I Intern" to DevOps
    v = t.template_vars(ROW, job=JOB, profile={})
    assert v["role_kind"] == "fullstack"
    assert v["team"] == "engineering"
    assert t.role_kind_for("AI Intern") == "ai"
    assert t.role_kind_for("Backend Intern, NestJS and PostgreSQL") == "backend"
    assert t.role_kind_for("Frontend Engineering Intern") == "frontend"
    assert t.role_kind_for("DevOps Intern") == "devops"
    # generic role with no area signal falls back to the JD excerpt
    generic = dict(ROW, role="Summer Intern")
    v2 = t.template_vars(generic, job={"excerpt": "Build React frontends with TypeScript."}, profile={})
    assert v2["role_kind"] == "frontend"
    assert t.team_for("Talent Acquisition at Acme") == "recruiting"
    assert t.team_for("Software Engineer at Amazon") == "engineering"


def test_missing_job_link_and_job_id_do_not_leave_placeholders(prof):
    row = dict(ROW, job_url="", company="", role="Backend Intern")
    out = {o["key"]: o["text"] for o in t.render_all(row, job={}, profile=prof)}
    for key, text in out.items():
        assert "(Job ID:" not in text, key
        assert "[Job ID]" not in text and "Job ID: " not in text, key
    assert "Job Link: (careers page link not saved in this row)" in out["full_cold"]
    assert "- Job Link: (careers page link not saved in this row)" in out["alumni"]
    assert "Backend Intern role at the company" in out["full_cold"]   # no company on the row -> generic wording


# ---------------------------------------------------------------------------
# dashboard API + page
# ---------------------------------------------------------------------------

def _seed(db_path: str):
    from jobautomation.db import Database
    d = Database(db_path)
    lo._save_rows(d, [{
        "job_url": ROW["job_url"], "company": "Amazon", "role": "SDE I Intern",
        "profile_url": "https://www.linkedin.com/in/first-d/", "name": "Divya Pillai",
        "headline": "SDE at Amazon", "degree": "1st", "tier": 1, "action": "dm", "status": "drafted",
        "dm_text": "Hi Divya, the AI draft.",
    }])
    lo.save_job_context(d, JOB)
    d.conn.close()


@pytest.fixture()
def dash(tmp_path):
    from jobautomation import dm_review
    db_path = str(tmp_path / "dash.db")
    _seed(db_path)
    srv = dm_review.make_server(db_path, port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    def _get(path):
        try:
            with urllib.request.urlopen(base + path, timeout=5) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def _post(path, payload=None):
        req = urllib.request.Request(base + path, data=json.dumps(payload or {}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    try:
        yield {"db_path": db_path, "get": _get, "post": _post, "mod": dm_review}
    finally:
        srv.shutdown()
        srv.server_close()


def test_dashboard_page_has_template_version_picker(dash):
    code, body = dash["get"]("/dm-review")
    assert code == 200
    assert "DM template version" in body
    assert "TEMPLATE_VERSIONS" in body and "__TEMPLATE_VERSIONS__" not in body
    for v in t.VERSIONS:
        assert v["key"] in body and v["label"].replace("<", "&lt;").replace(">", "&gt;") in body or v["label"] in body
    assert "sel.onchange" in body and "/template?version=" in body


def test_api_lists_versions_and_fills_one_for_a_row(dash):
    code, raw = dash["get"]("/api/dm-templates")
    assert code == 200
    data = json.loads(raw)
    assert [v["key"] for v in data["versions"]] == list(t.VERSION_KEYS)

    ready = json.loads(dash["get"]("/api/dashboard")[1])["ready"]
    rid = ready[0]["id"]
    code, raw = dash["get"](f"/api/dm/{rid}/template?version=full_cold")
    assert code == 200
    res = json.loads(raw)
    assert res["ok"] is True and res["key"] == "full_cold" and res["label"]
    text = res["text"]
    assert "Hi Divya, thanks for connecting!" in text
    assert "Job ID: 10627794" in text and "Job Link: https://atoz.amazon/jobs/job/10627794" in text
    assert "Full Name: Bhavesh Sabnani" in text and "bhavesh.sabnani2005@gmail.com" in text
    assert "Resume: https://bhaveshsabnani.tech" in text

    code, raw = dash["get"](f"/api/dm/{rid}/template?version=bogus")
    assert code == 400
    bad = json.loads(raw)
    assert bad["ok"] is False and bad["error"] == "unknown template version"

    code, raw = dash["get"]("/api/dm/99999/template?version=full_cold")
    assert code == 404 and json.loads(raw)["ok"] is False


def test_applying_a_template_saves_text_and_note(dash):
    ready = json.loads(dash["get"]("/api/dashboard")[1])["ready"]
    rid = ready[0]["id"]
    res = json.loads(dash["get"](f"/api/dm/{rid}/template?version=low_friction")[1])
    code, saved = dash["post"](f"/api/dm/{rid}/update",
                               {"dm_text": res["text"], "note": "tpl:low_friction"})
    assert code == 200 and saved["ok"] is True
    row = dash["mod"]._with_db(dash["db_path"], lambda db: lo.get_row(db, rid))
    assert row["dm_text"] == res["text"] and row["note"] == "tpl:low_friction"
    # the dashboard payload carries the saved text + note so the picker shows the applied version
    ready = json.loads(dash["get"]("/api/dashboard")[1])["ready"]
    item = [r for r in ready if r["id"] == rid][0]
    assert item["note"] == "tpl:low_friction" and item["dm_text"] == res["text"]
