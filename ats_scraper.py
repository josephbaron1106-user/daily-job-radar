"""Free public ATS (Greenhouse, Lever, Ashby) and remote JSON feed (Arbeitnow, Remotive) scrapers."""

from __future__ import annotations

import html
import json
import logging
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

logger = logging.getLogger(__name__)

REQUEST_HEADERS = {
    "User-Agent": "DailyJobRadar/2.0 (+https://github.com/josephbaron1106-user/daily-job-radar)",
    "Accept": "application/json",
}

INSTAHYRE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.instahyre.com/fresher-jobs-in-chennai/",
}

DEFAULT_INSTAHYRE_SKILLS = [
    "Java",
    "Spring Boot",
    "REST",
    "AWS",
    "JavaScript",
]

# Product & AI startups / GCCs hiring in Chennai / Bengaluru on public ATS boards.
DEFAULT_COMPANY_SLUGS: list[str] = [
    "whatfix",
    "devrev",
    "razorpay",
    "postman",
    "zamp",
    "greylabs",
    "browserstack",
    "chargebee",
    "freshworks",
    "gupshup",
]

ROLE_RELEVANCE_TERMS = (
    "java",
    "spring boot",
    "spring",
    "react",
    "full stack",
    "fullstack",
    "forward deployed",
    "solutions engineer",
    "implementation engineer",
    "integration engineer",
    "software engineer",
    "backend",
    "api",
    "ai engineer",
    "llm",
    "developer",
)

HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")


def clean_html_text(raw_html: str) -> str:
    """Convert entity-encoded HTML descriptions into compact plain text."""
    if not raw_html:
        return ""
    unescaped = html.unescape(raw_html)
    stripped = HTML_TAG_RE.sub(" ", unescaped)
    return WHITESPACE_RE.sub(" ", stripped).strip()


def normalize_ats_job(
    *,
    title: str,
    company: str,
    location: str,
    apply_url: str,
    source_portal: str,
    posted_at: str,
    description: str,
) -> dict[str, str]:
    """Return a job record conforming to the unified candidate schema."""
    return {
        "title": title.strip(),
        "company": company.strip() or "Unknown Company",
        "location": location.strip() or "India",
        "apply_url": apply_url.strip(),
        "source_portal": source_portal.strip(),
        "posted_at": posted_at.strip(),
        "description": description.strip()[:4000],
    }


def _fetch_json(
    url: str,
    timeout: int = 10,
    headers: dict[str, str] | None = None,
) -> Any | None:
    req = urllib.request.Request(url, headers=headers or REQUEST_HEADERS, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            logger.debug("HTTP %s from %s", exc.code, url)
        return None
    except Exception as exc:
        logger.debug("Failed fetching %s: %s", url, exc)
        return None


def is_relevant_role(title: str, description: str) -> bool:
    """Check if the posting matches Track 1 (Java Full Stack) or Track 2 (FDE/API/AI)."""
    text = f"{title}\n{description[:1200]}".lower()
    return any(term in text for term in ROLE_RELEVANCE_TERMS)


NON_INDIA_LOC_RE = re.compile(
    r"\b(?:usa|u\.s\.a?\.|united states|uk|united kingdom|england|london|germany|berlin|"
    r"france|paris|canada|toronto|australia|sydney|singapore|dubai|uae|europe|emea)\b",
    re.IGNORECASE,
)


def is_target_ats_location(location: str, is_remote: bool = False) -> bool:
    """Strictly keep roles explicitly located in Chennai, India (including Chennai hybrid)."""
    loc = (location or "").lower().strip()
    if not loc or NON_INDIA_LOC_RE.search(loc):
        return False
    return any(city in loc for city in ("chennai", "madras"))


def is_india_remote_location(location: str, is_remote: bool = False) -> bool:
    """Strictly allow roles explicitly mentioning Chennai."""
    return is_target_ats_location(location, is_remote=is_remote)


def fetch_greenhouse_board(slug: str) -> list[dict[str, str]]:
    """Fetch jobs from a public Greenhouse board JSON endpoint."""
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    data = _fetch_json(url)
    if not isinstance(data, dict):
        return []

    jobs_out: list[dict[str, str]] = []
    company_name = slug.replace("-", " ").title()
    for item in data.get("jobs", []):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        apply_url = str(item.get("absolute_url") or "").strip()
        loc_obj = item.get("location") or {}
        location = str(loc_obj.get("name") if isinstance(loc_obj, dict) else loc_obj or "").strip()
        desc = clean_html_text(str(item.get("content") or ""))
        posted_at = str(item.get("updated_at") or "")[:10]

        if not (title and apply_url):
            continue
        if not is_target_ats_location(location) or not is_relevant_role(title, desc):
            continue

        jobs_out.append(
            normalize_ats_job(
                title=title,
                company=company_name,
                location=location or "India",
                apply_url=apply_url,
                source_portal="greenhouse",
                posted_at=posted_at,
                description=desc,
            )
        )
    return jobs_out


def fetch_lever_board(slug: str) -> list[dict[str, str]]:
    """Fetch jobs from a public Lever v0 JSON endpoint."""
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    data = _fetch_json(url)
    if not isinstance(data, list):
        return []

    jobs_out: list[dict[str, str]] = []
    company_name = slug.replace("-", " ").title()
    for item in data:
        if not isinstance(item, dict):
            continue
        title = str(item.get("text") or "").strip()
        apply_url = str(item.get("hostedUrl") or item.get("applyUrl") or "").strip()
        cats = item.get("categories") or {}
        location = str(cats.get("location") if isinstance(cats, dict) else "" or "").strip()
        workplace = str(item.get("workplaceType") or "").lower()
        is_remote = workplace == "remote"
        desc = str(item.get("descriptionPlain") or clean_html_text(str(item.get("description") or "")))
        created_ms = item.get("createdAt")
        posted_at = ""
        if isinstance(created_ms, (int, float)) and created_ms > 0:
            posted_at = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

        if not (title and apply_url):
            continue
        if not is_target_ats_location(location, is_remote=is_remote) or not is_relevant_role(title, desc):
            continue

        jobs_out.append(
            normalize_ats_job(
                title=title,
                company=company_name,
                location=location or "India",
                apply_url=apply_url,
                source_portal="lever",
                posted_at=posted_at,
                description=desc,
            )
        )
    return jobs_out


def fetch_ashby_board(slug: str) -> list[dict[str, str]]:
    """Fetch jobs from a public Ashby job board JSON endpoint."""
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    data = _fetch_json(url)
    if not isinstance(data, dict):
        return []

    jobs_out: list[dict[str, str]] = []
    company_name = slug.replace("-", " ").title()
    for item in data.get("jobs", []):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        apply_url = str(item.get("jobUrl") or item.get("applyUrl") or "").strip()
        loc_raw = item.get("location") or ""
        if isinstance(loc_raw, dict):
            location = str(loc_raw.get("name") or loc_raw.get("city") or "").strip()
        else:
            location = str(loc_raw).strip()
        is_remote = bool(item.get("isRemote", False))
        desc = str(item.get("descriptionPlain") or clean_html_text(str(item.get("descriptionHtml") or "")))
        posted_at = str(item.get("publishedAt") or "")[:10]

        if not (title and apply_url):
            continue
        if not is_target_ats_location(location, is_remote=is_remote) or not is_relevant_role(title, desc):
            continue

        jobs_out.append(
            normalize_ats_job(
                title=title,
                company=company_name,
                location=location or "India",
                apply_url=apply_url,
                source_portal="ashby",
                posted_at=posted_at,
                description=desc,
            )
        )
    return jobs_out


def fetch_arbeitnow_jobs() -> list[dict[str, str]]:
    """Fetch relevant jobs from the free Arbeitnow public JSON API."""
    url = "https://www.arbeitnow.com/api/job-board-api"
    data = _fetch_json(url)
    if not isinstance(data, dict):
        return []

    jobs_out: list[dict[str, str]] = []
    for item in data.get("data", []):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        company = str(item.get("company_name") or "").strip()
        location = str(item.get("location") or "").strip()
        is_remote = bool(item.get("remote", False))
        apply_url = str(item.get("url") or "").strip()
        tags = " ".join(str(t) for t in (item.get("tags") or []))
        desc = clean_html_text(str(item.get("description") or ""))
        created_sec = item.get("created_at")
        posted_at = ""
        if isinstance(created_sec, (int, float)) and created_sec > 0:
            posted_at = datetime.fromtimestamp(created_sec, tz=timezone.utc).strftime("%Y-%m-%d")

        if not (title and apply_url):
            continue
        if not is_india_remote_location(location, is_remote=is_remote):
            continue
        if not is_relevant_role(title, f"{tags}\n{desc}"):
            continue

        jobs_out.append(
            normalize_ats_job(
                title=title,
                company=company,
                location=f"{location} (Remote)" if is_remote and "remote" not in location.lower() else (location or "India Remote"),
                apply_url=apply_url,
                source_portal="arbeitnow",
                posted_at=posted_at,
                description=desc,
            )
        )
    return jobs_out


def fetch_remotive_jobs() -> list[dict[str, str]]:
    """Fetch relevant jobs from the free Remotive public JSON API."""
    url = "https://remotive.com/api/remote-jobs?category=software-dev"
    data = _fetch_json(url)
    if not isinstance(data, dict):
        return []

    jobs_out: list[dict[str, str]] = []
    for item in data.get("jobs", []):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        company = str(item.get("company_name") or "").strip()
        location = str(item.get("candidate_required_location") or "").strip()
        apply_url = str(item.get("url") or "").strip()
        tags = " ".join(str(t) for t in (item.get("tags") or []))
        desc = clean_html_text(str(item.get("description") or ""))
        posted_at = str(item.get("publication_date") or "")[:10]

        if not (title and apply_url):
            continue
        if not is_india_remote_location(location, is_remote=True):
            continue
        if not is_relevant_role(title, f"{tags}\n{desc}"):
            continue

        jobs_out.append(
            normalize_ats_job(
                title=title,
                company=company,
                location=location or "Remote (India Eligible)",
                apply_url=apply_url,
                source_portal="remotive",
                posted_at=posted_at,
                description=desc,
            )
        )
    return jobs_out


def fetch_instahyre_jobs(
    locations: list[str] | None = None,
    skills: list[str] | None = None,
) -> list[dict[str, str]]:
    """Fetch fresher (years=0) engineering roles in target Indian cities from Instahyre."""
    target_locations = locations or ["Chennai"]
    target_skills = skills or DEFAULT_INSTAHYRE_SKILLS
    seen_urls: set[str] = set()
    jobs_out: list[dict[str, str]] = []

    for loc in target_locations:
        for skill in target_skills:
            query = urlencode(
                {
                    "jobLocations": loc,
                    "years": 0,
                    "skills": skill,
                    "limit": 35,
                    "offset": 0,
                }
            )
            url = f"https://www.instahyre.com/api/v1/candidate_opportunities/job_search?{query}"
            data = _fetch_json(url, timeout=15, headers=INSTAHYRE_HEADERS)
            if not isinstance(data, dict):
                continue

            for item in data.get("objects", []):
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "").strip()
                apply_url = str(item.get("public_url") or "").strip()
                job_loc = str(item.get("locations") or "").strip()
                if not (title and apply_url) or apply_url in seen_urls:
                    continue
                if not is_target_ats_location(job_loc):
                    continue

                employer = item.get("employer") or {}
                company = (
                    str(employer.get("company_name") or "").strip()
                    if isinstance(employer, dict)
                    else ""
                ) or "Unknown Company"
                tagline = (
                    str(employer.get("company_tagline") or "").strip()
                    if isinstance(employer, dict)
                    else ""
                )
                note = (
                    str(employer.get("instahyre_note_short") or employer.get("instahyre_note") or "").strip()
                    if isinstance(employer, dict)
                    else ""
                )
                keywords = [str(k).strip() for k in (item.get("keywords") or []) if str(k).strip()]
                skills_str = ", ".join(keywords)
                desc_parts = [p for p in (f"Skills: {skills_str}" if skills_str else "", tagline, note) if p]
                desc = " | ".join(desc_parts)

                if not is_relevant_role(title, f"{skills_str}\n{desc}"):
                    continue

                seen_urls.add(apply_url)
                jobs_out.append(
                    normalize_ats_job(
                        title=title,
                        company=company,
                        location=job_loc or loc,
                        apply_url=apply_url,
                        source_portal="instahyre",
                        posted_at=str(item.get("reviewed_at") or "")[:10],
                        description=desc,
                    )
                )

    return jobs_out


def fetch_all_ats_and_remote_jobs(
    company_slugs: list[str] | None = None,
    include_remote_feeds: bool = False,
    include_instahyre: bool = True,
    locations: list[str] | None = None,
) -> list[dict[str, str]]:
    """Concurrently fetch Chennai openings across Greenhouse, Lever, Ashby, and Instahyre."""
    slugs = company_slugs if company_slugs is not None else DEFAULT_COMPANY_SLUGS
    tasks: list[tuple[str, Any, tuple[Any, ...]]] = []

    for slug in slugs:
        tasks.append((f"greenhouse:{slug}", fetch_greenhouse_board, (slug,)))
        tasks.append((f"lever:{slug}", fetch_lever_board, (slug,)))
        tasks.append((f"ashby:{slug}", fetch_ashby_board, (slug,)))

    if include_instahyre:
        tasks.append(("instahyre", fetch_instahyre_jobs, (locations,)))

    if include_remote_feeds:
        tasks.append(("arbeitnow", fetch_arbeitnow_jobs, ()))
        tasks.append(("remotive", fetch_remotive_jobs, ()))

    collected: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        future_map = {
            pool.submit(fn, *args): label
            for label, fn, args in tasks
        }
        for future in as_completed(future_map):
            label = future_map[future]
            try:
                items = future.result()
                if items:
                    logger.info("ATS/feed '%s' returned %d matching role(s).", label, len(items))
                    collected.extend(items)
            except Exception as exc:
                logger.warning("ATS/feed '%s' failed cleanly: %s", label, exc)

    return collected
