"""Config-driven job-search eligibility: work modes, regions and timezones.

Single source of truth for discovery filters (job boards, ATS discovery, JSearch, Gmail-alert /
sourcing policy gates). Nothing here hardcodes an India-only or remote-only preference: the values
come from environment variables, then the ``job_search`` block of ``config/profile.yaml``, then the
built-in defaults below (which match the original behaviour).

Env overrides (comma-separated):
  PREFERRED_WORK_MODES   e.g. "remote" | "remote,hybrid" | "onsite"
  ELIGIBLE_REGIONS       e.g. "india" | "usa,canada" | "europe"
  ELIGIBLE_TIMEZONES     e.g. "UTC+05:30" | "UTC-05:00,UTC-08:00"
  INDIA_DUAL_MODE_DEFAULT  "1"/"0" — ask for remote + Summer 2027 onsite at Indian companies
"""
from __future__ import annotations

import os
import re
from pathlib import Path

DEFAULTS: dict = {
    "preferred_work_modes": ["remote"],
    "eligible_regions": ["india"],
    "eligible_timezones": ["UTC+05:30"],
    "india_dual_mode_default": True,
}

_WORLDWIDE = ("worldwide", "anywhere", "global", "international", "all locations")
_REMOTE_ONLY_LABEL_RX = re.compile(
    r"^(?:100%\s*)?remote(?:\s*[-–:,]\s*(?:worldwide|anywhere|global|work\s+from\s+home|wfh))?$")

_INDIA_CITIES = (
    "bengaluru", "bangalore", "hyderabad", "mumbai", "navi mumbai", "pune", "chennai", "new delhi",
    "delhi", "delhi ncr", "gurgaon", "gurugram", "noida", "greater noida", "ahmedabad", "jaipur",
    "chandigarh", "mohali", "panchkula", "indore", "kochi", "coimbatore", "kolkata", "surat",
    "vadodara", "nagpur", "bhubaneswar", "mysuru", "mysore", "goa", "dehradun", "bhopal",
    "visakhapatnam", "vijayawada",
)

_REGION_ALIASES: dict[str, tuple[str, ...]] = {
    "india": ("india", "indian", "in", "bharat") + _INDIA_CITIES,
    "usa": ("usa", "us", "united states", "u.s.", "u.s.a.", "america", "united states of america"),
    "uk": ("uk", "united kingdom", "britain", "england"),
    "canada": ("canada",),
    "europe": ("europe", "eu", "emea"),
    "apac": ("apac", "asia", "asia-pacific"),
    "germany": ("germany",),
    "australia": ("australia",),
    "singapore": ("singapore",),
    "uae": ("uae", "united arab emirates", "dubai"),
}

_REGION_DISPLAY = {
    "india": "India", "usa": "United States", "uk": "United Kingdom", "canada": "Canada",
    "europe": "Europe", "apac": "APAC", "germany": "Germany", "australia": "Australia",
    "singapore": "Singapore", "uae": "UAE",
}


def _profile_path() -> Path:
    base: Path | None = None
    try:
        from .config import REPO_ROOT  # local import: config.py imports this module
        base = Path(REPO_ROOT)
    except Exception:  # noqa: BLE001
        base = Path(__file__).resolve().parents[2]
    for p in (base / "config" / "profile.yaml", Path.cwd() / "config" / "profile.yaml"):
        if p.exists():
            return p
    return base / "config" / "profile.yaml"


def _yaml_job_search() -> dict:
    try:
        p = _profile_path()
        if not p.exists():
            return {}
        import yaml
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        js = data.get("job_search") or {}
        return js if isinstance(js, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _as_list(v) -> list[str]:
    if isinstance(v, str):
        return [x.strip().lower() for x in v.split(",") if x.strip()]
    if isinstance(v, (list, tuple)):
        return [str(x).strip().lower() for x in v if str(x).strip()]
    return []


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on", "y")


def job_search_config() -> dict:
    """Effective job-search preferences: env > profile.yaml ``job_search`` > DEFAULTS."""
    js = _yaml_job_search()
    modes = (_as_list(os.environ.get("PREFERRED_WORK_MODES", ""))
             or _as_list(js.get("preferred_work_modes")) or list(DEFAULTS["preferred_work_modes"]))
    regions = (_as_list(os.environ.get("ELIGIBLE_REGIONS", ""))
               or _as_list(js.get("eligible_regions")) or list(DEFAULTS["eligible_regions"]))
    tzs = (_as_list(os.environ.get("ELIGIBLE_TIMEZONES", ""))
           or _as_list(js.get("eligible_timezones")) or list(DEFAULTS["eligible_timezones"]))
    dual = _env_bool("INDIA_DUAL_MODE_DEFAULT", bool(js.get("india_dual_mode_default",
                                                             DEFAULTS["india_dual_mode_default"])))
    return {"preferred_work_modes": modes, "eligible_regions": regions,
            "eligible_timezones": tzs, "india_dual_mode_default": dual}


def preferred_work_modes() -> set[str]:
    modes = {m.replace("on-site", "onsite") for m in job_search_config()["preferred_work_modes"]}
    return modes or {"remote"}


def eligible_regions() -> list[str]:
    return list(job_search_config()["eligible_regions"])


def eligible_timezones() -> list[str]:
    return list(job_search_config()["eligible_timezones"])


def india_dual_mode_default() -> bool:
    return bool(job_search_config()["india_dual_mode_default"])


def india_selected() -> bool:
    return any(r == "in" or "india" in r for r in eligible_regions())


def work_mode_allowed(mode: str) -> bool:
    m = str(mode or "").strip().lower().replace("on-site", "onsite")
    return m in preferred_work_modes()


def primary_mode_word() -> str:
    modes = preferred_work_modes()
    for m in ("remote", "hybrid", "onsite"):
        if m in modes:
            return m
    return "remote"


def _mentions_region(text_low: str, region: str) -> bool:
    tokens = _REGION_ALIASES.get(region, (region,))
    for tok in tokens:
        if re.search(r"(?<![a-z])" + re.escape(tok) + r"(?![a-z])", text_low):
            return True
    return False


def region_allowed(loc_text) -> bool:
    """True when a location label is compatible with ``eligible_regions``.

    Empty/unknown location = allowed. Worldwide/anywhere/global = always allowed. Otherwise the
    label must mention one of the configured eligible regions (aliases + India metro cities).
    """
    s = str(loc_text or "").strip().lower()
    if not s:
        return True
    if any(w in s for w in _WORLDWIDE) or _REMOTE_ONLY_LABEL_RX.match(s):
        return True
    regions = eligible_regions()
    if not regions:
        return True
    return any(_mentions_region(s, r) for r in regions)


def location_list_allowed(locs) -> bool:
    """Himalayas-style list of allowed locations: empty/None = unrestricted; else at least one allowed."""
    if not locs or not isinstance(locs, list):
        return True
    return any(region_allowed(str(loc)) for loc in locs)


def _tz_offset(val) -> float | None:
    """Convert numeric 5.5 or '+05:30' / 'UTC+05:30' into decimal hours."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().upper()
    if not s:
        return None
    s = re.sub(r"^(UTC|GMT)", "", s).strip()
    m = re.match(r"^([+-]?)(\d{1,2})(?::?(\d{2}))?$", s)
    if not m:
        try:
            return float(s)
        except ValueError:
            return None
    sign = -1.0 if m.group(1) == "-" else 1.0
    return sign * (int(m.group(2)) + int(m.group(3) or 0) / 60.0)


def timezone_allowed(tz_list) -> bool:
    """Empty/None timezone restrictions = unrestricted; otherwise must include a configured timezone."""
    if not tz_list or not isinstance(tz_list, list):
        return True
    wanted = [off for off in (_tz_offset(t) for t in eligible_timezones()) if off is not None]
    if not wanted:
        return True
    for item in tz_list:
        off = _tz_offset(item)
        if off is not None and any(abs(off - w) < 0.01 for w in wanted):
            return True
    return False


def primary_timezone() -> str:
    tzs = eligible_timezones()
    return tzs[0] if tzs else "UTC"


def primary_region_name() -> str:
    regions = eligible_regions()
    if not regions:
        return ""
    r = regions[0]
    return _REGION_DISPLAY.get(r, r.title())


def region_query_terms() -> str:
    """Search-operator fragment for ATS discovery, e.g. '\"India\" OR \"Remote\"'."""
    names = [_REGION_DISPLAY.get(r, r.title()) for r in (eligible_regions() or ["india"])]
    modes = [m.title() for m in sorted(preferred_work_modes())]
    return " OR ".join(f'"{t}"' for t in names + modes)


def jsearch_query(role: str = "software engineer internship") -> str:
    mode = primary_mode_word()
    reg = primary_region_name()
    return f"{role} {mode} in {reg}".strip() if reg else f"{role} {mode}".strip()


_REGION_COUNTRY_CODES = {
    "india": "in", "usa": "us", "uk": "gb", "canada": "ca", "germany": "de", "australia": "au",
    "singapore": "sg", "uae": "ae",
}


def jsearch_country() -> str:
    """JSearch 'country' parameter derived from the first configured eligible region (default 'in' for india)."""
    regions = eligible_regions()
    if not regions:
        return ""
    r = regions[0]
    return _REGION_COUNTRY_CODES.get(r, "")
