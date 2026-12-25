"""Job scraping, normalization, pre-filtering, and deduplication."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import random
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import pandas as pd

from ats_scraper import fetch_all_ats_and_remote_jobs
from config import RadarConfig

logger = logging.getLogger(__name__)

# Reject roles requiring 1 or more years of experience (only allow freshers or < 1 year).
HIGH_MIN_EXP_PATTERN = re.compile(
    r"(?:\b(?:min(?:imum)?\.?\s+|at\s+least\s+)?([1-9]|1[0-9])\s*(?:\+|to|-|–)\s*(?:[1-9]|1[0-9])?\s*(?:years?|yrs?)\b"
    r"|\b([1-9]|1[0-9])\+\s*(?:years?|yrs?)\b"
    r"|\b(?:min(?:imum)?\.?\s+|at\s+least\s+|requires?\s+|requiring\s+|with\s+)([1-9]|1[0-9])\s*(?:years?|yrs?)\b"
    r"|\b([1-9]|1[0-9])\s*(?:years?|yrs?)\s+(?:of\s+)?(?:relevant\s+|hands-on\s+|work\s+|industry\s+|professional\s+|software\s+|development\s+)?(?:exp(?:erience)?)\b"
    r"|\b(?:exp(?:erience)?)\s*[:\-]?\s*([1-9]|1[0-9])\s*(?:years?|yrs?)\b)",
    re.IGNORECASE,
)

JSON_LD_SCRIPT_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
STRIP_BLOCKS_RE = re.compile(
    r"<(?:script|style|noscript|nav|header|footer)[^>]*>.*?</(?:script|style|noscript|nav|header|footer)>",
    re.IGNORECASE | re.DOTALL,
)
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")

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
    "fresher": 14,
    "entry level": 10,
    "entry-level": 10,
    "junior": 10,
    "associate": 8,
    "graduate": 12,
    "2026": 12,
    "0-1 year": 14,
    "0-1 yrs": 14,
    "less than 1 year": 14,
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
    """Return True when the text requires 1 or more years of experience."""
    if not text:
        return False
    # Strip explicit < 1 year / fresher ranges before checking 1+ year patterns.
    cleaned = re.sub(
        r"(?:\b0\s*(?:to|-|–)\s*1\s*(?:years?|yrs?)\b"
        r"|(?:less\s+than|under|below|up\s*to|max(?:imum)?(?:\s+of)?|<)\s*1\s*(?:years?|yrs?)\b)",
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
        snippet = f"{title}\n{description}"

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
            description=description[:8000],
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
        snippet = f"{title}\n{description}"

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
                description=description[:8000],
                search_term=rec.get("source_portal") or "ats",
                pre_score=compute_pre_score(title, description),
            )
        )
    return results


def _clean_html(raw: str) -> str:
    if not raw:
        return ""
    text = html.unescape(raw)
    text = HTML_TAG_RE.sub(" ", text)
    return WHITESPACE_RE.sub(" ", text).strip()


def _walk_json_ld_job_text(node: Any) -> list[str]:
    parts: list[str] = []
    if isinstance(node, list):
        for item in node:
            parts.extend(_walk_json_ld_job_text(item))
    elif isinstance(node, dict):
        node_type = str(node.get("@type") or "").lower()
        if "jobposting" in node_type or ("description" in node and "title" in node):
            desc = _clean_html(str(node.get("description") or ""))
            exp_req = node.get("experienceRequirements")
            if isinstance(exp_req, dict):
                exp_text = _clean_html(str(exp_req.get("monthsOfExperience") or exp_req))
            elif exp_req:
                exp_text = _clean_html(str(exp_req))
            else:
                exp_text = ""
            if exp_text:
                parts.append(f"Experience Requirements: {exp_text}")
            if desc:
                parts.append(desc)
        for val in node.values():
            if isinstance(val, (dict, list)):
                parts.extend(_walk_json_ld_job_text(val))
    return parts


def extract_description_from_html(raw_html: str) -> str:
    """Extract the full job description from an Apply page (JSON-LD first, then HTML body)."""
    if not raw_html:
        return ""

    ld_parts: list[str] = []
    for match in JSON_LD_SCRIPT_RE.finditer(raw_html):
        try:
            parsed = json.loads(match.group(1).strip())
            ld_parts.extend(_walk_json_ld_job_text(parsed))
        except Exception:
            continue

    ld_text = "\n".join(dict.fromkeys(p for p in ld_parts if p))
    if len(ld_text) >= 120:
        return ld_text[:8000]

    body_match = re.search(
        r"<(?:main|article|body)[^>]*>(.*)</(?:main|article|body)>",
        raw_html,
        re.IGNORECASE | re.DOTALL,
    )
    region = body_match.group(1) if body_match else raw_html
    cleaned = STRIP_BLOCKS_RE.sub(" ", region)
    visible = _clean_html(cleaned)
    combined = f"{ld_text}\n{visible}".strip() if ld_text and visible else (ld_text or visible)
    return combined[:8000]


def fetch_apply_page_description(url: str, timeout: int = 10) -> tuple[str, str]:
    """Fetch the Apply page URL and return (final_url, extracted_full_description)."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = canonicalize_url(resp.geturl() or url)
            if resp.status != 200:
                return final_url, ""
            raw = resp.read(512_000).decode("utf-8", errors="replace")
            return final_url, extract_description_from_html(raw)
    except Exception as exc:
        logger.debug("Could not fetch Apply page %s: %s", url, exc)
        return url, ""


def enrich_and_verify_jobs_from_apply_urls(
    jobs: list[JobPosting],
    max_fetch: int = 40,
) -> list[JobPosting]:
    """Read full descriptions from Apply URLs and reject any role requiring >= 1 year experience."""
    if not jobs:
        return []

    ranked = sorted(jobs, key=lambda j: j.pre_score, reverse=True)
    to_check = ranked[:max_fetch]
    ats_direct_sites = {"greenhouse", "lever", "ashby"}

    targets = [
        j for j in to_check
        if not (j.site in ats_direct_sites and len(j.description) >= 800)
    ]

    if targets:
        logger.info("Verifying full job descriptions from %d Apply URL(s)...", len(targets))
        with ThreadPoolExecutor(max_workers=4) as pool:
            future_map = {
                pool.submit(fetch_apply_page_description, job.job_url): job
                for job in targets
            }
            for future in as_completed(future_map):
                job = future_map[future]
                try:
                    final_url, fetched_desc = future.result()
                except Exception:
                    continue
                if "glassdoor." in final_url.lower():
                    job.site = "glassdoor"
                    continue
                if fetched_desc and (len(fetched_desc) > len(job.description) or len(job.description) < 300):
                    job.description = fetched_desc[:8000]
                    job.pre_score = compute_pre_score(job.title, job.description)

    verified: list[JobPosting] = []
    for job in to_check:
        if job.site.strip().lower() in BLOCKED_SITES or "glassdoor." in job.job_url.lower():
            continue
        if has_high_experience_requirement(f"{job.title}\n{job.description}"):
            logger.info(
                "Rejected '%s' @ %s after Apply-page verification (requires >= 1 year experience).",
                job.title,
                job.company,
            )
            continue
        if LOW_PAY_SUPPORT_PATTERN.search(f"{job.title}\n{job.description}"):
            continue
        verified.append(job)

    verified.sort(key=lambda j: j.pre_score, reverse=True)
    return verified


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

    # 1. Direct ATS career boards (Greenhouse, Lever, Ashby) + Instahyre
    if config.enable_ats_boards or config.enable_instahyre:
        logger.info("Fetching direct ATS career boards and Instahyre for Chennai...")
        try:
            ats_raw = fetch_all_ats_and_remote_jobs(
                company_slugs=None if config.enable_ats_boards else [],
                include_remote_feeds=config.enable_remote_feeds,
                include_instahyre=config.enable_instahyre,
                locations=config.locations,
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

    return enrich_and_verify_jobs_from_apply_urls(collected)
