"""Local DM review dashboard for LinkedIn referral outreach.

    jobauto dm-review            ->  http://127.0.0.1:8765/dm-review

Two lists:
  * Ready to Message       — accepted / 1st-degree people with an AI-written DM draft.
  * Sent Requests (Cannot DM Yet) — connection requests still pending. When someone accepts (you see it on
    your phone), click **Draft**: the row moves to accepted -> dm_drafting -> Ready to Message and the AI
    writes the DM in a background queue (clicking Draft / Regenerate again queues another version).

Nothing is ever typed into or sent from LinkedIn by this dashboard. Each ready row has:
  * **Copy & Open LinkedIn** — a fresh user click, so navigator.clipboard.writeText() succeeds; it copies
    the draft and opens the person's LinkedIn chat (compose URL from the saved profile URN, else their
    /in/<slug>/ profile) — just press Ctrl+V and Send yourself.
  * **Copy** — one-click copy without opening LinkedIn.
  * **↻ Regenerate** — queue a different-angle AI version (older queued jobs are discarded).
  * **Undo / Move back** — put a row back into Sent Requests if Draft was clicked by mistake.
  * **DM template version** picker — six ready LinkedIn DM versions (connection note, full cold DM with all
    referral details, low-friction ask, alumni, hiring manager/recruiter, gentle follow-up) rendered by
    dm_templates.py with this row's real details filled in (name, company, role, job id + link, email, phone,
    resume/portfolio links, JD-matched fit). Picking one fills the box and saves it; Copy / Copy & Open LinkedIn
    copy whatever is in the box.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import linkedin_outreach as lo

log = logging.getLogger("jobauto.dm_review")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_BATCH = 3

_OPEN_LOCK = threading.Lock()
_DRAFT_LOCK = threading.Lock()
_DRAFT_QUEUE: "queue.Queue[dict]" = queue.Queue()
_DRAFT_GEN: dict[tuple[str, int], int] = {}
_WORKER_STARTED = False


# ---------------------------------------------------------------------------
# data helpers (each request gets its own SQLite connection -> thread-safe)
# ---------------------------------------------------------------------------

def _with_db(db_path: str, fn):
    from .db import Database
    db = Database(db_path)
    try:
        return fn(db)
    finally:
        try:
            db.conn.close()
        except Exception:  # noqa: BLE001
            pass


def list_dms(db_path: str, statuses: tuple[str, ...] = ("drafted", "tab_opened"), limit: int = 100) -> list[dict]:
    """Legacy action='dm' drafts (kept for compatibility)."""
    return _with_db(db_path, lambda db: lo.dm_drafts(db, statuses=statuses, limit=limit))


def list_ready(db_path: str, limit: int = 200) -> list[dict]:
    return _with_db(db_path, lambda db: lo.ready_to_message(db, limit=limit))


def list_requests(db_path: str, limit: int = 300) -> list[dict]:
    return _with_db(db_path, lambda db: lo.sent_requests(db, limit=limit))


def list_drafting(db_path: str, limit: int = 100) -> list[dict]:
    return _with_db(db_path, lambda db: lo.drafting_rows(db, limit=limit))


def dashboard(db_path: str) -> dict:
    ready = list_ready(db_path)
    drafting = list_drafting(db_path)
    requests = list_requests(db_path)
    return {"ready": ready, "drafting": drafting, "requests": requests, "summary": summary(db_path)}


def summary(db_path: str) -> dict:
    def _q(db):
        lo._ensure_table(db)
        out = {"connect_sent": 0, "connect_skipped": 0, "dm_drafted": 0, "dm_tab_opened": 0, "dm_sent": 0,
               "dm_dismissed": 0, "dm_drafting": 0, "accepted": 0, "requests_pending": 0, "ready": 0}
        try:
            rows = db.conn.execute(
                "SELECT action, status, COUNT(*) AS n FROM linkedin_outreach GROUP BY action, status").fetchall()
            for r in rows:
                a, s, n = r["action"], r["status"], int(r["n"])
                if a == "connect" and s == "request_sent":
                    out["connect_sent"] += n
                    out["requests_pending"] += n
                elif a == "connect" and s == "skipped":
                    out["connect_skipped"] += n
                elif a == "connect" and s == "accepted":
                    out["accepted"] += n
                if s == "dm_drafting":
                    out["dm_drafting"] += n
                elif s in ("drafted", "dm_drafted"):
                    out["dm_drafted"] += n
                elif s == "tab_opened":
                    out["dm_tab_opened"] += n
                elif s == "sent":
                    out["dm_sent"] += n
                elif s == "dismissed":
                    out["dm_dismissed"] += n
            out["ready"] = int(db.conn.execute(
                "SELECT COUNT(*) FROM linkedin_outreach WHERE status IN ('drafted','dm_drafted','tab_opened') "
                "AND COALESCE(dm_text,'') != ''").fetchone()[0])
        except Exception as e:  # noqa: BLE001
            log.info("summary query failed: %s", e)
        return out
    return _with_db(db_path, _q)


def update_dm_text(db_path: str, dm_id: int, text: str) -> bool:
    return _with_db(db_path, lambda db: lo.update_row(db, dm_id, dm_text=text))


def update_dm_note(db_path: str, dm_id: int, note: str) -> bool:
    return _with_db(db_path, lambda db: lo.update_row(db, dm_id, note=note))


def set_dm_status(db_path: str, dm_id: int, status: str) -> bool:
    return _with_db(db_path, lambda db: lo.update_row(db, dm_id, status=status))


def template_versions() -> list[dict]:
    """The six LinkedIn DM template versions shown in the dashboard picker (key/label/hint)."""
    from . import dm_templates
    return [dict(v) for v in dm_templates.VERSIONS]


def template_for_row(db_path: str, dm_id: int, version: str) -> dict:
    """Render one DM template version for a row with every detail filled (name, company, role, job id/link,
    email, phone, resume/portfolio links, JD-matched fit summary). Read-only: the page decides to save it."""
    from . import dm_templates

    def _run(db):
        row = lo.get_row(db, dm_id)
        if not row:
            return {"ok": False, "error": "row not found"}
        job: dict = {}
        job_url = str(row.get("job_url") or "").strip()
        if job_url:
            try:
                job = lo.get_job_context(db, job_url) or {}   # cached only: never fetch the web on a click
            except Exception as e:  # noqa: BLE001
                log.info("job context lookup failed for %s (%s)", job_url, e)
                job = {}
        try:
            from .profile import load_profile
            profile = load_profile()
        except Exception as e:  # noqa: BLE001
            log.info("profile load failed for DM template (%s)", e)
            profile = {}
        try:
            res = dm_templates.render_version(version, row, job=job, profile=profile)
        except KeyError:
            return {"ok": False, "error": "unknown template version", "versions": dm_templates.VERSION_KEYS}
        res["ok"] = True
        res["row_id"] = int(dm_id)
        return res

    return _with_db(db_path, _run)


# ---------------------------------------------------------------------------
# AI draft queue: Draft click flips the row and queues generation (repeat clicks queue again)
# ---------------------------------------------------------------------------

def _ensure_worker() -> None:
    global _WORKER_STARTED
    with _DRAFT_LOCK:
        if _WORKER_STARTED:
            return
        _WORKER_STARTED = True
    threading.Thread(target=_draft_worker, name="dm-draft-worker", daemon=True).start()


def _draft_worker() -> None:
    while True:
        job = _DRAFT_QUEUE.get()
        try:
            _process_draft_job(job)
        except Exception:  # noqa: BLE001
            log.exception("draft job failed")
        finally:
            _DRAFT_QUEUE.task_done()


def _process_draft_job(job: dict) -> None:
    db_path = str(job["db_path"])
    row_id = int(job["row_id"])
    gen = int(job["gen"])
    angle = int(job.get("angle") or 0)
    key = (db_path, row_id)
    if _DRAFT_GEN.get(key) != gen:
        return                                    # superseded by a newer Draft click
    row = _with_db(db_path, lambda db: lo.get_row(db, row_id))
    if not row:
        return
    # Career-page context: the job link the user sent with /referal (cached in linkedin_jobs; fetched once if missing)
    job: dict = {}
    job_url = str(row.get("job_url") or "").strip()
    if job_url:
        try:
            job = _with_db(db_path, lambda db: lo.job_context_for(db, job_url)) or {}
        except Exception as e:  # noqa: BLE001
            log.info("career page context lookup failed for %s (%s)", job_url, e)
            job = {}
    company = str(row.get("company") or job.get("company") or "").strip()
    role = str(row.get("role") or job.get("role") or "").strip()
    extra_context = lo.job_dm_context(job) if job else ""
    text = ""
    try:
        from .config import load_settings
        settings = load_settings()
        text = lo.draft_dm_ai(settings, name=row.get("name") or "", company=company,
                              role=role, headline=row.get("headline") or "",
                              college=row.get("college") or "", angle=angle, previous=row.get("dm_text") or "",
                              extra_context=extra_context, purpose="referral")
    except Exception as e:  # noqa: BLE001
        log.info("AI DM draft failed (%s) — using template", e)
    if not text:
        rk = lo.classify_role_kind(role, extra_context, "")
        text = lo.draft_dm_text(row.get("name") or "", company, role, role_kind=rk, extra_context=extra_context)
    if _DRAFT_GEN.get(key) != gen:
        return                                    # a newer click arrived while the LLM was running
    compose = lo.compose_url_for(row)

    def _save(db):
        lo.update_row(db, row_id, dm_text=text, status="dm_drafted",
                      compose_url=compose if "messaging/compose" in compose else None,
                      note=f"ai:angle{angle}")
    _with_db(db_path, _save)


def queue_draft(db_path: str, row_id: int) -> dict:
    """Draft button: request_sent -> accepted -> dm_drafting, then enqueue AI generation.

    Can be clicked multiple times (also on an existing draft = regenerate): every click queues another job
    and only the latest one is applied.
    """
    _ensure_worker()

    def _flip(db):
        row = lo.get_row(db, row_id)
        if not row:
            return None
        if row.get("action") == "connect" and row.get("status") == "request_sent":
            lo.update_row(db, row_id, status="accepted")
        lo.update_row(db, row_id, status="dm_drafting")
        return lo.get_row(db, row_id)

    row = _with_db(db_path, _flip)
    if not row:
        return {"ok": False, "status": "not_found", "error": "row not found"}
    key = (db_path, int(row_id))
    with _DRAFT_LOCK:
        gen = int(_DRAFT_GEN.get(key, 0)) + 1
        _DRAFT_GEN[key] = gen
    _DRAFT_QUEUE.put({"db_path": db_path, "row_id": int(row_id), "gen": gen, "angle": gen - 1})
    return {"ok": True, "status": "dm_drafting", "queued": True, "gen": gen}


def undo_draft(db_path: str, row_id: int) -> dict:
    """Undo / Move back: put a row back into Sent Requests (invalidates any queued draft job)."""
    key = (db_path, int(row_id))
    with _DRAFT_LOCK:
        _DRAFT_GEN[key] = int(_DRAFT_GEN.get(key, 0)) + 1

    def _undo(db):
        row = lo.get_row(db, row_id)
        if not row:
            return None
        if row.get("action") == "connect":
            lo.update_row(db, row_id, status="request_sent", dm_text="", compose_url="", note="")
        else:
            lo.update_row(db, row_id, status="drafted" if (row.get("dm_text") or "").strip() else "dismissed")
        return lo.get_row(db, row_id)

    row = _with_db(db_path, _undo)
    return {"ok": bool(row), "status": (row or {}).get("status", "")}


def open_dm_tab(db_path: str, dm_id: int) -> dict:
    """Open ONE pre-filled chat tab for a draft and mark it tab_opened (legacy browser flow)."""
    def _run(db):
        row = lo.get_row(db, dm_id)
        if not row:
            return {"ok": False, "status": "not_found", "error": "draft not found"}
        cu = lo.compose_url_for(row)
        if "messaging/compose" not in cu:
            cu = ""
        res = lo.open_chat_tab(row.get("dm_text") or "", row.get("profile_url") or "", compose_url=cu)
        if res.get("ok"):
            lo.update_row(db, dm_id, status="tab_opened", compose_url=res.get("compose_url") or None)
        return res
    with _OPEN_LOCK:
        return _with_db(db_path, _run)


def open_batch(db_path: str, batch: int = DEFAULT_BATCH, ids: list[int] | None = None) -> list[dict]:
    """Open up to `batch` pre-filled chat tabs in ONE browser session (one by one, small pauses)."""
    batch = max(1, min(int(batch or DEFAULT_BATCH), 10))
    with _OPEN_LOCK:
        def _run(db):
            rows = [r for r in lo.ready_to_message(db, limit=200) if r.get("status") in ("drafted", "dm_drafted")]
            if ids:
                wanted = [int(i) for i in ids]
                rows = [r for r in rows if int(r["id"]) in wanted]
            rows = rows[:batch]
            out: list[dict] = []
            if not rows:
                return out
            page = None
            session = None
            try:
                from .autofill import browser as ab
                from .autofill.env import AutofillConfig
                session = ab.open_session(AutofillConfig.from_env())
                page = session.page
            except Exception as e:  # noqa: BLE001
                return [{"id": r["id"], "name": r["name"], "ok": False, "status": "browser_unavailable",
                         "error": str(e)} for r in rows]
            try:
                for i, r in enumerate(rows):
                    cu = lo.compose_url_for(r)
                    if "messaging/compose" not in cu:
                        cu = ""
                    res = lo.open_chat_tab(r.get("dm_text") or "", r.get("profile_url") or "",
                                           compose_url=cu, page=page)
                    if res.get("ok"):
                        lo.update_row(db, int(r["id"]), status="tab_opened", compose_url=res.get("compose_url") or None)
                    out.append({"id": r["id"], "name": r["name"], "ok": bool(res.get("ok")),
                                "status": res.get("status"), "error": res.get("error", "")})
                    if i < len(rows) - 1:
                        time.sleep(1.5)
            finally:
                try:
                    from .autofill import browser as ab
                    ab.close_session(session)   # CDP mode: only disconnects, Chrome stays open
                except Exception:  # noqa: BLE001
                    pass
            return out
        return _with_db(db_path, _run)


# ---------------------------------------------------------------------------
# HTML page
# ---------------------------------------------------------------------------

_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DM Review — JobAuto</title>
<style>
  :root { --bg:#0f1115; --card:#181b22; --line:#262a34; --txt:#e7e9ee; --muted:#9aa3b2; --accent:#4f8cff;
          --ok:#2ecc71; --warn:#f0b429; --danger:#ff5c5c; }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f4f5f8; --card:#ffffff; --line:#e2e5ec; --txt:#15181f; --muted:#5c6472; }
  }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--txt); font:14px/1.45 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif; }
  header { position:sticky; top:0; z-index:5; background:var(--bg); border-bottom:1px solid var(--line);
           padding:14px 20px; display:flex; flex-wrap:wrap; gap:10px; align-items:center; }
  h1 { font-size:17px; margin:0 10px 0 0; }
  h2 { font-size:14px; margin:0 0 10px; color:var(--muted); font-weight:600; letter-spacing:.2px; }
  .pill { border:1px solid var(--line); background:var(--card); border-radius:999px; padding:4px 10px; font-size:12px; color:var(--muted); }
  .pill b { color:var(--txt); }
  .spacer { flex:1; }
  button { font:inherit; border:1px solid var(--line); background:var(--card); color:var(--txt);
           border-radius:8px; padding:6px 11px; cursor:pointer; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }
  button.ok { border-color:var(--ok); color:var(--ok); }
  button.danger { border-color:var(--danger); color:var(--danger); }
  button.ghost { border-color:transparent; color:var(--muted); padding:6px 8px; }
  button:disabled { opacity:.5; cursor:default; }
  input[type=number] { width:52px; font:inherit; background:var(--card); color:var(--txt); border:1px solid var(--line); border-radius:8px; padding:5px 6px; }
  select { font:inherit; background:var(--card); color:var(--txt); border:1px solid var(--line); border-radius:8px; padding:5px 8px; max-width:340px; }
  .tplrow { display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; align-items:center; }
  .tplhint { font-size:12px; color:var(--muted); flex-basis:100%; }
  main { max-width:980px; margin:0 auto; padding:18px 16px 80px; display:flex; flex-direction:column; gap:22px; }
  section h2 .count { font-weight:400; }
  .list { display:flex; flex-direction:column; gap:12px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 16px; }
  .top { display:flex; gap:10px; align-items:baseline; flex-wrap:wrap; }
  .title { font-weight:800; font-size:16px; }
  .sub { margin-top:3px; display:flex; gap:8px; align-items:baseline; flex-wrap:wrap; }
  .sub a.job { color:var(--accent); font-size:12px; text-decoration:none; }
  .sub a.job:hover { text-decoration:underline; }
  .name { font-weight:700; font-size:15px; }
  .head { color:var(--muted); }
  .meta { color:var(--muted); font-size:12px; margin-left:auto; }
  .badge { font-size:11px; border-radius:999px; padding:2px 8px; border:1px solid var(--line); color:var(--muted); }
  .badge.dm_drafted, .badge.drafted { border-color:var(--warn); color:var(--warn); }
  .badge.tab_opened { border-color:var(--accent); color:var(--accent); }
  .badge.dm_drafting { border-color:var(--accent); color:var(--accent); }
  .badge.request_sent { border-color:var(--muted); }
  textarea { width:100%; min-height:118px; margin-top:10px; resize:vertical; background:var(--bg); color:var(--txt);
             border:1px solid var(--line); border-radius:8px; padding:10px; font:13px/1.5 inherit; }
  .actions { display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; align-items:center; }
  .msg { font-size:12px; color:var(--muted); }
  .msg.err { color:var(--danger); }
  .msg.ok { color:var(--ok); }
  .empty { color:var(--muted); padding:10px 2px; font-size:13px; }
  a { color:var(--accent); }
  .drafting { color:var(--accent); font-size:13px; margin-top:8px; }
  #toast { position:fixed; left:50%; bottom:26px; transform:translateX(-50%) translateY(20px); background:#111827;
           color:#fff; border:1px solid #374151; border-radius:10px; padding:10px 16px; font-size:13px;
           opacity:0; pointer-events:none; transition:opacity .18s, transform .18s; z-index:20; }
  #toast.show { opacity:1; transform:translateX(-50%) translateY(0); }
</style>
</head>
<body>
<header>
  <h1>📝 DM Review</h1>
  <span class="pill">Ready: <b id="c-ready">–</b></span>
  <span class="pill">Drafting: <b id="c-drafting">–</b></span>
  <span class="pill">Requests pending: <b id="c-requests">–</b></span>
  <span class="pill">Sent (you marked): <b id="c-sent">–</b></span>
  <span class="spacer"></span>
  <label class="msg">Open next <input type="number" id="batch" min="1" max="10" value="3"> drafts</label>
  <button id="btn-batch">Open tabs</button>
  <button id="btn-refresh" title="Refresh">↻ Refresh</button>
</header>
<main>
  <section id="sec-drafting" style="display:none">
    <h2>⏳ Drafting… <span class="count" id="n-drafting"></span></h2>
    <div class="list" id="list-drafting"></div>
  </section>
  <section id="sec-ready">
    <h2>✅ Ready to Message — your connections <span class="count" id="n-ready"></span></h2>
    <div class="list" id="list-ready"></div>
  </section>
  <section id="sec-requests">
    <h2>📨 Sent Requests — Cannot DM Yet <span class="count" id="n-requests"></span></h2>
    <div class="list" id="list-requests"></div>
  </section>
</main>
<div id="toast"></div>
<script>
const $ = (id) => document.getElementById(id);
const TEMPLATE_VERSIONS = __TEMPLATE_VERSIONS__;
let busy = false;
let dirty = false;   // a textarea was edited / a template was filled and not saved yet -> refresh() must not clobber it

async function api(path, opts) {
  const r = await fetch(path, Object.assign({headers: {'Content-Type': 'application/json'}}, opts || {}));
  return r.json();
}
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined && text !== null) e.textContent = text;
  return e;
}
let toastTimer = null;
function toast(text) {
  const t = $('toast');
  t.textContent = text;
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), 2600);
}
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch (e) {}
  try {
    const ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.focus(); ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch (e) { return false; }
}
function profileLink(d) {
  const a = el('a', '', 'LinkedIn profile');
  a.href = d.profile_url || '#'; a.target = '_blank'; a.rel = 'noopener';
  return a;
}
function openUrl(d) {
  return d.compose_url || d.profile_url || '#';
}

function cardHead(d, badgeCls, badgeText) {
  // Company name is the card title; the person's name + headline sit right below it.
  const c = el('div', 'card');
  const top = el('div', 'top');
  top.appendChild(el('span', 'title', d.company || '(unknown company)'));
  if (d.role) top.appendChild(el('span', 'head', d.role));
  top.appendChild(el('span', 'badge ' + badgeCls, badgeText));
  top.appendChild(el('span', 'meta', '#' + d.id));
  c.appendChild(top);
  const sub = el('div', 'sub');
  sub.appendChild(el('span', 'name', d.name || '(unknown)'));
  if (d.headline) sub.appendChild(el('span', 'head', d.headline));
  if (d.job_url) {
    const j = el('a', 'job', 'Career page');
    j.href = d.job_url; j.target = '_blank'; j.rel = 'noopener';
    sub.appendChild(j);
  }
  c.appendChild(sub);
  return c;
}

function readyCard(d) {
  const c = cardHead(d, d.status || '', d.status || '');
  const ta = el('textarea');
  ta.value = d.dm_text || '';
  ta.addEventListener('input', () => { dirty = true; });
  c.appendChild(ta);

  // LinkedIn DM template versions: pick one -> filled with this row's real details (name, company, role,
  // job id + link, email, phone, resume/portfolio links, JD-matched fit) -> saved -> Copy / Copy & Open LinkedIn.
  const tplRow = el('div', 'tplrow');
  tplRow.appendChild(el('label', 'msg', 'DM template version:'));
  const sel = el('select');
  sel.appendChild(el('option', '', '— choose a version (AI draft is in the box above) —')).value = '';
  TEMPLATE_VERSIONS.forEach(v => {
    const o = el('option', '', v.label);
    o.value = v.key;
    if ((d.note || '') === 'tpl:' + v.key) o.selected = true;
    sel.appendChild(o);
  });
  const tplHint = el('span', 'tplhint', '');
  const applied = TEMPLATE_VERSIONS.find(v => (d.note || '') === 'tpl:' + v.key);
  if (applied) tplHint.textContent = applied.hint || '';
  tplRow.append(sel, tplHint);
  c.appendChild(tplRow);

  const act = el('div', 'actions');
  const bCopyOpen = el('button', 'primary', 'Copy & Open LinkedIn');
  const bCopy = el('button', '', 'Copy');
  const bRegen = el('button', '', '↻ Regenerate');
  const bSave = el('button', '', 'Save text');
  const bSent = el('button', 'ok', 'Mark sent');
  const bDis = el('button', 'danger', 'Dismiss');
  const msg = el('span', 'msg', '');
  act.append(bCopyOpen, bCopy, bRegen, bSave, bSent, bDis, profileLink(d), msg);
  if (d.action === 'connect') {
    const bUndo = el('button', 'ghost', '↩ Undo / Move back');
    act.appendChild(bUndo);
    bUndo.onclick = async () => {
      await api('/api/dm/' + d.id + '/undo', {method: 'POST'});
      toast('Moved back to Sent Requests');
      refresh();
    };
  }
  c.appendChild(act);

  bCopyOpen.onclick = async () => {
    const ok = await copyText(ta.value);
    if (!ok) { msg.className = 'msg err'; msg.textContent = 'Copy failed — select the text and press Ctrl+C.'; return; }
    toast('Copied! Press Ctrl+V');
    window.open(openUrl(d), '_blank', 'noopener');
  };
  bCopy.onclick = async () => {
    const ok = await copyText(ta.value);
    if (ok) { toast('Copied! Press Ctrl+V'); msg.className = 'msg ok'; msg.textContent = 'Copied.'; }
    else { msg.className = 'msg err'; msg.textContent = 'Copy failed — select the text and press Ctrl+C.'; }
  };
  bRegen.onclick = async () => {
    bRegen.disabled = true;
    await api('/api/dm/' + d.id + '/draft', {method: 'POST'});
    toast('Queued a new AI draft…');
    refresh();
  };
  bSave.onclick = async () => {
    await api('/api/dm/' + d.id + '/update', {method: 'POST', body: JSON.stringify({dm_text: ta.value})});
    dirty = false;
    msg.className = 'msg ok'; msg.textContent = 'Saved.';
  };
  sel.onchange = async () => {
    const key = sel.value;
    if (!key) return;
    const r = await api('/api/dm/' + d.id + '/template?version=' + encodeURIComponent(key));
    if (!r.ok) { tplHint.textContent = 'Could not fill that version (' + (r.error || 'error') + ').'; return; }
    ta.value = r.text;
    await api('/api/dm/' + d.id + '/update', {method: 'POST', body: JSON.stringify({dm_text: r.text, note: 'tpl:' + key})});
    dirty = false;
    tplHint.textContent = r.hint || '';
    msg.className = 'msg ok'; msg.textContent = 'Template applied: ' + r.label + ' — edit if needed, then Copy or Copy & Open LinkedIn.';
    toast('Template filled: ' + r.label);
  };
  bSent.onclick = async () => {
    await api('/api/dm/' + d.id + '/update', {method: 'POST', body: JSON.stringify({status: 'sent'})});
    refresh();
  };
  bDis.onclick = async () => {
    await api('/api/dm/' + d.id + '/update', {method: 'POST', body: JSON.stringify({status: 'dismissed'})});
    refresh();
  };
  return c;
}

function draftingCard(d) {
  const c = cardHead(d, 'dm_drafting', 'drafting…');
  c.appendChild(el('div', 'drafting', 'AI is writing the DM… (you can queue another version)'));
  const act = el('div', 'actions');
  const bAgain = el('button', '', '↻ Queue another');
  const bUndo = el('button', 'ghost', '↩ Undo / Move back');
  act.append(bAgain, bUndo, profileLink(d));
  c.appendChild(act);
  bAgain.onclick = async () => {
    await api('/api/dm/' + d.id + '/draft', {method: 'POST'});
    toast('Queued another AI draft…');
    refresh();
  };
  bUndo.onclick = async () => {
    await api('/api/dm/' + d.id + '/undo', {method: 'POST'});
    refresh();
  };
  return c;
}

function requestCard(d) {
  const c = cardHead(d, 'request_sent', 'request sent');
  const act = el('div', 'actions');
  const bDraft = el('button', 'primary', '✍️ Draft');
  const msg = el('span', 'msg', 'Once they accepted (check on your phone), click Draft — the AI writes the DM.');
  act.append(bDraft, profileLink(d), msg);
  c.appendChild(act);
  bDraft.onclick = async () => {
    bDraft.disabled = true;
    const r = await api('/api/dm/' + d.id + '/draft', {method: 'POST'});
    if (r.ok) toast('Draft queued — AI is writing…');
    refresh();
  };
  return c;
}

function renderList(listId, items, makeCard, emptyText) {
  const box = $(listId);
  box.innerHTML = '';
  if (!items || !items.length) {
    if (emptyText) box.appendChild(el('div', 'empty', emptyText));
    return;
  }
  items.forEach(d => box.appendChild(makeCard(d)));
}

async function refresh() {
  const active = document.activeElement;
  if (active && active.tagName === 'TEXTAREA') return;   // don't clobber what you are editing
  if (dirty) return;                                      // keep filled template / unsaved edits on screen
  let data;
  try { data = await api('/api/dashboard'); } catch (e) { return; }
  const sum = data.summary || {};
  $('c-ready').textContent = sum.ready || 0;
  $('c-drafting').textContent = sum.dm_drafting || 0;
  $('c-requests').textContent = sum.requests_pending || 0;
  $('c-sent').textContent = sum.dm_sent || 0;
  $('n-ready').textContent = '(' + (data.ready || []).length + ')';
  $('n-drafting').textContent = '(' + (data.drafting || []).length + ')';
  $('n-requests').textContent = '(' + (data.requests || []).length + ')';
  $('sec-drafting').style.display = (data.drafting || []).length ? '' : 'none';
  renderList('list-drafting', data.drafting, draftingCard, '');
  renderList('list-ready', data.ready, readyCard,
             'No DM drafts ready yet. Click Draft on an accepted person under Sent Requests.');
  renderList('list-requests', data.requests, requestCard,
             'No pending connection requests. Run: jobauto linkedin-referral --apply (or /refer go <job-url> on Telegram).');
}

$('btn-refresh').onclick = refresh;
$('btn-batch').onclick = async () => {
  if (busy) return; busy = true; $('btn-batch').disabled = true;
  try {
    const r = await api('/api/open-batch', {method: 'POST', body: JSON.stringify({batch: parseInt($('batch').value || '3', 10)})});
    const ok = (r.results || []).filter(x => x.ok).length;
    toast('Opened ' + ok + ' pre-filled chat tab(s) in Chrome');
  } catch (e) { alert('Error: ' + e); }
  busy = false; $('btn-batch').disabled = false; refresh();
};
refresh();
setInterval(() => { if (!busy) refresh(); }, 2500);
</script>
</body>
</html>
"""


def _json_response(handler, payload: dict, code: int = 200) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def make_handler(db_path: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "JobAutoDMReview/2.0"

        def log_message(self, fmt, *args):  # quieter logging
            log.debug("%s - %s", self.address_string(), fmt % args)

        def _read_json(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b"{}"
                data = json.loads(raw.decode("utf-8") or "{}")
                return data if isinstance(data, dict) else {}
            except Exception:  # noqa: BLE001
                return {}

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path in ("/", "/dm-review", "/dm-review/"):
                body = _PAGE.replace("__TEMPLATE_VERSIONS__", json.dumps(template_versions())).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/dashboard":
                _json_response(self, dashboard(db_path))
                return
            if path == "/api/dms":
                qs = urllib.parse.parse_qs(parsed.query)
                status = (qs.get("status") or [""])[0].strip()
                if status in lo.DM_STATUSES:
                    items = _with_db(db_path, lambda db: [
                        lo._row_with_url(r) for r in db.conn.execute(
                            "SELECT * FROM linkedin_outreach WHERE status=? ORDER BY id DESC LIMIT 200",
                            (status,)).fetchall()])
                else:
                    items = list_ready(db_path)
                _json_response(self, {"items": items, "count": len(items)})
                return
            if path == "/api/requests":
                items = list_requests(db_path)
                _json_response(self, {"items": items, "count": len(items)})
                return
            if path == "/api/summary":
                _json_response(self, summary(db_path))
                return
            if path == "/api/dm-templates":
                items = template_versions()
                _json_response(self, {"versions": items, "count": len(items)})
                return
            parts = [p for p in path.split("/") if p]
            # /api/dm/<id>/template?version=<key>  -> one DM template version filled with the row's details
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "dm" and parts[3] == "template":
                try:
                    dm_id = int(parts[2])
                except ValueError:
                    _json_response(self, {"ok": False, "error": "bad id"}, code=400)
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                version = (qs.get("version") or [""])[0].strip()
                res = template_for_row(db_path, dm_id, version)
                code = 200 if res.get("ok") else (404 if res.get("error") == "row not found" else 400)
                _json_response(self, res, code=code)
                return
            if path == "/health":
                _json_response(self, {"ok": True})
                return
            self.send_error(404, "not found")

        def do_POST(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            data = self._read_json()
            if path == "/api/open-batch":
                batch = int(data.get("batch") or DEFAULT_BATCH)
                ids = data.get("ids") or None
                results = open_batch(db_path, batch=batch, ids=ids)
                _json_response(self, {"results": results})
                return
            parts = [p for p in path.split("/") if p]
            # /api/dm/<id>/<action>
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "dm":
                try:
                    dm_id = int(parts[2])
                except ValueError:
                    _json_response(self, {"ok": False, "error": "bad id"}, code=400)
                    return
                action = parts[3]
                if action == "open":
                    _json_response(self, open_dm_tab(db_path, dm_id))
                    return
                if action == "draft":
                    _json_response(self, queue_draft(db_path, dm_id))
                    return
                if action == "undo":
                    _json_response(self, undo_draft(db_path, dm_id))
                    return
                if action == "update":
                    ok = True
                    if "dm_text" in data:
                        ok = update_dm_text(db_path, dm_id, str(data.get("dm_text") or "")) and ok
                    if data.get("status"):
                        ok = set_dm_status(db_path, dm_id, str(data["status"])) and ok
                    if "note" in data:
                        ok = update_dm_note(db_path, dm_id, str(data.get("note") or "")) and ok
                    _json_response(self, {"ok": bool(ok)})
                    return
                _json_response(self, {"ok": False, "error": "unknown action"}, code=404)
                return
            self.send_error(404, "not found")

    return Handler


def requeue_orphaned_drafts(db_path: str) -> int:
    """Re-queue rows stuck in `dm_drafting` from a previous daemon run (the in-memory queue is lost on restart).

    This also regenerates old drafts with the current prompt + career-page context.
    """
    def _find(db):
        lo._ensure_table(db)
        rows = db.conn.execute("SELECT id FROM linkedin_outreach WHERE status='dm_drafting' ORDER BY id").fetchall()
        return [int(r["id"]) for r in rows]

    try:
        ids = _with_db(db_path, _find)
    except Exception as e:  # noqa: BLE001
        log.info("orphaned draft scan failed: %s", e)
        return 0
    n = 0
    for rid in ids:
        try:
            res = queue_draft(db_path, rid)
            if res.get("ok"):
                n += 1
        except Exception as e:  # noqa: BLE001
            log.info("requeue of orphaned draft #%s failed: %s", rid, e)
    if n:
        log.info("requeued %d orphaned dm_drafting row(s) with the latest code/career-page context", n)
    return n


def make_server(db_path: str, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, int(port)), make_handler(db_path))
    srv.daemon_threads = True
    try:
        requeue_orphaned_drafts(db_path)
    except Exception as e:  # noqa: BLE001
        log.info("orphaned draft requeue skipped: %s", e)
    return srv


def serve(db_path: str, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    _ensure_worker()
    srv = make_server(db_path, host, port)
    print(f"DM review dashboard: http://{host}:{port}/dm-review  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
