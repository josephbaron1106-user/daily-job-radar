"""AI job matching powered by Google Gemini (google-genai) with heuristic fallback."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from config import RadarConfig
from scraper import JobPosting

logger = logging.getLogger(__name__)

CANDIDATE_CORE_SKILLS = [
    "Java",
    "Java 21",
    "Spring Boot",
    "Spring MVC",
    "Spring Data JPA",
    "Hibernate",
    "React.js",
    "JavaScript",
    "REST API",
    "MySQL",
    "SQL",
    "MongoDB",
    "AWS",
    "Docker",
    "Git",
    "Maven",
    "Postman",
    "Razorpay",
]

GEMINI_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "evaluations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "job_key": {"type": "string"},
                    "match_score": {"type": "integer"},
                    "fit_level": {
                        "type": "string",
                        "enum": ["Strong Fit", "Good Fit", "Partial Fit", "Low Fit"],
                    },
                    "experience_alignment": {"type": "string"},
                    "matching_skills": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "missing_skills": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "reason": {"type": "string"},
                    "tailored_pitch": {"type": "string"},
                },
                "required": [
                    "job_key",
                    "match_score",
                    "fit_level",
                    "experience_alignment",
                    "matching_skills",
                    "missing_skills",
                    "reason",
                    "tailored_pitch",
                ],
            },
        }
    },
    "required": ["evaluations"],
}


@dataclass
class MatchedJob:
    """A job posting enriched with match scoring and application advice."""

    job: JobPosting
    match_score: int
    fit_level: str
    experience_alignment: str
    matching_skills: list[str]
    missing_skills: list[str]
    reason: str
    tailored_pitch: str
    scored_by: str = "gemini"

    def to_flat_dict(self) -> dict[str, Any]:
        return {
            "job_key": self.job.job_key,
            "match_score": self.match_score,
            "fit_level": self.fit_level,
            "title": self.job.title,
            "company": self.job.company,
            "location": self.job.location,
            "is_remote": self.job.is_remote,
            "site": self.job.site,
            "date_posted": self.job.date_posted,
            "salary": self.job.salary,
            "experience_alignment": self.experience_alignment,
            "matching_skills": ", ".join(self.matching_skills),
            "missing_skills": ", ".join(self.missing_skills),
            "reason": self.reason,
            "tailored_pitch": self.tailored_pitch,
            "scored_by": self.scored_by,
            "job_url": self.job.job_url,
            "search_term": self.job.search_term,
        }


def heuristic_evaluate_job(job: JobPosting) -> MatchedJob:
    """Score a job locally without AI using resume skill overlap."""
    text = f"{job.title}\n{job.description}".lower()
    matched = [skill for skill in CANDIDATE_CORE_SKILLS if skill.lower().replace(".js", "") in text]

    # Blend pre_score with skill count for a stable 0-100 heuristic score
    score = min(100, max(15, int(job.pre_score * 0.65) + len(matched) * 6))
    if score >= 80:
        fit_level = "Strong Fit"
    elif score >= 65:
        fit_level = "Good Fit"
    elif score >= 45:
        fit_level = "Partial Fit"
    else:
        fit_level = "Low Fit"

    return MatchedJob(
        job=job,
        match_score=score,
        fit_level=fit_level,
        experience_alignment="Keyword-estimated (run with GEMINI_API_KEY for deep evaluation)",
        matching_skills=matched[:8],
        missing_skills=[],
        reason=(
            f"Matched {len(matched)} core skills from your resume "
            f"({', '.join(matched[:4]) if matched else 'general software engineering'})."
        ),
        tailored_pitch=(
            "Highlight your Java 21 / Spring Boot / React.js full-stack internships "
            "and Flowra e-commerce platform with MySQL and Razorpay."
        ),
        scored_by="heuristic",
    )


def _build_batch_prompt(resume_text: str, jobs: list[JobPosting]) -> str:
    payload = [
        {
            "job_key": job.job_key,
            "title": job.title,
            "company": job.company,
            "location": job.location,
            "is_remote": job.is_remote,
            "salary": job.salary,
            "description": job.description[:2200] if job.description else "(No description provided)",
        }
        for job in jobs
    ]

    return (
        "You are an expert technical recruiter and career coach.\n"
        "Evaluate how well each job posting fits the candidate resume below.\n\n"
        "Candidate Profile Context:\n"
        "- 2026 B.Sc. IT graduate with hands-on Java 21, Spring Boot, React.js, REST API, MySQL, and AWS CloudFront internship experience.\n"
        "- Target roles: Fresher / Entry-Level / Junior (0-2 years experience) Full Stack, Java Backend, or React+Java Developer.\n"
        "- Penalize jobs that strictly require 3+ years of full-time production experience or completely unrelated stacks (e.g., PHP, .NET, SAP, pure manual QA).\n"
        "- Reward jobs aligning with Java, Spring Boot, React.js, REST APIs, MySQL, AWS, or fresher/graduate hiring.\n\n"
        f"CANDIDATE RESUME:\n{resume_text}\n\n"
        f"JOB POSTINGS TO EVALUATE:\n{json.dumps(payload, ensure_ascii=False)}"
    )


def _call_gemini_batch(
    client: Any,
    model_name: str,
    resume_text: str,
    batch: list[JobPosting],
    max_retries: int = 3,
) -> dict[str, dict[str, Any]]:
    prompt = _build_batch_prompt(resume_text, batch)

    for attempt in range(1, max_retries + 1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config={
                    "response_mime_type": "application/json",
                    "response_schema": GEMINI_RESPONSE_SCHEMA,
                    "temperature": 0.2,
                },
            )
            parsed = getattr(response, "parsed", None)
            if not isinstance(parsed, dict):
                parsed = json.loads(response.text)

            evaluations = parsed.get("evaluations", [])
            return {
                str(item.get("job_key", "")): item
                for item in evaluations
                if item.get("job_key")
            }
        except Exception as exc:
            wait_seconds = min(30, 3 * (2 ** (attempt - 1)))
            logger.warning(
                "Gemini API error (attempt %d/%d): %s. Retrying in %ds...",
                attempt,
                max_retries,
                exc,
                wait_seconds,
            )
            if attempt < max_retries:
                time.sleep(wait_seconds)
            else:
                raise
    return {}


def match_jobs(
    jobs: list[JobPosting],
    resume_text: str,
    config: RadarConfig,
    skip_ai: bool = False,
) -> list[MatchedJob]:
    """Score candidate jobs with Gemini AI (or heuristic fallback if disabled/unavailable)."""
    if not jobs:
        return []

    candidates = jobs[: config.max_ai_jobs]

    if skip_ai or not config.gemini_api_key:
        reason = "--skip-ai enabled" if skip_ai else "GEMINI_API_KEY not set"
        logger.info("Using local heuristic scoring (%s).", reason)
        scored = [heuristic_evaluate_job(job) for job in candidates]
        scored.sort(key=lambda m: m.match_score, reverse=True)
        return scored

    from google import genai

    client = genai.Client(api_key=config.gemini_api_key)
    matched_results: list[MatchedJob] = []
    batch_size = max(1, config.ai_batch_size)

    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        logger.info(
            "Scoring jobs %d-%d of %d with Gemini (%s)...",
            start + 1,
            start + len(batch),
            len(candidates),
            config.gemini_model,
        )
        try:
            by_key = _call_gemini_batch(client, config.gemini_model, resume_text, batch)
        except Exception as exc:
            logger.error("Gemini batch failed permanently (%s); falling back to heuristic.", exc)
            matched_results.extend(heuristic_evaluate_job(job) for job in batch)
            continue

        for job in batch:
            item = by_key.get(job.job_key)
            if not item:
                matched_results.append(heuristic_evaluate_job(job))
                continue

            raw_score = int(item.get("match_score", 0))
            clamped_score = max(0, min(100, raw_score))
            matched_results.append(
                MatchedJob(
                    job=job,
                    match_score=clamped_score,
                    fit_level=str(item.get("fit_level", "Partial Fit")),
                    experience_alignment=str(item.get("experience_alignment", "")),
                    matching_skills=[str(s) for s in item.get("matching_skills", [])],
                    missing_skills=[str(s) for s in item.get("missing_skills", [])],
                    reason=str(item.get("reason", "")),
                    tailored_pitch=str(item.get("tailored_pitch", "")),
                    scored_by=config.gemini_model,
                )
            )

        # Polite pause to stay comfortably within free-tier RPM limits
        if start + batch_size < len(candidates):
            time.sleep(2.0)

    matched_results.sort(key=lambda m: m.match_score, reverse=True)
    return matched_results
