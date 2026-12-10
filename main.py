"""CLI entry point for Daily Job Radar."""

from __future__ import annotations

import argparse
import logging
from dataclasses import replace
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config import BASE_DIR, RadarConfig, load_config
from matcher import match_jobs
from notifier import dispatch_notifications
from scraper import JobPosting, scrape_all_jobs
from storage import load_seen_jobs, save_seen_jobs, write_reports


def _configure_logging() -> logging.Logger:
    log_dir = BASE_DIR / "data"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.StreamHandler(),
        RotatingFileHandler(
            log_dir / "radar.log",
            maxBytes=1_000_000,
            backupCount=3,
            encoding="utf-8",
        ),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )
    return logging.getLogger("daily_job_radar")


logger = _configure_logging()


def _sample_jobs() -> list[JobPosting]:
    """Provide realistic offline sample postings across Track 1 and Track 2."""
    return [
        JobPosting(
            job_key="sample-java-001",
            title="Junior Java Full Stack Developer (Spring Boot + React)",
            company="Apex FinTech Labs",
            location="Chennai, Tamil Nadu, India",
            site="sample",
            job_url="https://example.com/jobs/junior-java-fullstack",
            date_posted=datetime.now().strftime("%Y-%m-%d"),
            is_remote=False,
            salary="INR 900000-1100000 yearly",
            description=(
                "Product FinTech startup hiring 0-2 years Junior Full Stack Developer "
                "with Java 21, Spring Boot, Spring Data JPA, REST APIs, MySQL, React.js, "
                "TypeScript, and AWS deployment experience."
            ),
            search_term="Java Full Stack Developer",
            pre_score=94,
        ),
        JobPosting(
            job_key="sample-fde-002",
            title="Forward Deployed Software Engineer (AI Agents)",
            company="AgentForge AI",
            location="Bengaluru, Karnataka, India",
            site="sample",
            job_url="https://example.com/jobs/fde-ai-startup",
            date_posted=datetime.now().strftime("%Y-%m-%d"),
            is_remote=False,
            salary="INR 1000000-1400000 yearly",
            description=(
                "AI-native startup seeking entry-level Forward Deployed Engineer (0-2 yrs) "
                "for rapid full-stack prototyping, LLM/AI agent integration, React + Java/REST APIs, "
                "Docker/AWS deployment, and client-facing technical engineering."
            ),
            search_term="Forward Deployed Engineer",
            pre_score=92,
        ),
    ]


def _load_resume(path: Path) -> str:
    if not path.exists():
        raise FileNotFoundError(f"Resume file not found: {path}")
    return path.read_text(encoding="utf-8").strip()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Continuous Daily Job Radar using JobSpy + Gemini AI."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run pipeline without updating seen_jobs.json or sending external notifications.",
    )
    parser.add_argument(
        "--skip-ai",
        action="store_true",
        help="Skip Gemini API calls and score jobs using local keyword heuristics.",
    )
    parser.add_argument(
        "--ignore-seen",
        action="store_true",
        help="Do not filter out jobs already recorded in data/seen_jobs.json.",
    )
    parser.add_argument(
        "--hours-old",
        type=int,
        default=None,
        help="Override HOURS_OLD lookback window for scraping.",
    )
    parser.add_argument(
        "--results-per-query",
        type=int,
        default=None,
        help="Override RESULTS_PER_QUERY limit per search term/location.",
    )
    parser.add_argument(
        "--min-score",
        type=int,
        default=None,
        help="Override MIN_MATCH_SCORE threshold for alerts.",
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Run offline smoke test using built-in sample job postings.",
    )
    return parser.parse_args()


def run_radar(args: argparse.Namespace) -> int:
    config: RadarConfig = load_config()
    if args.min_score is not None:
        config = replace(config, min_match_score=args.min_score)

    resume_text = _load_resume(config.resume_path)
    run_date = datetime.now().strftime("%Y-%m-%d")

    seen_records = (
        {}
        if args.ignore_seen
        else load_seen_jobs(config.seen_jobs_path, retention_days=config.seen_retention_days)
    )
    seen_keys = set(seen_records.keys())
    logger.info("Loaded %d previously seen job(s).", len(seen_keys))

    if args.sample:
        logger.info("Running in --sample offline mode.")
        candidates = _sample_jobs()
    else:
        candidates = scrape_all_jobs(
            config=config,
            seen_keys=seen_keys,
            hours_old_override=args.hours_old,
            results_per_query_override=args.results_per_query,
        )

    logger.info("Total new filtered candidates: %d", len(candidates))

    matches = match_jobs(
        jobs=candidates,
        resume_text=resume_text,
        config=config,
        skip_ai=args.skip_ai,
    )

    md_path, csv_path, digest_md = write_reports(
        output_dir=config.output_dir,
        matches=matches,
        min_score=config.min_match_score,
        total_scraped=len(candidates),
        run_date=run_date,
    )
    logger.info("Saved Markdown report: %s", md_path)
    logger.info("Saved CSV report: %s", csv_path)

    if not args.dry_run and not args.sample and matches:
        save_seen_jobs(config.seen_jobs_path, seen_records, matches)
        logger.info("Updated seen jobs history: %s", config.seen_jobs_path)

    dispatch_notifications(
        config=config,
        matches=matches,
        digest_md=digest_md,
        csv_path=csv_path,
        run_date=run_date,
        dry_run=args.dry_run or args.sample,
    )

    recommended_count = sum(1 for m in matches if m.match_score >= config.min_match_score)
    logger.info(
        "Daily Job Radar finished: %d evaluated, %d alert-worthy (>= %d%%).",
        len(matches),
        recommended_count,
        config.min_match_score,
    )
    return 0


def main() -> None:
    args = parse_args()
    raise SystemExit(run_radar(args))


if __name__ == "__main__":
    main()
