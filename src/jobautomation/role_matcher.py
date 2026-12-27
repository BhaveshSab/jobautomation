"""Unfair-advantage role matcher + honest eligibility gap check.

Matches the job description against the candidate's workflow_tools and each project's verified
`capabilities` (never invented skills) to pick ONE featured project, list the concrete matches to
surface in the answer, and flag honest eligibility gaps against `candidate_context`
(e.g. final-year CS/IT requirement vs a 3rd-year Electrical Engineering student; 6-month full-time
availability when `full_time_availability_note` is null).

Shared by the email drafter and `/fill` (works with a plain profile dict or a qa_writer.Facts).
"""
from __future__ import annotations

import re

# (key, jd regex, project weights, workflow tools that make it an unfair advantage, advantage line)
_SIGNALS = [
    ("mcp_coding_agents",
     re.compile(r"\bmcp\b[^.\n]{0,80}\b(?:claude|cursor|copilot|codex|ai coding)\b|"
                r"\b(?:claude|cursor|copilot)\b[^.\n]{0,60}\bmcp\b|\bai coding (?:agents?|tools?)\b", re.I),
     {"AuditLens": 4}, ["Claude Code"],
     "MCP + Claude/Cursor/Copilot -> Claude Code + AuditLens MCP server (6 read-only tools)"),
    ("mcp", re.compile(r"\bmcp\b|model context protocol", re.I),
     {"AuditLens": 2}, ["Claude Code"], "MCP server experience -> AuditLens (6 read-only MCP tools)"),
    ("adversarial_tests",
     re.compile(r"adversarial|hostile users|e2e tests?|end-to-end tests?|test automation|integration tests?|"
                r"test coverage|write tests?|automated tests?", re.I),
     {"AssetFlow": 2, "VendorBridge": 2}, ["Playwright", "GitHub Actions"],
     "adversarial + end-to-end test coverage -> AssetFlow (451 automated checks) and VendorBridge (692 automated checks)"),
    ("auth", re.compile(r"\b(?:auth(?:entication|orization)?|oauth|rbac|sso|jwt|sign-?in|permissions?)\b", re.I),
     {"VendorBridge": 2, "AssetFlow": 1}, [], "auth + RBAC -> VendorBridge (httpOnly JWT, vendor-scoped RBAC) and AssetFlow (4-role authorization)"),
    ("payments",
     re.compile(r"\b(?:payments?|billing|ledgers?|stripe|webhooks?|invoic(?:e|ing)|checkout|subscriptions?|fintech)\b", re.I),
     {"VendorBridge": 3}, [], "payments + webhook settlement -> VendorBridge (row-locked double-entry ledger, signed Stripe webhooks)"),
    ("multi_tenant", re.compile(r"multi-?tenant|tenants?|tenant isolation", re.I),
     {"VendorBridge": 2, "AssetFlow": 1}, [], "multi-tenant + roles -> VendorBridge (vendor-scoped RBAC) and AssetFlow (4-role authorization)"),
    ("agents",
     re.compile(r"\bagentic\b|computer[- ]use|\b(?:ai|llm|autonomous|tool[- ]using)\s+agents?\b|"
                r"\btool[- ]use\b|\btool[- ]calling\b|\bagents? that\b", re.I),
     {"CueBolt": 3}, [], "async agents / LLM tool use -> CueBolt (concurrent loops, intent/UI fencing, 0 stray clicks)"),
    ("async_ui", re.compile(r"\basync\b|websockets?|real-?time|\breact\b|frontend|\bui\b", re.I),
     {"CueBolt": 1, "VendorBridge": 1}, [], "async UI -> CueBolt (WebRTC, latest-frame backpressure) and VendorBridge (React 19 SPA)"),
    ("frontend_ui",
     re.compile(r"\breact\b|next\.?js|frontend|front-end|typescript|\bui\b|component|accessib|\bwcag\b|\baria\b|"
                r"design system|testing library|tailwind|\bcss\b|single-page|\bspa\b", re.I),
     {"VendorBridge": 2, "AssetFlow": 2}, ["Playwright"],
     "React/TypeScript UI -> VendorBridge (23-route React 19 SPA) and AssetFlow (17 React.lazy views, WAI-ARIA 1.2 combobox, 128 Testing Library tests)"),
    ("rag",
     re.compile(r"\brag\b|retrieval|vector (?:db|database|search)|pgvector|citations?|grounded|compliance|\baudit", re.I),
     {"AuditLens": 3}, [], "RAG with verbatim citations -> AuditLens (pgvector hybrid retrieval, refusal gate)"),
    ("python_backend", re.compile(r"\bpython\b|fastapi|django|flask", re.I),
     {"AuditLens": 2}, [], "Python/FastAPI -> AuditLens"),
    ("node_fullstack", re.compile(r"\bnode(?:\.?js)?\b|express|nestjs|typescript|javascript|\breact\b|full-?stack|next\.?js", re.I),
     {"VendorBridge": 2, "AssetFlow": 2}, [], "Node/React full-stack -> VendorBridge and AssetFlow"),
    ("devops",
     re.compile(r"terraform|\baws\b|\bec2\b|\bs3\b|infra(?:structure)?|devops|ci/cd|github actions|docker|observability|prometheus|grafana|deploy", re.I),
     {"AssetFlow": 3}, ["GitHub Actions", "Docker Compose"], "Terraform + AWS + CI -> AssetFlow (Terraform on AWS EC2, 12-job GitHub Actions pipeline)"),
    ("data_integrity",
     re.compile(r"transactions?|consisten(?:cy|t)|row locks?|idempoten|concurren(?:cy|t)|double-entry|integrity", re.I),
     {"VendorBridge": 2, "AssetFlow": 2}, [], "transactional integrity -> VendorBridge (row locks, append-only ledger) and AssetFlow (transactional outbox)"),
    ("sql", re.compile(r"\bsql\b|postgres(?:ql)?|prisma|database|schema", re.I),
     {"VendorBridge": 1, "AssetFlow": 1, "AuditLens": 1}, ["SQLite"], "PostgreSQL/Prisma schema work -> VendorBridge (25 models) and AssetFlow"),
]

# workflow tool -> regex that shows the JD asks for that way of working
_WORKFLOW_HINTS = {
    "claude code": re.compile(r"\bclaude\b|\bcursor\b|\bcopilot\b|ai coding (?:agents?|tools?)|coding agents?", re.I),
    "playwright": re.compile(r"\bplaywright\b|e2e tests?|end-to-end tests?|browser (?:tests?|automation)", re.I),
    "github actions": re.compile(r"github actions|\bci/cd\b|\bci\b|continuous integration|pipeline", re.I),
    "docker compose": re.compile(r"docker(?: compose)?|containers?", re.I),
    "n8n": re.compile(r"\bn8n\b|workflow automation|no-code automation", re.I),
    "sqlite": re.compile(r"sqlite|embedded (?:db|database)|\bsql\b", re.I),
}

_PROJECT_ORDER = ["VendorBridge", "AssetFlow", "AuditLens", "CueBolt"]
_STOP = {"and", "the", "with", "for", "that", "this", "from", "into", "your", "you", "our", "are", "will",
         "using", "used", "use", "build", "built", "work", "workflow", "workflows", "apps", "app"}


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]{2,}", (s or "").lower()) if w not in _STOP}


def _resolve_inputs(profile=None, facts=None, candidate_context=None, proof_bank=None,
                    workflow_tools=None):
    ctx: dict = {}
    bank: dict = {}
    tools: list[str] = []
    if facts is not None:
        bank = dict(getattr(facts, "project_bank", {}) or {})
        ctx = dict(getattr(facts, "candidate_context", {}) or {})
        tools = list(getattr(facts, "workflow_tools", []) or [])
    if profile:
        af = (profile or {}).get("autofill") or {}
        bank = bank or {str(k): dict(v or {}) for k, v in (af.get("project_proof_bank") or {}).items()}
        ctx = ctx or dict((profile or {}).get("candidate_context") or {})
        if not tools:
            wf = af.get("workflow_tools") or ctx.get("workflow_tools") or []
            tools = list(wf) if isinstance(wf, list) else []
    if candidate_context:
        ctx = {**ctx, **dict(candidate_context)}
    if proof_bank:
        bank = {**bank, **{str(k): dict(v or {}) for k, v in proof_bank.items()}}
    if workflow_tools:
        tools = list(workflow_tools)
    if not tools:
        tools = list(ctx.get("workflow_tools") or [])
    return ctx, bank, tools


def _jd_bullets(jd_text: str) -> list[str]:
    out: list[str] = []
    for ln in (jd_text or "").splitlines():
        s = re.sub(r"^\s*[-*•·]\s*", "", ln).strip()
        if 12 <= len(s) <= 220 and not s.endswith(":"):
            out.append(s)
    return out[:24]


def _eligibility_gaps(jd_text: str, ctx: dict, duration_hint: str = "") -> list[dict]:
    if not ctx:
        return []
    jd = jd_text or ""
    low = jd.lower()
    gaps: list[dict] = []
    degree = str(ctx.get("degree_status") or "3rd-year B.Tech in Electrical Engineering")
    uni = str(ctx.get("university") or "Punjab Engineering College (PEC), Chandigarh")
    if ctx.get("is_final_year") is False and re.search(
            r"final[- ]year|recent graduate|graduating (?:in )?(?:19|20)\d{2}|final year student", low):
        gaps.append({
            "code": "FINAL_YEAR",
            "requirement": "Final-year student or recent graduate",
            "candidate": degree,
            "disclosure": f"I'm a {degree} student at {uni}, so I'm not in my final year yet.",
            "needs_human": False,
        })
    if ctx.get("is_cs_it_major") is False and (
            re.search(r"computer science|information technology|\bcs\b", low)
            or re.search(r"\b(?:CS|IT)\b", jd)):   # uppercase IT only: the English word "it" is not a degree requirement
        gaps.append({
            "code": "MAJOR",
            "requirement": "CS, IT or a related field",
            "candidate": degree,
            "disclosure": f"My degree is in Electrical Engineering, not CS or IT.",
            "needs_human": False,
        })
    avail_note = ctx.get("full_time_availability_note")
    if not avail_note:
        m_full = re.search(r"full[- ]time[^.\n]{0,60}?(\d{1,2})\s*months?", low) or \
                 re.search(r"(\d{1,2})\s*months?[^.\n]{0,40}full[- ]time", low)
        m_dur = m_full or re.search(r"available full[- ]time", low)
        if m_dur and (re.search(r"full[- ]time", low) and (m_full or re.search(r"\b\d{1,2}\s*months?\b", (duration_hint or "") + " " + low))):
            months = m_full.group(1) if m_full else ""
            if not months:
                md = re.search(r"(\d{1,2})\s*months?", (duration_hint or "") + " " + low)
                months = md.group(1) if md else ""
            phrase = (f"I can confirm my {months}-month remote availability once we chat" if months
                      else "I can confirm my remote availability once we chat")
            gaps.append({
                "code": "FULL_TIME",
                "requirement": f"Available full-time for {months + ' months' if months else 'the internship'}",
                "candidate": "availability not confirmed",
                "disclosure": phrase + ".",
                "needs_human": True,
            })
    return gaps


def match_role(jd_text: str, *, profile=None, facts=None, candidate_context=None,
               proof_bank=None, workflow_tools=None, duration_hint: str = "") -> dict:
    """Return featured project, JD matches, advantages and honest eligibility gaps for a JD."""
    jd = jd_text or ""
    ctx, bank, tools = _resolve_inputs(profile, facts, candidate_context, proof_bank, workflow_tools)
    tools_low = {str(t).lower() for t in tools}
    known = [p for p in bank if isinstance(bank.get(p), dict)] or list(bank.keys())
    scores: dict[str, float] = {p: 0.0 for p in known}
    advantages: list[str] = []
    jd_matches: list[dict] = []
    for key, rx, weights, need_tools, line in _SIGNALS:
        if not rx.search(jd):
            continue
        present = [p for p in weights if p in scores]
        if not present:
            continue
        tool_ok = (not need_tools) or any(t.lower() in tools_low for t in need_tools)
        for p in present:
            scores[p] += weights[p] * (1.0 if tool_ok else 0.5)
        if tool_ok:
            if line not in advantages:
                advantages.append(line)
            jd_matches.append({"requirement": key.replace("_", " "), "project": present[0],
                               "evidence": line, "tools": [t for t in need_tools if t.lower() in tools_low]})
    # capability overlap: JD tokens vs each project's verified capabilities
    jd_tokens = _tokens(jd)
    cap_hits: dict[str, list[str]] = {}
    for p in known:
        caps = bank.get(p, {}).get("capabilities") or []
        hits = []
        for cap in caps:
            ct = _tokens(str(cap))
            if ct and len(ct & jd_tokens) >= max(1, min(2, len(ct))):
                hits.append(str(cap))
        cap_hits[p] = hits
        scores[p] = scores.get(p, 0.0) + 0.5 * len(hits)
    # workflow tools directly named in the JD
    tools_matched = [t for t in tools if t.lower() in _WORKFLOW_HINTS and _WORKFLOW_HINTS[t.lower()].search(jd)]
    for t in tools_matched:
        if t.lower() == "claude code" and "MCP + Claude/Cursor/Copilot -> Claude Code + AuditLens MCP server (6 read-only tools)" not in advantages:
            advantages.insert(0, "MCP + Claude/Cursor/Copilot -> Claude Code + AuditLens MCP server (6 read-only tools)")
    # featured project: highest score among projects that have a confirmed repo link (a featured project
    # must be linkable with its exact github_url; VendorBridge stays null until confirmed).
    linkable = [p for p in known if (bank.get(p, {}).get("github_url") or "").strip()]
    pool = linkable or known
    ranked = sorted(pool, key=lambda p: (-scores.get(p, 0.0), _PROJECT_ORDER.index(p) if p in _PROJECT_ORDER else 99, p))
    featured = ranked[0] if ranked and scores.get(ranked[0], 0.0) > 0 else (ranked[0] if ranked else "")
    secondary = ""
    for p in ranked[1:]:
        if p != featured and scores.get(p, 0.0) > 0:
            secondary = p
            break
    if not secondary and len(ranked) > 1:
        secondary = ranked[1]
    # project-specific matches for the prompt (capabilities + signal evidence)
    for p in [featured, secondary]:
        if not p:
            continue
        for cap in cap_hits.get(p, [])[:2]:
            if not any(m.get("evidence") == cap for m in jd_matches):
                jd_matches.append({"requirement": "capability", "project": p, "evidence": cap, "tools": []})
    gaps = _eligibility_gaps(jd, ctx, duration_hint=duration_hint)
    note = " ".join(g["disclosure"] for g in gaps).strip()
    needs_human = any(g.get("needs_human") for g in gaps)
    assumptions: list[str] = []
    for g in gaps:
        if g.get("needs_human"):
            assumptions.append(f"{g['requirement']} is not confirmed in profile.yaml (full_time_availability_note is null)")
    return {
        "featured_project": featured,
        "secondary_project": secondary,
        "scores": {p: round(v, 2) for p, v in scores.items()},
        "jd_matches": jd_matches[:6],
        "tools_matched": tools_matched,
        "advantages": advantages[:4],
        "eligibility_gaps": gaps,
        "eligibility_gap_note": note,
        "needs_human_review": needs_human,
        "unverified_assumptions": assumptions,
        "github_urls": {p: (bank.get(p, {}).get("github_url") or "") for p in known},
    }


def audit_lines(role_match: dict | None) -> list[str]:
    """Compact audit lines for the Telegram pre-send review card."""
    if not role_match:
        return []
    lines: list[str] = []
    adv = list(role_match.get("advantages") or [])
    matches = [str(m.get("evidence")) for m in (role_match.get("jd_matches") or []) if m.get("evidence")]
    shown = adv or matches
    if shown:
        lines.append("JD matches surfaced: " + "; ".join(shown[:2]))
    else:
        lines.append("JD matches surfaced: none")
    gaps = list(role_match.get("eligibility_gaps") or [])
    if gaps:
        parts = []
        for g in gaps:
            tag = "needs your confirmation" if g.get("needs_human") else "disclose"
            parts.append(f"{g.get('requirement')} ({tag})")
        lines.append("Eligibility flag: " + "; ".join(parts))
    else:
        lines.append("Eligibility flag: none found")
    return lines


def profile_evidence_gaps(profile: dict | None) -> list[str]:
    """Evidence fields in profile.yaml that still need the candidate's confirmation (doctor + audit)."""
    prof = profile or {}
    af = prof.get("autofill") or {}
    bank = af.get("project_proof_bank") or prof.get("project_proof_bank") or {}
    ctx = prof.get("candidate_context") or {}
    gaps: list[str] = []
    for name, b in bank.items():
        if not isinstance(b, dict):
            continue
        url = str(b.get("github_url") or "").strip()
        if not url:
            status = str(b.get("github_url_status") or "missing")
            gaps.append(f"{name}: github_url missing ({status}) — cannot be the featured project until confirmed")
        elif re.fullmatch(r"https://github\.com/[^/]+/?", url):
            gaps.append(f"{name}: github_url is a bare profile URL, not a repo ({url})")
        for m in b.get("canonical_metrics") or []:
            if not isinstance(m, dict):
                continue
            ver = str(m.get("verification") or "").strip().lower()
            src = str(m.get("source") or "").strip().lower()
            if ver in ("needs_confirmation", "unverified", "needs_review") or "needs confirmation" in src:
                gaps.append(f"{name}: metric {m.get('value')} {m.get('unit') or ''} needs confirmation "
                            f"(source: {m.get('source') or 'unknown'})")
        lessons = [l for l in (b.get("lessons_learned") or []) if isinstance(l, dict)]
        unverified = [l for l in lessons if l.get("verified") is not True]
        if not lessons:
            gaps.append(f"{name}: lessons_learned missing — lesson questions stay blank (needs_human)")
        elif unverified:
            gaps.append(f"{name}: {len(unverified)}/{len(lessons)} lessons_learned not verified (verified: false) — "
                        f"lesson questions stay blank until you confirm them")
    for key in ("degree_status", "university", "is_final_year", "is_cs_it_major", "work_mode", "timezone"):
        if key not in ctx or ctx.get(key) in (None, ""):
            gaps.append(f"candidate_context.{key} missing")
    if not ctx.get("workflow_tools"):
        gaps.append("candidate_context.workflow_tools missing or empty")
    if ctx.get("full_time_availability_note") in (None, ""):
        gaps.append("candidate_context.full_time_availability_note is null — full-time duration answers say "
                    "'I can confirm my ... availability once we chat' and need your confirmation")
    return gaps


# ---------------------------------------------------------------------------
# relevance-selected project evidence lines (for emails + /fill prompts)
# ---------------------------------------------------------------------------

_LINE_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "under", "after", "before", "while",
    "when", "where", "which", "who", "what", "why", "how", "are", "was", "were", "has", "have", "had", "its",
    "it's", "not", "but", "can", "can't", "could", "would", "should", "will", "than", "then", "them", "they",
    "their", "there", "here", "each", "every", "only", "also", "just", "more", "most", "some", "any", "all",
    "one", "two", "per", "via", "out", "off", "own", "same", "other", "such", "about", "across", "between",
    "both", "so", "if", "on", "in", "to", "of", "at", "by", "as", "an", "a", "is", "be", "been", "or", "up",
    "down", "you", "your", "we", "our", "us", "it", "no", "yes", "do", "does", "did", "make", "made", "use",
    "used", "using", "run", "runs", "run", "keep", "keeps", "stay", "stays", "stored", "round", "well",
}


def _line_tokens(text: str) -> set[str]:
    toks = set()
    for w in re.findall(r"[a-z0-9][a-z0-9+#.]*", (text or "").lower()):
        w = w.strip(".")
        if len(w) < 2 or w in _LINE_STOP:
            continue
        toks.add(w)
        if w.endswith(".js"):
            toks.add(w[:-3])
    return toks


def _line_relevance(line: str, jd_tokens: set[str], jd_low: str) -> float:
    score = 0.0
    for t in _line_tokens(line):
        if t in jd_tokens:
            score += 1.0 if len(t) >= 4 else 0.6
        elif len(t) >= 5 and t in jd_low:
            score += 0.5
    return score


def select_relevant_lines(jd_text: str, *, profile=None, facts=None, candidate_context=None,
                          proof_bank=None, workflow_tools=None, per_project: int = 6) -> dict[str, list[str]]:
    """Pick the evidence lines of each project that match THIS posting (startup / careers page / LinkedIn post).

    Deterministic keyword-overlap ranking over `project_proof_bank.<Project>.evidence_lines`; ties keep the
    profile's own order, and the chosen lines are returned in their original order so answers read naturally.
    """
    _ctx, bank, _tools = _resolve_inputs(profile, facts, candidate_context, proof_bank, workflow_tools)
    jd = jd_text or ""
    jd_low = jd.lower()
    jd_tokens = _line_tokens(jd)
    out: dict[str, list[str]] = {}
    for name, b in bank.items():
        if not isinstance(b, dict):
            continue
        lines = [str(l).strip() for l in (b.get("evidence_lines") or []) if str(l).strip()]
        if not lines:
            continue
        scored = sorted(enumerate(lines), key=lambda p: (-_line_relevance(p[1], jd_tokens, jd_low), p[0]))
        keep = scored[:per_project] if (per_project and per_project < len(lines)) else scored
        out[name] = [lines[i] for i, _ in sorted(keep, key=lambda p: p[0])]
    return out


def resume_facts_for_posting(profile: dict | None, jd_text: str, *, per_project: int = 6) -> str:
    """resume_facts with each project's evidence bullets narrowed to the lines most relevant to this posting.

    Header lines (name + exact URL + demo link) and the "(Best for: ...)" hint stay verbatim; only the
    detail bullets under each proof-bank project are swapped for the relevance-selected subset.
    """
    prof = profile or {}
    facts_text = str(prof.get("resume_facts") or "")
    sel = select_relevant_lines(jd_text, profile=prof, per_project=per_project)
    if not facts_text or not sel:
        return facts_text
    sel_ci = {k.lower(): (k, v) for k, v in sel.items()}
    header_rx = re.compile(r"^(\s*)-\s+([A-Za-z][A-Za-z0-9]*)\s+[—–-]\s")
    out: list[str] = []
    cur: str | None = None
    cur_indent = 0
    emitted = False
    for ln in facts_text.splitlines():
        m = header_rx.match(ln)
        if m and m.group(2).lower() in sel_ci:
            cur = m.group(2).lower()
            cur_indent = len(m.group(1))
            emitted = False
            out.append(ln)
            continue
        if cur is not None:
            indent = len(ln) - len(ln.lstrip())
            if not ln.strip():
                out.append(ln)
                continue
            if indent <= cur_indent:
                # any non-blank line at the header's own indent ends the block (next project / next section)
                cur = None
            elif re.match(r"^\s*-\s+", ln):
                # detail bullet of the current project: swap the whole bullet list for the selected subset once
                if not emitted:
                    out.extend((" " * indent) + "- " + x for x in sel_ci[cur][1])
                    emitted = True
                continue
        out.append(ln)
    return "\n".join(out)
