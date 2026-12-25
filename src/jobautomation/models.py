"""Lead model and lifecycle states."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional

# Lifecycle:
#  discovered -> enriched -> verified -> drafted -> pending_approval -> approved -> sent
#                                  \-> rejected (policy) / low_score / failed
STATUS_DISCOVERED = "discovered"
STATUS_ENRICHED = "enriched"
STATUS_VERIFIED = "verified"
STATUS_REJECTED = "rejected"        # failed a hard policy (unpaid, no remote, no stipend, …)
STATUS_LOW_SCORE = "low_score"      # scored below threshold
STATUS_PENDING = "pending_approval" # drafted, waiting for you
STATUS_SKIPPED = "skipped"          # you pressed Skip
STATUS_APPROVED = "approved"
STATUS_SENT = "sent"
STATUS_REPLIED = "replied"
STATUS_FAILED = "failed"
STATUS_DRAFT_ONLY = "gmail_draft"   # approved & saved as Gmail draft (SEND_MODE=draft)

VERIFY_VALID = "valid"              # upstream verifier says valid
VERIFY_ACCEPT_ALL = "accept_all"    # domain accepts everything (risky but deliverable-ish)
VERIFY_MX_OK = "mx_ok"              # syntax + MX ok, not SMTP/API verified
VERIFY_INVALID = "invalid"
VERIFY_UNKNOWN = "unknown"

SENDABLE_VERIFY = {VERIFY_VALID, VERIFY_ACCEPT_ALL}


@dataclass
class Lead:
    company: str = ""
    domain: str = ""
    source: str = ""                # yc | hn-whohiring | remotive | jobicy | remoteok | arbeitnow | himalayas | rss:<name> | ats:<name> | linkedin | wellfound | paste
    source_url: str = ""
    role: str = ""
    remote: bool = False
    stipend_signal: bool = False    # paid/stipend keyword present
    unpaid_signal: bool = False
    intern: bool = False
    funded: bool = False
    funding_summary: str = ""
    stack_hits: list[str] = field(default_factory=list)
    contact_name: str = ""
    contact_first: str = ""
    contact_last: str = ""
    contact_role: str = ""          # founder | cto | head of eng | ... (free text)
    contact_email: str = ""
    verify_status: str = VERIFY_UNKNOWN
    verify_detail: str = ""
    score: int = 0
    raw_text: str = ""              # post/description/article text used for drafting
    pub_date: str = ""              # ISO date of the post/article if known
    # drafting outputs
    fit: str = ""
    subject: str = ""
    body: str = ""
    matched_project: str = ""
    resume_track: str = ""          # ai | backend
    one_line_hook: str = ""
    status: str = STATUS_DISCOVERED
    followup_stage: int = 0
    sent_at: str = ""
    last_error: str = ""
    id: Optional[int] = None

    def to_row(self) -> dict:
        d = asdict(self)
        d["remote"] = int(bool(self.remote))
        d["stipend_signal"] = int(bool(self.stipend_signal))
        d["unpaid_signal"] = int(bool(self.unpaid_signal))
        d["intern"] = int(bool(self.intern))
        d["funded"] = int(bool(self.funded))
        d["stack_hits"] = ",".join(self.stack_hits or [])
        return d
