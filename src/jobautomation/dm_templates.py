"""Six ready-to-send LinkedIn DM template versions, auto-filled with the candidate's real details.

Used by the DM review dashboard (http://127.0.0.1:8765/dm-review): every "Ready to Message" card has a
"DM template version" picker (see dm_review.py) so the user can choose which version to copy and send.
Nothing here sends anything — it only renders text.

Versions (keys are stable; the dashboard picker and tests rely on them):
  connect_note    - connection request note (LinkedIn's 300-char limit)
  full_cold       - full cold DM with every referral detail upfront (best after they accept)
  low_friction    - short ask that works with busy engineers
  alumni          - alumni / shared-background DM
  hiring_manager  - hiring manager / recruiter DM (not a referral ask)
  followup        - gentle 4-5 day follow-up

Every placeholder is filled from the outreach row (name, company, role, job link, college), the cached career
page (linkedin_jobs: role/title/excerpt -> job id + JD-matched fit) and config/profile.yaml (name, email,
phone, portfolio, GitHub, stack). No [Placeholders] are left behind.
"""
from __future__ import annotations

import re
import urllib.parse

CONNECT_NOTE_MAX = 300

VERSIONS: tuple[dict, ...] = (
    {"key": "connect_note", "label": "Connection request note (<=300 chars)",
     "hint": "Attach as the invite note when you send a new connection request."},
    {"key": "full_cold", "label": "Full cold DM (all details upfront)",
     "hint": "Best after they accept — gives every referral detail in one place."},
    {"key": "low_friction", "label": "Low-friction DM (short ask)",
     "hint": "Short ask that works well with busy engineers."},
    {"key": "alumni", "label": "Alumni / shared-background DM",
     "hint": "Use when their profile shows the same college (auto-filled with PEC Chandigarh)."},
    {"key": "hiring_manager", "label": "Hiring manager / recruiter DM",
     "hint": "Not a referral ask — use only after you've applied via the careers portal."},
    {"key": "followup", "label": "Gentle follow-up (4-5 days later)",
     "hint": "Send once, 4-5 days after the first DM, if there's no reply."},
)
VERSION_KEYS = tuple(v["key"] for v in VERSIONS)
_VERSION_BY_KEY = {v["key"]: v for v in VERSIONS}

# ---------------------------------------------------------------------------
# job id / team / role-kind derivation
# ---------------------------------------------------------------------------
_JOB_ID_QUERY_KEYS = {"jobid", "job_id", "job", "jid", "gh_jid", "id", "req", "reqid", "requisition",
                      "requisitionid", "posting_id", "postingid", "position", "positionid", "opening"}
_JOB_ID_TEXT_RX = re.compile(
    r"\b(?:job|position|posting|requisition|req|opening)\s*(?:id|no\.?|number|#)\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9_-]{1,24})",
    re.I)
_JOB_ID_PATH_RX = re.compile(
    r"/(?:jobs?|positions?|openings?|postings?|vacanc(?:y|ies)|requisitions?|o|r)/([A-Za-z0-9_-]*\d{3,}[A-Za-z0-9_-]*)",
    re.I)
_JOB_ID_DIGITS_RX = re.compile(r"/(\d{4,})(?:/|$|[?#])")
_JOB_ID_TOKEN_RX = re.compile(r"\b([A-Z]{1,3}-?\d{3,})\b")


def extract_job_id(*texts) -> str:
    """Pull the job / requisition id out of a career-page URL, the cached job title/excerpt or the row role."""
    for raw in texts:
        s = str(raw or "").strip()
        if not s:
            continue
        # 1) explicit label in text ("Job ID: 12345", "Requisition ID: R-12345")
        m = _JOB_ID_TEXT_RX.search(s)
        if m:
            return m.group(1).strip("-_")
        # 2) query parameter on the URL (?jobId=12345, ?gh_jid=98765)
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(s).query)
        except Exception:  # noqa: BLE001
            q = {}
        for k, vals in q.items():
            if k.lower() in _JOB_ID_QUERY_KEYS and vals and re.search(r"\d", vals[0]):
                return vals[0].strip()
        # 3) path segment (/jobs/10627794, /job/10627794, /o/12345, /r/12345)
        m = _JOB_ID_PATH_RX.search(s)
        if m:
            return m.group(1).strip("-_")
        m = _JOB_ID_DIGITS_RX.search(s)
        if m:
            return m.group(1)
        # 4) bare requisition token (R-12345, JR1234)
        m = _JOB_ID_TOKEN_RX.search(s)
        if m:
            return m.group(1)
    return ""


_TEAM_RULES = (
    (r"\b(recruit|talent|hiring|people|human resources|\bhr\b)\b", "recruiting"),
    (r"\b(data|analytics|machine learning|\bml\b|\bai\b)\b", "data"),
    (r"\bproduct manager|\bproduct\b", "product"),
    (r"\b(design|ux|ui design)\b", "design"),
    (r"\b(front[- ]?end|\bui\b|react)\b", "frontend"),
    (r"\b(back[- ]?end|\bapi\b|server|node|java|python)\b", "backend"),
    (r"\b(devops|sre|infra(?:structure)?|platform|cloud)\b", "platform"),
)


def team_for(*texts) -> str:
    """Rough team label from the person's headline / role (e.g. 'SDE at Amazon' -> 'engineering')."""
    hay = " ".join(_clean(t) for t in texts if t).lower()
    for rx, team in _TEAM_RULES:
        if re.search(rx, hay):
            return team
    return "engineering"


# Role kinds are matched in this order: explicit AI / DevOps / Full-stack wording wins before the broad
# frontend/backend keywords (so "Full Stack Engineer (React/Node)" stays full-stack, not frontend).
_ROLE_KINDS = (
    ("ai", r"\b(ai|ml|llm|rag|mcp|agent(?:ic)?|genai|prompt|data scien(?:ce|tist)|machine learning|deep learning)\b"),
    ("devops", r"\b(devops|sre|site reliability|infra(?:structure)?|platform engineer|cloud|aws|terraform|"
               r"kubernetes|k8s)\b"),
    ("fullstack", r"\b(full[- ]?stack|software (?:engineer|development|developer)|software engineer|"
                  r"\bsde\b|\bswe\b|member of technical staff|programmer)\b"),
    ("frontend", r"\b(front[- ]?end|react|next\.?js|ui engineer|web developer|typescript)\b"),
    ("backend", r"\b(back[- ]?end|\bapi\b|server|node(?:\.?js)?|nestjs|postgres(?:ql)?|database|java|golang|"
                r"python)\b"),
)
DEFAULT_KIND = "fullstack"

# Grounded, verified content per role kind (same facts as config/profile.yaml resume_facts).
_FIT: dict[str, dict] = {
    "ai": {
        "stack": "Python, FastAPI, RAG and MCP",
        "highlight": "built AuditLens, a FastAPI audit platform with pgvector RAG, verbatim citations and 17 "
                     "prompt-injection test cases that keep wrong non-refusals at 0",
        "bullets": [
            "AuditLens: FastAPI + pgvector RAG with verbatim citations and MCP read-only tools, plus 17 "
            "prompt-injection test cases that keep wrong non-refusals at 0.",
            "VendorBridge: Node.js + PostgreSQL double-entry ledger with row locks so a replayed Stripe webhook "
            "can't double-credit an invoice; 692 automated checks cover it.",
        ],
    },
    "devops": {
        "stack": "AWS, Terraform, Docker and GitHub Actions",
        "highlight": "set up Terraform-provisioned AWS infrastructure with a 14 s row-verified S3 restore and "
                     "automatic rollback on failed deploys",
        "bullets": [
            "AssetFlow: Terraform provisions EC2, S3 and IAM, with a 14 s row-verified S3 restore and failed "
            "deploys rolling back automatically in 48 s.",
            "AssetFlow: 451 automated checks in a 12-job GitHub Actions CI pipeline, with 18 Prometheus alert "
            "rules and Grafana dashboards.",
        ],
    },
    "frontend": {
        "stack": "React, TypeScript and Next.js",
        "highlight": "built a React 19 front end with 23 routes and route-level code splitting, plus a 17-view "
                     "React.lazy app with 128 Testing Library tests",
        "bullets": [
            "AssetFlow: React + TypeScript front end with 17 React.lazy views, a 146 kB first load and 128 "
            "Testing Library tests.",
            "VendorBridge: React 19 single-page app with 23 routes and route-level code splitting over a "
            "Node.js/PostgreSQL API covered by 692 automated checks.",
        ],
    },
    "backend": {
        "stack": "Node.js/NestJS, PostgreSQL and Redis",
        "highlight": "built a PostgreSQL double-entry ledger with row locks so concurrent payments can't "
                     "double-post, with 692 automated checks covering it",
        "bullets": [
            "VendorBridge: Node.js + PostgreSQL double-entry ledger with row locks so concurrent payments can't "
            "corrupt balances; 692 automated checks cover it.",
            "AssetFlow: NestJS + PostgreSQL ERP with a transactional outbox and row locks that stop conflicting "
            "allocations; 451 automated checks.",
        ],
    },
    "fullstack": {
        "stack": "TypeScript, Node/NestJS, PostgreSQL and React",
        "highlight": "built a Node.js + PostgreSQL ledger ERP with a React 19 front end and 692 automated checks "
                     "covering it",
        "bullets": [
            "VendorBridge: Node.js/Express + PostgreSQL + React 19 ERP with a row-locked double-entry ledger; "
            "692 automated checks cover it.",
            "AssetFlow: NestJS + PostgreSQL backend with Terraform on AWS EC2 and a 14 s row-verified S3 "
            "restore, covered by 451 automated checks.",
        ],
    },
}


def _kind_match(hay: str) -> str | None:
    for kind, rx in _ROLE_KINDS:
        if re.search(rx, hay):
            return kind
    return None


def role_kind_for(*texts) -> str:
    hay = " ".join(_clean(t) for t in texts if t).lower()
    return _kind_match(hay) or DEFAULT_KIND


# ---------------------------------------------------------------------------
# value helpers
# ---------------------------------------------------------------------------

def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _first_name(name: str) -> str:
    n = _clean(name)
    if not n:
        return "there"
    tok = n.split()[0].strip(".,")
    if len(tok) < 2 or tok.lower() in ("mr", "mr.", "ms", "ms.", "dr", "dr.", "mrs", "mrs."):
        return n
    return tok


def _contact(profile: dict | None) -> dict:
    auto = (profile or {}).get("autofill") or {}
    ident = auto.get("identity") or {}
    edu = auto.get("education") or {}
    university = _clean(edu.get("university")) or "Punjab Engineering College (PEC), Chandigarh"
    if "pec" in university.lower() or "punjab engineering" in university.lower():
        college_short = "PEC Chandigarh"
    else:
        college_short = university
    return {
        "full_name": _clean(ident.get("full_name")) or "Bhavesh Sabnani",
        "email": _clean(ident.get("email")),
        "phone": _clean(ident.get("phone")),
        "portfolio": _clean(ident.get("portfolio_url")) or "https://bhaveshsabnani.tech",
        "github": _clean(ident.get("github_url")) or "https://github.com/BhaveshSab",
        "university": university,
        "college_short": college_short,
    }


def template_vars(row: dict, job: dict | None = None, profile: dict | None = None) -> dict:
    """All values needed to fill the six templates from the outreach row + cached career page + profile."""
    row = dict(row or {})
    job = dict(job or {})
    contact = _contact(profile)

    company = _clean(row.get("company")) or _clean(job.get("company")) or "the company"
    role = _clean(row.get("role")) or _clean(job.get("role")) or _clean(job.get("title")) or "internship"
    job_url = _clean(row.get("job_url")) or _clean(job.get("job_url"))
    job_id = extract_job_id(row.get("job_id"), job.get("job_id"), job.get("title"), job.get("excerpt"),
                            job_url, row.get("role"))
    job_link = job_url or "(careers page link not saved in this row)"

    role_hay = " ".join([_clean(job.get("title")), role]).lower()
    # The role/title decides the fit. Only a role with NO area signal at all ("Intern", "Summer Intern")
    # falls back to the JD excerpt — an explicit "SDE I Intern" must not flip to DevOps just because the
    # Amazon JD excerpt mentions AWS.
    kind = _kind_match(role_hay)
    if not kind and job.get("excerpt"):
        kind = _kind_match(_clean(job.get("excerpt")).lower())
    kind = kind or DEFAULT_KIND
    fit = _FIT[kind]

    stack = fit["stack"]
    highlight = fit["highlight"]
    bullets = list(fit["bullets"])

    resume_line = f"{contact['portfolio']} | GitHub: {contact['github']}"
    return {
        "first": _first_name(row.get("name") or ""),
        "team": team_for(row.get("headline"), role),
        "company": company,
        "role": role,
        "job_id": job_id,
        "job_id_txt": f" (Job ID: {job_id})" if job_id else "",
        "job_link": job_link,
        "full_name": contact["full_name"],
        "email": contact["email"],
        "phone": contact["phone"],
        "portfolio": contact["portfolio"],
        "github": contact["github"],
        "resume_line": resume_line,
        "college_short": contact["college_short"],
        "stack": stack,
        "highlight": highlight,
        "background": f"hands-on project experience in {stack}",
        "bullets": bullets,
        "fit_summary": f"I work mainly in {stack}. Most recently I {highlight}.",
        "role_kind": kind,
    }


# ---------------------------------------------------------------------------
# the six versions
# ---------------------------------------------------------------------------

def _tpl_connect_note(v: dict) -> str:
    full = (f"Hi {v['first']}, saw you're on the {v['team']} team at {v['company']}. I'm interested in the "
            f"{v['role']} opening{v['job_id_txt']} and would appreciate connecting — happy to share my resume "
            f"and a brief note on fit if you're open to referring. Thanks!")
    if len(full) <= CONNECT_NOTE_MAX:
        return full
    short = (f"Hi {v['first']}, saw you're on the {v['team']} team at {v['company']}. I'm interested in the "
             f"{v['role']} opening{v['job_id_txt']} and would appreciate connecting — happy to share my resume "
             f"if you're open to referring. Thanks!")
    if len(short) <= CONNECT_NOTE_MAX:
        return short
    return short[: CONNECT_NOTE_MAX - 1].rstrip() + "…"


def _tpl_full_cold(v: dict) -> str:
    lines = [
        f"Hi {v['first']}, thanks for connecting!",
        "",
        f"I'm applying for the {v['role']} role at {v['company']} and wanted to ask if you'd be open to referring me.",
        "",
        "Here are the details if it's convenient:",
        f"- Role: {v['role']}",
    ]
    if v["job_id"]:
        lines.append(f"- Job ID: {v['job_id']}")
    lines.append(f"- Job Link: {v['job_link']}")
    lines.append(f"- Full Name: {v['full_name']}")
    if v["email"]:
        lines.append(f"- Email: {v['email']}")
    if v["phone"]:
        lines.append(f"- Phone: {v['phone']}")
    lines += [
        f"- Resume: {v['resume_line']}",
        f"- Fit summary: {v['fit_summary']}",
        "",
        "Totally understand if you're busy or don't refer folks you haven't worked with — thanks either way!",
    ]
    return "\n".join(lines)


def _tpl_low_friction(v: dict) -> str:
    return (f"Hi {v['first']}, quick question — I'm looking at the {v['role']} opening at {v['company']}"
            f"{v['job_id_txt']}.\n\n"
            f"My background is mainly {v['stack']}, and I recently {v['highlight']}.\n\n"
            "Would you be comfortable putting in a referral if I send over my resume and details? "
            "No worries at all if not.")


def _tpl_alumni(v: dict) -> str:
    lines = [
        f"Hi {v['first']}, fellow {v['college_short']} alum here — hope you're doing well!",
        "",
        f"I came across the {v['role']} role at {v['company']}{v['job_id_txt']} and noticed you're working there. "
        f"I have {v['background']}, most recently {v['highlight']}.",
        "",
        "If you're open to referring, here's everything in one place:",
    ]
    if v["job_id"]:
        lines.append(f"- Job ID & Link: {v['job_id']} | {v['job_link']}")
    else:
        lines.append(f"- Job Link: {v['job_link']}")
    lines.append(f"- Name & Email: {v['full_name']}" + (f" | {v['email']}" if v["email"] else ""))
    lines.append(f"- Resume: {v['resume_line']}")
    lines += [
        "",
        "Happy to send a quick blurb tailored to the referral form too. Thanks!",
    ]
    return "\n".join(lines)


def _tpl_hiring_manager(v: dict) -> str:
    lines = [
        f"Hi {v['first']}, I saw your team is hiring for {v['role']}{v['job_id_txt']} at {v['company']}.",
        "",
        f"I've already submitted my application via the careers portal ({v['job_link']}). Quick context on fit:",
    ]
    lines += [f"- {b}" for b in v["bullets"]]
    lines += [
        "",
        f"Resume: {v['portfolio']} | GitHub: {v['github']}",
        "",
        "Would be glad to chat if the team is still reviewing profiles. Thanks for your time!",
    ]
    return "\n".join(lines)


def _tpl_followup(v: dict) -> str:
    return (f"Hi {v['first']}, just bumping this in case it got buried — still very interested in the "
            f"{v['role']} role{v['job_id_txt']} at {v['company']}. Happy to resend my resume or any details "
            "if you're open to referring, and no worries if the timing doesn't work!")


_RENDERERS = {
    "connect_note": _tpl_connect_note,
    "full_cold": _tpl_full_cold,
    "low_friction": _tpl_low_friction,
    "alumni": _tpl_alumni,
    "hiring_manager": _tpl_hiring_manager,
    "followup": _tpl_followup,
}


def render_version(version: str, row: dict, job: dict | None = None, profile: dict | None = None) -> dict:
    """Render ONE template version with every placeholder filled. Raises KeyError for an unknown version."""
    key = str(version or "").strip()
    if key not in _RENDERERS:
        raise KeyError(key)
    v = template_vars(row, job=job, profile=profile)
    meta = _VERSION_BY_KEY[key]
    return {"key": key, "label": meta["label"], "hint": meta["hint"], "text": _RENDERERS[key](v)}


def render_all(row: dict, job: dict | None = None, profile: dict | None = None) -> list[dict]:
    """All six versions rendered for one outreach row (in VERSIONS order)."""
    return [render_version(k, row, job=job, profile=profile) for k in VERSION_KEYS]
