"""Centralized configuration for Daily Job Radar."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


def _parse_csv_env(name: str, default: list[str]) -> list[str]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def _parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


DEFAULT_SEARCH_TERMS = [
    # Track 1: Java Full Stack
    "Java Full Stack Developer",
    "Junior Java Full Stack Developer",
    "Spring Boot React Developer",
    "Associate Software Engineer Java",
    # Track 2: Forward Deployed Engineer (FDE)
    "Forward Deployed Engineer",
    "Associate Forward Deployed Engineer",
    "Forward Deployed Software Engineer",
    "Solutions Engineer API",
    "Implementation Engineer Cloud API",
    "Integration Engineer Java",
]

DEFAULT_LOCATIONS = [
    "Chennai",
]

DEFAULT_SITES = ["indeed", "naukri", "linkedin"]
DEFAULT_FALLBACK_SITES: list[str] = []

DEFAULT_EXCLUDE_TITLE_KEYWORDS = [
    "senior",
    "sr.",
    "sr ",
    "lead",
    "principal",
    "staff",
    "architect",
    "manager",
    "director",
    "vp ",
    "head of",
    "qa ",
    "manual testing",
    "tech support",
    "technical support",
    "it support",
    "service desk",
    "helpdesk",
    "bpo",
    "customer support",
    "application support",
    "production support",
    "l1 support",
    "l2 support",
    "devops",
    "sap ",
    "salesforce",
    "servicenow",
    "php ",
    "wordpress",
    ".net",
    "c# ",
]


@dataclass(frozen=True)
class RadarConfig:
    """Runtime settings loaded from environment variables and defaults."""

    base_dir: Path = BASE_DIR
    resume_path: Path = BASE_DIR / "resume.txt"
    data_dir: Path = BASE_DIR / "data"
    output_dir: Path = BASE_DIR / "output"
    seen_jobs_path: Path = BASE_DIR / "data" / "seen_jobs.json"

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    search_terms: list[str] = field(default_factory=lambda: list(DEFAULT_SEARCH_TERMS))
    locations: list[str] = field(default_factory=lambda: list(DEFAULT_LOCATIONS))
    sites: list[str] = field(default_factory=lambda: list(DEFAULT_SITES))
    fallback_sites: list[str] = field(default_factory=lambda: list(DEFAULT_FALLBACK_SITES))
    country_indeed: str = "India"

    results_per_query: int = 12
    hours_old: int = 2
    min_match_score: int = 75
    max_ai_jobs: int = 25
    ai_batch_size: int = 5
    seen_retention_days: int = 60
    enable_ats_boards: bool = True
    enable_instahyre: bool = True
    enable_remote_feeds: bool = False
    exclude_title_keywords: list[str] = field(
        default_factory=lambda: list(DEFAULT_EXCLUDE_TITLE_KEYWORDS)
    )

    smtp_email: str = ""
    smtp_app_password: str = ""
    notify_email: str = ""
    discord_webhook_url: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""


def load_config() -> RadarConfig:
    """Load configuration from `.env` (if present) and environment variables."""
    load_dotenv(BASE_DIR / ".env", override=False)

    return RadarConfig(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
        or "gemini-2.5-flash",
        search_terms=_parse_csv_env("JOB_SEARCH_TERMS", DEFAULT_SEARCH_TERMS),
        locations=_parse_csv_env("JOB_LOCATIONS", DEFAULT_LOCATIONS),
        sites=[
            s for s in _parse_csv_env("JOB_SITES", DEFAULT_SITES)
            if s.strip().lower() != "glassdoor"
        ] or list(DEFAULT_SITES),
        fallback_sites=[
            s for s in _parse_csv_env("JOB_FALLBACK_SITES", DEFAULT_FALLBACK_SITES)
            if s.strip().lower() != "glassdoor"
        ],
        country_indeed=os.getenv("COUNTRY_INDEED", "India").strip() or "India",
        results_per_query=_parse_int_env("RESULTS_PER_QUERY", 12),
        hours_old=_parse_int_env("HOURS_OLD", 2),
        min_match_score=_parse_int_env("MIN_MATCH_SCORE", 75),
        max_ai_jobs=_parse_int_env("MAX_AI_JOBS", 25),
        ai_batch_size=_parse_int_env("AI_BATCH_SIZE", 5),
        seen_retention_days=_parse_int_env("SEEN_RETENTION_DAYS", 60),
        enable_ats_boards=os.getenv("ENABLE_ATS_BOARDS", "true").strip().lower() != "false",
        enable_instahyre=os.getenv("ENABLE_INSTAHYRE", "true").strip().lower() != "false",
        enable_remote_feeds=os.getenv("ENABLE_REMOTE_FEEDS", "false").strip().lower() == "true",
        exclude_title_keywords=_parse_csv_env(
            "EXCLUDE_TITLE_KEYWORDS", DEFAULT_EXCLUDE_TITLE_KEYWORDS
        ),
        smtp_email=os.getenv("SMTP_EMAIL", "").strip(),
        smtp_app_password=os.getenv("SMTP_APP_PASSWORD", "").strip(),
        notify_email=os.getenv("NOTIFY_EMAIL", "").strip(),
        discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
    )
