"""Referral DM review dashboard — stdlib only, loopback only (127.0.0.1).

GET  /dm-review            review page (editable drafts, lint badges, badges)
POST /api/save             {id, text}      -> re-lint + persist dm_draft
POST /api/mark-dm-sent     {id}            -> status=dm_sent (record; the Send click is yours)
POST /api/mark-accepted    {id}
POST /api/mark-skipped     {id}
POST /api/open-chat        {id}            -> open profile + pre-fill DM (assist; never sends)
POST /api/ref-more         {}              -> Get Next 25 (discovery)
POST /api/open-tabs        {}              -> open up to MAX_DM_TABS profiles with prefilled DMs
GET  /api/state            -> current state JSON

--demo seeds three synthetic [DEMO] drafts: nothing is written to the real DB.
Never exposes bindings beyond 127.0.0.1; no credentials are read or returned.
"""
from __future__ import annotations

import html
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .. import db as db_mod

log = logging.getLogger("jobauto.referrals.dashboard")

DEMO_ROWS = [
    {"id": -1, "campaign_id": 0, "full_name": "Asha Patel [DEMO]", "tier": "1_pec",
     "headline": "Software Engineer at Acme Corp · PEC University of Technology",
     "linkedin_url": "https://www.linkedin.com/in/demo-asha",
     "score_reason": "PEC alumnus • software • 2nd degree",
     "prior_campaign_touch_at": None, "dm_needs_human": 0, "has_existing_thread": 0,
     "dm_template_variant": "newly_accepted", "batch_number": 1, "is_existing_connection": 0,
     "status": "dm_drafted", "job_id": "2639579", "role_title": "Software Engineer",
     "job_url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x_R-2639579", "jd_excerpt": "JD 2639579 Software Engineer at Acme Corp",
     "dm_draft": ("Hi Asha, thanks for connecting! Fellow PEC Chandigarh student here (3rd-year B.Tech EE). "
                  "I'm applying for Software Engineer at Acme Corp (ID: 2639579): "
                  "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x_R-2639579.\n\n"
                  "Quick proof of my work: I built AssetFlow (https://github.com/BhaveshSab/assetflow), "
                  "a asset and maintenance ERP with 451 automated checks and 14 s row-verified S3 restore. "
                  "Portfolio: https://bhaveshsabnani.tech.\n\n"
                  "If it looks like a fit, would you be open to referring me? Happy to drop my PDF resume "
                  "right here. No worries if you're busy!")},
    {"id": -2, "campaign_id": 0, "full_name": "Vikram Rao [DEMO]", "tier": "0_connected_pec",
     "headline": "Backend Engineer at Acme Corp · PEC Chandigarh",
     "linkedin_url": "https://www.linkedin.com/in/demo-vikram",
     "score_reason": "1st-degree connection • PEC alumnus",
     "prior_campaign_touch_at": "2026-11-20T10:00:00Z", "dm_needs_human": 1, "has_existing_thread": 1,
     "dm_template_variant": "existing_connection", "batch_number": 0, "is_existing_connection": 1,
     "status": "dm_drafted", "job_id": "2639579", "role_title": "Software Engineer",
     "job_url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x_R-2639579", "jd_excerpt": "JD 2639579 Software Engineer at Acme Corp",
     "dm_draft": ("Hi Vikram, hope you're doing well! Fellow PEC Chandigarh student here (3rd-year B.Tech EE). "
                  "I'm applying for Software Engineer at Acme Corp (ID: 2639579): "
                  "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x_R-2639579.\n\n"
                  "Quick proof of my work: I built AssetFlow (https://github.com/BhaveshSab/assetflow), "
                  "a asset and maintenance ERP with 451 automated checks and 14 s row-verified S3 restore. "
                  "Portfolio: https://bhaveshsabnani.tech.\n\n"
                  "If it looks like a fit, would you be open to referring me? No worries if you're busy!")},
    {"id": -3, "campaign_id": 0, "full_name": "Priya Nair [DEMO]", "tier": "3_peer",
     "headline": "Engineer at Acme Corp",
     "linkedin_url": "https://www.linkedin.com/in/demo-priya",
     "score_reason": "peer engineer • software",
     "prior_campaign_touch_at": None, "dm_needs_human": 0, "has_existing_thread": 0,
     "dm_template_variant": "newly_accepted", "batch_number": 1, "is_existing_connection": 0,
     "status": "dm_drafted", "job_id": "2639579", "role_title": "Software Engineer",
     "job_url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x_R-2639579", "jd_excerpt": "JD 2639579 Software Engineer at Acme Corp",
     "dm_draft": ("Hi Priya, thanks for connecting! I'm a 3rd-year B.Tech EE student at PEC Chandigarh applying for "
                  "Software Engineer at Acme Corp (ID: 2639579): "
                  "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x_R-2639579.\n\n"
                  "Relevant work: I built AssetFlow (https://github.com/BhaveshSab/assetflow), "
                  "a asset and maintenance ERP with 451 automated checks and 14 s row-verified S3 restore. "
                  "Portfolio: https://bhaveshsabnani.tech.\n\n"
                  "If you have a minute and think I'm a fit, I'd really appreciate a referral. Happy to send my "
                  "resume PDF here. No worries if you're busy!")},
]

_CSS = """
:root { color-scheme: dark; }
body { margin: 0; background: #0b1220; color: #dbe4f3; font: 15px/1.5 -apple-system, 'Segoe UI', Roboto, sans-serif; }
header { padding: 18px 28px; border-bottom: 1px solid #1f2c47; display: flex; align-items: center; gap: 14px; position: sticky; top: 0; background: rgba(11,18,32,.92); backdrop-filter: blur(6px); z-index: 5; }
h1 { font-size: 19px; margin: 0; letter-spacing: .2px; }
.badge { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 11px; font-weight: 700; letter-spacing: .4px; margin-left: 6px; vertical-align: 2px; }
.tier-pec { background: #7c2d12; color: #fed7aa; }
.tier-conn { background: #1e3a8a; color: #bfdbfe; }
.tier-other { background: #3f3f46; color: #e4e4e7; }
.tier-peer { background: #27272a; color: #a1a1aa; }
.badge-warn { background: #7f1d1d; color: #fecaca; margin-left: 6px; }
.badge-prior { background: #713f12; color: #fde68a; margin-left: 6px; }
.badge-human { background: #581c87; color: #e9d5ff; margin-left: 6px; }
main { padding: 18px 28px 80px; max-width: 1060px; margin: 0 auto; }
section h2 { font-size: 13px; text-transform: uppercase; letter-spacing: 1.5px; color: #8ea6cf; border-bottom: 1px solid #1f2c47; padding-bottom: 6px; margin-top: 30px; }
.card { background: #111a2e; border: 1px solid #1f2c47; border-radius: 14px; padding: 16px 18px; margin: 14px 0; }
.card h3 { margin: 0 0 2px; font-size: 16px; }
.muted { color: #8ea6cf; font-size: 12px; margin: 2px 0 8px; }
.reason { color: #64748b; font-size: 11px; margin-bottom: 10px; font-family: ui-monospace, monospace; }
textarea { width: 100%; min-height: 150px; resize: vertical; background: #0b1220; color: #e2e8f0; border: 1px solid #27324f; border-radius: 10px; padding: 12px; font: 13px/1.55 ui-monospace, SFMono-Regular, monospace; box-sizing: border-box; }
textarea:focus { outline: 2px solid #3b82f6; border-color: transparent; }
.row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
button { cursor: pointer; border: 1px solid #27324f; background: #182242; color: #dbe4f3; border-radius: 9px; padding: 8px 13px; font-size: 13px; font-weight: 600; }
button:hover { border-color: #3b82f6; }
button.primary { background: #2563eb; border-color: #2563eb; color: #fff; }
button.good { background: #166534; border-color: #166534; }
button.subtle { background: transparent; }
.lint { margin-top: 8px; font-size: 12px; color: #fca5a5; font-family: ui-monospace, monospace; white-space: pre-wrap; }
.lint.clean { color: #86efac; }
.toast { position: fixed; bottom: 24px; left: 50%; transform: translateX(-50%); background: #1f2c47; border: 1px solid #3b82f6; padding: 10px 18px; border-radius: 10px; display: none; max-width: 720px; }
.meta { font-size: 12px; color: #8ea6cf; margin-left: auto; }
.words { font-size: 11px; color: #64748b; margin-top: 4px; font-family: ui-monospace, monospace; }
"""

_JS = """
async function post(url, body) {
  const r = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body || {})});
  return await r.json();
}
function toast(msg) { const t = document.getElementById('toast'); t.textContent = msg; t.style.display = 'block'; setTimeout(() => t.style.display = 'none', 5000); }
async function saveDraft(id) {
  const ta = document.getElementById('dm-' + id);
  const res = await post('/api/save', {id, text: ta.value});
  const lint = document.getElementById('lint-' + id);
  if (res.ok) { lint.textContent = res.lint || '✓ lint clean (re-checked)'; lint.className = 'lint' + (res.lint ? '' : ' clean'); toast('Saved to SQLite'); }
  else toast('Save failed: ' + (res.error || 'unknown'));
}
async function openChat(id) {
  const res = await post('/api/open-chat', {id});
  toast(res.message || (res.ok ? 'Opening LinkedIn chat — draft pre-filled; review and Send yourself' : ('Could not open: ' + (res.error || res.status))));
}
async function markSent(id) { const res = await post('/api/mark-dm-sent', {id}); toast(res.ok ? 'Marked DM Sent (record only — Send happens in LinkedIn)' : ('Error: ' + res.error)); if (res.ok) document.getElementById('card-' + id).style.opacity = .45; }
async function markAccepted(id) { const res = await post('/api/mark-accepted', {id}); toast(res.ok ? 'Marked Accepted — run ref-sync to draft their DM' : ('Error: ' + res.error)); if (res.ok) document.getElementById('card-' + id).style.opacity = .45; }
async function markSkipped(id) { const res = await post('/api/mark-skipped', {id}); toast(res.ok ? 'Skipped' : ('Error: ' + res.error)); if (res.ok) document.getElementById('card-' + id).style.display = 'none'; }
function copyText(id) {
  const ta = document.getElementById('dm-' + id);
  ta.select(); document.execCommand('copy');
  if (navigator.clipboard) navigator.clipboard.writeText(ta.value);
  toast('Copied — paste into the LinkedIn chat');
}
async function copyAndOpen(id) {
  const ta = document.getElementById('dm-' + id);
  ta.select(); document.execCommand('copy');
  if (navigator.clipboard) navigator.clipboard.writeText(ta.value);
  const res = await post('/api/open-chat', {id});
  toast(res.ok ? 'Copied + opening LinkedIn chat — review and Send yourself'
               : ('Copied; open failed: ' + (res.error || res.status)));
}
async function refMore() { const res = await post('/api/ref-more', {}); toast(res.message || (res.queued + ' queued (batch ' + res.batch_number + ')')); if (res.ok && !res.demo) setTimeout(() => location.reload(), 1200); }
async function openTabs() { const res = await post('/api/open-tabs', {}); toast(res.message || ('Opened ' + (res.opened || 0) + ' chat tab(s) — review and Send each yourself')); }
function countWords(id) { const ta = document.getElementById('dm-' + id); document.getElementById('words-' + id).textContent = (ta.value.trim().match(/\\S+/g) || []).length + ' words (target 65-110)'; }
"""


def _esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def _tier_badge(tier: str) -> str:
    t = str(tier or "")
    cls = {"1_pec": "tier-pec", "0_connected_pec": "tier-conn", "0_connected_other": "tier-conn",
           "2_other_college": "tier-other", "3_peer": "tier-peer"}.get(t, "tier-peer")
    label = {"1_pec": "PEC ALUMNUS", "0_connected_pec": "1ST-DEG · PEC", "0_connected_other": "1ST-DEGREE",
             "2_other_college": "OTHER COLLEGE", "3_peer": "PEER"}.get(t, t.upper())
    return f'<span class="badge {cls}">{_esc(label)}</span>'


def _badges(row: dict) -> str:
    out = []
    if row.get("prior_campaign_touch_at"):
        out.append(f'<span class="badge badge-prior">PRIOR CONTACT · {_esc(str(row["prior_campaign_touch_at"])[:10])}</span>')
    if row.get("has_existing_thread"):
        out.append('<span class="badge badge-warn">EXISTING THREAD — pre-fill paused</span>')
    if row.get("dm_needs_human"):
        out.append('<span class="badge badge-human">NEEDS HUMAN</span>')
    return " ".join(out)


def _card(row: dict, *, demo: bool) -> str:
    pid = int(row["id"])
    confirm = ' data-confirm="1"' if demo else ""
    return f"""
<div class="card" id="card-{pid}" data-id="{pid}">
  <h3><a href="{_esc(row['linkedin_url'])}" target="_blank" rel="noopener noreferrer" style="color:#93c5fd;text-decoration:none">{_esc(row['full_name'])}</a>
    {_tier_badge(row.get('tier'))}{_badges(row)}
  </h3>
  <div class="muted">{_esc(row.get('headline'))}</div>
  <div class="reason">{_esc(row.get('score_reason'))} · score {_esc(row.get('priority_score', 0))} · template {_esc(row.get('dm_template_variant'))}</div>
  <textarea id="dm-{pid}" oninput="countWords({pid})" spellcheck="false">{_esc(row.get('dm_draft'))}</textarea>
  <div class="words" id="words-{pid}">{len(str(row.get('dm_draft', '')).split())} words (target 65-110)</div>
  <div class="lint" id="lint-{pid}">{_esc(row.get('lint_note', ''))}</div>
  <div class="row"{confirm}>
    <button class="subtle" onclick="copyText({pid})">Copy DM</button>
    <button class="subtle" onclick="copyAndOpen({pid})">Copy &amp; Open</button>
    <button onclick="saveDraft({pid})">Save Edit</button>
    <button class="primary" onclick="openChat({pid})">Open LinkedIn Chat &amp; Pre-fill</button>
    <button class="good" onclick="markSent({pid})">Mark DM Sent</button>
    <button onclick="markAccepted({pid})">Mark Accepted</button>
    <button class="subtle" onclick="markSkipped({pid})">Skip</button>
  </div>
</div>"""


def render_review_html(state: dict) -> str:
    rows = state.get("rows") or []
    camp = state.get("campaign") or {}
    demo = bool(state.get("demo"))
    sections = [
        ("⚡ Fast-Track — 1st-degree connections", [r for r in rows if r.get("batch_number") == 0]),
        ("✉ Newly accepted — DM drafts", [r for r in rows if r.get("batch_number") != 0 and r.get("status") == "dm_drafted" and not r.get("is_existing_connection")]),
        ("🗂 Current batch (queued)", [r for r in rows if r.get("status") == "queued"]),
        ("✅ DM sent", [r for r in rows if r.get("status") == "dm_sent"]),
    ]
    body_sections = []
    for title, items in sections:
        if not items:
            continue
        body_sections.append(f"<section><h2>{_esc(title)} · {len(items)}</h2>"
                             + "".join(_card(r, demo=demo) for r in items) + "</section>")
    if not body_sections:
        body_sections.append("<section><h2>Nothing to review</h2><p class='muted'>Run <code>jobauto refer &lt;job_url&gt;</code> then <code>ref-more</code>, or <code>ref-sync</code> after a connection accepts.</p></section>")
    demo_banner = '<div style="background:#713f12;color:#fde68a;padding:8px 28px;font-size:13px">DEMO MODE — synthetic [DEMO] prospects; Save/Send actions are no-ops and nothing touches your database.</div>' if demo else ""
    camp_line = f"{_esc(camp.get('company_name'))} · {_esc(camp.get('role_title'))} · ID {_esc(camp.get('job_id'))}" if camp else "no campaign"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>JobAuto — Referral DM Review</title><style>{_CSS}</style></head>
<body>
{demo_banner}
<header>
  <h1>🤝 Referral DM Review</h1>
  <span class="badge tier-pec" style="margin-left:0">{_esc(str(camp.get('status', '')).upper() or '—')}</span>
  <span class="meta">{camp_line}<br>daily cap {state.get('daily_used', 0)}/{state.get('daily_cap', 12)} connects used today (IST)</span>
  <button class="primary" onclick="refMore()">Get Next 25</button>
  <button onclick="openTabs()">Open Next Batch of Chat Tabs (max 5)</button>
</header>
<main>
{''.join(body_sections)}
<p class="muted">Sending is always manual — every Send happens in LinkedIn by you. The pre-fill just types the draft into the composer.</p>
</main>
<div id="toast" class="toast"></div>
<script>{_JS}</script>
</body></html>"""


def _lint_text(profile: dict, text: str, row: dict) -> tuple[list, str]:
    """Re-lint an edited DM. Returns (errors, printable)."""
    try:
        from ..autofill.qa_writer import load_facts, lint_structured, facts_allow_urls
        facts = load_facts(profile)
        camp_url = str(row.get("job_url") or "")
        facts = facts_allow_urls(facts, [camp_url] if camp_url else [])
        context = " ".join(str(row.get(k) or "") for k in ("jd_excerpt", "job_url", "job_id", "role_title"))
        errs = lint_structured(text, facts=facts, jd_excerpt=context,
                               tier=("dm", 65, 115), question="referral dm",
                               job_title=str(row.get("role_title") or ""))
        hard = [e for e in errs if e.severity == "hard"]
        return hard, ("\n".join(e.message for e in hard) if hard else "")
    except Exception as e:  # noqa: BLE001
        return [], f"lint unavailable: {e}"


class DMReviewServer:
    """Threading HTTP server on 127.0.0.1. Bring your own actions for tests."""

    def __init__(self, *, cfg, db_factory, profile: dict | None = None,
                 campaign_id: int | None = None, demo: bool = False,
                 actions: dict | None = None, host: str = "127.0.0.1"):
        self.cfg = cfg
        self.db_factory = db_factory
        self.profile = profile if profile is not None else _safe_profile()
        self.campaign_id = campaign_id
        self.demo = demo
        self.actions = actions or {}
        self.host = host
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---------- state ----------
    def build_state(self) -> dict:
        if self.demo:
            return {"demo": True, "campaign": {"company_name": "Acme Corp [DEMO]", "role_title": "Software Engineer",
                                               "job_id": "2639579", "status": "active"},
                    "rows": [dict(r) for r in DEMO_ROWS], "daily_used": 0, "daily_cap": self.cfg.daily_connect_cap}
        db = self.db_factory()
        try:
            from . import services
            camp, err = services.campaign_or_error(db, self.campaign_id)
            if camp is None:
                return {"demo": False, "campaign": {}, "rows": [], "error": err,
                        "daily_used": 0, "daily_cap": self.cfg.daily_connect_cap}
            rows = db_mod.ref_prospects(db, int(camp["id"]),
                                        statuses=["queued", "dm_drafted", "dm_sent", "requested"])
            camp_d = dict(camp)
            out_rows = []
            for r in rows:
                d = dict(r)
                d["job_url"] = camp_d.get("job_url", "")
                d["role_title"] = camp_d.get("role_title", "")
                d["job_id"] = camp_d.get("job_id", "")
                d["jd_excerpt"] = camp_d.get("jd_excerpt", "")
                if d.get("dm_needs_human"):
                    d["lint_note"] = "kept after rewrite attempts — human review required before sending"
                out_rows.append(d)
            cap = services.daily_cap_status(db, self.cfg)
            return {"demo": False, "campaign": camp_d, "rows": out_rows,
                    "daily_used": cap["used"], "daily_cap": cap["cap"]}
        finally:
            try:
                db.close()
            except Exception:
                pass

    # ---------- actions ----------
    def _do_save(self, body: dict) -> dict:
        pid = int(body.get("id") or 0)
        text = str(body.get("text") or "")
        if self.demo:
            hard, printed = _lint_text(self.profile, text,
                                       {"job_url": "https://demo.example/job_R-2639579", "job_id": "2639579",
                                        "jd_excerpt": "JD 2639579 Software Engineer at Acme Corp",
                                        "role_title": "Software Engineer"})
            return {"ok": True, "demo": True, "lint": printed}
        if pid <= 0:
            return {"ok": False, "error": "bad prospect id"}
        db = self.db_factory()
        try:
            row = db_mod.ref_prospect(db, pid)
            if row is None:
                return {"ok": False, "error": f"prospect {pid} not found"}
            camp = db_mod.ref_get_campaign(db, row["campaign_id"])
            r = dict(row)
            r["job_url"] = camp["job_url"] if camp else ""
            r["role_title"] = camp["role_title"] if camp else ""
            r["jd_excerpt"] = camp["jd_excerpt"] if camp else ""
            hard, printed = _lint_text(self.profile, text, r)
            from . import services
            db_mod.ref_update_prospect(db, pid, dm_draft=text, dm_needs_human=1 if hard else 0)
            db_mod.ref_log_action(db, "dm_edit_saved", prospect_id=pid, campaign_id=r["campaign_id"])
            return {"ok": True, "lint": printed}
        finally:
            try:
                db.close()
            except Exception:
                pass

    def _do_mark(self, body: dict, kind: str) -> dict:
        pid = int(body.get("id") or 0)
        if self.demo:
            return {"ok": True, "demo": True}
        from . import services
        db = self.db_factory()
        try:
            if kind == "dm_sent":
                return services.mark_dm_sent(db, pid)
            if kind == "accepted":
                return services.mark_accepted(db, pid)
            if kind == "skipped":
                return services.mark_skipped(db, pid)
            return {"ok": False, "error": f"unknown action {kind}"}
        finally:
            try:
                db.close()
            except Exception:
                pass

    def _action_open_chat(self, body: dict) -> dict:
        pid = int(body.get("id") or 0)
        if self.demo:
            return {"ok": True, "demo": True, "message": "DEMO — would open LinkedIn chat and pre-fill the draft"}
        fn = self.actions.get("open_chat")
        if fn is not None:
            return fn(pid)
        return {"ok": False, "error": "open-chat is not wired in this process (run `jobauto ref-review --open-tabs` in your terminal)"}

    def _action_open_tabs(self, body: dict) -> dict:
        if self.demo:
            return {"ok": True, "demo": True, "opened": 3, "message": "DEMO — would open 3 chat tabs (max 5)"}
        fn = self.actions.get("open_tabs")
        if fn is not None:
            return fn(int(self.cfg.max_dm_tabs))
        return {"ok": False, "error": "open-tabs is not wired in this process (run `jobauto ref-review --open-tabs`)"}

    def _action_ref_more(self, body: dict) -> dict:
        if self.demo:
            return {"ok": True, "demo": True, "queued": 25, "batch_number": 2,
                    "message": "DEMO — would fetch the next 25 prospects"}
        fn = self.actions.get("ref_more")
        if fn is not None:
            out = fn()
            if out.get("ok"):
                n = out.get("queued", 0) + out.get("promoted", 0)
                out.setdefault("message", f"Queued {n} prospect(s) — batch {out.get('batch_number')}")
            else:
                out.setdefault("message", out.get("error", "discovery failed"))
            return out
        return {"ok": False, "error": "ref-more is not wired in this process (run `jobauto ref-more`)"}

    # ---------- server ----------
    def start(self) -> None:
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: A003
                log.info("dm-review %s - %s", self.address_string(), fmt % args)

            def _send_json(self, obj, status=200):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, text: str, status=200):
                body = text.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> dict:
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8"))
                    return data if isinstance(data, dict) else {}
                except Exception:
                    return {}

            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path in ("/", "/dm-review"):
                    self._send_html(render_review_html(server.build_state()))
                    return
                if parsed.path == "/api/state":
                    self._send_json(server.build_state())
                    return
                if parsed.path == "/healthz":
                    self._send_json({"ok": True})
                    return
                self._send_json({"ok": False, "error": "not found"}, status=404)

            def do_POST(self):  # noqa: N802
                parsed = urlparse(self.path)
                body = self._read_json()
                routes = {
                    "/api/save": lambda: server._do_save(body),
                    "/api/mark-dm-sent": lambda: server._do_mark(body, "dm_sent"),
                    "/api/mark-accepted": lambda: server._do_mark(body, "accepted"),
                    "/api/mark-skipped": lambda: server._do_mark(body, "skipped"),
                    "/api/open-chat": lambda: server._action_open_chat(body),
                    "/api/ref-more": lambda: server._action_ref_more(body),
                    "/api/open-tabs": lambda: server._action_open_tabs(body),
                }
                fn = routes.get(parsed.path)
                if fn is None:
                    self._send_json({"ok": False, "error": "not found"}, status=404)
                    return
                try:
                    self._send_json(fn())
                except Exception as e:  # noqa: BLE001
                    log.exception("dm-review action %s failed", parsed.path)
                    self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}, status=500)

        self._httpd = ThreadingHTTPServer((self.host, int(self.cfg.review_port)), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="dm-review", daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        port = self._httpd.server_address[1] if self._httpd else self.cfg.review_port
        return f"http://127.0.0.1:{port}/dm-review"

    def serve_forever(self) -> None:
        self.start()
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        if self._httpd:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None


def _safe_profile() -> dict:
    try:
        from ..profile import load_profile
        return load_profile() or {}
    except Exception:
        return {}
