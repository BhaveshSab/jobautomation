"""Loads config/profile.yaml — your resume facts, projects, templates and routing rules."""
from __future__ import annotations

from pathlib import Path
import yaml

DEFAULT_PROFILE_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "profile.yaml"


def load_profile(path: str | Path | None = None) -> dict:
    p = Path(path) if path else DEFAULT_PROFILE_PATH
    if not p.exists():
        # fall back to CWD config/ for installed contexts
        p = Path.cwd() / "config" / "profile.yaml"
    with open(p, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    for key in ("candidate", "resume_facts", "templates", "routing_rules"):
        data.setdefault(key, "")
    return data
