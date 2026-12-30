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

from . import eligibility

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
INTRO_LOOKING = "I'm a 3rd-year EE student at PEC Chandigarh looking for "
INTRO_PREFIX_BASE = INTRO_LOOKING + "a "
INTRO_PREFIX = INTRO_PREFIX_BASE + "remote "
INTRO_TEMPLATE = INTRO_PREFIX + "{role} internship."
# Legacy constant kept for callers/tests that expect the old backend wording; new drafts use intro_line(kind).
INTRO_LINE = INTRO_TEMPLATE.format(role=ROLE_PHRASES["backend"])
# Validation pattern: canonical base + known role phrase + one of the supported work-type endings.
_INTRO_ROLE_ALT = "|".join(re.escape(v) for v in sorted(set(ROLE_PHRASES.values()), key=len, reverse=True))
_INTRO_ROLE = "(?:" + _INTRO_ROLE_ALT + ")"
INTRO_RX = re.compile(
    re.escape(INTRO_LOOKING) + r"(?:a |an )(?:"
    r"remote " + _INTRO_ROLE + r" internship(?: \(depends (?:up)?on the company\))?, or an onsite role for Summer 2027"
    r"|remote " + _INTRO_ROLE + r" internship"
    r"|summer " + _INTRO_ROLE + r" internship"
    r"|" + _INTRO_ROLE + r" internship for Summer 2027"
    r")\.", re.I)
# Looser pattern used when replacing an older/variant intro sentence already in the model output.
_ANY_INTRO_RX = re.compile(
    r"I(?:'m| am) a (?:3rd|third)[- ]year[^.\n]{0,70}looking for a [^.\n]{0,170}?(?:internship|Summer 2027)\.", re.I)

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
    if is_placeholder_role(role_title):
        role_title = ""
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


# Subject role wording must match the role kind used in the intro line and closer
# (e.g. subject "Backend infra for lending APIs" with a "remote AI internship" intro is a mismatch).
_SUBJECT_ROLE_LABELS = {
    "ai": "AI", "fullstack": "Full-stack", "frontend": "Frontend", "backend": "Backend",
    "data": "Data", "mobile": "Mobile", "devops": "DevOps", "software": "Software",
}
# Only role-context words count: a kind word right before a role noun ("backend intern", "AI role") or
# a role-ish word ("backend infra", "frontend work"). Plain tech/domain mentions ("React 19", "AI agents",
# "data pipelines") are never rewritten, so subjects never turn into nonsense.
_SUBJECT_ROLE_CTX = (r"(?:intern(?:ship)?s?|role|roles|position|opening|opportunity|engineer(?:ing)?|"
                     r"developer|analyst|scientist|specialist|associate|infra(?:structure)?|work|team|track)")
_SUBJECT_KIND_RXS: tuple[tuple[str, re.Pattern], ...] = tuple(
    (kind, re.compile(r"\b(?:" + toks + r")\b(?=(?:\s+[A-Za-z0-9+#./-]+){0,2}\s+" + _SUBJECT_ROLE_CTX + r"\b)", re.I))
    for kind, toks in (
        ("fullstack", r"full[- ]?stack|fullstack"),
        ("frontend", r"front[- ]?end"),
        ("backend", r"back[- ]?end|server[- ]side"),
        ("mobile", r"mobile"),
        ("devops", r"devops|dev ops|sre|site reliability"),
        ("ai", r"artificial intelligence|machine learning|deep learning|generative ai|gen ?ai|"
               r"ai\s*/\s*ml|ml\s*/\s*ai|llms?|ml|ai"),
        ("data", r"data (?:science|engineer(?:ing)?|analyst|analytics|scientist|intern(?:ship)?)|data|"
                 r"analytics|business intelligence"),
        ("software", r"software|sde|swe"),
    )
)
_SUBJECT_MODIFIER_TAIL_RX = re.compile(r"^\s*(?:-| )(?:driven|powered|based|first|native|focused|enabled)\b", re.I)


def _subject_matches(subj: str, company: str = "") -> list[tuple[int, int, str]]:
    """(start, end, kind) for every role-context kind word in the subject, skipping the company name."""
    protected = []
    comp = (company or "").strip()
    if comp:
        protected = [(m.start(), m.end()) for m in re.finditer(re.escape(comp), subj, re.I)]
    found: list[tuple[int, int, str]] = []
    for kind, rx in _SUBJECT_KIND_RXS:
        for m in rx.finditer(subj):
            s, e = m.start(), m.end()
            if any(s < pe and e > ps for ps, pe in protected):
                continue
            if _SUBJECT_MODIFIER_TAIL_RX.match(subj[e:]):
                continue
            found.append((s, e, kind))
    found.sort()
    return found


def subject_role_kind(subject: str, company: str = "") -> str:
    """Role kind explicitly named in the subject (ignores the company name); '' when none is named."""
    subj = str(subject or "")
    if not subj.strip():
        return ""
    hits = _subject_matches(subj, company)
    return hits[0][2] if hits else ""


def align_subject_role(subject: str, role_kind: str, company: str = "") -> str:
    """Rewrite role words in a cold-email subject so they name the SAME role kind as the intro/closer.

    'Backend infra for lending APIs' + kind 'ai' -> 'AI infra for lending APIs';
    'ML intern: RAG and evals' + kind 'ai' -> 'AI intern: RAG and evals'.
    Only role-context words are touched; company names, tech mentions and modifiers stay intact.
    """
    subj = str(subject or "").strip()
    kind = (role_kind or "").strip().lower()
    if not subj or kind not in ROLE_PHRASES or kind not in _SUBJECT_ROLE_LABELS:
        return subject
    if re.match(r"^\s*application\s*:", subj, re.I):
        return subject                   # direct applications keep the exact role title in the subject
    label = _SUBJECT_ROLE_LABELS[kind]
    lab_low = label.lower()
    acronym = label in ("AI", "DevOps")
    hits = _subject_matches(subj, company)
    if not hits:
        return subject
    label_present = False
    edits: list[tuple[int, int, str]] = []
    for s, e, k in hits:
        orig = subj[s:e]
        low = orig.strip().lower()
        if k == kind and (low == lab_low or low.startswith(lab_low + " ")):
            label_present = True
            continue                         # already names the right role area
        if label_present:
            edits.append((s, e, ""))         # drop the conflicting duplicate role word, keep the role noun
        else:
            repl = label if (acronym or s == 0 or orig.isupper() or orig[:1].isupper()) else lab_low
            edits.append((s, e, repl))
            label_present = True
    if not edits:
        return subject
    out: list[str] = []
    last = 0
    for s, e, repl in edits:
        if s < last:
            continue
        out.append(subj[last:s])
        out.append(repl)
        last = e
    out.append(subj[last:])
    new = "".join(out)
    new = re.sub(r"\b(" + re.escape(label) + r")\s+\1\b", r"\1", new, flags=re.I)   # "AI AI intern" -> "AI intern"
    new = re.sub(r"\s{2,}", " ", new).strip()
    new = re.sub(r"\s+([:;,.)])", r"\1", new)
    new = re.sub(r"^[\s:;,.\-]+", "", new)
    if 8 <= len(new) <= 58:
        return new
    return subject


def normalize_intern_mode(mode: str) -> str:
    """Normalize a work-type request to remote_only | summer_only | both (or '' when unknown)."""
    m = re.sub(r"[\s\-]+", "_", str(mode or "").strip().lower())
    if m in ("both", "remote_and_summer", "remote_summer", "summer_and_remote", "summer_remote", "remote+summer", "remote_summer_only"):
        return "both"
    if m in ("remote", "remote_only", "remoteonly", "only_remote", "fully_remote"):
        return "remote_only"
    if m in ("summer", "summer_only", "summeronly", "only_summer"):
        return "summer_only"
    return ""


MODEL_MODE_LABELS = {"remote_only": "remote only", "summer_only": "summer only", "both": "remote and summer"}


def intro_line(role_kind: str = "", mode: str = "remote_only") -> str:
    """Canonical intro sentence for the chosen role kind and work-type mode."""
    kind = (role_kind or "").strip().lower()
    if kind not in ROLE_PHRASES:
        kind = DEFAULT_ROLE_KIND
    m = normalize_intern_mode(mode) or "remote_only"
    role = ROLE_PHRASES[kind]
    if m == "both":
        return (INTRO_PREFIX_BASE + f"remote {role} internship, "
                "or an onsite role for Summer 2027.")
    if m == "summer_only":
        article = "an" if role[:1].lower() in "aeiou" else "a"
        return INTRO_LOOKING + f"{article} {role} internship for Summer 2027."
    return INTRO_PREFIX + role + " internship."


_INDIA_RX = re.compile(
    r"\b(?:india|indian|bengaluru|bangalore|hyderabad|mumbai|navi mumbai|pune|chennai|new delhi|delhi ncr|"
    r"delhi|gurgaon|gurugram|noida|greater noida|ahmedabad|jaipur|chandigarh|mohali|panchkula|indore|kochi|"
    r"coimbatore|kolkata|surat|vadodara|nagpur|bhubaneswar|mysuru|mysore|goa|dehradun|bhopal|"
    r"visakhapatnam|vijayawada)\b", re.I)


def is_india_company(lead) -> bool:
    """True when the lead's company is Indian or has an India office (domain .in, or India/city named in the post/site)."""
    dom = str(getattr(lead, "domain", "") or getattr(lead, "company_domain", "") or "").strip().lower()
    if re.search(r"\.(?:co\.)?in$", dom):
        return True
    for attr in ("raw_text", "site_text"):
        txt = str(getattr(lead, attr, "") or "")
        if txt and _INDIA_RX.search(txt):
            return True
    return False


def effective_intern_mode(lead, *, include_india: bool = True) -> str:
    """Explicit Telegram work type wins. The 'remote + Summer 2027' default for Indian companies is an
    AUTO-DISCOVERY rule (Gmail job alerts / sourced leads) gated by config (job_search.india_dual_mode_default
    and eligible_regions containing India); a post the user pastes manually follows the post itself and asks
    for a remote internship unless Bhavesh explicitly requested another work type."""
    m = normalize_intern_mode(getattr(lead, "intern_mode", "") or "")
    if m:
        return m
    src = str(getattr(lead, "source", "") or "").strip().lower()
    manual_paste = src in ("paste", "linkedin", "wellfound") or str(getattr(lead, "lane", "") or "").lower() == "paste"
    if (include_india and not manual_paste and is_india_company(lead)
            and eligibility.india_dual_mode_default() and eligibility.india_selected()):
        return "both"
    return "remote_only"


def parse_role_mode_request(text: str) -> tuple[str, str]:
    """Parse Bhavesh's Telegram note, e.g. 'Backend Intern Remote Only' -> ('Backend Intern', 'remote_only'),
    'Backend Intern Remote and Summer Only' -> ('Backend Intern', 'both'), 'AI Intern Summer Only' -> ('AI Intern', 'summer_only').
    Returns ('', '') when the note is free-form (no role and no mode phrase)."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip(" \t\r\n-:,;")
    if not raw:
        return "", ""
    mode = ""
    cleaned = raw
    mode_rxs = [
        ("both", re.compile(r"\b(?:remote\s*(?:and|&|\+|/)\s*summer|summer\s*(?:and|&|\+|/)\s*remote)\b(?:\s*(?:only|intern(?:ship)?))?", re.I)),
        ("both", re.compile(r"\bboth\b(?:\s+(?:remote|summer))?", re.I)),
        ("remote_only", re.compile(r"\b(?:remote[\s-]*only|only\s+remote|fully\s+remote)\b", re.I)),
        ("summer_only", re.compile(r"\b(?:summer[\s-]*only|only\s+summer)\b", re.I)),
    ]
    for m, rx in mode_rxs:
        hit = rx.search(cleaned)
        if hit:
            mode = m
            cleaned = (cleaned[:hit.start()] + " " + cleaned[hit.end():]).strip()
            break
    if not mode:
        hit = re.search(r"\b(remote|summer)\s*$", cleaned, re.I)
        if hit and cleaned[:hit.start()].strip():
            mode = "remote_only" if hit.group(1).lower() == "remote" else "summer_only"
            cleaned = cleaned[:hit.start()].strip()
    cleaned = re.sub(
        r"^(?:(?:for|as|the|role\s*[:\-]?|position\s*[:\-]?|focus(?:ing)? on|looking for|apply(?:ing)? for|interested in)\s+)+",
        "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+(?:role|position|opening)$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .,:;-/")
    if not cleaned:
        return "", mode
    if not mode:
        if re.search(r"\b(?:intern|internship|engineer|developer|analyst|designer|scientist|manager|architect|"
                     r"consultant|specialist|lead|dev|sde|swe)\b", cleaned, re.I):
            return cleaned[:80], ""
        return "", ""
    if len(cleaned) > 80 or len(cleaned.split()) > 8:
        return "", mode
    return cleaned[:80], mode


# ---------------------------------------------------------------------------
# Explicit user instruction on copy-pasted / zero-JD posts
#   raw_post_text  = the pasted post itself (what the company wrote)
#   user_instruction = Bhavesh's own note/ask typed with the post (never shown to the model as post data)
#   target_role (= lead.requested_role) and work_mode_ask are parsed from that instruction.
# ---------------------------------------------------------------------------

_WORK_MODE_ASK_SYNONYMS = {
    "remote": "remote", "wfh": "remote", "work from home": "remote", "work-from-home": "remote",
    "hybrid": "hybrid", "on-site": "onsite", "onsite": "onsite", "in-office": "onsite", "in office": "onsite",
}


def normalize_work_mode_ask(value: str) -> str:
    """Normalize a work-mode ask to remote | hybrid | onsite (or '' when unknown)."""
    v = re.sub(r"\s+", " ", str(value or "").strip().lower())
    if not v:
        return ""
    if v in _WORK_MODE_ASK_SYNONYMS:
        return _WORK_MODE_ASK_SYNONYMS[v]
    for key, mode in _WORK_MODE_ASK_SYNONYMS.items():
        if re.search(r"\b" + re.escape(key) + r"\b", v):
            return mode
    return ""


def availability_question(work_mode_ask: str) -> str:
    """Polite availability question for an explicit user work-mode ask (never an assertion about the JD)."""
    m = normalize_work_mode_ask(work_mode_ask)
    if m == "hybrid":
        return "Would you be open to a hybrid arrangement?"
    if m == "remote":
        return "Would you be open to a remote arrangement?"
    if m == "onsite":
        return "Would an onsite arrangement be possible for this role?"
    return ""


# Trailing line(s) of a pasted message that are instructions to the bot, not part of the post.
_INSTRUCTION_LINE_RX = re.compile(
    r"^\s*(?:ask|tell|mention|say|note|please|pls|make\s+sure|check|write|apply\s+for|target|instruction|ps|p\.s\.|also|"
    r"send\s+(?:my|the|a|an|backend|ai|devops|frontend|tailored)\s+(?:resume|cv)|"
    r"use\s+(?:the\s+)?(?:backend|ai|devops|frontend|tailored)\s+(?:resume|cv)|"
    r"attach\s+(?:the\s+)?(?:backend|ai|devops|frontend|tailored)\s+(?:resume|cv))\b", re.I)
_INSTRUCTION_CUE_RX = re.compile(
    r"\b(?:ask|tell|mention|say|check|note|instruction|make\s+sure|write|apply\s+for|"
    r"send\s+(?:my|the|a|an|backend|ai|devops|frontend|tailored)\s+(?:resume|cv)|"
    r"use\s+(?:the\s+)?(?:backend|ai|devops|frontend|tailored)\s+(?:resume|cv)|"
    r"attach\s+(?:the\s+)?(?:backend|ai|devops|frontend|tailored)\s+(?:resume|cv))\b", re.I)
_INLINE_INSTRUCTION_RX = re.compile(
    r"(?:^|[.!?]\s+)((?:ask\s+(?:them|him|her)|tell\s+(?:them|him|her)|mention\s+that|please\s+ask|"
    r"also\s+ask|and\s+ask\s+(?:them|for))\b[^.!?\n]{3,160})", re.I)


def split_post_and_instruction(text: str) -> tuple[str, str]:
    """Split a pasted Telegram message into (post_text, instruction).

    'Hiring a AI Intern ... There's no JD. Email me at dk@ambitio.in ...\\nask them for remote AI intern available'
      -> post_text = the post, instruction = 'ask them for remote AI intern available'
    Only trailing instruction-looking lines (or a trailing 'ask them ...' sentence on the last line) are split off;
    normal post lines such as 'Apply for this role' stay in the post.
    """
    raw = str(text or "")
    lines = raw.splitlines()
    # 1) trailing instruction line(s)
    idx = len(lines)
    found: list[str] = []
    for i in range(len(lines) - 1, -1, -1):
        s = lines[i].strip()
        if not s:
            if found:
                break
            continue
        if _INSTRUCTION_LINE_RX.match(s) and len(s) <= 200:
            found.insert(0, s)
            idx = i
            continue
        break
    if found:
        instr = " ".join(found).strip()
        looks_like_post_line = bool(re.match(r"^\s*apply\s+for\s+(?:this|the)\b", instr, re.I))
        if _INSTRUCTION_CUE_RX.search(instr) and not looks_like_post_line:
            post = "\n".join(lines[:idx]).rstrip()
            if len(post) >= 40:
                return post, instr
    # 2) trailing 'ask them ...' sentence at the end of the last non-empty line
    m_instr = None
    for m in _INLINE_INSTRUCTION_RX.finditer(raw):
        m_instr = m
    if m_instr:
        start = m_instr.start(1)
        post = raw[:start].rstrip()
        instr = raw[start:].strip()
        if len(post) >= 40 and len(instr) <= 200:
            return post, instr
    return raw, ""


_ROLE_PHRASE_RX = re.compile(
    r"\b((?:[A-Za-z][A-Za-z0-9+#/.-]*\s+){0,3}?(?:intern(?:ship)?|engineer(?:ing)?|developer|analyst|designer|scientist|"
    r"manager|architect|consultant|specialist|sde|swe))\b", re.I)
_ROLE_STOPWORDS = {
    "remote", "hybrid", "onsite", "on-site", "on", "site", "for", "the", "a", "an", "ask", "them", "him", "her",
    "about", "if", "whether", "role", "position", "opening", "available", "availability", "hiring", "open", "to",
    "any", "please", "and", "or", "only", "summer", "is", "are", "have", "has", "they", "with", "this", "that",
    "intern", "internship",
}


def _role_from_instruction(phrase: str) -> str:
    """Extract a role title from a free-form instruction: 'ask them for remote AI intern available' -> 'AI Intern'."""
    s = re.sub(r"\s+", " ", str(phrase or "")).strip()
    if not s:
        return ""
    m = _ROLE_PHRASE_RX.search(s)
    if not m:
        return ""
    tokens = [t for t in m.group(1).split() if t]
    while tokens and tokens[0].strip(".,;:").lower() in _ROLE_STOPWORDS:
        tokens.pop(0)
    if not tokens:
        return ""
    if all(t.strip(".,;:").lower() in _ROLE_STOPWORDS for t in tokens):
        return ""
    out = []
    for t in tokens[:5]:
        t = t.strip(".,;:")
        if not t:
            continue
        out.append(t if (t.isupper() and len(t) <= 4) else t[:1].upper() + t[1:])
    role = " ".join(out).strip()
    return role if len(role) >= 3 else ""


_APPLY_FOR_ROLE_RX = re.compile(
    r"\b(?:apply\s+for|target(?:ing)?|for\s+the)\s+(?:the\s+)?([A-Za-z][A-Za-z0-9+#/& -]{2,60}?)"
    r"(?=\s+(?:and|with|using|send|attach|use|role|position|internship|at|in|only)\b|[.,;!?]|$)", re.I)
_RESUME_TRACK_RX = re.compile(
    r"\b(?:send|attach|use|submit|pick|choose|with)\s+(?:(?:my|the|a|an|tailored|relevant|matching)\s+)*"
    r"(ai|backend|devops|frontend)\s+(?:resume|cv)\b"
    r"|\b(ai|backend|devops|frontend)\s+(?:resume|cv)\b", re.I)


def parse_resume_track(text: str) -> str:
    """Explicit CV/resume track requested by the user: 'send backend resume' -> 'backend' (or '')."""
    m = _RESUME_TRACK_RX.search(str(text or ""))
    if not m:
        return ""
    return str(m.group(1) or m.group(2) or "").strip().lower()


def parse_user_instruction(text: str) -> tuple[str, str, str]:
    """Parse Bhavesh's explicit instruction attached to a pasted post.

    Returns (target_role, work_mode_ask, extra_note):
      'ask them for remote AI intern available' -> ('AI Intern', 'remote', 'ask them for remote AI intern available')
      'apply for Product Engineering and send backend resume' -> ('Product Engineering', '', ...)
      'Backend Intern Remote Only'               -> ('Backend Intern', '', 'Backend Intern Remote Only')
      'focus on backend'                         -> ('', '', 'focus on backend')
    """
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return "", "", ""
    target_role, mode = parse_role_mode_request(raw)
    if re.match(r"^\s*(?:ask|check|tell|mention|please|pls|make\s+sure|note|find\s+out|apply\s+for)\b", raw, re.I):
        target_role = ""      # an instruction sentence is not itself a role title
    # Explicit "apply for <role/domain>" (e.g. "apply for Product Engineering and send backend resume")
    m_apply = _APPLY_FOR_ROLE_RX.search(raw)
    if m_apply:
        cand = _role_from_instruction(m_apply.group(1))
        if cand:
            target_role = cand
    work_mode_ask = ""
    # Explicit availability ask: "ask them for remote ...", "check if they are open to hybrid", "ask about remote"
    ask_phrase = ""
    m = re.search(r"\b(?:ask|check|inquire|find\s+out)\b[^.\n]{0,40}?\b(?:for|about|if|whether|regarding|on)\b\s+(.{2,90})",
                  raw, re.I)
    if not m:
        m = re.search(r"\b(?:ask|tell)\s+(?:them|him|her|the\s+\w+)\s+(.{2,90})", raw, re.I)
    if m:
        ask_phrase = m.group(1)
    elif re.search(r"\b(?:ask|check)\b[^.\n]{0,30}\b(?:remote|hybrid|on[- ]?site|wfh|work\s+from\s+home)\b", raw, re.I):
        ask_phrase = raw
    if ask_phrase:
        work_mode_ask = normalize_work_mode_ask(ask_phrase)
        if not target_role:
            cand = _role_from_instruction(ask_phrase)
            if cand:
                target_role = cand
    if not target_role and not mode:
        # A bare role mention ("for the AI Intern role") without an ask cue
        if re.search(r"\b(?:role|position|intern|internship|engineer|developer|analyst|designer|scientist)\b", raw, re.I):
            target_role = _role_from_instruction(raw)
    if mode and not work_mode_ask and mode in ("remote_only", "both", "summer_only"):
        # "Remote Only" style note is an explicit request, not an availability question
        work_mode_ask = ""
    return target_role, work_mode_ask, raw


def apply_user_instruction(lead, instruction: str, *, raw_post_text: str = ""):
    """Attach a pasted post's explicit user instruction to the lead (target role, work-mode ask, raw note)."""
    raw = re.sub(r"[ \t]+", " ", str(instruction or "")).strip()
    if raw_post_text and not getattr(lead, "raw_post_text", ""):
        lead.raw_post_text = raw_post_text
    if not raw:
        return lead
    target_role, work_mode_ask, extra_note = parse_user_instruction(raw)
    req_role, req_mode = parse_role_mode_request(raw)
    target_role = target_role or req_role
    lead.user_instruction = extra_note or raw
    if target_role:
        lead.requested_role = target_role
        lead.role = target_role
    if req_mode:
        lead.intern_mode = req_mode
    if work_mode_ask:
        lead.work_mode_ask = work_mode_ask
    track = parse_resume_track(raw)
    if track:
        lead.requested_resume_track = track
    return lead


def has_valid_intro(text: str) -> bool:
    """True when the body contains the mandatory role-aware intro sentence."""
    return bool(INTRO_RX.search(text or ""))


RESUME_SHARE_LINE = "Happy to send my resume PDF if you're open to a chat."
# Cold-email template (updated Dec 29 after review): NO "I've been following your work at <Company>..." flattery
# opener and NO company/site summary — sentence 1 goes straight to the role or the engineering problem. Projects are
# told with VARIED, impact-first stems (never the old "Recently, I worked on X, which taught me how to Y." mad-lib).
# The cold email closes with a single attached-resume line (the "grow and contribute to a team doing meaningful work"
# filler is gone) and always attaches the tailored resume PDF.
# 3-tier opener selector (Dec 29 review): personalize ONLY from a specific technical detail, never from homepage
# marketing copy. Pick the FIRST tier that actually exists:
#   Tier 1: a real technical page was fetched (docs / changelog / GitHub / API / engineering blog) -> name ONE
#           concrete technical detail (trade-off, bug, migration, benchmark, protocol) from that page.
#   Tier 2: no public technical artifact -> derive ONE real failure mode from the JD stack (webhooks replay,
#           lock contention, ungrounded RAG answers, stale agent clicks...).
#   Tier 3: neither exists (agencies / sparse sites) -> honest fallback, zero personalization:
#           "Reaching out about the <role> role at <Company>."
# Every opener is <= ~22 words and carries zero flattery / zero explanation of what the company sells.
COLD_OPENING_PREFIX = "Reaching out about"
COLD_OPENING_RX = re.compile(
    r"^\s*(?:Reaching out about\b|I(?:'m| am) applying for\b|I(?:'m| am) reaching out about\b|"
    r"I(?:'d| would) like to apply\b|You(?:'re| are) hiring\b)", re.I)
OPENER_MAX_WORDS = 26
# Hard-banned inside sentence 1 (fake flattery / site-services summary).
_OPENER_BANNED_RX = re.compile(
    r"following your work|listed on your site|\bservices\b|leading provider|love what you(?:'re| are) building|"
    r"impressed by|your (?:site|website|homepage)|what you do|what your company does", re.I)
COLD_INTERNSHIP_LINE = "I've attached my resume. Happy to share more if this feels like a fit."
# Legacy name kept for callers/tests; the real prompt shows several varied stems (see _STORY_STEMS).
PROJECT_STORY_TEMPLATE = "I worked on {project}, where I {action}."
# Boilerplate that must never reach a draft: fake-flattery / site-summary openers, the copy-pasted project stem and
# the filler "grow and contribute" sentence.
_COLD_FLATTERY_OPENER_RX = re.compile(
    r"^[^.\n]*\bI(?:'ve| have) been following (?:your|the|[\w&.'-]+'s?) work\b[^.\n]*\.?\s*|"
    r"^[^.\n]*\bI(?:'ve| have) been (?:impressed|amazed|blown away|excited) by\b[^.\n]*\.?\s*|"
    r"^[^.\n]*\bI (?:really )?(?:love|like|admire) what (?:you|your team|[\w&.'-]+)(?:'re| are)? (?:building|doing)\b[^.\n]*\.?\s*|"
    r"^[^.\n]*\bI (?:recently )?came across your (?:site|website|profile|post|company|work)\b[^.\n]*\.?\s*|"
    r"^[^.\n]*\bI (?:took a look at|checked out|browsed) your (?:site|website|homepage|services)\b[^.\n]*\.?\s*", re.I)
_COLD_REDUNDANT_ASK_RX = re.compile(
    r"^\s*I(?:'m| am) (?:writing|reaching out|applying) (?:about|regarding|to ask about|to express interest in|to apply for)"
    r"\b[^.\n]*\brole\b[^.\n]*\.?\s*", re.I)
# "Technical page (<url>):\n<snippet>" block appended by enrich.fetch_site_text_detailed for the ONE fetched tech page.
_TECH_PAGE_RX = re.compile(r"Technical page \((https?://[^)]+)\):\s*(.+)", re.S)
# Homepage/site text is appended to lead.raw_text after this marker. Tier-2 failure modes must read only the JD/post.
_SITE_BLOCK_RX = re.compile(r"\n\s*---\s*site\s*---\s*\n", re.I)


def jd_only_text(raw_text: str = "") -> str:
    """Return only the JD/post text, never the homepage/site block appended by enrich."""
    return _SITE_BLOCK_RX.split(raw_text or "", maxsplit=1)[0]
# Tier-2: stack keyword -> ONE real failure mode (derived from the JD / post, never from homepage marketing copy).
_FAILURE_MODES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(stripe|webhooks?|payments?|billing|checkout|invoic(?:e|ing)|ledger|reconciliation|payouts?)\b", re.I),
     "Keeping payment state consistent when webhooks replay or fire out of order is the exact failure mode I like debugging."),
    (re.compile(r"\b(postgres(?:ql)?|mysql|row[- ]?lock|lock contention|transactions?|concurren(?:cy|t)|"
                r"order state|inventory|double[- ]?(?:credit|post)|deadlock)\b", re.I),
     "Keeping records correct under concurrent writes and lock contention is the kind of problem I like debugging."),
    (re.compile(r"\b(llms?|rag|ai agents?|agentic|prompt[- ]?injection|evals?|vector (?:db|search)|embeddings?|"
                r"mcp|grounded answers?|hallucinat\w*)\b", re.I),
     "Keeping LLM answers grounded and stopping prompt-injection or stale tool actions is the failure mode I like testing."),
    (re.compile(r"\b(kubernetes|k8s|docker|terraform|infra(?:structure)?|devops|ci/cd|deploy(?:ment)?s?|"
                r"backups?|rollbacks?|aws|gcp|azure)\b", re.I),
     "Making deploys and restores repeatable, where a bad rollback or a lost backup is the real risk, is the infra work I want to be near."),
    (re.compile(r"\b(react|next\.?js|frontend|typescript|ui state|optimistic updates?|state management)\b", re.I),
     "Keeping UI state consistent when requests race or retry is the frontend failure mode I like working on."),
    (re.compile(r"\b(auth(?:entication)?|oauth|jwt|rbac|access control|permissions?|session expiry)\b", re.I),
     "Getting authentication and permission boundaries right when sessions expire or tokens replay is the security problem I like working on."),
]
# Concrete technical vocabulary a Tier-1/2 opener must contain (a real artifact / failure mode, not fluff).
_TECH_OPENER_RX = re.compile(
    r"\b(?:changelog|docs?|documentation|api|webhooks?|retr(?:y|ies|ied)|rate limits?|migrations?|latency|benchmarks?|"
    r"trade-?offs?|idempotenc\w*|issue\s*#?\d+|pull request|pr\s*#?\d+|readme|release notes?|outbox|lock contention|"
    r"replay\w*|failure mode|race condition|stale|prompt[- ]?injection|grounded|rollbacks?|backfills?|schema|"
    r"throughput|p9[59]|timeouts?|deadlocks?|duplicate|consistency|state machine|queues?|backpressure|webhook)\b", re.I)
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
    "ai": "prompt-injection or refusal-eval",
    "ml": "eval",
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
        ("tech_take_scoped", f"I'd be glad to take a small, well-scoped {task} task as a remote intern. If someone else owns that area, pointing me there works too."),
        ("tech_pick_up", f"I'd be glad to pick up one concrete {task} task and run with it."),
        ("tech_start_there", f"If there's a small {task} task you'd like a hand with, I can start there."),
        ("tech_dig_in", "I'd be glad to dig into one specific issue on your stack and show my work."),
        ("tech_first_project", "If this lines up, I'd love to hear what a small first project could look like."),
    ]


# Backend-default closers kept for backward compatibility with older callers.
_TECH_CLOSERS = _tech_closers("backend")


def closer_options(kind: str, role: str = "", role_kind: str = "") -> list[tuple[str, str]]:
    task = _CLOSER_TASKS.get((role_kind or "").strip().lower(), _CLOSER_TASKS["software"])
    if kind == "non_engineering":
        team = team_label(role)
        if team == "recruiting" or is_hr_role(role):
            # A recruiter / HR / talent contact IS the hiring owner for the intern role: ask them directly.
            # Never "Since you're in recruiting, could you point me to who owns..." (they own it) and never ask
            # them to "forward my resume" (the resume is already attached).
            return [
                ("recruiter_look", f"You're hiring for the {task} intern role, so I'd love to be considered for it."),
                ("recruiter_shortlist", f"Since you're handling hiring for the {task} intern role, could I ask you to consider my application?"),
                ("recruiter_apply", f"I'd like to apply for the {task} intern role you're hiring for."),
            ]
        return [
            ("noneng_point", f"Since you're in {team}, could you point me to who owns the {task} intern role?"),
            ("noneng_owner", f"Since you're on the {team} side, could you point me to the {task} intern hiring owner?"),
            ("noneng_forward", f"I know this sits outside {team}, so could you point me to whoever owns the {task} intern role?"),
        ]
    if kind == "exec":
        return [
            ("exec_point", f"I'd be glad to take a small, well-scoped {task} task as a remote intern. If someone else owns that area, pointing me there works too."),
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
    re.compile(r"[^.\n]*i'd be glad to take a small[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*i'd be glad to take on a small[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*i'd be glad to pick up one concrete[^.\n]*\.?", re.I),
    re.compile(r"[^.\n]*i'd be glad to dig into one specific issue[^.\n]*\.?", re.I),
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
    re.compile(rf"[^.\n]*you're hiring for the {_TASK_RX} intern role[^.\n]*\.?", re.I),
    re.compile(rf"[^.\n]*handling hiring for the {_TASK_RX} intern role[^.\n]*\.?", re.I),
    re.compile(rf"[^.\n]*apply for the {_TASK_RX} intern role you're hiring for[^.\n]*\.?", re.I),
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
    all_opts += closer_options("non_engineering") + closer_options("non_engineering", "HR Executive") + closer_options("exec")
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


def is_company_summary_opener(sentence: str, company: str = "", company_text: str = "",
                              technical: bool = False) -> bool:
    """True when sentence 1 just summarizes what the company sells/builds.

    technical=True (Tier-1 opener quoting the fetched technical page) skips the company_text overlap test,
    because the technical page snippet is stored inside company_text and overlap there is expected."""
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
    if company_text and not technical:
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
    (re.compile(r"\bAI/ML\b"), "GenAI"),
    (re.compile(r"\bA\.I\./M\.L\.\b", re.I), "GenAI"),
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
_ROLE_PLACEHOLDERS = {"", "remote internship (post)", "unknown", "unknown role", "unknown company",
                      "cold startup", "startup", "cold", "cold outreach", "general", "any"}
# Role fields that are really notes/labels scraped from a post, not an actual role title
# (e.g. "YC company hiring now (cold internship pitch)") must never be quoted in an email.
_ROLE_PLACEHOLDER_RX = re.compile(
    r"\(\s*cold\b|\bcold (?:internship|outreach|pitch|email)\b|\bhiring now\b|\byc company\b|"
    r"\bremote internship \(post\)\b|\bgeneral (?:internship|application|role)\b|\bunknown\b|"
    r"\bno role\b|\bnot stated\b|\bopen application\b", re.I)


def is_placeholder_role(role: str = "") -> bool:
    """True when the stored role is empty or a scraped label/note rather than a real role title."""
    r = re.sub(r"\s+", " ", str(role or "")).strip(" .,-")
    if not r or r.lower() in _ROLE_PLACEHOLDERS:
        return True
    return bool(_ROLE_PLACEHOLDER_RX.search(r))
_NUMBERED_START_RX = re.compile(r"^\s*\d{1,2}[a-z]?[.)]\s+", re.I)
_OLD_INTRO_RX = _ANY_INTRO_RX


def _lead_role_kind(lead, role_title: str = "", role_kind: str = "", company_text: str = "") -> str:
    req = str(getattr(lead, "requested_role", "") or "").strip()
    if req:
        return classify_role_kind(req, "", "")
    if role_kind:
        return role_kind
    return classify_role_kind(
        role_title or str(getattr(lead, "role", "") or ""),
        str(getattr(lead, "raw_text", "") or ""),
        company_text or str(getattr(lead, "site_text", "") or ""),
    )


def _role_opener(lead, role_title: str = "", role_kind: str = "", company_text: str = "") -> str:
    role = str(role_title or getattr(lead, "role", "") or "").strip()
    kind = _lead_role_kind(lead, role_title, role_kind, company_text)
    return cold_opening_line(str(getattr(lead, "company", "") or ""), role, kind)


_PAST_TENSE = {
    "build": "built", "wire": "wired", "provision": "provisioned", "write": "wrote", "design": "designed",
    "set": "set", "add": "added", "create": "created", "make": "made", "use": "used", "implement": "implemented",
    "deploy": "deployed", "ship": "shipped", "run": "ran", "automate": "automated", "test": "tested",
    "fix": "fixed", "debug": "debugged", "integrate": "integrated", "optimize": "optimized", "reduce": "reduced",
    "cut": "cut", "scale": "scaled", "migrate": "migrated", "verify": "verified", "configure": "configured",
    "harden": "hardened", "monitor": "monitored", "develop": "developed", "lead": "led", "teach": "taught",
    "learn": "learned", "get": "got", "keep": "kept", "turn": "turned", "bring": "brought", "handle": "handled",
    "manage": "managed", "own": "owned", "drive": "drove", "grow": "grew", "hold": "held", "put": "put",
    "read": "read", "send": "sent", "spend": "spent", "split": "split", "take": "took", "throw": "threw",
    "understand": "understood", "win": "won", "work": "worked", "lock": "locked", "model": "modelled",
    "structure": "structured", "streamline": "streamlined", "simplify": "simplified", "improve": "improved",
    "secure": "secured", "protect": "protected", "track": "tracked", "trace": "traced", "query": "queried",
    "cache": "cached", "index": "indexed", "parse": "parsed", "validate": "validated", "enforce": "enforced",
    "document": "documented", "containerize": "containerized", "orchestrate": "orchestrated", "instrument": "instrumented",
    "benchmark": "benchmarked", "profile": "profiled", "refactor": "refactored", "replace": "replaced",
    "eliminate": "eliminated", "prevent": "prevented", "catch": "caught", "resolve": "resolved",
    "reconcile": "reconciled", "audit": "audited", "settle": "settled", "convert": "converted", "expose": "exposed",
    "return": "returned", "serve": "served", "store": "stored", "stream": "streamed", "sync": "synced",
}


def _past_verb(phrase: str) -> str:
    words = (phrase or "").strip().split()
    if not words:
        return phrase
    low = re.sub(r"[^a-z]", "", words[0].lower())
    past = _PAST_TENSE.get(low)
    if past is None:
        if low.endswith("e"):
            past = low + "d"
        elif low.endswith("y") and len(low) > 1 and low[-2] not in "aeiou":
            past = low[:-1] + "ied"
        else:
            past = low + "ed"
    return " ".join([past] + words[1:])


# Varied, direct stems for project sentences (never the same stem twice in one email, never "Recently, I worked on").
_STORY_STEMS = (
    "I worked on {p}, where I {act}.",
    "For {p}, I {act}.",
    "On {p}, I {act}.",
    "{p} is where I {act}.",
)
_OLD_STORY_RX = re.compile(
    r"(?:Recently,\s*)?I worked on ([A-Z][\w-]*),?\s+which taught me how to ([^.\n]+)\.", re.I)
_OLD_STORY_TAIL_RX = re.compile(r",?\s*which taught me how to ([a-z]+)", re.I)


def _rewrite_project_stems(text: str) -> str:
    """Replace the old copy-pasted 'Recently, I worked on X, which taught me how to Y.' stem with varied, direct
    past-tense sentences so two project sentences never open the same way."""
    counter = {"n": 0}

    def _repl(m):
        p = m.group(1)
        act = _past_verb(m.group(2).strip())
        stem = _STORY_STEMS[counter["n"] % len(_STORY_STEMS)]
        counter["n"] += 1
        return stem.format(p=p, act=act)

    t = _OLD_STORY_RX.sub(_repl, text or "")
    t = _OLD_STORY_TAIL_RX.sub(lambda m: ", where I " + _past_verb(m.group(1)), t)
    return t


_PROJECT_CONTEXT = {
    "AuditLens": "a FastAPI + pgvector audit platform",
    "CueBolt": "a TypeScript computer-use agent",
    "AssetFlow": "a NestJS + Postgres asset ERP",
    "VendorBridge": "a Node + Postgres ledger ERP",
}
_PROJECT_CONTEXT_HINT_RX = re.compile(
    r"\b(platform|agent|erp|app|application|service|tool|system|fastapi|pgvector|postgres|nestjs|typescript|node)\b",
    re.I)
_CAUSE_EFFECT_RXS = [
    re.compile(r"(?:In|For|On)\s+AuditLens,\s*I (?:built|wrote|created) 17 prompt[- ]?injection (?:test )?cases? so "
               r"(?:that )?(?:wrong )?non[- ]?refusals? (?:stay|stayed|remain|remained) at 0(?: across \d+ rows)?\.?",
               re.I),
    re.compile(r"I (?:built|wrote|created) (?:17|62)[^.\n]*prompt[- ]?injection[^.\n]*\bso\b[^.\n]*non[- ]?refusals?"
               r"[^.\n]*at 0[^.\n]*\.?", re.I),
    re.compile(r"(?:the )?prompt[- ]?injection (?:test )?cases? (?:keep|kept|make|made|ensure|ensured)[^.\n]*"
               r"non[- ]?refusals?[^.\n]*\.?", re.I),
]
_AUDITLENS_CAUSE_FIX = (
    "AuditLens is a FastAPI + pgvector audit platform: its refusal gate and verbatim citations "
    "keep wrong non-refusals at 0, checked by a 62-case harness with 17 prompt-injection cases.")


def _apply_project_context(text: str) -> str:
    """First mention of each project gets 3-5 words of context in cold-email prose."""
    out_lines = []
    for ln in (text or "").splitlines():
        if "http" in ln or re.match(r"^\s*(AssetFlow|VendorBridge|AuditLens|CueBolt)\s*:", ln):
            out_lines.append(ln)
            continue
        for name, ctx in _PROJECT_CONTEXT.items():
            m = re.search(r"\b" + re.escape(name) + r"\b", ln, re.I)
            if not m:
                continue
            tail = re.split(r"(?<=[.!?])\s+", ln[m.end():], maxsplit=1)[0][:120]
            if _PROJECT_CONTEXT_HINT_RX.search(tail):
                continue
            rest = re.sub(r"^\s*,\s*", " ", ln[m.end():])
            ln = ln[:m.start()] + f"{ln[m.start():m.end()]}, {ctx}," + rest
        out_lines.append(ln)
    return "\n".join(out_lines)


def _fix_cold_phrasing(text: str) -> str:
    """Phrasing fixes for ALL cold emails:
    * tests never 'prevent' failures: name the mechanism (refusal gate, verbatim citations) and the test count as proof
    * first mention of every project carries 3-5 words of context
    * 'queued clicks' in CueBolt is fenced mid-stream
    * never two sentences in a row that open with 'Happy to'
    """
    t = text or ""
    for rx in _CAUSE_EFFECT_RXS:
        if rx.search(t):
            t = rx.sub(_AUDITLENS_CAUSE_FIX, t)
            break
    t = re.sub(r"((?:fenced|blocked|intercepted)[^.\n]{0,60}queued clicks)(?!\s+mid-stream)", r"\1 mid-stream", t, flags=re.I)
    t = _apply_project_context(t)
    lines = []
    for ln in t.splitlines():
        parts = re.split(r"(?<=[.!?])\s+", ln)
        seen = False
        for i, s in enumerate(parts):
            if re.match(r"^\s*Happy to\b", s):
                if seen:
                    parts[i] = re.sub(r"^\s*Happy to\b", "I'd be glad to", s, count=1)
                seen = True
        lines.append(" ".join(parts))
    return "\n".join(lines)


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


_ROLE_LIKE_RX = re.compile(
    r"\b(?:intern(?:ship)?|engineer(?:ing)?|developer|designer|analyst|scientist|architect|consultant|"
    r"manager|specialist|associate|executive|programmer|devops|sre|administrator|coordinator|officer|"
    r"assistant|trainee|apprentice|fellow|researcher|writer|marketer|recruiter)\b", re.I)


def technical_artifact(company_text: str = "") -> tuple[str, str]:
    """(url, snippet) of the ONE fetched technical page (docs / changelog / GitHub / API / blog) when present in the
    stored site text. A /careers page is not a technical artifact -> ("", "")."""
    m = _TECH_PAGE_RX.search(company_text or "")
    if not m:
        return "", ""
    url = m.group(1).strip()
    snippet = re.sub(r"\s+", " ", m.group(2) or "").strip()
    if len(snippet) < 120 or re.search(r"/(careers?|jobs?|join|about|team)(/|$)", url, re.I):
        return "", ""
    return url, snippet[:1200]


def failure_mode_hint(raw_text: str = "", role: str = "") -> str:
    """Tier-2 hint: ONE real failure mode derived from the JD / hiring post stack (never from homepage copy)."""
    hay = f"{jd_only_text(raw_text)}\n{role or ''}"
    for rx, hint in _FAILURE_MODES:
        if rx.search(hay):
            return hint
    return ""


def opener_tier(lead, company_text: str = "", role_kind: str = "") -> dict:
    """Pick the FIRST tier that actually exists (never fall back to homepage marketing copy).
    Returns {"tier": 1|2|3, "tech_url", "snippet", "hint"}."""
    url, snippet = technical_artifact(company_text)
    if url:
        return {"tier": 1, "tech_url": url, "snippet": snippet, "hint": ""}
    hint = failure_mode_hint(str(getattr(lead, "raw_text", "") or ""), str(getattr(lead, "role", "") or ""))
    if hint:
        return {"tier": 2, "tech_url": "", "snippet": "", "hint": hint}
    return {"tier": 3, "tech_url": "", "snippet": "", "hint": ""}


def opener_is_acceptable(sentence: str, *, tier: int, company: str = "", company_text: str = "") -> bool:
    """True when sentence 1 is a valid opener for this tier: no flattery/site-summary bans, not a company summary,
    <= ~22 words (small slack), and either a direct role opener or a concrete Tier-1/2 technical hook."""
    s = (sentence or "").strip()
    if not s:
        return False
    if _OPENER_BANNED_RX.search(s):
        return False
    if _ROLE_PLACEHOLDER_RX.search(s):
        return False                      # scraped label / note quoted as the role ("cold internship pitch")
    if is_company_summary_opener(s, company, company_text,
                                 technical=(tier == 1 and bool(_TECH_OPENER_RX.search(s)))):
        return False
    if len(s.split()) > OPENER_MAX_WORDS + 4:
        return False
    if COLD_OPENING_RX.match(s):
        return True                       # direct role opener (Tier 3 style) is acceptable at any tier
    if tier in (1, 2) and _TECH_OPENER_RX.search(s):
        return True                       # Tier 1/2 concrete technical detail / failure mode
    return False


def cold_opening_line(company: str = "", role: str = "", role_kind: str = "") -> str:
    """Tier-3 honest fallback opener (no technical artifact and no stack-specific failure mode):
    'Reaching out about the <role> role at <Company>.' — zero flattery, zero site summary."""
    comp = re.sub(r"\s+", " ", str(company or "")).strip(" .,-")
    r = re.sub(r"\s+", " ", str(role or "")).strip(" .,-")
    if not is_placeholder_role(r) and len(r) <= 60 and _ROLE_LIKE_RX.search(r):
        return f"{COLD_OPENING_PREFIX} the {r} role at {comp}." if comp else f"{COLD_OPENING_PREFIX} the {r} role."
    kind = (role_kind or "").strip().lower()
    phrase = ROLE_PHRASES.get(kind, ROLE_PHRASES[DEFAULT_ROLE_KIND])
    return (f"{COLD_OPENING_PREFIX} a remote {phrase} internship at {comp}." if comp
            else f"{COLD_OPENING_PREFIX} a remote {phrase} internship.")


def has_cold_opening(text: str) -> bool:
    return bool(COLD_OPENING_RX.match((text or "").lstrip("\n")))


def _ensure_cold_opening(text: str, *, is_linkedin: bool, is_application: bool, lead,
                         company_text: str = "", role_title: str = "", role_kind: str = "") -> str:
    """Cold emails open straight with a valid tiered opener. Strips fake-flattery / site-summary / redundant-ask
    openers and falls back to the Tier-3 role line whenever the model's first sentence is not acceptable for the
    tier (Tier 1 = fetched technical artifact, Tier 2 = JD failure mode, Tier 3 = honest role-only fallback)."""
    if is_linkedin or is_application or str(getattr(lead, "source", "") or "").lower() == "gmail-alert":
        return text
    stripped = (text or "").lstrip("\n")
    if not stripped:
        return text
    comp = str(getattr(lead, "company", "") or "")
    role = role_title or str(getattr(lead, "role", "") or "")
    # 1) drop leading fake-flattery / "came across your site" / "love what you're building" opener sentence(s)
    cleaned = stripped
    for _ in range(3):
        m = _COLD_FLATTERY_OPENER_RX.match(cleaned)
        if not m:
            break
        cleaned = cleaned[m.end():].lstrip()
    was_flattery = cleaned != stripped
    stripped = cleaned
    if not stripped:
        return cold_opening_line(comp, role, role_kind)
    parts = _SENT_SPLIT.split(stripped, maxsplit=1)
    first = parts[0].strip()
    rest = parts[1] if len(parts) > 1 else ""
    # 2) flattery removed: also drop a leftover duplicate "I'm writing about the ... role." sentence
    if was_flattery and _COLD_REDUNDANT_ASK_RX.match(first):
        m2 = _COLD_REDUNDANT_ASK_RX.match(stripped)
        stripped = stripped[m2.end():].lstrip() if m2 else stripped
        parts = _SENT_SPLIT.split(stripped, maxsplit=1)
        first = parts[0].strip() if parts else ""
        rest = parts[1] if len(parts) > 1 else ""
        if not stripped:
            return cold_opening_line(comp, role, role_kind)
    tier_info = opener_tier(lead, company_text, role_kind)
    tier = tier_info["tier"]
    if opener_is_acceptable(first, tier=tier, company=comp, company_text=company_text):
        return stripped if was_flattery else text
    if tier == 2 and tier_info.get("hint"):
        # Deterministic Tier-2 fallback: keep the JD-stack failure mode instead of dropping to Tier 3.
        opening = tier_info["hint"]
        first = ""
    else:
        opening = cold_opening_line(comp, role, role_kind)
        if (is_company_summary_opener(first, comp, company_text) or _COLD_REDUNDANT_ASK_RX.match(first)
                or _ROLE_PLACEHOLDER_RX.search(first)):
            first = ""
    tail = f"{first} {rest}".strip() if first else rest.strip()
    return f"{opening} {tail}".strip() if tail else opening


def _insert_intro_after_first_sentence(t: str, line: str) -> str:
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


def _ensure_intro(text: str, *, is_linkedin: bool, lead, role_title: str = "", role_kind: str = "",
                  company_text: str = "", is_application: bool = False) -> str:
    kind = _lead_role_kind(lead, role_title, role_kind, company_text)
    mode = effective_intern_mode(lead, include_india=not is_application)
    line = intro_line(kind, mode)
    t = _ANY_INTRO_RX.sub(line, text or "")
    if is_linkedin:
        if line in t:
            return t
        req = str(getattr(lead, "requested_role", "") or "").strip()
        if req or normalize_intern_mode(getattr(lead, "intern_mode", "") or "") or mode != "remote_only":
            return _insert_intro_after_first_sentence(t, line)
        return t
    if line in t:
        return t
    return _insert_intro_after_first_sentence(t, line)


_AVAILABILITY_ASK_RX = re.compile(
    r"\b(?:open\s+to|consider|considering|possible|okay\s+with|ok\s+with|fine\s+with|flexible\s+(?:on|with|about)|"
    r"scope\s+for|chance\s+of|opportunit(?:y|ies)\s+for|whether)\b[^?\n]{0,70}\b(?:remote|hybrid|work\s+from\s+home|wfh|on[- ]?site)\b"
    r"|\b(?:remote|hybrid|work\s+from\s+home|wfh)\b[^?\n]{0,50}\?",
    re.I)


def _ensure_availability_ask(text: str, *, lead, is_linkedin: bool = False) -> str:
    """When Bhavesh explicitly asked to check a work mode (work_mode_ask) and the post itself is not remote,
    make sure the draft asks about it as a polite availability QUESTION instead of asserting the role is remote."""
    q = availability_question(getattr(lead, "work_mode_ask", "") or "")
    if not q:
        return text
    wm = str(getattr(lead, "work_mode", "") or "").strip().lower()
    if wm == "remote" or (getattr(lead, "remote", False) and wm != "onsite"):
        return text                      # the post itself is remote: no need to ask about remote availability
    t = (text or "").rstrip()
    if _AVAILABILITY_ASK_RX.search(t):
        return text
    if not t:
        return q
    return t + (" " if is_linkedin else " ") + q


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
    if has_valid_intro(first) or first == intro_line(_lead_role_kind(lead, role_title, role_kind, company_text),
                                                     effective_intern_mode(lead)):
        return text
    tier = opener_tier(lead, company_text, _lead_role_kind(lead, role_title, role_kind, company_text))["tier"]
    if is_company_summary_opener(first, getattr(lead, "company", "") or "", company_text,
                                 technical=(tier == 1 and bool(_TECH_OPENER_RX.search(first)))):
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
    t = _rewrite_project_stems(t)   # "Recently, I worked on X, which taught me how to Y." -> varied direct stems

    # sign-off + attachment claim + resume offer + closer / application pitch cleanup
    lines = _strip_signoff_lines(t.splitlines())
    t = "\n".join(lines).strip()
    is_cold = ((not is_linkedin) and (not is_application)
               and str(getattr(lead, "source", "") or "").lower() != "gmail-alert")
    if is_cold:
        t = _fix_cold_phrasing(t)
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
                                company_text=company_text, role_title=role_title, role_kind=rk)
    rest = _fix_summary_opener(rest, is_linkedin=is_linkedin, lead=lead, role_title=role_title,
                               company_text=company_text, role_kind=rk)
    rest = _ensure_intro(rest, is_linkedin=is_linkedin, lead=lead, role_title=role_title, role_kind=rk,
                         company_text=company_text, is_application=is_application)
    rest = _ensure_availability_ask(rest, lead=lead, is_linkedin=is_linkedin)

    include_closer = (not is_linkedin) and (not is_application)
    kind = recipient_kind(str(getattr(lead, "contact_role", "") or ""))
    if closer is None and include_closer:
        closer_key, closer = pick_closer(kind, closer_idx, closer_history,
                                         str(getattr(lead, "contact_role", "") or ""), role_kind=rk)
    elif closer is not None and closer_key is None:
        closer_key = "custom"

    # Every project named in the draft must carry its exact repo URL, and the link block stays at max 2
    # project repos (+ portfolio + optional CueBolt demo). The model may answer an application question with
    # a project outside the top-2 ranked pair, so named projects take precedence over unmentioned ranked ones.
    effective_ranked = list(ranked or [])
    if rest and profile:
        try:
            from . import project_ranker as _pr
            _bank = _pr._bank_from_profile(profile, None)
            _named = _pr.project_names_in_text(rest, list(_bank.keys()))
            if _named:
                _ranked_by_name = {str(getattr(rp, "name", "") or "").lower(): rp
                                   for rp in effective_ranked}
                _ordered_names = [str(getattr(rp, "name", "")) for rp in effective_ranked
                                  if str(getattr(rp, "name", "")).lower() in {n.lower() for n in _named}]
                _ordered_names += [n for n in _named if n.lower() not in {x.lower() for x in _ordered_names}]
                _named_refs = []
                for _nm in _ordered_names:
                    _rp = _ranked_by_name.get(_nm.lower())
                    if _rp is not None:
                        _named_refs.append(_rp)
                        continue
                    _entry = _bank.get(_nm) or {}
                    _gh = str(_entry.get("github_url") or _entry.get("url") or "").strip()
                    if not _gh:
                        continue
                    _named_refs.append(_pr.RankedProject(
                        name=_nm, github_url=_gh,
                        demo_url=str(_entry.get("demo_url") or "").strip(),
                        demo_note=_pr._demo_note(_entry), link_line=_pr._link_line(_nm, _entry),
                        meta=_entry))
                _rest_ranked = [rp for rp in effective_ranked
                                if str(getattr(rp, "name", "")).lower() not in {n.lower() for n in _named}]
                effective_ranked = _named_refs + _rest_ranked
                if len(_named_refs) <= 2:
                    effective_ranked = effective_ranked[:2]
        except Exception:  # noqa: BLE001
            pass

    core = f"{greeting}\n\n{rest}".strip() if rest else greeting
    out = _assemble_tail(core, ranked=effective_ranked, attach_resume=attach_resume, include_closer=include_closer,
                         closer=closer or "", is_linkedin=is_linkedin,
                         include_resume_line=(not is_application and not is_linkedin), is_cold=is_cold)
    # final tidy
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out, {"closer_key": closer_key or "", "closer": closer or "", "greeting": greeting,
                 "recipient_kind": kind, "role_kind": rk,
                 "intern_mode": effective_intern_mode(lead, include_india=not is_application),
                 "intro_line": intro_line(rk, effective_intern_mode(lead, include_india=not is_application)),
                 "work_mode_ask": normalize_work_mode_ask(getattr(lead, "work_mode_ask", "") or "")}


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
