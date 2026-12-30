"""Lead model, lifecycle states and row (de)serialization."""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from typing import Optional

# Canonical granular lifecycle states:
# new -> rejected_hard | failed_fetch (retryable, max 3) | rejected_score (post-fetch/score)
#      -> enriched (verified contact ready for draft) | held_accept_all (manual review)
#      -> drafted (awaiting human approval) -> approved -> sent (or gmail_draft in draft mode)
#      -> replied | bounced
STATUS_NEW = "new"
STATUS_FAILED_FETCH = "failed_fetch"
STATUS_REJECTED_HARD = "rejected_hard"
STATUS_REJECTED_SCORE = "rejected_score"
STATUS_ENRICHED = "enriched"
STATUS_HELD_ACCEPT_ALL = "held_accept_all"
STATUS_DRAFTED = "drafted"
STATUS_SENT = "sent"
STATUS_REPLIED = "replied"
STATUS_BOUNCED = "bounced"

# Legacy statuses retained so pre-existing DB rows & integrations still work:
STATUS_DISCOVERED = "discovered"
STATUS_VERIFIED = "verified"
STATUS_REJECTED = "rejected"
STATUS_LOW_SCORE = "low_score"
STATUS_PENDING = "pending_approval"
STATUS_SKIPPED = "skipped"
STATUS_APPROVED = "approved"
STATUS_FAILED = "failed"
STATUS_DRAFT_ONLY = "gmail_draft"   # approved & saved as Gmail draft (SEND_MODE=draft), not yet sent

DRAFT_PENDING_STATUSES = ("drafted", "pending_approval")
# Lead states that mean we already committed effort/contact to this company (used by cooldown)
CONTACT_ACTIVE_STATUSES = ("enriched", "drafted", "pending_approval", "approved", "sent", "gmail_draft", "replied", "bounced")

VERIFY_VALID = "valid"              # upstream verifier says valid / deliverable / verified
VERIFY_CATCH_ALL = "catch_all"      # domain accepts everything (risky — held unless ALLOW_ACCEPT_ALL_SEND=1)
VERIFY_ACCEPT_ALL = VERIFY_CATCH_ALL  # legacy alias; canonical stored value is 'catch_all'
VERIFY_MX_OK = "mx_ok"              # syntax + MX ok, not SMTP/API verified
VERIFY_INVALID = "invalid"
VERIFY_UNKNOWN = "unknown"

SENDABLE_VERIFY = {VERIFY_VALID}


@dataclass
class Lead:
    company: str = ""
    domain: str = ""
    source: str = ""                # yc | hn-whohiring | remotive | jobicy | remoteok | arbeitnow | himalayas | rss:<name> | launch:... | show-hn | ats:... | linkedin | wellfound | paste
    source_url: str = ""
    role: str = ""
    requested_role: str = ""      # explicit role Bhavesh typed in Telegram (post link or /hr), not persisted to DB
    intern_mode: str = ""        # explicit work type from Telegram: remote_only | summer_only | both
    # Copy-pasted / zero-JD posts: the post text is kept separate from Bhavesh's own instruction
    # ("ask them for remote AI intern available"), so the instruction never leaks into the post data.
    raw_post_text: str = ""      # the pasted post itself (raw_text may additionally carry the instruction line)
    user_instruction: str = ""   # Bhavesh's explicit note for this draft, not persisted to DB
    work_mode_ask: str = ""      # explicit work-mode ask from the note: remote | hybrid | onsite (asked as a question)
    requested_resume_track: str = ""  # explicit CV track from the note: ai | backend | devops | frontend
    remote: bool = False
    stipend_signal: bool = False    # paid/stipend signal present (local)
    unpaid_signal: bool = False
    intern: bool = False
    funded: bool = False
    funding_summary: str = ""
    stack_hits: list[str] = field(default_factory=list)
    contact_name: str = ""
    contact_first: str = ""
    contact_last: str = ""
    contact_role: str = ""          # explicit role or "" / "unknown" / "generic" — NEVER defaulted to "founder"
    contact_email: str = ""
    verify_status: str = VERIFY_UNKNOWN
    verify_detail: str = ""
    score: int = 0
    raw_text: str = ""
    pub_date: str = ""              # real initial publish date (not 'last updated')
    fit: str = ""
    subject: str = ""
    body: str = ""
    matched_project: str = ""
    resume_track: str = ""          # ai | backend | devops | frontend
    one_line_hook: str = ""
    status: str = STATUS_NEW
    followup_stage: int = 0
    sent_at: str = ""
    last_error: str = ""
    id: Optional[int] = None

    # ---- new columns (added via idempotent migrations on existing DBs) ----
    company_domain: str = ""        # canonical root company domain for dedup & 90-day cooldown
    lane: str = "cold"              # cold | apply_manual
    application_link: str = ""      # verbatim external apply link (Himalayas etc.), never rewritten
    first_seen_at: str = ""         # local first-seen timestamp (protects against updated_at bumps)
    last_attempt_at: str = ""
    retry_count: int = 0
    drafted_at: str = ""
    verified_at: str = ""
    pub_date_is_updated: bool = False
    sources: str = ""               # comma-separated merged source labels
    candidate_emails: list[str] = field(default_factory=list)
    decision_makers: list[dict] = field(default_factory=list)
    site_text: str = ""
    site_fetched: bool = False
    work_mode: str = "unclear"      # remote | hybrid | onsite | unclear
    remote_india_eligible: Optional[bool] = None
    pay_status: str = "unknown"     # paid | unpaid | equity_only | unknown
    pay_evidence: str = ""
    funding_stage: str = "unknown"  # pre_seed | seed | series_a | series_b_plus | none | unknown
    funding_days_ago: Optional[int] = None
    funding_tier: int = 0
    funding_pub_date: str = ""      # dated funding announcement date (RSS only; never YC batch date)
    score_lane: str = ""            # dual | hiring | funded | none (from score.py)
    score_breakdown: str = ""       # JSON: funding_pts/hiring_pts/intent_pts/dual_bonus/stack_pts/penalty_pts/total
    is_genuine: Optional[bool] = None
    genuineness_confidence: int = 0
    classification_json: str = ""
    email_provider: str = ""        # post_inline | site_inline | hunter | datagma | snov | tomba | salesql | pattern | manual
    email_verifier: str = ""        # hunter_finder | zerobounce | salesql | reoon | hunter_verifier | datagma | mx_only | none
    email_verification_status: str = ""
    finder_attempts: list[dict] = field(default_factory=list)    # [{provider, outcome, error_code_or_reason}]
    verifier_attempts: list[dict] = field(default_factory=list)  # [{provider, outcome, error_code_or_reason}]
    manual_override: bool = False
    gmail_draft_id: str = ""
    gmail_message_id: str = ""
    gmail_thread_id: str = ""
    attach_resume: bool = True
    personalization_evidence: str = ""
    apply_deadline: str = ""
    linkedin_comment: str = ""
    linkedin_dm: str = ""
    linkedin_connect_note: str = ""
    audit_json: str = ""            # shared linter verdict (JSON): hard/soft/review codes, coverage, links
    audit_summary: str = ""         # compact human audit lines shown on the Telegram review card
    review_blocked: bool = False    # hard lint errors survived the rewrite -> never promoted to ready-to-send

    def to_row(self) -> dict:
        d = asdict(self)
        for b in ("remote", "stipend_signal", "unpaid_signal", "intern", "funded",
                  "pub_date_is_updated", "site_fetched", "manual_override", "attach_resume", "review_blocked"):
            d[b] = int(bool(getattr(self, b)))
        d["remote_india_eligible"] = None if self.remote_india_eligible is None else int(bool(self.remote_india_eligible))
        d["stack_hits"] = ",".join(self.stack_hits or [])
        d["candidate_emails"] = json.dumps(self.candidate_emails or [], ensure_ascii=False)
        d["decision_makers"] = json.dumps(self.decision_makers or [], ensure_ascii=False)
        d["finder_attempts"] = json.dumps(self.finder_attempts or [], ensure_ascii=False)
        d["verifier_attempts"] = json.dumps(self.verifier_attempts or [], ensure_ascii=False)
        return d

    @classmethod
    def from_row(cls, row) -> "Lead":
        keys = set(cls.__dataclass_fields__)
        data = {k: row[k] for k in row.keys() if k in keys}
        for b in ("remote", "stipend_signal", "unpaid_signal", "intern", "funded",
                  "pub_date_is_updated", "site_fetched", "manual_override", "review_blocked"):
            data[b] = bool(data.get(b, 0))
        data["attach_resume"] = True if data.get("attach_resume") is None else bool(data.get("attach_resume"))
        rie = data.get("remote_india_eligible")
        data["remote_india_eligible"] = None if rie is None else bool(rie)
        sh = data.get("stack_hits")
        data["stack_hits"] = [s for s in sh.split(",") if s] if isinstance(sh, str) else (list(sh) if isinstance(sh, list) else [])
        for jf in ("candidate_emails", "decision_makers", "finder_attempts", "verifier_attempts"):
            val = data.get(jf)
            if isinstance(val, str):
                try:
                    data[jf] = json.loads(val) if val.strip() else []
                except json.JSONDecodeError:
                    data[jf] = []
            elif val is None:
                data[jf] = []
        if data.get("funding_days_ago") is not None:
            try:
                data["funding_days_ago"] = int(data["funding_days_ago"])
            except (ValueError, TypeError):
                data["funding_days_ago"] = None
        return cls(**data)
