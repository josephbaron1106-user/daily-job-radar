"""AI job matching powered by Google Gemini (google-genai) with heuristic fallback."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from config import RadarConfig
from scraper import (
    BLOCKED_SITES,
    NON_INDIA_LOCATION_PATTERN,
    JobPosting,
    has_high_experience_requirement,
)

logger = logging.getLogger(__name__)

TRACK_JAVA = "TRACK 1: JAVA FULL STACK"
TRACK_FDE = "TRACK 2: FDE"

CANDIDATE_CORE_SKILLS = [
    "Java",
    "Java 21",
    "Spring Boot",
    "Spring MVC",
    "Spring Data JPA",
    "Hibernate",
    "React.js",
    "TypeScript",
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
    "CORS",
    "CloudFront",
    "Razorpay",
    "DNS",
    "LLM",
    "AI Agent",
]

FDE_INDICATORS = (
    "forward deployed",
    "fde",
    "solutions engineer",
    "implementation engineer",
    "integration engineer",
    "api integration",
    "third-party api",
    "troubleshooting",
    "llm",
    "ai agent",
    "generative ai",
    "prototype",
    "prototyping",
    "client-facing",
    "customer-facing",
)

LOW_PAY_SUPPORT_TERMS = (
    "l1 support",
    "l2 support",
    "service desk",
    "helpdesk",
    "tech support",
    "technical support",
    "application support",
    "production support",
    "bpo",
    "3 lpa",
    "3.5 lpa",
    "4 lpa",
)

GEMINI_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "evaluations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "job_key": {"type": "string"},
                    "track": {
                        "type": "string",
                        "enum": [TRACK_JAVA, TRACK_FDE],
                    },
                    "match_score": {"type": "integer"},
                    "fit_level": {
                        "type": "string",
                        "enum": ["Strong Fit", "Good Fit", "Partial Fit", "Low Fit"],
                    },
                    "estimated_salary_tier": {"type": "string"},
                    "company_type": {"type": "string"},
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
                    "linkedin_outreach": {"type": "string"},
                },
                "required": [
                    "job_key",
                    "track",
                    "match_score",
                    "fit_level",
                    "estimated_salary_tier",
                    "company_type",
                    "experience_alignment",
                    "matching_skills",
                    "missing_skills",
                    "reason",
                    "tailored_pitch",
                    "linkedin_outreach",
                ],
            },
        }
    },
    "required": ["evaluations"],
}


@dataclass
class MatchedJob:
    """A job posting enriched with match scoring, track label, and outreach advice."""

    job: JobPosting
    match_score: int
    fit_level: str
    experience_alignment: str
    matching_skills: list[str]
    missing_skills: list[str]
    reason: str
    tailored_pitch: str
    track: str = TRACK_JAVA
    estimated_salary_tier: str = "8-10+ LPA (Estimated)"
    company_type: str = "Product / Tech"
    linkedin_outreach: str = ""
    scored_by: str = "gemini"

    @property
    def track_badge(self) -> str:
        return f"[{self.track}]"

    def to_flat_dict(self) -> dict[str, Any]:
        return {
            "job_key": self.job.job_key,
            "track": self.track_badge,
            "match_score": self.match_score,
            "fit_level": self.fit_level,
            "estimated_salary_tier": self.estimated_salary_tier,
            "company_type": self.company_type,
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
            "linkedin_outreach": self.linkedin_outreach,
            "scored_by": self.scored_by,
            "job_url": self.job.job_url,
            "search_term": self.job.search_term,
        }


def _detect_track(job: JobPosting) -> str:
    text = f"{job.title}\n{job.search_term}\n{job.description}".lower()
    if any(ind in text for ind in FDE_INDICATORS):
        return TRACK_FDE
    return TRACK_JAVA


def _default_outreach(job: JobPosting, track: str) -> str:
    if track == TRACK_FDE:
        return (
            f"Hi [Recruiter Name], I saw the {job.title} opening at {job.company} in {job.location} and would love to connect.\n"
            "I have hands-on internship experience integrating REST/third-party APIs (Razorpay), testing payloads in Postman, resolving live CORS/DNS issues, and deploying on AWS CloudFront.\n"
            "Happy to share my resume and live deployments (Flowra & AI Question Generator) for an entry-level FDE/Integration interview!"
        )
    return (
        f"Hi [Recruiter Name], I noticed the {job.title} role at {job.company} in {job.location} and am very interested.\n"
        "I have hands-on internship experience building Java 21 / Spring Boot REST APIs, normalized MySQL schemas, and React.js frontends deployed on AWS CloudFront and Vercel.\n"
        "Would love to connect and share my portfolio (Flowra e-commerce + Java full-stack projects) for an entry-level interview!"
    )


def heuristic_evaluate_job(job: JobPosting) -> MatchedJob:
    """Score a job locally without AI using Track 1/Track 2 heuristics."""
    text = f"{job.title}\n{job.description}".lower()
    track = _detect_track(job)
    matched = [skill for skill in CANDIDATE_CORE_SKILLS if skill.lower().replace(".js", "") in text]

    if has_high_experience_requirement(f"{job.title}\n{job.description}") or any(
        term in text for term in LOW_PAY_SUPPORT_TERMS
    ):
        return MatchedJob(
            job=job,
            track=track,
            match_score=30,
            fit_level="Low Fit",
            estimated_salary_tier="Rejected (<8 LPA support or 1+ YoE)",
            company_type="Filtered Out",
            experience_alignment="Requires 1+ years experience or falls into low-paying support/service tier",
            matching_skills=matched[:6],
            missing_skills=[],
            reason="Filtered out: requires 1+ years experience or low-pay support role.",
            tailored_pitch="Skip this role; focus on fresher / < 1 yr India builder roles.",
            linkedin_outreach=_default_outreach(job, track),
            scored_by="heuristic",
        )

    score = min(100, max(20, int(job.pre_score * 0.68) + len(matched) * 6))
    if score >= 82:
        fit_level = "Strong Fit"
    elif score >= 75:
        fit_level = "Good Fit"
    elif score >= 55:
        fit_level = "Partial Fit"
    else:
        fit_level = "Low Fit"

    is_startup_or_gcc = any(
        w in text for w in ("startup", "ai", "saas", "fintech", "product", "gcc", "global capability")
    )
    company_type = "Product Startup / GCC (Estimated)" if is_startup_or_gcc else "Tech / Engineering"
    salary_tier = (
        "8-12 LPA (Estimated)"
        if (score >= 75 and is_startup_or_gcc)
        else ("8-10 LPA (Estimated)" if score >= 75 else "Unverified / Below target tier")
    )

    return MatchedJob(
        job=job,
        track=track,
        match_score=score,
        fit_level=fit_level,
        estimated_salary_tier=salary_tier,
        company_type=company_type,
        experience_alignment="Keyword-estimated Fresher / < 1 yr fit (run with GEMINI_API_KEY for deep evaluation)",
        matching_skills=matched[:8],
        missing_skills=["TypeScript"] if track == TRACK_JAVA and "typescript" not in text else [],
        reason=(
            f"Matched {len(matched)} core skills for {track} "
            f"({', '.join(matched[:4]) if matched else 'software engineering'})."
        ),
        tailored_pitch=(
            "Highlight your Java 21 / Spring Boot / React.js internships, Flowra e-commerce platform, "
            "and AI Question Generator deployed on AWS CloudFront."
        ),
        linkedin_outreach=_default_outreach(job, track),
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
            "search_term": job.search_term,
            "description": job.description[:6000] if job.description else "(No description provided)",
        }
        for job in jobs
    ]

    return (
        "You are a ruthless, high-precision technical recruiter and career strategist for a 2026 B.Sc. IT graduate in India.\n"
        "Evaluate each job posting strictly against TWO target tracks for India-based companies in Chennai (onsite or Chennai-based hybrid):\n\n"
        "1. TRACK 1: JAVA FULL STACK\n"
        "   - Core stack: Java 21, Spring Boot, React.js, REST APIs, MySQL, AWS.\n"
        "2. TRACK 2: FDE (Forward Deployed Engineer / Solutions / Implementation / Integration Engineer)\n"
        "   - Core stack: REST & third-party API integration, Postman validation, live troubleshooting of CORS/payload/DNS issues, AWS CloudFront/Docker deployment, and client-facing technical engineering.\n\n"
        "STRICT FILTERING & SCORING RULES (Fresher / < 1 Year Experience & India Companies Only):\n"
        "- CLASSIFY ONLY FOR FRESHERS (0 YRS) OR LESS THAN 1 YEAR EXPERIENCE (< 1 YR):\n"
        "  * REJECT (score <= 30, fit_level='Low Fit') ANY role whose title or full description requires 1 or more years of experience (e.g. '1+ year', '1-2 years', '1-3 years', '1 year experience', 'minimum 1 year', '2+ years').\n"
        "  * ONLY allow roles open to freshers, 2026 graduates, trainees, or < 1 year experience ('0 years', '0-1 year', 'less than 1 year', '0-6 months').\n"
        "  * REJECT (score <= 35, fit_level='Low Fit') ANY foreign-only company without Indian operations, any role outside India/Chennai, or any non-Indian remote posting.\n"
        "  * REJECT (score <= 40, fit_level='Low Fit') ANY low-paying IT support, helpdesk, L1/L2 production support, BPO, QA manual testing, or mass-hiring service-desk role likely below 8 LPA.\n"
        "- PRIORITIZE (score 75-98, fit_level='Strong Fit' or 'Good Fit'):\n"
        "  * Indian product startups, AI-native startups, and Global Capability Centers (GCCs) operating in Chennai likely offering 8 to 10+ LPA for freshers / < 1 year builders.\n"
        "  * Roles matching Track 1 or Track 2 where the candidate's internships (REST APIs, Postman, Razorpay integration, CORS/payload/DNS troubleshooting, AWS CloudFront deployment, Java 21/Spring Boot/React/MySQL) directly transfer.\n\n"
        "OUTPUT REQUIREMENTS PER JOB:\n"
        "- track: Choose exactly 'TRACK 1: JAVA FULL STACK' or 'TRACK 2: FDE'.\n"
        "- estimated_salary_tier: Concise estimate e.g. '8-12 LPA (Product Startup)', '10-14 LPA (GCC)', or '<8 LPA (Rejected)'.\n"
        "- company_type: e.g. 'AI-Native Startup', 'Product Startup', 'GCC', or 'IT Services'.\n"
        "- linkedin_outreach: Write a crisp, ready-to-send 3-line LinkedIn recruiter outreach message (exactly 3 short lines separated by newlines) referencing the specific company, role, and Joseph's most relevant project/internship.\n\n"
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
    filtered_jobs = [
        job
        for job in jobs
        if job.site.strip().lower() not in BLOCKED_SITES
        and "glassdoor." not in job.job_url.lower()
        and not NON_INDIA_LOCATION_PATTERN.search((job.location or "").lower())
    ]
    if not filtered_jobs:
        return []

    candidates = filtered_jobs[: config.max_ai_jobs]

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
            fit_level = str(item.get("fit_level", "Partial Fit"))
            exp_align = str(item.get("experience_alignment", ""))
            if has_high_experience_requirement(f"{job.title}\n{job.description}") or has_high_experience_requirement(exp_align):
                clamped_score = min(clamped_score, 30)
                fit_level = "Low Fit"
                exp_align = "Rejected: requires 1+ years experience (fresher / < 1 yr only)"

            track_val = str(item.get("track", "")).strip()
            if track_val not in {TRACK_JAVA, TRACK_FDE}:
                track_val = _detect_track(job)

            outreach = str(item.get("linkedin_outreach", "")).strip() or _default_outreach(job, track_val)
            matched_results.append(
                MatchedJob(
                    job=job,
                    track=track_val,
                    match_score=clamped_score,
                    fit_level=fit_level,
                    estimated_salary_tier=str(item.get("estimated_salary_tier", "8-10+ LPA")),
                    company_type=str(item.get("company_type", "Product / Startup")),
                    experience_alignment=exp_align,
                    matching_skills=[str(s) for s in item.get("matching_skills", [])],
                    missing_skills=[str(s) for s in item.get("missing_skills", [])],
                    reason=str(item.get("reason", "")),
                    tailored_pitch=str(item.get("tailored_pitch", "")),
                    linkedin_outreach=outreach,
                    scored_by=config.gemini_model,
                )
            )

        # Polite pause to stay comfortably within free-tier RPM limits
        if start + batch_size < len(candidates):
            time.sleep(2.0)

    matched_results.sort(key=lambda m: m.match_score, reverse=True)
    return matched_results
