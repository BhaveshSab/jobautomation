"""Dynamic project ordering for cold/application emails.

Ranks two projects from `config/profile.yaml` (`project_proof_bank`) so Project #1 matches the
company's problem, opening hook, JD and email subject (never one fixed order).

Rules (from the upgrade spec):
  * payments / checkout / ledger / webhooks / order state / e-commerce / fintech -> VendorBridge, AssetFlow
  * cloud / AWS / Docker / Terraform / Kubernetes / CI/CD / infra / NestJS / PostgreSQL / backups / ERP
    -> AssetFlow, VendorBridge
  * prompt-injection / evals / RAG / FastAPI / pgvector / MCP / Python AI -> AuditLens, CueBolt
  * computer-use agents / voice / WebRTC / TypeScript async UI / automation / Claude Code tools
    -> CueBolt, AuditLens
  * frontend / React 19 / Next.js / accessibility / WAI-ARIA / performance -> AssetFlow or VendorBridge
    depending on which keyword leads the JD, the other #2
  * Teaching / DSA + backend hybrid -> AssetFlow, VendorBridge (keep "Teaching" in the subject)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_PAYMENT_RX = re.compile(
    r"\b(payments?|checkout|ledgers?|webhooks?|order state|orders?|e-?commerce|fintech|billing|"
    r"invoices?|invoicing|stripe|subscriptions?|gift cards?|marketplace|transactions?|accounts? payable|"
    r"settlement|refunds?|payouts?|cart|sellouts?|catalog)\b", re.I)
_INFRA_RX = re.compile(
    r"\b(cloud|aws|docker|terraform|kubernetes|k8s|ci/cd|ci-cd|infra(?:structure)?|nestjs|postgres(?:ql)?|"
    r"backups?|restore|erp|s3|ec2|devops|deploy(?:ment)?s?|encoding|observability|prometheus|grafana|"
    r"github actions|platform engineering|site reliability|sre)\b", re.I)
_AI_RX = re.compile(
    r"\b(prompt[- ]injection|evals?|evaluations?|\brag\b|fastapi|pgvector|\bmcp\b|python\s+ai|llm|"
    r"grounded|citations?|retrieval|vector\s+dbs?|genai|agents? that|compliance)\b", re.I)
_AGENT_RX = re.compile(
    r"\b(computer[- ]use|agents?|agentic|voice|webrtc|typescript\s+async|async\s+ui|automation|"
    r"claude code|tool[- ]use|tool calling|browser automation|concurrent|computer use)\b", re.I)
_FRONTEND_RX = re.compile(
    r"\b(frontend|front-end|react(?:\s*19)?|next\.?js|accessib(?:ility)?|wai-aria|\baria\b|performance|"
    r"web\s+ui|ui\s+engineer|typescript\s+ui|component|design system)\b", re.I)
_FRONTEND_ASSET_RX = re.compile(
    r"(react\.?lazy|wai-aria|\baria\b|accessib|next\.?js|performance|first load|146\s*kb|testing library|"
    r"code[- ]split|combobox)", re.I)
_FRONTEND_VENDOR_RX = re.compile(
    r"(23\s+routes|react\s*19\s+spa|single[- ]page|\bspa\b|106|76[- ]check|route[- ]level|code splitting|"
    r"chromium|e2e\s+checks?)", re.I)
_TEACHING_RX = re.compile(
    r"\b(teaching|instructor|tutor|mentor(?:ing)?|dsa|data structures|algorithms|competitive programming|"
    r"leetcode|codeforces)\b", re.I)


@dataclass
class RankedProject:
    name: str
    github_url: str = ""
    demo_url: str = ""
    demo_note: str = ""
    link_line: str = ""
    meta: dict = field(default_factory=dict)


_DEFAULT_BANK = {
    "VendorBridge": {"name": "VendorBridge", "github_url": "https://github.com/BhaveshSab/VendorBridge-kagnus",
                     "has_readme_demo_video": True},
    "AssetFlow": {"name": "AssetFlow", "github_url": "https://github.com/BhaveshSab/assetflow",
                  "has_readme_demo_video": True},
    "AuditLens": {"name": "AuditLens", "github_url": "https://github.com/BhaveshSab/auditlens",
                  "has_readme_demo_video": True},
    "CueBolt": {"name": "CueBolt", "github_url": "https://github.com/BhaveshSab/cuebolt",
                "demo_url": "https://bhaveshsab.github.io/Cuebolt/demo/", "has_readme_demo_video": True},
}


def _bank_from_profile(profile: dict | None, bank: dict | None) -> dict:
    out = {k: dict(v) for k, v in _DEFAULT_BANK.items()}
    if bank:
        out.update({str(k): dict(v or {}) for k, v in bank.items()})
    elif profile:
        af = (profile or {}).get("autofill") or {}
        out.update({str(k): dict(v or {}) for k, v in (af.get("project_proof_bank") or {}).items()})
    return out


def _score(rx: re.Pattern, text: str, cap: int = 6) -> int:
    if not text:
        return 0
    return min(cap, len(rx.findall(text)))


def _weighted(rx: re.Pattern, subject: str, role: str, company: str, jd: str) -> int:
    return (4 * _score(rx, subject) + 4 * _score(rx, role) + 2 * _score(rx, company)
            + min(3, _score(rx, jd, cap=3)))


def is_teaching_role(role: str = "", subject: str = "") -> bool:
    return bool(_TEACHING_RX.search(role or "") or _TEACHING_RX.search(subject or ""))


def expected_order(*, profile: dict | None = None, bank: dict | None = None,
                   company: str = "", role: str = "", subject: str = "", jd_text: str = "",
                   company_text: str = "") -> list[str]:
    """Return the two project names in the order Project #1 must lead, Project #2 second."""
    b = _bank_from_profile(profile, bank)
    role_s = role or ""
    subj = subject or ""
    comp = company or ""
    jd = ((jd_text or "") + "\n" + (company_text or ""))[:20000]

    # Teaching / DSA + backend hybrid: keep "Teaching" in the subject, AssetFlow first, VendorBridge second.
    if is_teaching_role(role_s, subj) or (not role_s and not subj and _TEACHING_RX.search(jd)):
        return ["AssetFlow", "VendorBridge"]

    votes: dict[tuple[str, str], int] = {}

    def vote(order: tuple[str, str], weight: int) -> None:
        if weight <= 0:
            return
        if order[0] not in b or order[1] not in b:
            # fall back to whatever exists in the bank
            avail = [n for n in order if n in b]
            if len(avail) < 2:
                avail += [n for n in ("AssetFlow", "VendorBridge", "AuditLens", "CueBolt") if n in b and n not in avail]
            order = (avail[0], avail[1])
        votes[order] = votes.get(order, 0) + weight

    vote(("VendorBridge", "AssetFlow"), _weighted(_PAYMENT_RX, subj, role_s, comp, jd))
    vote(("AssetFlow", "VendorBridge"), _weighted(_INFRA_RX, subj, role_s, comp, jd))
    vote(("AuditLens", "CueBolt"), _weighted(_AI_RX, subj, role_s, comp, jd))
    vote(("CueBolt", "AuditLens"), _weighted(_AGENT_RX, subj, role_s, comp, jd))

    fe_all = _weighted(_FRONTEND_RX, subj, role_s, comp, jd)
    if fe_all:
        fe_asset = _weighted(_FRONTEND_ASSET_RX, subj, role_s, comp, jd)
        fe_vendor = _weighted(_FRONTEND_VENDOR_RX, subj, role_s, comp, jd)
        if fe_asset > fe_vendor:
            vote(("AssetFlow", "VendorBridge"), fe_all + fe_asset)
        elif fe_vendor > fe_asset:
            vote(("VendorBridge", "AssetFlow"), fe_all + fe_vendor)
        else:
            vote(("AssetFlow", "VendorBridge"), fe_all)

    if not votes:
        return ["AssetFlow", "VendorBridge"]
    # deterministic tie-break: order of insertion (payments, infra, ai, agents, frontend)
    best = max(votes.items(), key=lambda kv: (kv[1], -list(votes.keys()).index(kv[0])))
    return [best[0][0], best[0][1]]


def _demo_note(entry: dict) -> str:
    demo_url = str(entry.get("demo_url") or "").strip()
    if demo_url:
        return f"demo: {demo_url}"
    if entry.get("has_readme_demo_video"):
        return "(demo in README)"
    return ""


def _link_line(name: str, entry: dict) -> str:
    gh = str(entry.get("github_url") or entry.get("url") or "").strip()
    note = _demo_note(entry)
    base = f"{name}: {gh}" if gh else f"{name}:"
    return f"{base} {note}".strip()


def rank_projects(*, profile: dict | None = None, bank: dict | None = None,
                  company: str = "", role: str = "", subject: str = "", jd_text: str = "",
                  company_text: str = "") -> list[RankedProject]:
    """Return the two ranked projects with exact repo URL, demo note and clean link line."""
    b = _bank_from_profile(profile, bank)
    names = expected_order(profile=profile, bank=bank, company=company, role=role, subject=subject,
                           jd_text=jd_text, company_text=company_text)
    out: list[RankedProject] = []
    for name in names:
        entry = b.get(name) or {}
        demo_url = str(entry.get("demo_url") or "").strip()
        gh = str(entry.get("github_url") or entry.get("url") or "").strip()
        out.append(RankedProject(
            name=name,
            github_url=gh,
            demo_url=demo_url,
            demo_note=_demo_note(entry),
            link_line=_link_line(name, entry),
            meta=entry,
        ))
    return out


def project_names_in_text(text: str, names: list[str] | None = None) -> list[str]:
    """Project names in order of first appearance in prose (URLs stripped first)."""
    prose = re.sub(r"https?://[^\s)<>\"']+", " ", text or "")
    names = list(names or ["AssetFlow", "VendorBridge", "AuditLens", "CueBolt"])
    low = prose.lower()
    found = []
    for n in names:
        m = re.search(r"\b" + re.escape(n.lower()) + r"\b", low)
        if m:
            found.append((m.start(), n))
    found.sort()
    return [n for _, n in found]
