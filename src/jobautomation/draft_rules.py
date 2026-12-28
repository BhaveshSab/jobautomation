"""Deterministic draft post-processing shared by the drafter and `jobauto regenerate-drafts`.

Every rule from the outreach upgrade spec that can be enforced without an LLM lives here:
  * mandatory intro line
  * no company-summary opener (deterministic fallback to the role opener)
  * clean project-named link block (2 repos + portfolio, no GitHub profile line, demo policy)
  * named-recipient greeting (Hi Shravan, not Hi team,)
  * strict two-line sign-off (Thanks, / Bhavesh Sabnani)
  * recipient-role-aware closer rotation (routing CTA for non-engineering / broad exec inboxes)
  * resume-share line in cold emails that do not attach a PDF
  * copy/casing cleanup (CueBolt, SPA, E2E, 106 Chromium E2E checks, 14 s row-verified S3 restore)
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# role-aware intro line (AI / frontend / full-stack / backend / ... picked from the company + role)
# ---------------------------------------------------------------------------

ROLE_PHRASES: dict[str, str] = {
    "ai": "AI",
    "ml": "machine learning",
    "frontend": "frontend",
    "backend": "backend",
    "fullstack": "full-stack",
    "software": "software engineering",
    "data": "data",
    "mobile": "mobile",
    "devops": "DevOps",
}
DEFAULT_ROLE_KIND = "software"
INTRO_PREFIX = "I'm a 3rd-year EE student at PEC Chandigarh looking for a remote "
INTRO_TEMPLATE = INTRO_PREFIX + "{role} internship."
# Legacy constant kept for callers/tests that expect the old backend wording; new drafts use intro_line(kind).
INTRO_LINE = INTRO_TEMPLATE.format(role=ROLE_PHRASES["backend"])
# Validation pattern: canonical prefix + any role phrase + "internship." (never hard-coded to backend).
INTRO_RX = re.compile(re.escape(INTRO_PREFIX) + r"[A-Za-z][A-Za-z/ +\-]{0,30} internship\.", re.I)
# Looser pattern used when replacing an older/variant intro sentence already in the model output.
_ANY_INTRO_RX = re.compile(
    r"I(?:'m| am) a (?:3rd|third)[- ]year[^.\n]{0,70}looking for a remote[^.\n]{0,50}internship\.", re.I)

# (weight, regex) signals; role-title hits weigh 3x, job post / raw text 1x, company site text 0.5x.
_ROLE_SIGNALS: dict[str, list[tuple[float, re.Pattern]]] = {
    "ai": [
        (6.0, re.compile(
            r"\b(?:generative ai|gen ?ai|artificial intelligence|machine learning|deep learning|"
            r"ai engineer|ai intern|ai developer|ai/ml|ml engineer|ml intern|ai agent|agentic|"
            r"ai backend|ai frontend|ai software|ai (?:product|platform|startup|company)|"
            r"llms?|large language models?|rag|nlp|computer vision|data scien(?:ce|tist))\b", re.I)),
        (4.0, re.compile(
            r"\b(?:pytorch|tensorflow|langchain|llamaindex|pgvector|vector (?:db|database|store|search)|"
            r"embeddings?|fine-?tun(?:e|ing)|prompt engineering|hugging ?face|transformers|openai|"
            r"anthropic|gemini|inference|evals?|mcp|agents?)\b", re.I)),
        (2.0, re.compile(r"\b(?:ai|ml)\b", re.I)),
    ],
    "fullstack": [
        (7.0, re.compile(
            r"\b(?:full[- ]?stack|fullstack|mern|mean[- ]stack|full[- ]stack (?:developer|engineer|intern))\b", re.I)),
    ],
    "frontend": [
        (6.0, re.compile(
            r"\b(?:frontend|front[- ]end|front end|react(?:\.?js)?|next\.?js|vue(?:\.?js)?|angular|svelte|"
            r"tailwind|ui (?:engineer|developer|intern)|web developer|web frontend)\b", re.I)),
        (3.0, re.compile(
            r"\b(?:typescript|javascript|css3?|html5?|redux|webpack|vite|accessibility|wai-aria|"
            r"storybook|responsive ui)\b", re.I)),
    ],
    "backend": [
        (6.0, re.compile(
            r"\b(?:backend|back[- ]end|back end|backend (?:developer|engineer|intern)|api engineer|"
            r"server[- ]side)\b", re.I)),
        (3.0, re.compile(
            r"\b(?:node\.?js|express(?:\.?js)?|nest\.?js|django|flask|fastapi|spring boot|golang|"
            r"ruby on rails|postgres(?:ql)?|mysql|mongodb|redis|graphql|microservices?|rest apis?|"
            r"sql|message queues?|kafka|bullmq)\b", re.I)),
    ],
    "data": [
        (6.0, re.compile(
            r"\b(?:data engineer|data analyst|data analytics|data science intern|data intern|"
            r"business intelligence|analytics intern|bi developer)\b", re.I)),
        (3.0, re.compile(
            r"\b(?:etl|data pipelines?|snowflake|databricks|spark|airflow|pandas|power ?bi|tableau|"
            r"sql dashboards?)\b", re.I)),
    ],
    "mobile": [
        (6.0, re.compile(
            r"\b(?:android|ios|mobile (?:app|developer|engineer|intern)|react native|flutter|swift|kotlin)\b", re.I)),
    ],
    "devops": [
        (6.0, re.compile(
            r"\b(?:devops|sre|site reliability|platform engineer(?:ing)?|infrastructure engineer|"
            r"cloud engineer|cloud intern)\b", re.I)),
        (3.0, re.compile(
            r"\b(?:kubernetes|k8s|docker|terraform|ansible|aws|azure|gcp|ci/cd|jenkins|linux)\b", re.I)),
    ],
    "software": [
        (4.0, re.compile(
            r"\b(?:software engineer|software developer|software intern|sde|swe|programmer|"
            r"application developer|software engineering)\b", re.I)),
        (2.0, re.compile(r"\b(?:software|developer|engineering intern|computer science|sde intern)\b", re.I)),
    ],
}

_AI_COMPANY_RX = re.compile(
    r"\b(?:artificial intelligence|generative ai|gen ?ai|ai[- ]powered|ai platform|ai startup|ai agents?|"
    r"llms?|machine learning|deep learning|computer vision|nlp|ai infrastructure|ai products?)\b", re.I)
_ROLE_ORDER = ("ai", "fullstack", "frontend", "backend", "data", "mobile", "devops", "software")


def _role_scores(role_title: str = "", raw_text: str = "", company_text: str = "") -> dict[str, float]:
    title = role_title or ""
    raw = (raw_text or "")[:6000]
    site = (company_text or "")[:3000]
    scores: dict[str, float] = {}
    for kind, signals in _ROLE_SIGNALS.items():
        s = 0.0
        for w, rx in signals:
            if title and rx.search(title):
                s += w * 3.0
            if raw and rx.search(raw):
                s += w * 1.0
            if site and rx.search(site):
                s += w * 0.5
        scores[kind] = s
    return scores


def role_probabilities(role_title: str = "", raw_text: str = "", company_text: str = "") -> dict[str, float]:
    """Probability-like distribution over the intern role kind this company is most likely to hire for.

    Deterministic keyword model: role-title hits weigh 3x, the job post 1x, company-site text 0.5x.
    Returns a normalised distribution over ROLE_PHRASES (light smoothing keeps every kind possible).
    """
    scores = _role_scores(role_title, raw_text, company_text)
    smoothed = {k: v + 0.05 for k, v in scores.items()}
    total = sum(smoothed.values()) or 1.0
    return {k: round(v / total, 4) for k, v in smoothed.items()}


def _strong_ai_company(company_text: str) -> bool:
    txt = company_text or ""
    hits = _AI_COMPANY_RX.findall(txt)
    if len(hits) >= 2:
        return True
    low = txt.lower()
    return any(k in low for k in ("artificial intelligence", "generative ai", "ai startup", "ai-powered", "ai platform"))


def classify_role_kind(role_title: str = "", raw_text: str = "", company_text: str = "") -> str:
    """Pick the most likely intern role kind for this company/role (never hard-coded to backend)."""
    scores = _role_scores(role_title, raw_text, company_text)
    if max(scores.values(), default=0.0) <= 0.0:
        return DEFAULT_ROLE_KIND
    title = role_title or ""
    raw = (raw_text or "")[:6000]
    site = (company_text or "")[:3000]

    def _key(kind: str):
        t_hit = sum(w for w, rx in _ROLE_SIGNALS.get(kind, []) if title and rx.search(title))
        raw_hit = sum(w for w, rx in _ROLE_SIGNALS.get(kind, []) if raw and rx.search(raw))
        site_hit = sum(w for w, rx in _ROLE_SIGNALS.get(kind, []) if site and rx.search(site))
        return (scores.get(kind, 0.0), t_hit, raw_hit, site_hit, -_ROLE_ORDER.index(kind))

    best = max(_ROLE_ORDER, key=_key)
    # Generic "software engineer" at an AI company -> the company most likely hires AI interns.
    if best == "software" and _strong_ai_company(company_text):
        title_hits_other = any(
            any(rx.search(title) for _w, rx in _ROLE_SIGNALS.get(k, []))
            for k in ("frontend", "backend", "fullstack", "mobile", "data", "devops")
        )
        if not title_hits_other:
            return "ai"
    return best


def intro_line(role_kind: str = "") -> str:
    """Canonical intro sentence for the chosen role kind (defaults to neutral software engineering)."""
    kind = (role_kind or "").strip().lower()
    if kind not in ROLE_PHRASES:
        kind = DEFAULT_ROLE_KIND
    return INTRO_TEMPLATE.format(role=ROLE_PHRASES[kind])


def has_valid_intro(text: str) -> bool:
    """True when the body contains the mandatory role-aware intro sentence."""
    return bool(INTRO_RX.search(text or ""))


RESUME_SHARE_LINE = "Happy to send my resume PDF if you're open to a chat."
# Cold-email template (requested by Bhavesh): every cold email opens with the "following your work" line, tells
# each project as "Recently, I worked on X, which taught me how to Y.", closes with the internship + attached
# resume line, and always attaches the tailored resume PDF.
COLD_OPENING_PREFIX = "I've been following your work at"
COLD_OPENING_RX = re.compile(r"^\s*I(?:'ve| have) been following (?:your|the|[\w&.'-]+'s?) work\b", re.I)
COLD_INTERNSHIP_LINE = ("I'm looking for an internship where I can grow and contribute to a team doing meaningful work. "
                        "I've attached my resume. Happy to share more if this feels like a fit.")
PROJECT_STORY_TEMPLATE = "Recently, I worked on {project}, which taught me how to {lesson}."
_COLD_INTERNSHIP_LINE_RX = re.compile(
    r"I(?:'m| am) looking for an internship where I can grow and contribute[^.\n]*\.?|"
    r"I(?:'ve| have) attached my resume[,.;]?\s*happy to share more[^.\n]*\.?|"
    r"happy to share more if this feels like a fit\.?", re.I)
PORTFOLIO_URL = "https://bhaveshsabnani.tech"
GITHUB_PROFILE_URL = "https://github.com/BhaveshSab"
SIGN_OFF_LINES = ("Thanks,", "Bhavesh Sabnani")
SIGN_OFF_BLOCK = "Thanks,\nBhavesh Sabnani"

ROLE_INBOX_PREFIXES = {
    "info", "hr", "hrd", "careers", "career", "jobs", "job", "team", "hello", "support", "admin",
    "contact", "sales", "marketing", "office", "recruiting", "recruitment", "talent", "hiring", "apply",
    "resumes", "resume", "press", "billing", "finance", "legal", "partnerships", "growth", "noreply",
    "no-reply", "donotreply", "do-not-reply", "accounts", "account", "enquiries", "enquiry", "query",
    "queries", "help", "people", "business", "bd", "ops", "operations", "founders", "founder",
    "connect", "community", "general", "mail", "inquiries", "work",
}

_NON_ENG_ROLE_RX = re.compile(
    r"\b(strategic accounts?|account management|sales|partnerships?|marketing|growth|"
    r"human resources|\bhr\b|\bhrd\b|recruit(?:er|ing|ment)?|talent|legal|finance|financial|accounting|"
    r"demand generation|customer success|customer support|business development|\bbd\b|operations|\bops\b|"
    r"communications?|content|brand|people ops|administration|procurement|supply chain|investor relations)\b",
    re.I)
_EXEC_ROLE_RX = re.compile(
    r"\b(ceo|cto|coo|cfo|founder|co-?founder|chief|president|vice president|\bvp\b|head of|director|"
    r"owner|managing partner|general manager|\bgm\b|partner)\b", re.I)
_TECH_ROLE_RX = re.compile(
    r"\b(engineer(?:ing)?|developer|software|technical|technology|data scientist|data engineer|"
    r"machine learning|\bml\b|\bai\b|product|platform|infrastructure|devops|architect|programmer|"
    r"research|science|scientist|computer|backend|frontend|full[- ]?stack|cto)\b", re.I)

_TEAM_PATTERNS = [
    ("strategic accounts", re.compile(r"strategic accounts?", re.I)),
    ("demand generation", re.compile(r"demand generation", re.I)),
    ("customer success", re.compile(r"customer success", re.I)),
    ("business development", re.compile(r"business development", re.I)),
    ("partnerships", re.compile(r"partnerships?", re.I)),
    ("marketing", re.compile(r"marketing|growth|brand|content", re.I)),
    ("recruiting", re.compile(r"recruit|talent|human resources|\bhr\b|people", re.I)),
    ("sales", re.compile(r"\bsales\b", re.I)),
    ("legal", re.compile(r"\blegal\b", re.I)),
    ("finance", re.compile(r"\bfinance\b|financial|accounting", re.I)),
    ("operations", re.compile(r"operations|\bops\b|supply chain|procurement", re.I)),
    ("communications", re.compile(r"communications?", re.I)),
    ("support", re.compile(r"support|success", re.I)),
]

# ---------------------------------------------------------------------------
# recipient / greeting helpers
# ---------------------------------------------------------------------------


_ROLE_LOCAL_RX = re.compile(
    r"^(?:[a-z]{2})?(?:info|support|team|sales|jobs?|careers?|hr|hrd|admin|contact|hello|help|"
    r"enquiries|inquiries|office|recruit(?:ing|ment)?|talent|hiring|apply|mail|billing|finance|legal)$")


def is_role_inbox(email: str) -> bool:
    local = (email or "").strip().lower().split("@")[0]
    if not local:
        return False
    first = re.split(r"[._+\-]", local)[0]
    return local in ROLE_INBOX_PREFIXES or first in ROLE_INBOX_PREFIXES or bool(_ROLE_LOCAL_RX.match(first))


# HR / recruiter / hiring-team mailboxes: these are valid EXTRA recipients (2nd contact) and are also
# the preferred fallback when no founder/CTO email can be found.
HR_INBOX_PREFIXES = {
    "hr", "hrd", "careers", "career", "jobs", "job", "recruiting", "recruitment", "talent",
    "hiring", "people", "apply", "resume", "resumes", "work", "placement", "placements",
}
_HR_LOCAL_RX = re.compile(
    r"^(?:[a-z]{2})?(?:hr|hrd|careers?|jobs?|recruit(?:ing|ment)?|talent|hiring|people|apply|"
    r"resumes?|placements?)\d*$")


def is_hr_inbox(email: str) -> bool:
    """True for hr@ / careers@ / jobs@ / talent@ / recruiting@ / hiring@ / people@ / apply@ style mailboxes."""
    local = (email or "").strip().lower().split("@")[0]
    if not local:
        return False
    first = re.split(r"[._+\-]", local)[0]
    if first in HR_INBOX_PREFIXES or re.sub(r"\d+$", "", first) in HR_INBOX_PREFIXES:
        return True
    return bool(_HR_LOCAL_RX.match(first))


_HR_ROLE_RX = re.compile(
    r"\b(hr|hrd|human resources|recruit(?:er|ing|ment)?|talent|people ops|people operations|"
    r"hiring manager|staffing|placements?)\b", re.I)


def is_hr_role(role: str) -> bool:
    """True when a job title / role string is an HR, recruiter, talent or hiring-manager role."""
    return bool(_HR_ROLE_RX.search(str(role or "")))


_FREE_MAIL_DOMAINS = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com",
                      "live.com", "protonmail.com", "proton.me", "icloud.com", "rediffmail.com"}


def first_name_from_email(email: str) -> str:
    addr = (email or "").strip().lower()
    local = addr.split("@")[0]
    if not local or is_role_inbox(email):
        return ""
    first = re.split(r"[._+\-]", local)[0]
    if not re.fullmatch(r"[a-z]{2,20}", first):
        return ""
    if first in ROLE_INBOX_PREFIXES:
        return ""
    # free-mail local parts are often brand/company handles ("bytebyteworkshop@gmail.com"), not people
    domain = addr.split("@")[1] if "@" in addr else ""
    if domain in _FREE_MAIL_DOMAINS and len(first) > 12:
        return ""
    return first.capitalize()


def recipient_kind(role: str) -> str:
    """'non_engineering' | 'exec' | 'technical' | 'unknown'."""
    r = (role or "").strip()
    if not r or r.lower() in ("unknown", "generic", "?"):
        return "unknown"
    if _NON_ENG_ROLE_RX.search(r):
        return "non_engineering"
    if _EXEC_ROLE_RX.search(r) and not _TECH_ROLE_RX.search(r):
        return "exec"
    if _TECH_ROLE_RX.search(r) or re.search(r"\b(cto|founder|co-?founder)\b", r, re.I):
        return "technical"
    return "unknown"


def team_label(role: str) -> str:
    for label, rx in _TEAM_PATTERNS:
        if rx.search(role or ""):
            return label
    return "your team"


def greeting_first_name(lead) -> str:
    first = str(getattr(lead, "contact_first", "") or "").strip()
    if not first:
        name = str(getattr(lead, "contact_name", "") or "").strip()
        if name and name.lower() not in ("?", "unknown", "team"):
            first = name.split(" ")[0]
    email = str(getattr(lead, "contact_email", "") or "")
    if not first:
        first = first_name_from_email(email)
    if not first or first.lower() in ("?", "unknown", "team", "careers", "jobs", "hiring", "hr", "info",
                                      "admin", "support", "hello", "contact", "recruiting", "talent"):
        return ""
    return first


def greeting_line(lead) -> str:
    first = greeting_first_name(lead)
    return f"Hi {first}," if first else "Hi team,"


# ---------------------------------------------------------------------------
# closers (recipient-role aware, rotated)
# ---------------------------------------------------------------------------

_CLOSER_TASKS = {
    "ai": "AI/ML",
    "ml": "ML",
    "frontend": "frontend",
    "backend": "backend or infra",
    "fullstack": "full-stack",
    "software": "software",
    "data": "data",
    "mobile": "mobile",
    "devops": "DevOps",
}


def _tech_closers(role_kind: str = "") -> list[tuple[str, str]]:
    """Role-aware technical closers (same five rotating shapes, task noun follows the company's hiring role)."""
    kind = (role_kind or "").strip().lower()
    task = _CLOSER_TASKS.get(kind, _CLOSER_TASKS["software"])
    return [
        ("tech_take_scoped", f"Happy to take a small, well-scoped {task} task off your plate as a remote intern."),
        ("tech_pick_up", f"I'd be glad to pick up one concrete {task} task and run with it."),
        ("tech_start_there", f"If there's a small {task} task you'd like a hand with, I can start there."),
        ("tech_dig_in", "Happy to dig into one specific issue on your stack and show my work."),
        ("tech_first_project", "If this lines up, I'd love to hear what a small first project could look like."),
    ]


# Backend-default closers kept for backward compatibility with older callers.
_TECH_CLOSERS = _tech_closers("backend")


def closer_options(kind: str, role: str = "", role_kind: str = "") -> list[tuple[str, str]]:
    task = _CLOSER_TASKS.get((role_kind or "").strip().lower(), _CLOSER_TASKS["software"])
    if kind == "non_engineering":
        team = team_label(role)
        return [
            ("noneng_point", f"Since you're in {team}, could you point me to who owns the {task} intern role, or forward my resume?"),
            ("noneng_owner", f"Since you're on the {team} side, could you point me to the {task} intern hiring owner, or forward my resume?"),
            ("noneng_forward", f"I know this sits outside {team}, so could you forward my resume to whoever owns the {task} intern role?"),
        ]
    if kind == "exec":
        return [
            ("exec_point", f"Happy to take a small, well-scoped {task} task as a remote intern. If that sits with another team, pointing me there works too."),
            ("exec_team", f"I'd be glad to take on a small {task} task as a remote intern. If someone else owns that area, pointing me there works too."),
            ("exec_owner", f"If there's a small {task} task I could own as a remote intern, I'd love to help. If another team owns it, pointing me there works too."),
        ]
    return _tech_closers(role_kind)


def pick_closer(kind: str, idx: int, history: set[str] | list[str] | tuple[str, ...] = (), role: str = "",
                role_kind: str = "") -> tuple[str, str]:
    opts = closer_options(kind, role, role_kind=role_kind)
    hist = set(history or ())
    for k in range(len(opts)):
        key, text = opts[(idx + k) % len(opts)]
        if key not in hist:
            return key, text
    return opts[idx % len(opts)]


_TASK_RX = (r"(?:backend|back-end|frontend|front-end|full[- ]stack|ai(?:/ml)?|ml|machine learning|data|mobile|"
            r"devops|infra(?:structure)?|software)")
_CLOSER_PATTERNS = [
    re.compile(r"[^.\n]*\boff your plate\b[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*happy to take something scoped[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*could you point me to who owns[^.\n]*\.?", re.I),
    re.compile(rf"[^.\n]*point me to the {_TASK_RX}[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*forward my resume to whoever owns[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*if that sits with another team[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*pointing me there works too[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*if someone else owns that area[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*if another team owns it[^.\n]*\.?", re.I),
    re.compile(rf"[^.\n]*i'd be glad to pick up one concrete {_TASK_RX}[^.\n]*\.?", re.I),
    re.compile(rf"[^.\n]*if there's a small {_TASK_RX}[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*happy to dig into one specific issue[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*if this lines up, i'd love to hear what a small first project[^.\n]*\.?", re.I),
    re.compile(rf"[^.\n]*happy to take a small, well-scoped {_TASK_RX}[^.\n]*\.?", re.I),
    re.compile(rf"[^.\n]*i'd be glad to take on a small {_TASK_RX}[^.\n]*\.?", re.I),
    re.compile(rf"[^.\n]*if there's a small {_TASK_RX} task i could own[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*since you're in [^.\n]*forward my resume[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*since you're on the [^.\n]*forward my resume[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*open to a (?:quick )?(?:chat|call)[^.\n]*\.?", re.I),
]

_APP_PITCH_RX = re.compile(
    r"off your plate|open to a (?:quick )?chat|happy to (?:share|send) (?:my |over my )?(?:resume|cv)|"
    r"(?:send|share) (?:over |you )?my (?:resume|cv)(?: pdf)? (?:if|on reply|when)|"
    r"would you (?:like|want) me to send (?:my |over my )?(?:resume|cv)", re.I)

_RESUME_OFFER_RX = re.compile(
    r"(?:happy to|glad to|i can|i could|i'd be happy to|would you like me to|let me know if you(?:'d| would) like)"
    r"[^.\n]{0,60}\b(?:resume|cv)\b[^.\n]{0,60}\.?|"
    r"\b(?:resume|cv)\b[^.\n]{0,40}\b(?:on reply|if useful|if you(?:'d| would) like|available on request)\b[^.\n]*\.?",
    re.I)

_ATTACH_RX = re.compile(
    r"(?:attach(?:ed|ing)?|enclos(?:ed|ing)?)[^.\n]{0,40}\b(?:cv|resume|r[eé]sum[eé])\b[^.\n]*\.?|"
    r"\b(?:my\s+)?(?:cv|resume|r[eé]sum[eé])\b[^.\n]{0,25}\b(?:is|are)\s+(?:attached|enclosed)\b[^.\n]*\.?",
    re.I)


def extract_closer(text: str) -> str:
    """Key of the closer used in a body (matches known closer variants), else a short key of the last sentence."""
    low = (text or "").lower()
    all_opts = [opt for k in ROLE_PHRASES for opt in _tech_closers(k)]
    all_opts += closer_options("non_engineering") + closer_options("exec")
    for kind_opts in (all_opts,):
        for key, phrase in kind_opts:
            probe = phrase.lower().split(".")[0][:45]
            if probe and probe in low:
                return key
    # generic fallback: last sentence before sign-off / resume line / links
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln in ("Thanks,", "Bhavesh Sabnani", "Bhavesh") or ln.startswith("http") or "https://" in ln:
            continue
        if ln == RESUME_SHARE_LINE or ln.lower().startswith("my cv is attached"):
            continue
        sents = [s for s in re.split(r"(?<=[.!?])\s+", ln) if s]
        if sents:
            words = re.findall(r"[a-z0-9']+", sents[-1].lower())[:6]
            return " ".join(words) if len(words) >= 2 else ""
    return ""


# ---------------------------------------------------------------------------
# company summary opener detection
# ---------------------------------------------------------------------------

_COMPANY_VERB_RX = re.compile(
    r"^\s*(?:(?:the company)|they|this company)\s+(?:sells|builds|offers|provides|is a|is the|"
    r"helps teams|powers|supplies|enables)\b", re.I)
_GENERIC_COMPANY_VERB_RX = re.compile(
    r"^\s*(?:[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,4})\s+(?:sells|builds|offers|provides|is a|is the|"
    r"helps teams|powers|supplies|enables)\b")
_PROJECT_NAMES_RX = re.compile(r"\b(AssetFlow|VendorBridge|AuditLens|CueBolt)\b", re.I)
_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "your", "you", "our", "are", "was",
    "were", "will", "would", "can", "could", "should", "about", "they", "them", "their", "what",
    "when", "where", "which", "who", "why", "how", "not", "but", "its", "have", "has", "had", "been",
    "being", "does", "did", "doing", "make", "made", "more", "most", "some", "any", "all", "than",
    "then", "there", "here", "also", "just", "like", "over", "such", "very", "into", "onto", "per",
}


def _content_words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) >= 3 and w not in _STOPWORDS]


def _shingles(words: list[str], n: int = 3) -> set[tuple]:
    return {tuple(words[i:i + n]) for i in range(0, max(0, len(words) - n + 1))}


def is_company_summary_opener(sentence: str, company: str = "", company_text: str = "") -> bool:
    s = (sentence or "").strip()
    if not s:
        return False
    if _PROJECT_NAMES_RX.search(s):
        return False
    first_person = bool(re.match(r"^\s*I(?:['\u2019][a-z]+)?\s", s))
    # "I noticed on your careers page that <Company> builds ..." is still a company summary
    if first_person and re.search(
            r"\b(?:your|the)\s+(?:company|team|careers? page|site|website|product|platform|startup)\b[^.]{0,80}?"
            r"\b(?:builds?|sells?|offers?|provides?|makes?|develops?|creates?|helps|powers|supplies|enables)\b",
            s, re.I):
        return True
    # "<Company> builds ..." anywhere in the sentence (also when the model spells the company differently)
    if company:
        comp_rx = re.compile(r"\b" + re.escape(company.strip()) + r"\s+(?:sells|builds|offers|provides|"
                             r"makes|develops|creates|helps teams|powers|supplies|enables)\b", re.I)
        if comp_rx.search(s):
            return True
    if company:
        comp_start_rx = re.compile(r"^\s*" + re.escape(company.strip()) + r"\s+(?:is a|is the)\b", re.I)
        if comp_start_rx.match(s):
            return True
    # First-person openers ("I'm applying for ...", "I built ...") are never company summaries on their own,
    # even when the role title overlaps the company text.
    if first_person:
        return False
    if _COMPANY_VERB_RX.match(s):
        return True
    if _GENERIC_COMPANY_VERB_RX.match(s):
        return True
    if company_text:
        sw = _content_words(s)
        if len(sw) >= 3:
            comp_sh = _shingles(_content_words(company_text), 3)
            overlap = _shingles(sw, 3) & comp_sh
            if len(overlap) >= 2:
                return True
    return False


# ---------------------------------------------------------------------------
# copy normalization
# ---------------------------------------------------------------------------

_COPY_RULES = [
    (re.compile(r"\bCuebolt\b(?!\s*/)"), "CueBolt"),
    (re.compile(r"\bsingle[- ]page applications?\b", re.I), "SPA"),
    (re.compile(r"\bsingle[- ]page apps?\b", re.I), "SPA"),
    (re.compile(r"\bsingle[- ]page\b", re.I), "SPA"),
    (re.compile(r"(\d+)[- ]check Chromium end-to-end (?:test )?suites?", re.I), r"\1 Chromium E2E checks"),
    (re.compile(r"Chromium end-to-end (?:test )?suites?", re.I), "Chromium E2E checks"),
    (re.compile(r"\bend-to-end testing suites?\b", re.I), "E2E checks"),
    (re.compile(r"\bend-to-end (?:test )?suites?\b", re.I), "E2E checks"),
    (re.compile(r"\bend-to-end testing\b", re.I), "E2E testing"),
    (re.compile(r"\bend-to-end tests?\b", re.I), "E2E tests"),
    (re.compile(r"\brow-verified S3 restore mechanism\b", re.I), "row-verified S3 restore"),
    (re.compile(r"\bS3 restore mechanism\b", re.I), "S3 restore"),
    # canonical metrics: unit + wording locked to profile.yaml verified metrics
    (re.compile(r"\b451\s+(?:automated\s+)?tests?\b", re.I), "451 automated checks"),
    (re.compile(r"\b692\s+(?:automated\s+)?tests?\b", re.I), "692 automated checks"),
    (re.compile(r"\b106\s+(?:Chromium\s+)?(?:end-to-end|E2E)\s+(?:test\s+)?(?:checks|tests|suites?)\b", re.I),
     "106 Chromium E2E checks"),
    (re.compile(r"\b14\s*(?:seconds?|secs?|s)\b", re.I), "14 s"),
]

# Common LLM clichés rewritten deterministically to plain wording before the shared linter sees the text
# (the linter treats every AI_CLICHE as a hard error; a model slip like "robust test coverage" must not block a draft).
_CLICHE_COPY_RULES = [
    (re.compile(r"\butiliz(?:e|es|ed|ing)\b", re.I), "use"),
    (re.compile(r"\butilization\b", re.I), "use"),
    (re.compile(r"\bleverag(?:e|es|ed|ing)\b", re.I), "use"),
    (re.compile(r"\bspearhead(?:s|ed|ing)?\b", re.I), "lead"),
    (re.compile(r"\bdelv(?:e|es|ed|ing)\b", re.I), "dig"),
    (re.compile(r"\bshowcas(?:e|es|ed|ing)\b", re.I), "show"),
    (re.compile(r"\bfoster(?:s|ed|ing)?\b", re.I), "support"),
    (re.compile(r"\bunderscor(?:e|es|ed|ing)\b", re.I), "show"),
    (re.compile(r"\bempower(?:s|ed|ing)?\b", re.I), "help"),
    (re.compile(r"\bstreamlin(?:e|es|ed|ing)\b", re.I), "simplify"),
    (re.compile(r"\bpassionate about\b", re.I), "interested in"),
    (re.compile(r"\bpassionat(?:e|ely)\b", re.I), "interested"),
    (re.compile(r"\bseamlessly\b", re.I), "cleanly"),
    (re.compile(r"\bseamless\b", re.I), "smooth"),
    (re.compile(r"\brobustly\b", re.I), "reliably"),
    (re.compile(r"\brobustness\b", re.I), "reliability"),
    (re.compile(r"\brobust\b", re.I), "reliable"),
    (re.compile(r"\bholistically\b", re.I), "end to end"),
    (re.compile(r"\bholistic\b", re.I), "end-to-end"),
    (re.compile(r"\bcutting[- ]edge\b", re.I), "modern"),
    (re.compile(r"\bgame[- ]chang(?:er|ing)\b", re.I), "big improvement"),
    (re.compile(r"\bsynerg(?:y|istic|ies)\b", re.I), "collaboration"),
    (re.compile(r"\btestament\b", re.I), "sign"),
    (re.compile(r"\btapestry\b", re.I), "mix"),
    (re.compile(r"\bpivotal\b", re.I), "central"),
    (re.compile(r"\btransformative\b", re.I), "major"),
    (re.compile(r"\bmeticulously\b", re.I), "carefully"),
    (re.compile(r"\bmeticulous\b", re.I), "careful"),
    (re.compile(r"\bkeen eye\b", re.I), "good eye"),
    (re.compile(r"\brealm\b", re.I), "area"),
    (re.compile(r"\blandscape\b", re.I), "field"),
    (re.compile(r"\bthrives\b", re.I), "does well"),
    (re.compile(r"\bthriving\b", re.I), "doing well"),
    (re.compile(r"\bthrived\b", re.I), "did well"),
    (re.compile(r"\bthrive\b", re.I), "do well"),
    (re.compile(r"\bfast[- ]paced\b", re.I), "quick-moving"),
    (re.compile(r"\bdynamic\b", re.I), "fast-changing"),
    (re.compile(r"\bdeep[- ]dive\b", re.I), "close look"),
    (re.compile(r"\bmyriad\b", re.I), "many"),
    (re.compile(r"\bplethora\b", re.I), "many"),
    (re.compile(r"\bembark(?:s|ed|ing)?\b", re.I), "start"),
    (re.compile(r"\bcrucial\b", re.I), "important"),
    (re.compile(r"\bmoreover\b", re.I), "also"),
    (re.compile(r"\bfurthermore\b", re.I), "also"),
    (re.compile(r"\badditionally\b", re.I), "also"),
    (re.compile(r"\bin conclusion\b", re.I), "overall"),
    (re.compile(r"\bit'?s worth noting\b", re.I), "note that"),
    (re.compile(r"\bunique blend\b", re.I), "mix"),
    (re.compile(r"\bsteeped in\b", re.I), "grounded in"),
    (re.compile(r"\beager to contribute\b", re.I), "ready to contribute"),
    (re.compile(r"\bhit the ground running\b", re.I), "start contributing quickly"),
    (re.compile(r"\bensur(?:e|es|ed|ing)\s+reliability\b", re.I), "keeping it reliable"),
    (re.compile(r"\brigorous focus\b", re.I), "careful focus"),
    (re.compile(r"\balign(?:s|ed|ing)?\s+perfectly\b", re.I), "fit"),
    (re.compile(r"\bresonates\b", re.I), "fits"),
    (re.compile(r"\bresonated\b", re.I), "fitted"),
    (re.compile(r"\bresonating\b", re.I), "fitting"),
    (re.compile(r"\bresonate\b", re.I), "fit"),
    (re.compile(r"\bvibrant\b", re.I), "lively"),
    (re.compile(r"\bproven track record\b", re.I), "track record"),
    (re.compile(r"\bwide range of\b", re.I), "many"),
    (re.compile(r"\bi love that\b", re.I), "I like that"),
    (re.compile(r"\bgoverned platform\b", re.I), "platform"),
]


def _match_case(src: str, repl: str) -> str:
    if src[:1].isupper() and repl[:1].islower():
        return repl[:1].upper() + repl[1:]
    return repl


def normalize_copy(text: str, protect=()) -> str:
    """Apply the deterministic copy rules. Phrases in `protect` (company / site names) are masked first so a
    cliché word inside a proper noun ("Nixon Dynamic Solutions") is never rewritten."""
    t = text or ""
    saved: list[tuple[str, str]] = []
    for i, ph in enumerate([p for p in (protect or ()) if p and len(str(p).strip()) >= 3]):
        tok = f"\x00P{i}\x00"

        def _mask(m, _tok=tok):
            saved.append((_tok, m.group(0)))
            return _tok

        t = re.sub(re.escape(str(ph).strip()), _mask, t, flags=re.I)
    for rx, repl in _COPY_RULES:
        t = rx.sub(repl, t)
    for rx, repl in _CLICHE_COPY_RULES:
        t = rx.sub(lambda m, _r=repl: _match_case(m.group(0), _r), t)
    # orphan "Second, <Project>:" without a matching "First," is banned
    if not re.search(r"(?i)\bFirst\s*[,:]", t):
        t = re.sub(r"(?i)\bSecond,\s*(?=(?:AssetFlow|VendorBridge|AuditLens|CueBolt)\b)", "", t)
    for tok, orig in reversed(saved):
        t = t.replace(tok, orig)
    return t


# ---------------------------------------------------------------------------
# body post-processing
# ---------------------------------------------------------------------------

_LABEL_LINE_RX = re.compile(
    r"(?im)^\s*(?:[-*•]\s*)?(?:\*\*)?(?:github|portfolio|projects?|second project|first project|links?|"
    r"demo(?: video)?|code and demo|repo(?:sitory)?)(?:\s+and\s+demo)?\s*(?:\*\*)?\s*[:\-].*$")
_LINK_ONLY_LINE_RX = re.compile(
    r"(?im)^\s*(?:[-*•]\s*)?(?:AssetFlow|VendorBridge|AuditLens|CueBolt|GitHub|Portfolio|Projects?|Demo|Repo|"
    r"Links?)\s*:?\s*$")
_DEMO_FRAGMENT_RX = re.compile(
    r"\(\s*demo video available here[^)]*\)|\(\s*demo in readme\s*\)|demo video available here\s*:?|"
    r"\bdemo\s*:\s*(?=$|[.,;\n])", re.I)
_SIGNOFF_LINE_RX = re.compile(
    r"^(?:thanks|best|regards|warm regards|kind regards|sincerely|cheers|best regards|thank you)[,!.]?$|"
    r"^Bhavesh(?:\s+Sabnani)?$", re.I)
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")
_ROLE_PLACEHOLDERS = {"", "remote internship (post)", "unknown", "unknown role", "unknown company"}
_NUMBERED_START_RX = re.compile(r"^\s*\d{1,2}[a-z]?[.)]\s+", re.I)
_OLD_INTRO_RX = _ANY_INTRO_RX


def _lead_role_kind(lead, role_title: str = "", role_kind: str = "", company_text: str = "") -> str:
    if role_kind:
        return role_kind
    return classify_role_kind(
        role_title or str(getattr(lead, "role", "") or ""),
        str(getattr(lead, "raw_text", "") or ""),
        company_text or str(getattr(lead, "site_text", "") or ""),
    )


def _role_opener(lead, role_title: str = "", role_kind: str = "", company_text: str = "") -> str:
    role = str(role_title or getattr(lead, "role", "") or "").strip()
    if role and role.lower() not in _ROLE_PLACEHOLDERS:
        return f"I'm applying for the {role} role."
    kind = _lead_role_kind(lead, role_title, role_kind, company_text)
    return f"I'm reaching out about a remote {ROLE_PHRASES.get(kind, ROLE_PHRASES[DEFAULT_ROLE_KIND])} internship."


def _strip_signoff_lines(lines: list[str]) -> list[str]:
    out = list(lines)
    while out:
        s = out[-1].strip()
        if not s:
            out.pop()
            continue
        if _SIGNOFF_LINE_RX.match(s):
            out.pop()
            continue
        break
    return out


def _strip_sentences(text: str, rxs: list[re.Pattern]) -> str:
    lines = (text or "").splitlines()
    out_lines: list[str] = []
    for ln in lines:
        if not ln.strip():
            out_lines.append("")
            continue
        parts = _SENT_SPLIT.split(ln.strip())
        kept: list[str] = []
        for s in parts:
            if any(rx.search(s) for rx in rxs):
                continue
            kept.append(s)
        new_ln = " ".join(kept).strip()
        if new_ln:
            out_lines.append(new_ln)
    return "\n".join(out_lines)


def _strip_links(text: str) -> str:
    t = text or ""
    t = _LABEL_LINE_RX.sub("", t)
    t = _DEMO_FRAGMENT_RX.sub("", t)
    # parenthetical groups that only carry a URL / repo-and-demo note
    t = re.sub(r"\(\s*[^()]*https?://[^()]*\)", "", t)
    # all URLs (the clean link block is re-added deterministically)
    t = re.sub(r"https?://[^\s)<>\]}]+", "", t)
    # a label colon left dangling right before punctuation ("restore:.") or a new sentence ("citations: That")
    t = re.sub(r"[ \t]*:[ \t]*(?=[.,;:!?])", "", t)
    t = re.sub(r"[ \t]*:[ \t]+(?=[A-Z])", " ", t)
    # bare domains without scheme
    t = re.sub(r"(?<![\w/])(?:www\.)?(?:github\.com/BhaveshSab(?:/[A-Za-z0-9_\-]+)?|bhaveshsabnani\.tech(?:/[A-Za-z0-9_\-/]*)?|"
               r"bhaveshsab\.github\.io(?:/[A-Za-z0-9_\-/]*)?)", "", t, flags=re.I)
    t = _LINK_ONLY_LINE_RX.sub("", t)
    t = re.sub(r"\(\s*[,;:/\-]*\s*\)", "", t)
    t = re.sub(r"[ \t]+([,.;:!?])", r"\1", t)
    t = re.sub(r",\s*([.;:])", r"\1", t)
    t = re.sub(r"([,;:])\s*[,;:]+", r"\1", t)
    t = re.sub(r"(?im)^[\s,;:.\-•*]+$", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def cold_opening_line(company: str = "") -> str:
    """Canonical first sentence of every cold email: 'I've been following your work at <Company>.'"""
    comp = re.sub(r"\s+", " ", str(company or "")).strip(" .,-")
    return f"{COLD_OPENING_PREFIX} {comp}." if comp else "I've been following your work."


def has_cold_opening(text: str) -> bool:
    return bool(COLD_OPENING_RX.match((text or "").lstrip("\n")))


def _ensure_cold_opening(text: str, *, is_linkedin: bool, is_application: bool, lead,
                         company_text: str = "") -> str:
    """Cold emails start with 'I've been following your work at <Company>...' (replaces a company-summary opener)."""
    if is_linkedin or is_application or str(getattr(lead, "source", "") or "").lower() == "gmail-alert":
        return text
    stripped = (text or "").lstrip("\n")
    if not stripped or has_cold_opening(stripped):
        return text
    comp = str(getattr(lead, "company", "") or "")
    opening = cold_opening_line(comp)
    parts = _SENT_SPLIT.split(stripped, maxsplit=1)
    first = parts[0].strip()
    rest = parts[1] if len(parts) > 1 else ""
    if is_company_summary_opener(first, comp, company_text):
        return f"{opening} {rest}".strip()
    return f"{opening} {stripped}"


def _ensure_intro(text: str, *, is_linkedin: bool, lead, role_title: str = "", role_kind: str = "",
                  company_text: str = "") -> str:
    kind = _lead_role_kind(lead, role_title, role_kind, company_text)
    line = intro_line(kind)
    t = _ANY_INTRO_RX.sub(line, text or "")
    if is_linkedin:
        return t
    if line in t:
        return t
    stripped = t.lstrip("\n")
    if not stripped:
        return line
    if _NUMBERED_START_RX.match(stripped):
        return line + "\n\n" + stripped
    parts = _SENT_SPLIT.split(stripped, maxsplit=1)
    first = parts[0].strip()
    rest = parts[1] if len(parts) > 1 else ""
    return f"{first} {line}" + (f" {rest}" if rest else "")


def _fix_summary_opener(text: str, *, is_linkedin: bool, lead, role_title: str = "", company_text: str = "",
                        role_kind: str = "") -> str:
    if is_linkedin:
        return text
    stripped = (text or "").lstrip("\n")
    if not stripped:
        return text
    parts = _SENT_SPLIT.split(stripped, maxsplit=1)
    first = parts[0].strip()
    rest = parts[1] if len(parts) > 1 else ""
    if has_valid_intro(first) or first == intro_line(_lead_role_kind(lead, role_title, role_kind, company_text)):
        return text
    if is_company_summary_opener(first, getattr(lead, "company", "") or "", company_text):
        opener = _role_opener(lead, role_title, role_kind=role_kind, company_text=company_text)
        return opener + (f" {rest}" if rest else "")
    return text


def _assemble_tail(body_core: str, *, ranked, attach_resume: bool, include_closer: bool,
                   closer: str, is_linkedin: bool, include_resume_line: bool, is_cold: bool = False) -> str:
    core = (body_core or "").strip()
    tail_lines: list[str] = []
    if include_closer and closer:
        tail_lines.append(closer)
    if attach_resume:
        if is_cold:
            # Cold emails always attach the tailored resume and close with the internship + attached-resume line.
            tail_lines.append(COLD_INTERNSHIP_LINE)
        else:
            tail_lines.append("My CV is attached.")
    elif include_resume_line and not is_linkedin:
        tail_lines.append(RESUME_SHARE_LINE)
    link_lines = [rp.link_line for rp in (ranked or []) if getattr(rp, "link_line", "")]
    link_lines.append(f"Portfolio: {PORTFOLIO_URL}")
    parts: list[str] = []
    if core:
        parts.append(core)
    if tail_lines:
        parts.append("\n".join(tail_lines))
    parts.append("\n".join(link_lines))
    parts.append(SIGN_OFF_BLOCK)
    return "\n\n".join(parts).strip()


def postprocess_body(body: str, *, lead, profile: dict | None = None, ranked=None, attach_resume: bool,
                     is_linkedin: bool = False, is_application: bool = False, closer_idx: int = 0,
                     closer_history=(), role_title: str = "", closer: str | None = None,
                     closer_key: str | None = None, company_text: str = "",
                     role_kind: str = "") -> tuple[str, dict]:
    """Return (clean_body, info). info carries the closer key/text used and ranked project names."""
    protect: list[str] = []
    comp_name = str(getattr(lead, "company", "") or "").strip()
    if comp_name:
        protect.append(comp_name)
    site_title = (company_text or "").splitlines()[0].split("|")[0].strip() if company_text else ""
    if 3 <= len(site_title) <= 60 and re.search(r"[A-Za-z]", site_title):
        protect.append(site_title)
    rk = _lead_role_kind(lead, role_title, role_kind, company_text)
    t = normalize_copy(body or "", protect=protect).replace("**", "")
    t = _strip_links(t)

    # sign-off + attachment claim + resume offer + closer / application pitch cleanup
    lines = _strip_signoff_lines(t.splitlines())
    t = "\n".join(lines).strip()
    is_cold = ((not is_linkedin) and (not is_application)
               and str(getattr(lead, "source", "") or "").lower() != "gmail-alert")
    strip_rxs = [_ATTACH_RX, _RESUME_OFFER_RX]
    if is_cold:
        strip_rxs.append(_COLD_INTERNSHIP_LINE_RX)   # re-added verbatim in the tail
    if is_application:
        strip_rxs.append(_APP_PITCH_RX)
    strip_rxs.extend(_CLOSER_PATTERNS)
    t = _strip_sentences(t, strip_rxs)
    t = _strip_links(t)

    # greeting
    lines = t.splitlines()
    g_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    gl = greeting_line(lead)
    if g_idx is not None and re.match(r"^\s*(hi|hello|dear|hey|greetings)\b", lines[g_idx], re.I):
        lines[g_idx] = gl
        t = "\n".join(lines)
    else:
        t = gl + "\n\n" + t.lstrip("\n")
    # split greeting from content
    lines = t.splitlines()
    g_idx = next((i for i, ln in enumerate(lines) if ln.strip()), 0)
    greeting = lines[g_idx].strip() if lines else gl
    rest = "\n".join(lines[g_idx + 1:]).strip("\n")

    rest = _ensure_cold_opening(rest, is_linkedin=is_linkedin, is_application=is_application, lead=lead,
                                company_text=company_text)
    rest = _fix_summary_opener(rest, is_linkedin=is_linkedin, lead=lead, role_title=role_title,
                               company_text=company_text, role_kind=rk)
    rest = _ensure_intro(rest, is_linkedin=is_linkedin, lead=lead, role_title=role_title, role_kind=rk,
                         company_text=company_text)

    include_closer = (not is_linkedin) and (not is_application)
    kind = recipient_kind(str(getattr(lead, "contact_role", "") or ""))
    if closer is None and include_closer:
        closer_key, closer = pick_closer(kind, closer_idx, closer_history,
                                         str(getattr(lead, "contact_role", "") or ""), role_kind=rk)
    elif closer is not None and closer_key is None:
        closer_key = "custom"

    core = f"{greeting}\n\n{rest}".strip() if rest else greeting
    out = _assemble_tail(core, ranked=ranked, attach_resume=attach_resume, include_closer=include_closer,
                         closer=closer or "", is_linkedin=is_linkedin,
                         include_resume_line=(not is_application and not is_linkedin), is_cold=is_cold)
    # final tidy
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out, {"closer_key": closer_key or "", "closer": closer or "", "greeting": greeting,
                 "recipient_kind": kind, "role_kind": rk, "intro_line": intro_line(rk)}


# ---------------------------------------------------------------------------
# human-review checklist for job posts asking for things the bot can't fabricate
# ---------------------------------------------------------------------------

_HUMAN_REVIEW_PATTERNS = [
    ("one line about an animation you're proud of", re.compile(r"one line about an animation|animation you(?:'re| are) proud of", re.I)),
    ("live demo / deployed link requested", re.compile(r"\blive demo\b|\bdeployed link\b|\blive link\b|\bworking demo link\b", re.I)),
    ("read the linked research note / required reading before replying", re.compile(
        r"\bASPI\b|\bresearch note\b|\brequired reading\b|\bread (?:the |our |this )?(?:linked |attached |short )?"
        r"(?:research |blog |design |engineering )?(?:note|post|article|doc)\b[^.\n]{0,60}\bbefore (?:replying|applying)\b", re.I)),
    ("take-home assignment / writing sample requested", re.compile(
        r"\btake[- ]home\b|\bassignment\b|\bdesign doc\b|\bwriting sample\b|\bsample work\b", re.I)),
    ("cover letter / video / transcript requested", re.compile(
        r"\bcover letter\b|\bvideo introduction\b|\bintro video\b|\btranscript\b|\bmarksheet\b", re.I)),
]


def detect_human_review_items(raw_text: str, role_title: str = "") -> list[str]:
    text = raw_text or ""
    items: list[str] = []
    for label, rx in _HUMAN_REVIEW_PATTERNS:
        m = rx.search(text)
        if m:
            items.append(f"{label}: \"{m.group(0)[:80]}\"")
    return items
