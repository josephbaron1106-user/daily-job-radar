"""Job scraping, normalization, pre-filtering, and deduplication."""

from __future__ import annotations

import hashlib
import logging
import random
import re
import time
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import pandas as pd

from ats_scraper import fetch_all_ats_and_remote_jobs
from config import RadarConfig

logger = logging.getLogger(__name__)

# Reject roles requiring 2+ years of mandatory experience (only allow fresher / 0-1 yr roles).
HIGH_MIN_EXP_PATTERN = re.compile(
    r"(?:\b(?:min(?:imum)?\.?\s+|at\s+least\s+)?([2-9]|1[0-9])\s*(?:\+|to|-|–)\s*(?:[2-9]|1[0-9])?\s*(?:years?|yrs?)\b"
    r"|\b([2-9]|1[0-9])\+\s*(?:years?|yrs?)\b"
    r"|\b(?:min(?:imum)?\.?\s+|at\s+least\s+|requires?\s+)([2-9]|1[0-9])\s*(?:years?|yrs?)\b)",
    re.IGNORECASE,
)

BLOCKED_SITES = {"glassdoor"}

NON_INDIA_LOCATION_PATTERN = re.compile(
    r"\b(?:usa|u\.s\.a?\.|united states|uk|united kingdom|england|london|germany|berlin|"
    r"munich|france|paris|canada|toronto|vancouver|australia|sydney|melbourne|"
    r"singapore|dubai|uae|abu dhabi|europe|emea|north america|latam)\b",
    re.IGNORECASE,
)

FOREIGN_SALARY_CURRENCY_PATTERN = re.compile(
    r"\b(?:USD|EUR|GBP|CAD|AUD|SGD|AED)\b",
    re.IGNORECASE,
)

LOW_PAY_SUPPORT_PATTERN = re.compile(
    r"\b(?:l1\s+support|l2\s+support|service\s+desk|help\s*desk|technical\s+support\s+engineer|voice\s+process|bpo|rotational\s+shifts?)\b",
    re.IGNORECASE,
)

CITY_ALIASES: dict[str, tuple[str, ...]] = {
    "chennai": ("chennai", "madras"),
    "bengaluru": ("bengaluru", "bangalore"),
    "bangalore": ("bengaluru", "bangalore"),
}

TECH_BOOST_KEYWORDS: dict[str, int] = {
    # Track 1: Java Full Stack
    "java": 12,
    "spring boot": 14,
    "spring": 8,
    "react": 12,
    "typescript": 10,
    "full stack": 10,
    "fullstack": 10,
    "mysql": 8,
    "sql": 5,
    "rest api": 8,
    "restful": 7,
    "hibernate": 7,
    "jpa": 7,
    "aws": 6,
    "javascript": 6,
    # Track 2: Forward Deployed Engineer
    "forward deployed": 18,
    "solutions engineer": 12,
    "implementation engineer": 12,
    "integration engineer": 12,
    "api integration": 10,
    "postman": 8,
    "cors": 6,
    "cloudfront": 8,
    "razorpay": 6,
    "ai agent": 12,
    "llm": 12,
    "generative ai": 10,
    "prototype": 8,
    "prototyping": 8,
    "docker": 6,
    "client-facing": 6,
    "customer facing": 6,
    # Entry-level & high-signal company markers
    "fresher": 12,
    "entry level": 10,
    "entry-level": 10,
    "junior": 10,
    "associate": 8,
    "graduate": 10,
    "2026": 10,
    "0-1 year": 14,
    "0-1 yrs": 14,
    "1 year": 10,
    "startup": 6,
    "product": 5,
}

TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "referer",
    "trk",
    "trackingid",
    "currentjobid",
}


@dataclass
class JobPosting:
    """Normalized job listing ready for filtering, matching, and export."""

    job_key: str
    title: str
    company: str
    location: str
    site: str
    job_url: str
    date_posted: str
    is_remote: bool
    salary: str
    description: str
    search_term: str
    pre_score: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def canonicalize_url(url: str) -> str:
    """Strip common tracking parameters so duplicate links collapse cleanly."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        filtered_query = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if k.lower() not in TRACKING_QUERY_PARAMS
        ]
        cleaned = parsed._replace(
            scheme=parsed.scheme.lower(),
            netloc=parsed.netloc.lower(),
            path=parsed.path.rstrip("/") if parsed.path != "/" else "/",
            query=urlencode(filtered_query),
            fragment="",
        )
        return urlunparse(cleaned)
    except Exception:
        return raw


def build_job_key(job_url: str, title: str, company: str, location: str) -> str:
    """Create a stable unique key for deduplication across runs."""
    canon_url = canonicalize_url(job_url)
    base = canon_url or f"{title.lower().strip()}|{company.lower().strip()}|{location.lower().strip()}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:16]


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and pd.isna(value):
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "nat"} else text


def _format_salary(row: dict[str, Any]) -> str:
    min_amt = row.get("min_amount")
    max_amt = row.get("max_amount")
    currency = _safe_str(row.get("currency")) or "INR"
    interval = _safe_str(row.get("interval"))

    has_min = min_amt is not None and not (isinstance(min_amt, float) and pd.isna(min_amt))
    has_max = max_amt is not None and not (isinstance(max_amt, float) and pd.isna(max_amt))

    if not has_min and not has_max:
        return ""
    if has_min and has_max:
        amt = f"{min_amt:g}-{max_amt:g}"
    elif has_min:
        amt = f"{min_amt:g}+"
    else:
        amt = f"up to {max_amt:g}"
    return f"{currency} {amt} {interval}".strip()


def has_high_experience_requirement(text: str) -> bool:
    """Return True when the text requires 2+ years experience (beyond fresher / 1 yr)."""
    if not text:
        return False
    # Allow explicit fresher / 0-1 yr ranges (e.g., "0-1 year", "0-2 years", "1 year")
    # unless a 2+ years minimum requirement also appears elsewhere in the text.
    cleaned = re.sub(
        r"\b[01]\s*(?:to|-|–)\s*[12]\s*(?:years?|yrs?)\b",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return bool(HIGH_MIN_EXP_PATTERN.search(cleaned))


def is_allowed_location(job_location: str, configured_locations: list[str]) -> bool:
    """Ensure job location is strictly in India and matches configured cities (Chennai)."""
    loc_lower = (job_location or "").lower().strip()
    if not loc_lower:
        return False
    if NON_INDIA_LOCATION_PATTERN.search(loc_lower):
        return False

    allowed_tokens: set[str] = set()
    for target in configured_locations:
        t = target.lower().strip()
        if t in {"india", "remote"}:
            return True
        matched_city = False
        for key, aliases in CITY_ALIASES.items():
            if key in t:
                allowed_tokens.update(aliases)
                matched_city = True
        if not matched_city and t:
            allowed_tokens.add(t.split(",")[0].strip())

    if not allowed_tokens:
        return True
    return any(token in loc_lower for token in allowed_tokens)


def compute_pre_score(title: str, description: str) -> int:
    """Compute a fast keyword relevance score before calling Gemini."""
    title_l = title.lower()
    combined_l = f"{title_l}\n{description.lower()}"
    score = 0
    for keyword, weight in TECH_BOOST_KEYWORDS.items():
        if keyword in title_l:
            score += weight + 4
        elif keyword in combined_l:
            score += weight
    return min(score, 100)


def filter_and_normalize_jobs(
    df: pd.DataFrame,
    config: RadarConfig,
    seen_keys: set[str] | None = None,
    search_term: str = "",
    fallback_location: str = "",
) -> list[JobPosting]:
    """Normalize a raw JobSpy DataFrame, filter out mismatches, and deduplicate."""
    if df is None or df.empty:
        return []

    seen = set(seen_keys or set())
    results: list[JobPosting] = []
    exclude_keywords = [kw.lower() for kw in config.exclude_title_keywords]

    for row in df.to_dict(orient="records"):
        title = _safe_str(row.get("title"))
        # Prefer direct company career page URL whenever JobSpy provides it.
        job_url = canonicalize_url(_safe_str(row.get("job_url_direct")) or _safe_str(row.get("job_url")))
        site_name = (_safe_str(row.get("site")) or "unknown").lower()
        if not title or not job_url:
            continue
        if site_name in BLOCKED_SITES or "glassdoor." in job_url.lower():
            continue

        title_lower = title.lower()
        if any(bad in title_lower for bad in exclude_keywords):
            continue

        company = _safe_str(row.get("company")) or "Unknown Company"
        location = _safe_str(row.get("location")) or fallback_location or "Unknown"
        if not is_allowed_location(location, config.locations):
            continue

        salary = _format_salary(row)
        if salary and FOREIGN_SALARY_CURRENCY_PATTERN.search(salary) and "inr" not in salary.lower():
            continue

        description = _safe_str(row.get("description"))
        snippet = f"{title}\n{description[:1800]}"

        if has_high_experience_requirement(snippet):
            continue
        if LOW_PAY_SUPPORT_PATTERN.search(snippet):
            continue

        key = build_job_key(job_url, title, company, location)
        if key in seen:
            continue
        seen.add(key)

        is_remote_raw = row.get("is_remote")
        is_remote = bool(is_remote_raw) if not (isinstance(is_remote_raw, float) and pd.isna(is_remote_raw)) else False

        posting = JobPosting(
            job_key=key,
            title=title,
            company=company,
            location=location,
            site=site_name,
            job_url=job_url,
            date_posted=_safe_str(row.get("date_posted")),
            is_remote=is_remote,
            salary=salary,
            description=description[:4000],
            search_term=search_term or _safe_str(row.get("search_term")),
            pre_score=compute_pre_score(title, description),
        )
        results.append(posting)

    results.sort(key=lambda j: j.pre_score, reverse=True)
    return results


def _scrape_sites_resilient(
    scrape_fn: Any,
    sites: list[str],
    term: str,
    location: str,
    results_wanted: int,
    hours_old: int,
    country_indeed: str,
) -> list[pd.DataFrame]:
    """Query configured sites together, falling back per-site on rate-limit/errors."""
    if not sites:
        return []
    try:
        df = scrape_fn(
            site_name=sites,
            search_term=term,
            google_search_term=f"{term} jobs in {location}",
            location=location,
            results_wanted=results_wanted,
            hours_old=hours_old,
            country_indeed=country_indeed,
            linkedin_fetch_description=True,
        )
        return [df] if df is not None and not df.empty else []
    except Exception as exc:
        logger.warning(
            "Batch scrape failed for sites=%s, term='%s', location='%s' (%s); retrying per site...",
            sites,
            term,
            location,
            exc,
        )

    frames: list[pd.DataFrame] = []
    for site in sites:
        try:
            df_single = scrape_fn(
                site_name=[site],
                search_term=term,
                google_search_term=f"{term} jobs in {location}",
                location=location,
                results_wanted=results_wanted,
                hours_old=hours_old,
                country_indeed=country_indeed,
                linkedin_fetch_description=True,
            )
            if df_single is not None and not df_single.empty:
                frames.append(df_single)
        except Exception as site_exc:
            logger.warning(
                "Site '%s' failed for term='%s', location='%s': %s",
                site,
                term,
                location,
                site_exc,
            )
        time.sleep(random.uniform(1.0, 2.0))
    return frames


def _normalize_ats_records(
    records: list[dict[str, str]],
    config: RadarConfig,
    seen_keys: set[str],
    seen_title_company: set[tuple[str, str]],
) -> list[JobPosting]:
    """Filter and normalize unified ATS/remote records into JobPosting objects."""
    exclude_keywords = [kw.lower() for kw in config.exclude_title_keywords]
    results: list[JobPosting] = []

    for rec in records:
        title = (rec.get("title") or "").strip()
        apply_url = canonicalize_url(rec.get("apply_url") or "")
        if not title or not apply_url:
            continue

        title_lower = title.lower()
        if any(bad in title_lower for bad in exclude_keywords):
            continue

        company = (rec.get("company") or "").strip() or "Unknown Company"
        location = (rec.get("location") or "").strip()
        if not is_allowed_location(location, config.locations):
            continue
        description = (rec.get("description") or "").strip()
        snippet = f"{title}\n{description[:1800]}"

        if has_high_experience_requirement(snippet):
            continue
        if LOW_PAY_SUPPORT_PATTERN.search(snippet):
            continue

        key = build_job_key(apply_url, title, company, location)
        tc_key = (title_lower, company.lower())
        if key in seen_keys or tc_key in seen_title_company:
            continue

        seen_keys.add(key)
        seen_title_company.add(tc_key)

        is_remote = "remote" in location.lower()
        source_portal = (rec.get("source_portal") or "ats").strip().lower()
        if source_portal in BLOCKED_SITES or "glassdoor." in apply_url.lower():
            continue

        results.append(
            JobPosting(
                job_key=key,
                title=title,
                company=company,
                location=location,
                site=source_portal,
                job_url=apply_url,
                date_posted=(rec.get("posted_at") or "").strip(),
                is_remote=is_remote,
                salary="",
                description=description[:4000],
                search_term=rec.get("source_portal") or "ats",
                pre_score=compute_pre_score(title, description),
            )
        )
    return results


def scrape_all_jobs(
    config: RadarConfig,
    seen_keys: set[str] | None = None,
    hours_old_override: int | None = None,
    results_per_query_override: int | None = None,
) -> list[JobPosting]:
    """Scrape direct ATS career boards + JobSpy boards and return deduplicated postings."""
    from jobspy import scrape_jobs

    hours_old = hours_old_override if hours_old_override is not None else config.hours_old
    results_wanted = (
        results_per_query_override
        if results_per_query_override is not None
        else config.results_per_query
    )

    local_seen = set(seen_keys or set())
    seen_title_company: set[tuple[str, str]] = set()
    collected: list[JobPosting] = []

    # 1. Direct ATS career boards (Greenhouse, Lever, Ashby)
    if config.enable_ats_boards:
        logger.info("Fetching direct ATS career boards for Chennai...")
        try:
            ats_raw = fetch_all_ats_and_remote_jobs(
                include_remote_feeds=config.enable_remote_feeds
            )
            ats_postings = _normalize_ats_records(
                ats_raw,
                config=config,
                seen_keys=local_seen,
                seen_title_company=seen_title_company,
            )
            collected.extend(ats_postings)
            logger.info("Collected %d new ATS candidate jobs.", len(ats_postings))
        except Exception as exc:
            logger.warning("ATS scraping skipped due to error: %s", exc)

    # 2. JobSpy portals (Indeed, Naukri, LinkedIn — Glassdoor explicitly excluded)
    active_sites = [s for s in config.sites if s.strip().lower() not in BLOCKED_SITES]
    for term in config.search_terms:
        for location in config.locations:
            logger.info(
                "Scraping '%s' in '%s' across %s (hours_old=%d)...",
                term,
                location,
                active_sites,
                hours_old,
            )
            frames = _scrape_sites_resilient(
                scrape_fn=scrape_jobs,
                sites=active_sites,
                term=term,
                location=location,
                results_wanted=results_wanted,
                hours_old=hours_old,
                country_indeed=config.country_indeed,
            )

            batch: list[JobPosting] = []
            for df in frames:
                new_items = filter_and_normalize_jobs(
                    df=df,
                    config=config,
                    seen_keys=local_seen,
                    search_term=term,
                    fallback_location=location,
                )
                for item in new_items:
                    tc_key = (item.title.lower(), item.company.lower())
                    if item.job_key in local_seen or tc_key in seen_title_company:
                        continue
                    local_seen.add(item.job_key)
                    seen_title_company.add(tc_key)
                    batch.append(item)

            # Optional graceful fallback (if configured separately) when primary boards yield 0 hits
            if not batch and config.fallback_sites:
                fallback_sites = [
                    s for s in config.fallback_sites
                    if s not in active_sites and s.strip().lower() not in BLOCKED_SITES
                ]
                if fallback_sites:
                    logger.info(
                        "Primary sites returned 0 new jobs for '%s' (%s); trying fallback %s...",
                        term,
                        location,
                        fallback_sites,
                    )
                    fb_frames = _scrape_sites_resilient(
                        scrape_fn=scrape_jobs,
                        sites=fallback_sites,
                        term=term,
                        location=location,
                        results_wanted=results_wanted,
                        hours_old=hours_old,
                        country_indeed=config.country_indeed,
                    )
                    for df in fb_frames:
                        new_items = filter_and_normalize_jobs(
                            df=df,
                            config=config,
                            seen_keys=local_seen,
                            search_term=term,
                            fallback_location=location,
                        )
                        for item in new_items:
                            tc_key = (item.title.lower(), item.company.lower())
                            if item.job_key in local_seen or tc_key in seen_title_company:
                                continue
                            local_seen.add(item.job_key)
                            seen_title_company.add(tc_key)
                            batch.append(item)

            collected.extend(batch)
            logger.info("Found %d new candidate jobs for '%s' (%s).", len(batch), term, location)
            time.sleep(random.uniform(1.0, 2.0))

    collected.sort(key=lambda j: j.pre_score, reverse=True)
    return collected
