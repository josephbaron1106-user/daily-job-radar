"""Unit tests for Daily Job Radar."""

from __future__ import annotations

import json
import smtplib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

# Provide lightweight fallbacks ONLY when optional third-party packages are not
# installed in the bare Python environment running unit tests.
if "dotenv" not in sys.modules:
    try:
        import dotenv  # noqa: F401
    except ImportError:
        dotenv_stub = types.ModuleType("dotenv")
        dotenv_stub.load_dotenv = lambda *args, **kwargs: False
        sys.modules["dotenv"] = dotenv_stub

if "pandas" not in sys.modules:
    try:
        import pandas  # noqa: F401
    except ImportError:
        import csv

        pd_stub = types.ModuleType("pandas")

        class _FakeDataFrame:
            def __init__(self, rows=None):
                self._rows = list(rows or [])

            @property
            def empty(self) -> bool:
                return len(self._rows) == 0

            def to_dict(self, orient="records"):
                return list(self._rows)

            def to_csv(self, path, index=False, encoding="utf-8-sig"):
                with open(path, "w", newline="", encoding=encoding) as fh:
                    if not self._rows:
                        return
                    writer = csv.DictWriter(fh, fieldnames=list(self._rows[0].keys()))
                    writer.writeheader()
                    writer.writerows(self._rows)

        pd_stub.DataFrame = _FakeDataFrame
        pd_stub.isna = lambda v: v is None
        sys.modules["pandas"] = pd_stub

import pandas as pd

import ats_scraper
from config import (
    DEFAULT_FALLBACK_SITES,
    DEFAULT_LOCATIONS,
    DEFAULT_SEARCH_TERMS,
    DEFAULT_SITES,
    RadarConfig,
)
from matcher import TRACK_FDE, TRACK_JAVA, MatchedJob, heuristic_evaluate_job, match_jobs
from notifier import _build_html_email, dispatch_notifications, format_source_portal_label, send_email_notification
from scraper import (
    JobPosting,
    _scrape_sites_resilient,
    build_job_key,
    canonicalize_url,
    enrich_and_verify_jobs_from_apply_urls,
    extract_description_from_html,
    filter_and_normalize_jobs,
    has_high_experience_requirement,
    is_allowed_location,
    scrape_all_jobs,
)
from storage import load_seen_jobs, save_seen_jobs, write_reports


class ConfigTests(unittest.TestCase):
    def test_strict_defaults_for_continuous_two_track_alerts(self) -> None:
        cfg = RadarConfig()
        self.assertEqual(cfg.locations, ["Chennai"])
        self.assertEqual(DEFAULT_LOCATIONS, ["Chennai"])
        self.assertEqual(cfg.sites, ["indeed", "naukri", "linkedin"])
        self.assertEqual(DEFAULT_SITES, ["indeed", "naukri", "linkedin"])
        self.assertNotIn("glassdoor", DEFAULT_SITES)
        self.assertEqual(cfg.fallback_sites, [])
        self.assertEqual(DEFAULT_FALLBACK_SITES, [])
        self.assertEqual(cfg.hours_old, 2)
        self.assertEqual(cfg.min_match_score, 75)
        self.assertTrue(cfg.enable_ats_boards)
        self.assertTrue(cfg.enable_instahyre)
        self.assertFalse(cfg.enable_remote_feeds)
        self.assertIn("Java Full Stack Developer", DEFAULT_SEARCH_TERMS)
        self.assertIn("Forward Deployed Engineer", DEFAULT_SEARCH_TERMS)
        self.assertIn("Solutions Engineer API", DEFAULT_SEARCH_TERMS)
        self.assertIn("Implementation Engineer Cloud API", DEFAULT_SEARCH_TERMS)
        self.assertIn("Integration Engineer Java", DEFAULT_SEARCH_TERMS)


class ScraperTests(unittest.TestCase):
    def test_canonicalize_url_strips_tracking_params(self) -> None:
        raw = "HTTPS://Example.com/jobs/123/?utm_source=linkedin&id=42&trk=abc#top"
        cleaned = canonicalize_url(raw)
        self.assertEqual(cleaned, "https://example.com/jobs/123?id=42")

    def test_high_experience_filter_rejects_one_or_more_years(self) -> None:
        self.assertTrue(has_high_experience_requirement("Requires 1+ year of Java experience"))
        self.assertTrue(has_high_experience_requirement("1-2 years experience in Spring Boot"))
        self.assertTrue(has_high_experience_requirement("1-3 yrs mandatory"))
        self.assertTrue(has_high_experience_requirement("Minimum 1 year experience"))
        self.assertTrue(has_high_experience_requirement("1 year of software experience required"))
        self.assertTrue(has_high_experience_requirement("Requires 2+ years of Java experience"))
        self.assertFalse(has_high_experience_requirement("0-1 years experience, freshers welcome"))
        self.assertFalse(has_high_experience_requirement("Less than 1 year experience in Java"))
        self.assertFalse(has_high_experience_requirement("< 1 year of experience"))
        self.assertFalse(has_high_experience_requirement("Up to 1 year experience"))
        self.assertFalse(has_high_experience_requirement("0-6 months internship"))
        self.assertFalse(has_high_experience_requirement("Fresher / 2026 graduate"))

    def test_strict_location_filter_chennai_and_india_only(self) -> None:
        locs = ["Chennai"]
        self.assertTrue(is_allowed_location("Chennai, Tamil Nadu, India", locs))
        self.assertTrue(is_allowed_location("Chennai (Hybrid)", locs))
        self.assertFalse(is_allowed_location("Bengaluru, Karnataka, India", locs))
        self.assertFalse(is_allowed_location("Hyderabad, Telangana, India", locs))
        self.assertFalse(is_allowed_location("Remote, India", locs))
        self.assertFalse(is_allowed_location("Chennai / Singapore", locs))
        self.assertFalse(is_allowed_location("London, UK", locs))
        self.assertFalse(is_allowed_location("", locs))

    def test_filter_and_deduplicate_jobs(self) -> None:
        cfg = RadarConfig()
        rows = [
            {
                "title": "Junior Java Full Stack Developer",
                "company": "FinTech India",
                "location": "Chennai, India",
                "site": "indeed",
                "job_url": "https://indeed.co.in/viewjob?jk=111&utm_source=test",
                "description": "Java 21, Spring Boot, React.js, TypeScript, MySQL for 0-2 yrs.",
                "is_remote": False,
            },
            {
                # Duplicate URL with different tracking param
                "title": "Junior Java Full Stack Developer",
                "company": "FinTech India",
                "location": "Chennai, India",
                "site": "indeed",
                "job_url": "https://indeed.co.in/viewjob?jk=111&utm_medium=email",
                "description": "Java 21, Spring Boot, React.js, TypeScript, MySQL for 0-2 yrs.",
                "is_remote": False,
            },
            {
                # Excluded by city (Hyderabad not in Chennai/Bengaluru)
                "title": "Junior Java Full Stack Developer",
                "company": "HydCo",
                "location": "Hyderabad, Telangana, India",
                "site": "linkedin",
                "job_url": "https://linkedin.com/jobs/view/444",
                "description": "Java 21, Spring Boot, React.js",
                "is_remote": False,
            },
            {
                # Excluded by title seniority keyword
                "title": "Senior Java Architect",
                "company": "BigCorp",
                "location": "Chennai, India",
                "site": "indeed",
                "job_url": "https://indeed.co.in/jobs/view/222",
                "description": "Lead architecture across teams.",
                "is_remote": False,
            },
            {
                # Excluded by 2+ years experience requirement
                "title": "Java Backend Developer",
                "company": "OldTech",
                "location": "Chennai, India",
                "site": "naukri",
                "job_url": "https://naukri.com/job/333",
                "description": "Must have 2+ years of production Spring Boot experience.",
                "is_remote": False,
            },
            {
                # Excluded because Glassdoor is blocked
                "title": "Junior Java Full Stack Developer",
                "company": "GlassCo",
                "location": "Chennai, India",
                "site": "glassdoor",
                "job_url": "https://www.glassdoor.co.in/job-listing/555",
                "description": "Java 21, Spring Boot, React.js, 0-1 years.",
                "is_remote": False,
            },
            {
                # Excluded because foreign-currency compensation indicates non-India role
                "title": "Junior Java Developer",
                "company": "USRemoteCo",
                "location": "Chennai, India",
                "site": "indeed",
                "job_url": "https://indeed.com/viewjob?jk=666",
                "min_amount": 80000,
                "max_amount": 100000,
                "currency": "USD",
                "interval": "yearly",
                "description": "Java 21, Spring Boot, 0-1 years.",
                "is_remote": True,
            },
        ]
        df = pd.DataFrame(rows)
        jobs = filter_and_normalize_jobs(df, cfg, seen_keys=set(), search_term="Java")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].title, "Junior Java Full Stack Developer")
        self.assertGreater(jobs[0].pre_score, 40)

    def test_resilient_per_site_fallback_and_linkedin_optional_fallback(self) -> None:
        calls = []

        def _fake_scrape_jobs(**kwargs):
            sites = kwargs["site_name"]
            calls.append(list(sites))
            if sites == ["indeed", "naukri"]:
                raise RuntimeError("429 Too Many Requests on indeed")
            if sites == ["indeed"]:
                raise RuntimeError("429 Too Many Requests")
            if sites == ["naukri"]:
                return pd.DataFrame([])
            if sites == ["linkedin"]:
                return pd.DataFrame(
                    [
                        {
                            "title": "Junior Java Full Stack Developer",
                            "company": "StartupLabs",
                            "location": "Bengaluru, India",
                            "site": "linkedin",
                            "job_url": "https://linkedin.com/jobs/view/999",
                            "description": "Java 21, Spring Boot, React.js, 0-2 years.",
                            "is_remote": False,
                        }
                    ]
                )
            return pd.DataFrame([])

        cfg = RadarConfig(
            search_terms=["Java Full Stack Developer"],
            locations=["Bengaluru"],
            sites=["indeed", "naukri"],
            fallback_sites=["linkedin"],
            enable_ats_boards=False,
        )
        jobspy_stub = types.ModuleType("jobspy")
        jobspy_stub.scrape_jobs = _fake_scrape_jobs

        with (
            patch.dict(sys.modules, {"jobspy": jobspy_stub}),
            patch("scraper.time.sleep", return_value=None),
            patch("scraper.fetch_apply_page_description", side_effect=lambda url: (url, "")),
        ):
            results = scrape_all_jobs(cfg, seen_keys=set())

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].site, "linkedin")
        self.assertEqual(calls, [["indeed", "naukri"], ["indeed"], ["naukri"], ["linkedin"]])

    def test_prefers_job_url_direct_over_job_url(self) -> None:
        cfg = RadarConfig()
        df = pd.DataFrame(
            [
                {
                    "title": "Forward Deployed Engineer",
                    "company": "DirectCo",
                    "location": "Chennai, India",
                    "site": "indeed",
                    "job_url": "https://in.indeed.com/viewjob?jk=abc",
                    "job_url_direct": "https://careers.directco.com/jobs/fde-1?utm_source=indeed",
                    "description": "REST API integration, Postman, AWS CloudFront, Java.",
                    "is_remote": False,
                }
            ]
        )
        jobs = filter_and_normalize_jobs(df, cfg, seen_keys=set(), search_term="Forward Deployed Engineer")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].job_url, "https://careers.directco.com/jobs/fde-1")

    def test_scrape_all_jobs_excludes_glassdoor_even_if_configured(self) -> None:
        calls = []

        def _fake_scrape_jobs(**kwargs):
            calls.append(list(kwargs["site_name"]))
            return pd.DataFrame([])

        cfg = RadarConfig(
            search_terms=["Java Full Stack Developer"],
            locations=["Chennai"],
            sites=["indeed", "glassdoor"],
            enable_ats_boards=False,
        )
        jobspy_stub = types.ModuleType("jobspy")
        jobspy_stub.scrape_jobs = _fake_scrape_jobs

        with (
            patch.dict(sys.modules, {"jobspy": jobspy_stub}),
            patch("scraper.time.sleep", return_value=None),
        ):
            scrape_all_jobs(cfg, seen_keys=set())

        self.assertEqual(calls, [["indeed"]])

    def test_apply_url_verification_drops_hidden_one_plus_year_requirement(self) -> None:
        html_hidden_1yr = """
        <html><head>
        <script type="application/ld+json">
        {"@type": "JobPosting", "title": "Java Developer",
         "description": "<p>Build APIs. Must have 1+ years of experience in Spring Boot.</p>"}
        </script>
        </head><body></body></html>
        """
        html_fresher_ok = """
        <html><body><main>
        <h1>Junior FDE</h1>
        <p>Open to 2026 freshers or candidates with less than 1 year experience in REST APIs and AWS.</p>
        </main></body></html>
        """
        self.assertIn("1+ years of experience", extract_description_from_html(html_hidden_1yr))
        self.assertIn("less than 1 year experience", extract_description_from_html(html_fresher_ok))

        job_hidden = JobPosting(
            job_key="k1",
            title="Java Developer",
            company="HiddenExpCo",
            location="Chennai, India",
            site="indeed",
            job_url="https://example.com/apply/hidden-1yr",
            date_posted="2026-12-25",
            is_remote=False,
            salary="",
            description="Short snippet without experience info.",
            search_term="Java Full Stack Developer",
            pre_score=50,
        )
        job_fresher = JobPosting(
            job_key="k2",
            title="Associate Forward Deployed Engineer",
            company="FresherStartup",
            location="Chennai, India",
            site="naukri",
            job_url="https://example.com/apply/fresher-ok",
            date_posted="2026-12-25",
            is_remote=False,
            salary="",
            description="Short snippet.",
            search_term="Forward Deployed Engineer",
            pre_score=50,
        )

        def _fake_fetch(url: str):
            if "hidden-1yr" in url:
                return url, extract_description_from_html(html_hidden_1yr)
            return url, extract_description_from_html(html_fresher_ok)

        with patch("scraper.fetch_apply_page_description", side_effect=_fake_fetch):
            verified = enrich_and_verify_jobs_from_apply_urls([job_hidden, job_fresher])

        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0].job_key, "k2")
        self.assertIn("less than 1 year experience", verified[0].description)


class AtsScraperTests(unittest.TestCase):
    def test_greenhouse_lever_ashby_strict_chennai_filtering(self) -> None:
        def _fake_fetch_json(url: str, timeout: int = 10, headers=None):
            if "boards-api.greenhouse.io/v1/boards/razorpay" in url:
                return {
                    "jobs": [
                        {
                            "title": "Solutions Engineer - API Integrations",
                            "absolute_url": "https://boards.greenhouse.io/razorpay/jobs/101",
                            "location": {"name": "Chennai, India"},
                            "updated_at": "2026-12-10T05:00:00Z",
                            "content": "&lt;p&gt;REST API, Postman, Java 21, Razorpay.&lt;/p&gt;",
                        },
                        {
                            "title": "Solutions Engineer - Bengaluru",
                            "absolute_url": "https://boards.greenhouse.io/razorpay/jobs/102",
                            "location": {"name": "Bengaluru, India"},
                            "updated_at": "2026-12-10T05:00:00Z",
                            "content": "<p>Bengaluru role</p>",
                        },
                    ]
                }
            if "api.lever.co/v0/postings/chargebee" in url:
                return [
                    {
                        "text": "Associate Forward Deployed Engineer",
                        "hostedUrl": "https://jobs.lever.co/chargebee/201",
                        "categories": {"location": "Chennai, India"},
                        "createdAt": 1796880000000,
                        "descriptionPlain": "API integration, React.js, CORS troubleshooting.",
                    }
                ]
            if "api.ashbyhq.com/posting-api/job-board/zamp" in url:
                return {
                    "jobs": [
                        {
                            "title": "Forward Deployed Software Engineer",
                            "jobUrl": "https://jobs.ashbyhq.com/zamp/301",
                            "location": "Chennai (Hybrid)",
                            "publishedAt": "2026-12-10T03:00:00Z",
                            "descriptionPlain": "Full stack React, Java/API, AWS deployment.",
                        }
                    ]
                }
            if "arbeitnow.com" in url:
                return {
                    "data": [
                        {
                            "title": "Junior Java Spring Boot Developer",
                            "company_name": "ChennaiTech",
                            "location": "Chennai, India",
                            "remote": False,
                            "url": "https://www.arbeitnow.com/view/401",
                            "tags": ["Java", "Spring Boot"],
                            "description": "<p>Java 21 Spring Boot REST API</p>",
                            "created_at": 1796880000,
                        },
                        {
                            "title": "Java Developer",
                            "company_name": "GenericIndia",
                            "location": "India",
                            "remote": True,
                            "url": "https://www.arbeitnow.com/view/402",
                            "tags": ["Java"],
                            "description": "<p>Generic remote</p>",
                            "created_at": 1796880000,
                        },
                    ]
                }
            if "remotive.com" in url:
                return {
                    "jobs": [
                        {
                            "title": "API Integration Engineer",
                            "company_name": "GlobalCloud",
                            "candidate_required_location": "Worldwide",
                            "url": "https://remotive.com/remote-jobs/501",
                            "tags": ["API", "Java"],
                            "description": "<p>REST APIs, Postman, AWS</p>",
                            "publication_date": "2026-12-10T04:00:00",
                        }
                    ]
                }
            return None

        with patch("ats_scraper._fetch_json", side_effect=_fake_fetch_json):
            records = ats_scraper.fetch_all_ats_and_remote_jobs(
                company_slugs=["razorpay", "chargebee", "zamp"],
                include_remote_feeds=True,
                include_instahyre=False,
            )

        self.assertEqual(len(records), 4)
        portals = {r["source_portal"] for r in records}
        self.assertEqual(portals, {"greenhouse", "lever", "ashby", "arbeitnow"})
        for rec in records:
            self.assertIn("chennai", rec["location"].lower())
            self.assertEqual(
                set(rec.keys()),
                {"title", "company", "location", "apply_url", "source_portal", "posted_at", "description"},
            )

    def test_scrape_all_jobs_integrates_ats_and_drops_non_chennai(self) -> None:
        ats_records = [
            ats_scraper.normalize_ats_job(
                title="Associate Forward Deployed Engineer",
                company="Chargebee",
                location="Chennai, India",
                apply_url="https://jobs.lever.co/chargebee/201",
                source_portal="lever",
                posted_at="2026-12-10",
                description="REST API integration, Postman, AWS CloudFront, Java.",
            ),
            ats_scraper.normalize_ats_job(
                title="Forward Deployed Engineer",
                company="OtherCityCo",
                location="Bengaluru, India",
                apply_url="https://jobs.lever.co/other/202",
                source_portal="lever",
                posted_at="2026-12-10",
                description="REST API integration, Java.",
            ),
        ]
        cfg = RadarConfig(
            search_terms=["Forward Deployed Engineer"],
            locations=["Chennai"],
            sites=["indeed"],
            enable_ats_boards=True,
        )
        jobspy_stub = types.ModuleType("jobspy")
        jobspy_stub.scrape_jobs = lambda **kwargs: pd.DataFrame([])

        with (
            patch("scraper.fetch_all_ats_and_remote_jobs", return_value=ats_records),
            patch.dict(sys.modules, {"jobspy": jobspy_stub}),
            patch("scraper.time.sleep", return_value=None),
            patch("scraper.fetch_apply_page_description", side_effect=lambda url: (url, "")),
        ):
            first_run = scrape_all_jobs(cfg, seen_keys=set())
            second_run = scrape_all_jobs(cfg, seen_keys={first_run[0].job_key})

        self.assertEqual(len(first_run), 1)
        self.assertEqual(first_run[0].site, "lever")
        self.assertEqual(first_run[0].location, "Chennai, India")
        self.assertEqual(len(second_run), 0)

    def test_instahyre_fetcher_normalizes_and_filters_chennai(self) -> None:
        def _fake_fetch_json(url: str, timeout: int = 15, headers=None):
            if "instahyre.com/api/v1/candidate_opportunities/job_search" in url:
                return {
                    "objects": [
                        {
                            "id": 633041,
                            "title": "Java Full Stack Developer - Spring Boot & React",
                            "public_url": "https://www.instahyre.com/job-633041-java-full-stack-at-citi-chennai/",
                            "locations": "Chennai",
                            "keywords": ["Java", "Spring Boot", "React", "REST"],
                            "reviewed_at": "2026-12-25T08:00:00Z",
                            "employer": {
                                "company_name": "Citi",
                                "company_tagline": "Global financial technology",
                                "instahyre_note_short": "Engineering team in Chennai.",
                            },
                        },
                        {
                            "id": 999999,
                            "title": "Java Backend Developer",
                            "public_url": "https://www.instahyre.com/job-999999-java-bengaluru/",
                            "locations": "Bengaluru",
                            "keywords": ["Java"],
                            "employer": {"company_name": "OtherCo"},
                        },
                        {
                            "id": 888888,
                            "title": "Sales Associate",
                            "public_url": "https://www.instahyre.com/job-888888-sales-chennai/",
                            "locations": "Chennai",
                            "keywords": ["Sales"],
                            "employer": {"company_name": "RetailCo"},
                        },
                    ]
                }
            return None

        with patch("ats_scraper._fetch_json", side_effect=_fake_fetch_json):
            records = ats_scraper.fetch_instahyre_jobs(
                locations=["Chennai"],
                skills=["Java", "REST"],
            )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["source_portal"], "instahyre")
        self.assertEqual(records[0]["company"], "Citi")
        self.assertEqual(records[0]["location"], "Chennai")
        self.assertEqual(format_source_portal_label("instahyre"), "Instahyre")


class MatcherAndStorageTests(unittest.TestCase):
    def _sample_posting(
        self,
        key: str = "abc123",
        title: str = "Java Spring Boot & React Developer (Fresher)",
        desc: str = "Product startup hiring freshers / 0-1 yrs with Java 21, Spring Boot, React.js, TypeScript, MySQL, AWS.",
        search_term: str = "Java Full Stack Developer",
    ) -> JobPosting:
        return JobPosting(
            job_key=key,
            title=title,
            company="Acme Software",
            location="Chennai, India",
            site="indeed",
            job_url="https://example.com/job/1",
            date_posted="2026-12-10",
            is_remote=False,
            salary="INR 900000 yearly",
            description=desc,
            search_term=search_term,
            pre_score=90,
        )

    def test_heuristic_track_detection_and_rejection(self) -> None:
        cfg = RadarConfig()
        java_job = self._sample_posting()
        fde_job = self._sample_posting(
            key="fde-1",
            title="AI Forward Deployed Engineer",
            desc="AI startup rapid prototyping with LLM agents, React, Docker, AWS, client-facing.",
            search_term="AI Forward Deployed Engineer",
        )
        support_job = self._sample_posting(
            key="sup-1",
            title="Application Support Engineer",
            desc="L1 support with rotational shifts and 3.5 LPA package.",
            search_term="Associate Software Engineer Java",
        )
        one_yr_job = self._sample_posting(
            key="exp-1",
            title="Java Full Stack Developer",
            desc="Requires 1+ years experience in Java and Spring Boot.",
            search_term="Java Full Stack Developer",
        )

        results = match_jobs([java_job, fde_job, support_job, one_yr_job], "Resume", cfg, skip_ai=True)
        by_key = {r.job.job_key: r for r in results}

        self.assertEqual(by_key["abc123"].track, TRACK_JAVA)
        self.assertGreaterEqual(by_key["abc123"].match_score, 75)
        self.assertEqual(by_key["fde-1"].track, TRACK_FDE)
        self.assertGreaterEqual(by_key["fde-1"].match_score, 75)
        self.assertLess(by_key["sup-1"].match_score, 50)
        self.assertLess(by_key["exp-1"].match_score, 50)
        self.assertEqual(len(by_key["fde-1"].linkedin_outreach.splitlines()), 3)

    def test_gemini_mocked_batch_scoring_with_tracks_and_outreach(self) -> None:
        cfg = RadarConfig(gemini_api_key="fake-key")
        job = self._sample_posting("key-999")

        fake_payload = {
            "evaluations": [
                {
                    "job_key": "key-999",
                    "track": TRACK_JAVA,
                    "match_score": 93,
                    "fit_level": "Strong Fit",
                    "estimated_salary_tier": "9-12 LPA (Product Startup)",
                    "company_type": "Product Startup",
                    "experience_alignment": "0-1 years — aligns with 2026 internships",
                    "matching_skills": ["Java 21", "Spring Boot", "React.js", "MySQL"],
                    "missing_skills": ["TypeScript"],
                    "reason": "Direct overlap with candidate's full-stack Java/React internships.",
                    "tailored_pitch": "Highlight Flowra e-commerce and CloudFront deployment.",
                    "linkedin_outreach": (
                        "Hi Recruiter, I saw the Junior Java Full Stack role at Acme Software in Chennai.\n"
                        "I built Flowra (Java 21, Spring Boot, React, MySQL, Razorpay) and deployed an AI app on AWS.\n"
                        "Would love to connect and share my resume for an interview!"
                    ),
                }
            ]
        }

        class _FakeModels:
            @staticmethod
            def generate_content(**kwargs):
                return types.SimpleNamespace(parsed=fake_payload, text=json.dumps(fake_payload))

        class _FakeClient:
            def __init__(self, api_key=None):
                self.models = _FakeModels()

        google_mod = types.ModuleType("google")
        genai_mod = types.ModuleType("google.genai")
        genai_mod.Client = _FakeClient
        google_mod.genai = genai_mod

        with patch.dict(sys.modules, {"google": google_mod, "google.genai": genai_mod}):
            results = match_jobs([job], "Resume text", cfg, skip_ai=False)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].match_score, 93)
        self.assertEqual(results[0].track, TRACK_JAVA)
        self.assertEqual(results[0].estimated_salary_tier, "9-12 LPA (Product Startup)")
        self.assertEqual(results[0].scored_by, cfg.gemini_model)
        self.assertEqual(len(results[0].linkedin_outreach.splitlines()), 3)

    def test_seen_jobs_and_report_writing(self) -> None:
        job = self._sample_posting(build_job_key("https://example.com/1", "Dev", "Co", "Chennai"))
        matched = [heuristic_evaluate_job(job)]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            seen_path = tmp_path / "data" / "seen_jobs.json"
            out_dir = tmp_path / "output"

            save_seen_jobs(seen_path, {}, matched)
            loaded = load_seen_jobs(seen_path, retention_days=60)
            self.assertIn(job.job_key, loaded)

            md_path, csv_path, digest = write_reports(
                output_dir=out_dir,
                matches=matched,
                min_score=75,
                total_scraped=1,
                run_date="2026-12-10",
            )
            self.assertTrue(md_path.exists())
            self.assertTrue(csv_path.exists())
            self.assertTrue((out_dir / "latest_digest.md").exists())
            self.assertIn("[TRACK 1: JAVA FULL STACK]", digest)
            self.assertIn("LinkedIn Recruiter Outreach", digest)


class NotifierTests(unittest.TestCase):
    def _matched_list(self, score: int = 88, track: str = TRACK_JAVA) -> list[MatchedJob]:
        job = JobPosting(
            job_key="smtp-1",
            title="Junior Java Full Stack Developer",
            company="TestCo",
            location="Chennai, India",
            site="indeed",
            job_url="https://example.com/job/smtp-1",
            date_posted="2026-12-10",
            is_remote=False,
            salary="INR 900000 yearly",
            description="Java 21 Spring Boot React",
            search_term="Java Full Stack Developer",
            pre_score=88,
        )
        return [
            MatchedJob(
                job=job,
                track=track,
                match_score=score,
                fit_level="Strong Fit" if score >= 80 else "Low Fit",
                estimated_salary_tier="9-12 LPA (Product Startup)",
                company_type="Product Startup",
                experience_alignment="0-2 yrs",
                matching_skills=["Java 21", "Spring Boot", "React.js"],
                missing_skills=[],
                reason="Great stack overlap.",
                tailored_pitch="Highlight Flowra.",
                linkedin_outreach="Line 1\nLine 2\nLine 3",
            )
        ]

    def test_zero_spam_skips_email_when_no_matches_meet_threshold(self) -> None:
        cfg = RadarConfig(
            smtp_email="sender@gmail.com",
            smtp_app_password="abcd efgh ijkl mnop",
            notify_email="dest@gmail.com",
            min_match_score=75,
        )
        low_matches = self._matched_list(score=70)

        with patch("notifier.smtplib.SMTP") as smtp_mock, patch("notifier.smtplib.SMTP_SSL") as ssl_mock:
            ok = send_email_notification(cfg, low_matches, "Digest", None, "2026-12-10")
            dispatch_notifications(cfg, low_matches, "Digest", None, "2026-12-10", dry_run=False)

        self.assertFalse(ok)
        smtp_mock.assert_not_called()
        ssl_mock.assert_not_called()

    def test_html_email_contains_portal_badge_apply_button_and_raw_url(self) -> None:
        matches = self._matched_list(score=88, track=TRACK_FDE)
        matches[0].job.site = "greenhouse"
        html_body = _build_html_email(matches, min_score=75, run_date="2026-12-10")

        self.assertEqual(format_source_portal_label("greenhouse"), "Company Career Page (Greenhouse)")
        self.assertIn("Company Career Page (Greenhouse)", html_body)
        self.assertIn("[TRACK 2: FDE]", html_body)
        self.assertIn("9-12 LPA (Product Startup)", html_body)
        self.assertIn("Apply Now &rarr;", html_body)
        self.assertIn("https://example.com/job/smtp-1", html_body)
        self.assertIn("LinkedIn Recruiter Outreach (3-line):", html_body)

    def test_gmail_starttls_587_uses_alert_prefix_and_strips_password(self) -> None:
        cfg = RadarConfig(
            smtp_email="sender@gmail.com",
            smtp_app_password=" abcd efgh ijkl mnop \n",
            notify_email="dest@gmail.com",
            min_match_score=75,
        )
        events = []
        subjects = []

        class _FakeSMTP:
            def __init__(self, host, port, timeout=30):
                events.append(("init", host, port, timeout))

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def ehlo(self):
                events.append(("ehlo",))

            def starttls(self, context=None):
                events.append(("starttls", context is not None))

            def login(self, user, password):
                events.append(("login", user, password))

            def send_message(self, msg):
                events.append(("send", msg["To"]))
                subjects.append(msg["Subject"])

        with patch("notifier.smtplib.SMTP", _FakeSMTP), patch("notifier.smtplib.SMTP_SSL") as ssl_mock:
            ok = send_email_notification(cfg, self._matched_list(score=88), "Digest", None, "2026-12-10")

        self.assertTrue(ok)
        ssl_mock.assert_not_called()
        self.assertTrue(subjects[0].startswith("[NEW JOB ALERT]"))
        self.assertIn(("init", "smtp.gmail.com", 587, 30), events)
        self.assertIn(("starttls", True), events)
        self.assertIn(("login", "sender@gmail.com", "abcdefghijklmnop"), events)
        self.assertIn(("send", "dest@gmail.com"), events)

    def test_gmail_falls_back_to_465_on_587_disconnect(self) -> None:
        cfg = RadarConfig(
            smtp_email="sender@gmail.com",
            smtp_app_password="abcd efgh ijkl mnop",
            notify_email="dest@gmail.com",
            min_match_score=75,
        )
        ssl_events = []

        class _FailingSMTP:
            def __init__(self, host, port, timeout=30):
                pass

            def __enter__(self):
                raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

            def __exit__(self, *args):
                return False

        class _FakeSMTPSSL:
            def __init__(self, host, port, timeout=30, context=None):
                ssl_events.append(("init_ssl", host, port, context is not None))

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def login(self, user, password):
                ssl_events.append(("login_ssl", user, password))

            def send_message(self, msg):
                ssl_events.append(("send_ssl", msg["To"]))

        with patch("notifier.smtplib.SMTP", _FailingSMTP), patch("notifier.smtplib.SMTP_SSL", _FakeSMTPSSL):
            ok = send_email_notification(cfg, self._matched_list(score=88), "Digest", None, "2026-12-10")

        self.assertTrue(ok)
        self.assertEqual(
            ssl_events,
            [
                ("init_ssl", "smtp.gmail.com", 465, True),
                ("login_ssl", "sender@gmail.com", "abcdefghijklmnop"),
                ("send_ssl", "dest@gmail.com"),
            ],
        )

    def test_gmail_auth_error_does_not_fallback_and_returns_false(self) -> None:
        cfg = RadarConfig(
            smtp_email="sender@gmail.com",
            smtp_app_password="bad pass",
            notify_email="dest@gmail.com",
            min_match_score=75,
        )

        class _AuthFailSMTP:
            def __init__(self, host, port, timeout=30):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def ehlo(self):
                pass

            def starttls(self, context=None):
                pass

            def login(self, user, password):
                raise smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")

        with patch("notifier.smtplib.SMTP", _AuthFailSMTP), patch("notifier.smtplib.SMTP_SSL") as ssl_mock:
            ok = send_email_notification(cfg, self._matched_list(score=88), "Digest", None, "2026-12-10")

        self.assertFalse(ok)
        ssl_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
