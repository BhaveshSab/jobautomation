"""Environment-driven settings. Everything is overridable via .env or real env vars.

Relative paths (DB, resumes, config files) resolve against the repository root,
NOT the caller's current working directory — so Windows Task Scheduler / cron
launched from anywhere never opens a fresh empty SQLite DB or misses a resume.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

try:
    from dotenv import load_dotenv
    # Real environment variables win over .env (important for schedulers & tests).
    # JOB_AUTO_CONFIG overrides the .env location entirely (e.g. non-repo installs).
    _env_override = os.environ.get("JOB_AUTO_CONFIG", "").strip()
    _candidates = ([Path(_env_override).expanduser()] if _env_override else []) + [
        REPO_ROOT / ".env",
        Path.cwd() / ".env",
        Path.home() / ".config" / "jobautomation" / ".env",
    ]
    for candidate in _candidates:
        if candidate.exists():
            load_dotenv(candidate, override=False)
except Exception:  # dotenv optional at import time
    pass


def resolve_path(value: str) -> str:
    """Expand ~ and env vars; resolve relative paths against repo root (never CWD)."""
    raw = os.path.expandvars(os.path.expanduser(str(value or "").strip()))
    if not raw:
        return str(REPO_ROOT / "jobautomation.db")
    if raw == ":memory:":
        return raw
    p = Path(raw)
    if not p.is_absolute():
        p = REPO_ROOT / p
    return str(p.resolve())


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _india_region_selected() -> bool:
    """True when the configured job-search regions include India (profile.yaml job_search / ELIGIBLE_REGIONS)."""
    try:
        from . import eligibility
        return bool(eligibility.india_selected())
    except Exception:  # noqa: BLE001
        return True


_SECRET_ENV_KEYS = (
    "GEMINI_API_KEY", "GEMINI_API_KEY2", "GEMINI_API_KEY3", "GEMINI_API_KEY4",
    "HUNTER_API_KEY", "HUNTER_API_KEY2", "HUNTER_API_KEY3",
    "DATAGMA_API_KEY", "ZEROBOUNCE_API_KEY",
    "SNOV_CLIENT_ID", "SNOV_CLIENT_SECRET", "TOMBA_API_KEY", "TOMBA_SECRET_KEY",
    "SALESQL_MCP_KEY", "SALESQL_BACKUP_MCP_KEY", "REOON_API_KEY",
    "OPENROUTER_API_KEY", "OPENROUTER_API_KEY2", "GROQ_API_KEY", "GROQ_API_KEY2", "GROQ_API_KEY3",
    "NVIDIA_API_KEY", "KITANI_API_KEY", "TOKENHARBOR_API_KEY", "INFERAFT_API_KEY", "DEEPSEEK_API_KEY",
    "PROSPEO_API_KEY", "TELEGRAM_BOT_TOKEN", "JINA_API_KEY", "HIMALAYAS_API_KEY",
    "JSEARCH_API_KEY", "RAPIDAPI_KEY", "BLUESKY_APP_PASSWORD", "GITHUB_TOKEN",
)
_URL_SECRET_QS = re.compile(r"([?&](?:api_key|apikey|apiid|key|token|access_token|auth_key)=)([^&\s]+)", re.I)
_AI_KEY = re.compile(r"AIza[A-Za-z0-9_\-]{20,}")
_BEARER_TOKEN = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.I)


def redact_secrets(text: str) -> str:
    """Strip API keys/tokens from any string before logging or storing last_error."""
    s = str(text or "")
    for env_key in _SECRET_ENV_KEYS:
        val = os.environ.get(env_key, "")
        if val and len(val) >= 6 and val in s:
            s = s.replace(val, "***")
    s = _URL_SECRET_QS.sub(r"\1***", s)
    s = _AI_KEY.sub("***", s)
    s = _BEARER_TOKEN.sub(r"\1***", s)
    return s


FINDER_ORDER_DEFAULT = ("hunter", "datagma", "snov", "tomba", "salesql")
# New Part A spec order (active providers first): MyEmailVerifier -> QuickEmailVerification ->
# ZeroBounce(disabled by default) -> SalesQL verify -> Reoon -> Verifalia.
VERIFIER_ORDER_DEFAULT = ("myemailverifier", "quickemailverification", "zerobounce",
                          "salesql_verify", "reoon", "verifalia")
_FINDER_ORDER_ALIASES = {"salesql_mcp": "salesql", "salesql_verify": "salesql"}
_VERIFIER_ORDER_ALIASES = {"salesql": "salesql_verify", "salesql_verify_email": "salesql_verify",
                           "zb": "zerobounce", "qev": "quickemailverification",
                           "quickemail": "quickemailverification", "mew": "myemailverifier",
                           "myemail_verifier": "myemailverifier"}


def parse_provider_order(raw: str, default: tuple[str, ...], aliases: dict | None = None) -> list[str]:
    """Parse a comma-separated waterfall order; unknown names ignored, empty -> default order."""
    out: list[str] = []
    for part in str(raw or "").split(","):
        name = part.strip().lower().replace("-", "_")
        name = (aliases or {}).get(name, name)
        if name in default and name not in out:
            out.append(name)
    return out or list(default)


@dataclass
class Settings:
    gemini_api_key: str = field(default_factory=lambda: os.environ.get("GEMINI_API_KEY", "").strip())
    gemini_api_key2: str = field(default_factory=lambda: os.environ.get("GEMINI_API_KEY2", "").strip())
    gemini_api_key3: str = field(default_factory=lambda: os.environ.get("GEMINI_API_KEY3", "").strip())
    gemini_api_key4: str = field(default_factory=lambda: os.environ.get("GEMINI_API_KEY4", "").strip())
    gemini_model: str = field(default_factory=lambda: os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite")
    gemini_model_fallbacks: str = field(default_factory=lambda: os.environ.get("GEMINI_MODEL_FALLBACKS", "gemini-3.5-flash,gemini-3-flash-lite").strip())
    # Low-volume drafting (emails + follow-ups) uses GEMINI_DRAFT_MODEL on GEMINI_API_KEY3 (with fallback to other keys).
    gemini_draft_model: str = field(default_factory=lambda: os.environ.get("GEMINI_DRAFT_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash")
    gemini_draft_model_fallbacks: str = field(default_factory=lambda: os.environ.get("GEMINI_DRAFT_MODEL_FALLBACKS", "gemini-4-hydrogen,gemini-3.5-flash,gemini-3.5-flash-lite").strip())
    gemini_timeout_seconds: int = field(default_factory=lambda: _int("GEMINI_TIMEOUT_SECONDS", 35))
    gemini_draft_timeout_seconds: int = field(default_factory=lambda: _int("GEMINI_DRAFT_TIMEOUT_SECONDS", 90))
    gemini_min_interval_seconds: float = field(default_factory=lambda: _float("GEMINI_MIN_INTERVAL_SECONDS", 4.0))
    # ---- Backup LLM providers (OpenAI-compatible Chat Completions) ----
    # Used automatically when Gemini fails (quota/429/5xx/timeout/missing key): after LLM_BACKUP_AFTER_FAILURES
    # failed Gemini attempts the client immediately switches to the best live backup model, and also as the
    # final fallback if every Gemini key/model is exhausted.
    # Keys are optional; set them yourself in .env (OPENROUTER_API_KEY / GROQ_API_KEY / NVIDIA_API_KEY).
    openrouter_api_key: str = field(default_factory=lambda: os.environ.get("OPENROUTER_API_KEY", "").strip())
    openrouter_api_key2: str = field(default_factory=lambda: os.environ.get("OPENROUTER_API_KEY2", "").strip())
    # "openrouter/free" routes each request to a currently available free model (verified live Dec 2026).
    openrouter_model: str = field(default_factory=lambda: os.environ.get("OPENROUTER_MODEL", "openrouter/free").strip() or "openrouter/free")
    openrouter_model_fallbacks: str = field(default_factory=lambda: os.environ.get("OPENROUTER_MODEL_FALLBACKS", "prime-intellect/intellect-4:free,recursive/flint-v1.1:free").strip())
    # Optional dedicated draft model for emails (empty -> same as OPENROUTER_MODEL, i.e. best available).
    openrouter_draft_model: str = field(default_factory=lambda: os.environ.get("OPENROUTER_DRAFT_MODEL", "").strip())
    openrouter_draft_model_fallbacks: str = field(default_factory=lambda: os.environ.get("OPENROUTER_DRAFT_MODEL_FALLBACKS", "").strip())
    openrouter_timeout_seconds: int = field(default_factory=lambda: _int("OPENROUTER_TIMEOUT_SECONDS", 60))
    openrouter_http_referer: str = field(default_factory=lambda: os.environ.get("OPENROUTER_HTTP_REFERER", "https://github.com/BhaveshSab/jobautomation").strip())
    openrouter_app_title: str = field(default_factory=lambda: os.environ.get("OPENROUTER_APP_TITLE", "jobautomation").strip() or "jobautomation")
    groq_api_key: str = field(default_factory=lambda: os.environ.get("GROQ_API_KEY", "").strip())
    groq_api_key2: str = field(default_factory=lambda: os.environ.get("GROQ_API_KEY2", "").strip())
    groq_api_key3: str = field(default_factory=lambda: os.environ.get("GROQ_API_KEY3", "").strip())
    # Groq's strongest hosted open-weight model by default; override with GROQ_MODEL if Groq retires it.
    groq_model: str = field(default_factory=lambda: os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b")
    groq_model_fallbacks: str = field(default_factory=lambda: os.environ.get("GROQ_MODEL_FALLBACKS", "qwen/qwen3.8-27b,openai/gpt-oss-20b").strip())
    groq_draft_model: str = field(default_factory=lambda: os.environ.get("GROQ_DRAFT_MODEL", "").strip())
    groq_draft_model_fallbacks: str = field(default_factory=lambda: os.environ.get("GROQ_DRAFT_MODEL_FALLBACKS", "").strip())
    groq_timeout_seconds: int = field(default_factory=lambda: _int("GROQ_TIMEOUT_SECONDS", 60))
    # NVIDIA NIM (build.nvidia.com) — OpenAI-compatible endpoint, key starts with "nvapi-".
    nvidia_api_key: str = field(default_factory=lambda: os.environ.get("NVIDIA_API_KEY", "").strip())
    nvidia_base_url: str = field(default_factory=lambda: os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1/chat/completions").strip() or "https://integrate.api.nvidia.com/v1/chat/completions")
    nvidia_model: str = field(default_factory=lambda: os.environ.get("NVIDIA_MODEL", "qwen/qwen4-35b-a3b").strip() or "qwen/qwen4-35b-a3b")
    nvidia_model_fallbacks: str = field(default_factory=lambda: os.environ.get("NVIDIA_MODEL_FALLBACKS", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning").strip())
    nvidia_draft_model: str = field(default_factory=lambda: os.environ.get("NVIDIA_DRAFT_MODEL", "").strip())
    nvidia_draft_model_fallbacks: str = field(default_factory=lambda: os.environ.get("NVIDIA_DRAFT_MODEL_FALLBACKS", "").strip())
    nvidia_timeout_seconds: int = field(default_factory=lambda: _int("NVIDIA_TIMEOUT_SECONDS", 60))
    # Kitani (api.kitani.ai) — OpenAI-compatible. Free-tier models verified live Dec 2026:
    # qwen/qwen4-35b-a3b and qwen/qwen3.8-27b-uncensored (other catalog models are paid / 502).
    kitani_api_key: str = field(default_factory=lambda: os.environ.get("KITANI_API_KEY", "").strip())
    kitani_base_url: str = field(default_factory=lambda: os.environ.get("KITANI_BASE_URL", "https://api.kitani.ai/v1/chat/completions").strip() or "https://api.kitani.ai/v1/chat/completions")
    kitani_model: str = field(default_factory=lambda: os.environ.get("KITANI_MODEL", "qwen/qwen4-35b-a3b").strip() or "qwen/qwen4-35b-a3b")
    kitani_model_fallbacks: str = field(default_factory=lambda: os.environ.get("KITANI_MODEL_FALLBACKS", "qwen/qwen3.8-27b-uncensored").strip())
    kitani_draft_model: str = field(default_factory=lambda: os.environ.get("KITANI_DRAFT_MODEL", "").strip())
    kitani_draft_model_fallbacks: str = field(default_factory=lambda: os.environ.get("KITANI_DRAFT_MODEL_FALLBACKS", "").strip())
    kitani_timeout_seconds: int = field(default_factory=lambda: _int("KITANI_TIMEOUT_SECONDS", 60))
    # TokenHarbor (tokenharbor.ai) — OpenAI-compatible. Free models use the ":free" suffix and work without
    # a paid plan (verified live Dec 2026); paid models return 402 balance_zero on a free account.
    tokenharbor_api_key: str = field(default_factory=lambda: os.environ.get("TOKENHARBOR_API_KEY", "").strip())
    tokenharbor_base_url: str = field(default_factory=lambda: os.environ.get("TOKENHARBOR_BASE_URL", "https://tokenharbor.ai/v1/chat/completions").strip() or "https://tokenharbor.ai/v1/chat/completions")
    tokenharbor_model: str = field(default_factory=lambda: os.environ.get("TOKENHARBOR_MODEL", "deepseek-v4.1-flash:free").strip() or "deepseek-v4.1-flash:free")
    tokenharbor_model_fallbacks: str = field(default_factory=lambda: os.environ.get("TOKENHARBOR_MODEL_FALLBACKS", "deepseek-v4-flash:free,mimo-v2.6-flash:free,mimo-v2.5:free").strip())
    tokenharbor_draft_model: str = field(default_factory=lambda: os.environ.get("TOKENHARBOR_DRAFT_MODEL", "").strip())
    tokenharbor_draft_model_fallbacks: str = field(default_factory=lambda: os.environ.get("TOKENHARBOR_DRAFT_MODEL_FALLBACKS", "").strip())
    tokenharbor_timeout_seconds: int = field(default_factory=lambda: _int("TOKENHARBOR_TIMEOUT_SECONDS", 60))
    # InferaFT (inferaft.com) — OpenAI-compatible. deepseek-v4.1-flash is free up to 10M tokens/day on the
    # free plan (verified live Dec 2026); every other model returns 402 subscription_required without a plan.
    inferaft_api_key: str = field(default_factory=lambda: os.environ.get("INFERAFT_API_KEY", "").strip())
    inferaft_base_url: str = field(default_factory=lambda: os.environ.get("INFERAFT_BASE_URL", "https://inferaft.com/v1/chat/completions").strip() or "https://inferaft.com/v1/chat/completions")
    inferaft_model: str = field(default_factory=lambda: os.environ.get("INFERAFT_MODEL", "deepseek-v4.1-flash").strip() or "deepseek-v4.1-flash")
    inferaft_model_fallbacks: str = field(default_factory=lambda: os.environ.get("INFERAFT_MODEL_FALLBACKS", "").strip())
    inferaft_draft_model: str = field(default_factory=lambda: os.environ.get("INFERAFT_DRAFT_MODEL", "").strip())
    inferaft_draft_model_fallbacks: str = field(default_factory=lambda: os.environ.get("INFERAFT_DRAFT_MODEL_FALLBACKS", "").strip())
    inferaft_timeout_seconds: int = field(default_factory=lambda: _int("INFERAFT_TIMEOUT_SECONDS", 60))
    # DeepSeek is ALWAYS tried last, only when every other provider gives no response.
    deepseek_api_key: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_API_KEY", "").strip())
    deepseek_base_url: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/chat/completions").strip() or "https://api.deepseek.com/chat/completions")
    # DeepSeek's official API: deepseek-chat/deepseek-reasoner were retired 2026-07-24. The drop-in replacement is
    # deepseek-flash (DeepSeek-V4.1-Flash); thinking defaults ON there, so short drafts must opt out explicitly
    # (see gemini.py thinking: {type: disabled}, env DEEPSEEK_DISABLE_THINKING=0 to restore thinking).
    deepseek_model: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_MODEL", "deepseek-flash").strip() or "deepseek-flash")
    deepseek_model_fallbacks: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_MODEL_FALLBACKS", "").strip())
    deepseek_draft_model: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_DRAFT_MODEL", "").strip())
    deepseek_draft_model_fallbacks: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_DRAFT_MODEL_FALLBACKS", "").strip())
    deepseek_timeout_seconds: int = field(default_factory=lambda: _int("DEEPSEEK_TIMEOUT_SECONDS", 90))
    # Order in which backup providers are tried after Gemini: comma-separated "groq,nvidia,openrouter".
    # Valid names: groq, nvidia, openrouter, kitani, tokenharbor, inferaft, deepseek.
    # DeepSeek always runs last regardless of this order.
    llm_backup_order: str = field(default_factory=lambda: os.environ.get("LLM_BACKUP_ORDER", "groq,nvidia,openrouter,deepseek").strip() or "groq,nvidia,openrouter,deepseek")
    # After this many failed Gemini attempts (429/5xx/timeout/bad key/non-JSON) in one call, switch to the
    # backup provider immediately instead of grinding through every Gemini key+model first.
    llm_backup_after_failures: int = field(default_factory=lambda: max(1, _int("LLM_BACKUP_AFTER_FAILURES", 3)))
    hunter_api_key: str = field(default_factory=lambda: os.environ.get("HUNTER_API_KEY", "").strip())
    hunter_api_key2: str = field(default_factory=lambda: os.environ.get("HUNTER_API_KEY2", "").strip())
    hunter_api_key3: str = field(default_factory=lambda: os.environ.get("HUNTER_API_KEY3", "").strip())
    hunter_monthly_cap: int = field(default_factory=lambda: _int("HUNTER_MONTHLY_CAP", 50))
    hunter_domain_search: bool = field(default_factory=lambda: _bool("HUNTER_DOMAIN_SEARCH", False))
    hunter_verify: bool = field(default_factory=lambda: _bool("HUNTER_VERIFY", True))
    hunter_verify_monthly_cap: int = field(default_factory=lambda: _int("HUNTER_VERIFY_MONTHLY_CAP", 40))
    datagma_api_key: str = field(default_factory=lambda: os.environ.get("DATAGMA_API_KEY", "").strip())
    datagma_monthly_cap: int = field(default_factory=lambda: _int("DATAGMA_MONTHLY_CAP", 90))
    datagma_fallback_on_miss: bool = field(default_factory=lambda: _bool("DATAGMA_FALLBACK_ON_MISS", True))
    zerobounce_api_key: str = field(default_factory=lambda: os.environ.get("ZEROBOUNCE_API_KEY", "").strip())
    zerobounce_monthly_cap: int = field(default_factory=lambda: _int("ZEROBOUNCE_MONTHLY_CAP", 95))
    zerobounce_base_url: str = field(default_factory=lambda: os.environ.get("ZEROBOUNCE_BASE_URL", "https://api.zerobounce.net").strip().rstrip("/") or "https://api.zerobounce.net")
    # Optional fallback email finders (enabled only when their credentials are set): Snov.io -> Tomba.io
    snov_client_id: str = field(default_factory=lambda: os.environ.get("SNOV_CLIENT_ID", "").strip())
    snov_client_secret: str = field(default_factory=lambda: os.environ.get("SNOV_CLIENT_SECRET", "").strip())
    snov_daily_cap: int = field(default_factory=lambda: _int("SNOV_DAILY_CAP", 5))
    tomba_api_key: str = field(default_factory=lambda: os.environ.get("TOMBA_API_KEY", "").strip())
    tomba_secret_key: str = field(default_factory=lambda: os.environ.get("TOMBA_SECRET_KEY", "").strip())
    tomba_daily_cap: int = field(default_factory=lambda: _int("TOMBA_DAILY_CAP", 2))
    # Tomba requests can be slow: timeout is clamped to >= 180s (configurable, respects pipeline limits).
    tomba_timeout_seconds: int = field(default_factory=lambda: max(180, _int("TOMBA_TIMEOUT_SECONDS", 180)))
    # Space out Tomba calls; after the first 429/cap hit Tomba is disabled until next IST day.
    tomba_min_interval_seconds: float = field(default_factory=lambda: max(0.0, _float("TOMBA_MIN_INTERVAL_SECONDS", 2.0)))
    # SalesQL MCP server (final fallback finder #5 + fallback verifier #2; Streamable HTTP + Bearer key).
    salesql_mcp_url: str = field(default_factory=lambda: os.environ.get("SALESQL_MCP_URL", "https://mcp.salesql.com/mcp").strip() or "https://mcp.salesql.com/mcp")
    salesql_mcp_key: str = field(default_factory=lambda: os.environ.get("SALESQL_MCP_KEY", "").strip())
    salesql_backup_mcp_key: str = field(default_factory=lambda: os.environ.get("SALESQL_BACKUP_MCP_KEY", "").strip())
    # Separate IST daily credit pools: enrichment (enrich_person) vs verification (verify_email).
    salesql_daily_cap: int = field(default_factory=lambda: _int("SALESQL_DAILY_CAP", 5))
    salesql_verify_daily_cap: int = field(default_factory=lambda: _int("SALESQL_VERIFY_DAILY_CAP", 10))
    # Reoon Email Verifier (Power Mode ONLY — never quick; timeout clamped to >= 90s; max 5 concurrent).
    reoon_api_key: str = field(default_factory=lambda: os.environ.get("REOON_API_KEY", "").strip())
    reoon_daily_cap: int = field(default_factory=lambda: _int("REOON_DAILY_CAP", 20))
    reoon_timeout_seconds: int = field(default_factory=lambda: max(90, _int("REOON_TIMEOUT_SECONDS", 120)))
    reoon_concurrency: int = field(default_factory=lambda: max(1, min(5, _int("REOON_CONCURRENCY", 5))))
    # Reoon verify mode (Part A spec: Quick is cheaper but the other AI ships Power by default;
    # user sign-off kept Power as default). Set REOON_MODE=quick to opt into Quick Mode.
    reoon_mode: str = field(default_factory=lambda: os.environ.get("REOON_MODE", "power").strip().lower() or "power")
    # Local DNS MX fail-fast BEFORE any paid provider call (Part A local pre-check).
    precheck_mx_fail_fast: bool = field(default_factory=lambda: _bool("PRECHECK_MX_FAIL_FAST", True))
    # Cap on jobs fed to the LLM classifier per run (token safety).
    max_llm_jobs_per_run: int = field(default_factory=lambda: max(1, _int("MAX_LLM_JOBS_PER_RUN", 30)))
    # --- New optional providers (Part A) — all skip cleanly when blank ---
    myemailverifier_api_key: str = field(default_factory=lambda: os.environ.get("MYEMAILVERIFIER_API_KEY", "").strip())
    quickemailverification_api_key: str = field(default_factory=lambda: os.environ.get("QUICKEMAILVERIFICATION_API_KEY", "").strip())
    verifalia_user: str = field(default_factory=lambda: os.environ.get("VERIFALIA_USER", "").strip())
    verifalia_pass: str = field(default_factory=lambda: os.environ.get("VERIFALIA_PASS", "").strip())
    themuse_api_key: str = field(default_factory=lambda: os.environ.get("THEMUSE_API_KEY", "").strip())
    jooble_api_key: str = field(default_factory=lambda: os.environ.get("JOOBLE_API_KEY", "").strip())
    jooble_domain: str = field(default_factory=lambda: os.environ.get("JOOBLE_DOMAIN", "").strip())
    fullenrich_api_key: str = field(default_factory=lambda: os.environ.get("FULLENRICH_API_KEY", "").strip())
    databar_api_key: str = field(default_factory=lambda: os.environ.get("DATABAR_API_KEY", "").strip())
    hirebase_api_key: str = field(default_factory=lambda: os.environ.get("HIREBASE_API_KEY", "").strip())
    databar_waterfall_id: str = field(default_factory=lambda: os.environ.get("DATABAR_WATERFALL_ID", "").strip())
    databar_enrichment_ids: str = field(default_factory=lambda: os.environ.get("DATABAR_ENRICHMENT_IDS", "").strip())
    databar_email_verifier: str = field(default_factory=lambda: os.environ.get("DATABAR_EMAIL_VERIFIER", "").strip())
    openwebninja_jsearch_key: str = field(default_factory=lambda: os.environ.get("OPENWEBNINJA_JSEARCH_KEY", "").strip())
    # Strict fail-through waterfall order overrides (comma-separated provider names).
    finder_waterfall_order: str = field(default_factory=lambda: os.environ.get("FINDER_WATERFALL_ORDER", ",".join(FINDER_ORDER_DEFAULT)).strip())
    verifier_waterfall_order: str = field(default_factory=lambda: os.environ.get("VERIFIER_WATERFALL_ORDER", ",".join(VERIFIER_ORDER_DEFAULT)).strip())
    # Max verified contacts to collect per company (1-2). Downstream backup providers are skipped once
    # reached. ONE verified email is enough to draft/mail — a lead is never discarded for lacking a 2nd
    # contact; remaining draft capacity is filled by backfilling more qualified companies (incl. an HR /
    # recruiter contact — named HR person or hr@/careers@/talent@ inbox — as the 2nd recipient when found).
    max_contacts_per_company: int = field(default_factory=lambda: max(1, min(2, _int("MAX_CONTACTS_PER_COMPANY", 2))))
    prospeo_api_key: str = field(default_factory=lambda: os.environ.get("PROSPEO_API_KEY", "").strip())
    prospeo_verify_url: str = field(default_factory=lambda: os.environ.get("PROSPEO_VERIFY_URL", "https://api.prospeo.io/email-verifier").strip())
    jina_api_key: str = field(default_factory=lambda: os.environ.get("JINA_API_KEY", "").strip())
    jsearch_api_key: str = field(default_factory=lambda: os.environ.get("JSEARCH_API_KEY", os.environ.get("RAPIDAPI_KEY", "")).strip())
    himalayas_api_key: str = field(default_factory=lambda: os.environ.get("HIMALAYAS_API_KEY", "").strip())
    bluesky_handle: str = field(default_factory=lambda: os.environ.get("BLUESKY_HANDLE", "").strip())
    bluesky_app_password: str = field(default_factory=lambda: os.environ.get("BLUESKY_APP_PASSWORD", "").strip())
    github_token: str = field(default_factory=lambda: os.environ.get("GITHUB_TOKEN", "").strip())
    # ATS slug discovery (Google Programmable Search or Brave Search; falls back to Bing HTML)
    google_cse_api_key: str = field(default_factory=lambda: os.environ.get("GOOGLE_CSE_API_KEY", "").strip())
    google_cse_cx: str = field(default_factory=lambda: os.environ.get("GOOGLE_CSE_CX", "").strip())
    brave_search_api_key: str = field(default_factory=lambda: os.environ.get("BRAVE_SEARCH_API_KEY", "").strip())
    # GullyHire public MCP server (India startup jobs, keyless, read-only)
    gullyhire_mcp_url: str = field(default_factory=lambda: os.environ.get("GULLYHIRE_MCP_URL", "https://gullyhire.in/jobs-mcp").strip() or "https://gullyhire.in/jobs-mcp")

    # Hard & hybrid policy knobs
    reject_unpaid: bool = field(default_factory=lambda: _bool("REJECT_UNPAID", True))
    # REQUIRE_REMOTE=1 keeps the remote gate on sourced leads; the actual work-mode / region preferences
    # live in config/profile.yaml -> job_search (overridable via PREFERRED_WORK_MODES / ELIGIBLE_REGIONS /
    # ELIGIBLE_TIMEZONES env vars, see eligibility.py). A pasted post is never rejected by this gate.
    require_remote: bool = field(default_factory=lambda: _bool("REQUIRE_REMOTE", True))
    require_explicit_paid_on_jobs: bool = field(default_factory=lambda: _bool("REQUIRE_EXPLICIT_PAID_ON_JOBS", False))
    paste_require_stipend: bool = field(default_factory=lambda: _bool("PASTE_REQUIRE_STIPEND", False))
    paste_require_email: bool = field(default_factory=lambda: _bool("PASTE_REQUIRE_EMAIL", True))
    max_post_age_days: int = field(default_factory=lambda: _int("MAX_POST_AGE_DAYS", 45))
    max_job_age_days: int = field(default_factory=lambda: _int("MAX_JOB_AGE_DAYS", 30))
    max_summer_intern_age_days: int = field(default_factory=lambda: _int("MAX_SUMMER_INTERN_AGE_DAYS", 120))
    max_funding_age_days: int = field(default_factory=lambda: _int("MAX_FUNDING_AGE_DAYS", 90))
    company_cooldown_days: int = field(default_factory=lambda: _int("COMPANY_COOLDOWN_DAYS", 90))
    lookback_days: int = field(default_factory=lambda: _int("LOOKBACK_DAYS", 7))
    max_fetch_retries: int = field(default_factory=lambda: _int("MAX_FETCH_RETRIES", 3))

    score_threshold: int = field(default_factory=lambda: _int("SCORE_THRESHOLD", 50))
    daily_draft_cap: int = field(default_factory=lambda: _int("DAILY_DRAFT_CAP", 20))
    # When SEND_MODE=draft and AUTO_GMAIL_DRAFTS=1, finished drafts are saved straight into Gmail Drafts
    # (with the role-matched PDF attached; To: left blank if no public email) for night review — NEVER auto-sent.
    auto_gmail_drafts: bool = field(default_factory=lambda: _bool("AUTO_GMAIL_DRAFTS", True))
    gmail_alert_auto_draft: bool = field(default_factory=lambda: _bool("GMAIL_ALERT_AUTO_DRAFT", True))
    gmail_alert_max_candidates: int = field(default_factory=lambda: _int("GMAIL_ALERT_MAX_CANDIDATES", 12))
    auto_draft_time: str = field(default_factory=lambda: os.environ.get("AUTO_DRAFT_TIME", "20:30").strip() or "20:30")
    daily_send_cap: int = field(default_factory=lambda: _int("DAILY_SEND_CAP", 10))
    # Two-lane daily slot quotas, counted in COMPANIES (not drafts/contacts):
    # DAILY_DRAFT_CAP=20 drafts = 10 companies x max_contacts_per_company (2) -> 6 hiring + 4 funded,
    # with spillover when one lane has fewer qualified companies.
    hiring_daily_reserved_slots: int = field(default_factory=lambda: max(0, _int("HIRING_DAILY_RESERVED_SLOTS", 6)))
    funded_daily_reserved_slots: int = field(default_factory=lambda: max(0, _int("FUNDED_DAILY_RESERVED_SLOTS", 4)))
    # Daily India + AI startup guarantee (counted in COMPANIES): at least 3 Indian startups every day,
    # including at least 1 AI startup (Indian AI startup preferred first, then any Indian startup).
    # Driven by config: when profile.yaml job_search.eligible_regions (or ELIGIBLE_REGIONS) does not
    # include India, the reserved India slots default to 0 instead of hardcoding an India preference.
    india_daily_reserved_slots: int = field(default_factory=lambda: max(0, _int("INDIA_DAILY_RESERVED_SLOTS", 3 if _india_region_selected() else 0)))
    india_ai_daily_reserved_slots: int = field(default_factory=lambda: max(0, _int("INDIA_AI_DAILY_RESERVED_SLOTS", 1 if _india_region_selected() else 0)))
    max_candidates_per_run: int = field(default_factory=lambda: _int("MAX_CANDIDATES_PER_RUN", 80))
    max_site_pages: int = field(default_factory=lambda: _int("MAX_SITE_PAGES", 3))
    # Resolve missing company website from funding-news headlines / job boards via web search
    resolve_company_domain: bool = field(default_factory=lambda: _bool("RESOLVE_COMPANY_DOMAIN", True))
    # Daily lane rotation (IST day of month): odd = funding-first, even = YC/hiring-first
    lane_rotation: bool = field(default_factory=lambda: _bool("LANE_ROTATION", True))
    # YC directory rows have no dated funding recency, so use gentler score gates for genuine YC companies
    yc_pre_score_floor: int = field(default_factory=lambda: max(0, _int("YC_PRE_SCORE_FLOOR", 15)))
    yc_score_threshold: int = field(default_factory=lambda: max(0, _int("YC_SCORE_THRESHOLD", 30)))
    # Cap domain web lookups for domain-less hiring/board leads per run (Gemini + Bing + site checks)
    max_domain_resolutions_per_run: int = field(default_factory=lambda: max(0, _int("MAX_DOMAIN_RESOLUTIONS_PER_RUN", 12)))

    send_mode: str = field(default_factory=lambda: os.environ.get("SEND_MODE", "draft").strip().lower())
    sender_display_name: str = field(default_factory=lambda: os.environ.get("SENDER_DISPLAY_NAME", "Bhavesh Sabnani").strip() or "Bhavesh Sabnani")
    # Follow-ups on already-sent emails are SENT automatically (not drafts) after live reply/bounce/OOO checks.
    followup_auto_send: bool = field(default_factory=lambda: _bool("FOLLOWUP_AUTO_SEND", True))
    followup_daily_cap: int = field(default_factory=lambda: _int("FOLLOWUP_DAILY_CAP", 10))
    followup_interval_minutes: int = field(default_factory=lambda: _int("FOLLOWUP_INTERVAL_MINUTES", 45))
    # Days after the original email was sent when follow-up #1 / #2 go out automatically.
    followup_day_1: int = field(default_factory=lambda: max(1, _int("FOLLOWUP_DAY_1", 4)))
    followup_day_2: int = field(default_factory=lambda: max(1, _int("FOLLOWUP_DAY_2", 10)))
    send_delay_seconds: int = field(default_factory=lambda: _int("SEND_DELAY_SECONDS", 45))
    allow_accept_all_send: bool = field(default_factory=lambda: _bool("ALLOW_ACCEPT_ALL_SEND", False))
    allow_mx_only_send: bool = field(default_factory=lambda: _bool("ALLOW_MX_ONLY_SEND", False))
    smtp_probe: bool = field(default_factory=lambda: _bool("SMTP_PROBE", False))
    pattern_guess_verify: bool = field(default_factory=lambda: _bool("PATTERN_GUESS_VERIFY", False))
    max_inline_emails_to_verify: int = field(default_factory=lambda: _int("MAX_INLINE_EMAILS_TO_VERIFY", 3))
    email_verification_cache_days: int = field(default_factory=lambda: _int("EMAIL_VERIFICATION_CACHE_DAYS", 30))

    gmail_client_secret: str = field(default_factory=lambda: os.path.expanduser(os.environ.get("GMAIL_CLIENT_SECRET", "~/.config/jobautomation/client_secret.json")))
    gmail_token: str = field(default_factory=lambda: os.path.expanduser(os.environ.get("GMAIL_TOKEN", "~/.config/jobautomation/token.json")))
    ai_resume_path: str = field(default_factory=lambda: resolve_path(os.environ.get("AI_RESUME_PATH", "./resumes/ai-resume.pdf")))
    backend_resume_path: str = field(default_factory=lambda: resolve_path(os.environ.get("BACKEND_RESUME_PATH", "./resumes/backend-resume.pdf")))
    devops_resume_path: str = field(default_factory=lambda: resolve_path(os.environ.get("DEVOPS_RESUME_PATH", "./resumes/devops-resume.pdf")))
    frontend_resume_path: str = field(default_factory=lambda: resolve_path(os.environ.get("FRONTEND_RESUME_PATH", "./resumes/frontend-resume.pdf")))

    telegram_bot_token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_id: str = field(default_factory=lambda: os.environ.get("TELEGRAM_CHAT_ID", "").strip())

    db_path: str = field(default_factory=lambda: resolve_path(os.environ.get("JOB_AUTO_DB", "./jobautomation.db")))

    @property
    def gemini_fallback_list(self) -> list[str]:
        out = []
        for part in (self.gemini_model_fallbacks or "").split(","):
            m = part.strip()
            # Never use the retired Dec 1, 2026 2.5 line as a fallback
            if m and "gemini-2.5" not in m and m not in out:
                out.append(m)
        return out

    @property
    def gemini_draft_fallback_list(self) -> list[str]:
        out = []
        for part in (self.gemini_draft_model_fallbacks or "").split(","):
            m = part.strip()
            if m and "gemini-2." not in m and m not in out:
                out.append(m)
        return out

    def high_volume_key_pool(self) -> list[str]:
        """Keys for high-volume work (classify, extract people): key 1 + key 2, key 3 last-resort fallback."""
        out: list[str] = []
        for k in (self.gemini_api_key, self.gemini_api_key2, self.gemini_api_key3, self.gemini_api_key4):
            if k and k not in out:
                out.append(k)
        return out

    def draft_key_pool(self) -> list[str]:
        """Keys for low-volume drafting: key 3 primary, then key 4, key 1 and key 2."""
        out: list[str] = []
        for k in (self.gemini_api_key3, self.gemini_api_key4, self.gemini_api_key, self.gemini_api_key2):
            if k and k not in out:
                out.append(k)
        return out

    def hunter_key_pool(self) -> list[str]:
        """Hunter keys in order: key 1, then backup key 2, then backup key 3."""
        out: list[str] = []
        for k in (self.hunter_api_key, self.hunter_api_key2, self.hunter_api_key3):
            if k and k not in out:
                out.append(k)
        return out

    @property
    def finder_order(self) -> list[str]:
        """Finder waterfall order (default Hunter -> Datagma -> Snov.io -> Tomba.io -> SalesQL MCP)."""
        return parse_provider_order(self.finder_waterfall_order, FINDER_ORDER_DEFAULT, _FINDER_ORDER_ALIASES)

    @property
    def verifier_order(self) -> list[str]:
        """Verifier waterfall order (default ZeroBounce -> SalesQL verify_email -> Reoon Power Mode)."""
        return parse_provider_order(self.verifier_waterfall_order, VERIFIER_ORDER_DEFAULT, _VERIFIER_ORDER_ALIASES)

    @property
    def sendable_verify_statuses(self) -> set[str]:
        base = {"valid"}
        if self.allow_accept_all_send:
            base.update({"catch_all", "accept_all"})
        if self.allow_mx_only_send:
            base.add("mx_ok")
        return base


def load_settings() -> Settings:
    return Settings()
