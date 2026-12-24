"""Persistence for seen jobs history and Markdown/CSV daily reports."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from matcher import MatchedJob

logger = logging.getLogger(__name__)


def load_seen_jobs(path: Path, retention_days: int = 60) -> dict[str, dict[str, Any]]:
    """Load seen-job records and prune entries older than retention_days."""
    if not path.exists():
        return {}

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
    except Exception as exc:
        logger.warning("Could not read %s (%s); starting fresh.", path, exc)
        return {}

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    pruned: dict[str, dict[str, Any]] = {}
    for key, meta in raw.items():
        if not isinstance(meta, dict):
            continue
        seen_str = meta.get("first_seen", "")
        try:
            seen_dt = datetime.fromisoformat(seen_str)
            if seen_dt.tzinfo is None:
                seen_dt = seen_dt.replace(tzinfo=timezone.utc)
            if seen_dt >= cutoff:
                pruned[key] = meta
        except ValueError:
            pruned[key] = meta
    return pruned


def save_seen_jobs(
    path: Path,
    existing: dict[str, dict[str, Any]],
    new_matches: list[MatchedJob],
) -> dict[str, dict[str, Any]]:
    """Record newly processed jobs in seen_jobs.json."""
    path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    updated = dict(existing)
    for item in new_matches:
        updated[item.job.job_key] = {
            "first_seen": updated.get(item.job.job_key, {}).get("first_seen", now_iso),
            "title": item.job.title,
            "company": item.job.company,
            "track": item.track_badge,
            "score": item.match_score,
            "url": item.job.job_url,
        }

    path.write_text(json.dumps(updated, indent=2, ensure_ascii=False), encoding="utf-8")
    return updated


def format_markdown_digest(
    matches: list[MatchedJob],
    min_score: int,
    total_scraped: int,
    run_date: str,
) -> str:
    """Render a clean GitHub-flavored Markdown digest of matched jobs."""
    recommended = [m for m in matches if m.match_score >= min_score]
    other = [m for m in matches if m.match_score < min_score]

    lines = [
        f"# Daily Job Radar — {run_date}",
        "",
        "- **Candidate:** Joseph Baron (Track 1: Java 21 / Spring Boot / React | Track 2: FDE / API Integration)",
        "- **Target City:** Chennai, India only (India-based companies, Fresher / 0–1 yr, 8–10+ LPA)",
        f"- **New Candidates Scraped:** {total_scraped}",
        f"- **Evaluated:** {len(matches)}",
        f"- **Strong Alerts (>= {min_score}%):** {len(recommended)}",
        "",
    ]

    if not recommended:
        lines.extend(
            [
                f"No new jobs scored **>= {min_score}%** in this cycle (zero-spam: no alert sent).",
                "",
            ]
        )
    else:
        lines.extend(["## Top Recommended Matches", ""])
        for idx, m in enumerate(recommended, start=1):
            remote_badge = " (Remote)" if m.job.is_remote else ""
            salary_part = f" | **Posted Salary:** {m.job.salary}" if m.job.salary else ""
            posted_part = f" | **Posted:** {m.job.date_posted}" if m.job.date_posted else ""
            outreach_lines = "\n".join(
                f"  > {line}" for line in (m.linkedin_outreach or "").splitlines() if line.strip()
            )
            lines.extend(
                [
                    f"### {idx}. `{m.track_badge}` [{m.job.title}]({m.job.job_url}) — {m.job.company}",
                    f"**Score:** `{m.match_score}/100` ({m.fit_level}) | **Est. Compensation:** {m.estimated_salary_tier} | **Company Type:** {m.company_type} | **Location:** {m.job.location}{remote_badge} | **Source:** `{m.job.site}`{salary_part}{posted_part}",
                    f"- **Apply Link:** {m.job.job_url}",
                    f"- **Experience Fit:** {m.experience_alignment}",
                    f"- **Matching Skills:** {', '.join(m.matching_skills) if m.matching_skills else 'N/A'}",
                    f"- **Gaps / Learn:** {', '.join(m.missing_skills) if m.missing_skills else 'None major'}",
                    f"- **Why it fits:** {m.reason}",
                    f"- **Application Hook:** {m.tailored_pitch}",
                    "- **LinkedIn Recruiter Outreach (3-line):**",
                    outreach_lines or "  > N/A",
                    "",
                ]
            )

    if other:
        lines.extend(
            [
                "## Lower-Scoring Evaluated Jobs",
                "",
                "| Score | Track | Title | Company | Est. Tier | Location | Link |",
                "| ---: | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for m in other[:15]:
            title_clean = m.job.title.replace("|", "/")
            company_clean = m.job.company.replace("|", "/")
            loc_clean = m.job.location.replace("|", "/")
            tier_clean = m.estimated_salary_tier.replace("|", "/")
            lines.append(
                f"| {m.match_score} | `{m.track_badge}` | {title_clean} | {company_clean} | {tier_clean} | {loc_clean} | [Apply]({m.job.job_url}) |"
            )
        lines.append("")

    return "\n".join(lines)


def write_reports(
    output_dir: Path,
    matches: list[MatchedJob],
    min_score: int,
    total_scraped: int,
    run_date: str | None = None,
) -> tuple[Path, Path, str]:
    """Write Markdown digest, latest_digest.md, and CSV export to output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")

    digest_md = format_markdown_digest(
        matches=matches,
        min_score=min_score,
        total_scraped=total_scraped,
        run_date=date_str,
    )

    md_path = output_dir / f"daily_radar_{date_str}.md"
    latest_path = output_dir / "latest_digest.md"
    csv_path = output_dir / f"daily_radar_{date_str}.csv"

    md_path.write_text(digest_md, encoding="utf-8")
    latest_path.write_text(digest_md, encoding="utf-8")

    rows = [m.to_flat_dict() for m in matches]
    df = pd.DataFrame(rows)
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    return md_path, csv_path, digest_md
