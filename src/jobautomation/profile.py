"""Loads config/profile.yaml — your resume facts, projects, templates and routing rules.

Resolution order (first hit wins):
  1. explicit `path` argument / JOB_AUTO_PROFILE env var
  2. repo-root-relative config/profile.yaml (works from any CWD / cron / Task Scheduler)
  3. CWD/config/profile.yaml (legacy)
  4. ~/.config/jobautomation/profile.yaml (installed, no repo checkout)
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_PROFILE_PATH = REPO_ROOT / "config" / "profile.yaml"


def _candidates(path: str | Path | None):
    env = os.environ.get("JOB_AUTO_PROFILE", "").strip()
    if path:
        yield Path(os.path.expandvars(os.path.expanduser(str(path))))
    if env:
        yield Path(os.path.expandvars(os.path.expanduser(env)))
    yield DEFAULT_PROFILE_PATH
    yield Path.cwd() / "config" / "profile.yaml"
    yield Path.home() / ".config" / "jobautomation" / "profile.yaml"


def load_profile(path: str | Path | None = None) -> dict:
    p = next((c for c in _candidates(path) if c.exists()), None)
    if p is None:
        raise SystemExit(
            "profile.yaml not found. Looked in: JOB_AUTO_PROFILE, "
            f"{DEFAULT_PROFILE_PATH}, ./config/profile.yaml, ~/.config/jobautomation/profile.yaml"
        )
    with open(p, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    for key in ("candidate", "resume_facts", "templates", "routing_rules"):
        data.setdefault(key, "")
    return data
