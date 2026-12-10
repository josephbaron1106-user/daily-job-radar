"""Unit tests for Daily Job Radar."""

from __future__ import annotations

import json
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

import smtplib
import pandas as pd

from config import RadarConfig
from matcher import heuristic_evaluate_job, match_jobs
from notifier import send_email_notification
from scraper import (
    JobPosting,
    build_job_key,
    canonicalize_url,
    filter_and_normalize_jobs,
    has_high_experience_requirement,
)
from storage import load_seen_jobs, save_seen_jobs, write_reports


class ScraperTests(unittest.TestCase):
    def test_canonicalize_url_strips_tracking_params(self) -> None:
        raw = "HTTPS://Example.com/jobs/123/?utm_source=linkedin&id=42&trk=abc#top"
        cleaned = canonicalize_url(raw)
        self.assertEqual(cleaned, "https://example.com/jobs/123?id=42")

    def test_high_experience_filter(self) -> None:
        self.assertTrue(has_high_experience_requirement("Requires 5+ years of Java experience"))
        self.assertTrue(has_high_experience_requirement("Minimum 4-7 years in Spring Boot"))
        self.assertFalse(has_high_experience_requirement("0-2 years experience, freshers welcome"))
        self.assertFalse(has_high_experience_requirement("0-5 years experience in Java"))

    def test_filter_and_deduplicate_jobs(self) -> None:
        cfg = RadarConfig()
        rows = [
            {
                "title": "Junior Java Full Stack Developer",
                "company": "FinTech India",
                "location": "Chennai, India",
                "site": "indeed",
                "job_url": "https://indeed.co.in/viewjob?jk=111&utm_source=test",
                "description": "Java 21, Spring Boot, React.js, MySQL for 2026 freshers.",
                "is_remote": False,
            },
            {
                # Duplicate URL with different tracking param
                "title": "Junior Java Full Stack Developer",
                "company": "FinTech India",
                "location": "Chennai, India",
                "site": "indeed",
                "job_url": "https://indeed.co.in/viewjob?jk=111&utm_medium=email",
                "description": "Java 21, Spring Boot, React.js, MySQL for 2026 freshers.",
                "is_remote": False,
            },
            {
                # Should be excluded by title seniority keyword
                "title": "Senior Java Architect",
                "company": "BigCorp",
                "location": "Bengaluru, India",
                "site": "linkedin",
                "job_url": "https://linkedin.com/jobs/view/222",
                "description": "Lead architecture across teams.",
                "is_remote": False,
            },
            {
                # Should be excluded by 5+ years experience requirement
                "title": "Java Backend Developer",
                "company": "OldTech",
                "location": "Hyderabad, India",
                "site": "naukri",
                "job_url": "https://naukri.com/job/333",
                "description": "Must have 5+ years of production Spring Boot experience.",
                "is_remote": False,
            },
        ]
        df = pd.DataFrame(rows)
        jobs = filter_and_normalize_jobs(df, cfg, seen_keys=set(), search_term="Java")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].title, "Junior Java Full Stack Developer")
        self.assertGreater(jobs[0].pre_score, 40)


class MatcherAndStorageTests(unittest.TestCase):
    def _sample_posting(self, key: str = "abc123") -> JobPosting:
        return JobPosting(
            job_key=key,
            title="Java Spring Boot & React Developer (Fresher)",
            company="Acme Software",
            location="Chennai, India",
            site="indeed",
            job_url="https://example.com/job/1",
            date_posted="2026-12-10",
            is_remote=True,
            salary="INR 600000 yearly",
            description="Java 21, Spring Boot, Hibernate, MySQL, React.js, REST API, AWS.",
            search_term="Java Full Stack Developer",
            pre_score=88,
        )

    def test_heuristic_scoring_and_skip_ai(self) -> None:
        cfg = RadarConfig()
        job = self._sample_posting()
        matched = match_jobs([job], "Joseph Baron Java Spring Boot React MySQL", cfg, skip_ai=True)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0].scored_by, "heuristic")
        self.assertGreaterEqual(matched[0].match_score, 75)

    def test_gemini_mocked_batch_scoring(self) -> None:
        cfg = RadarConfig(gemini_api_key="fake-key")
        job = self._sample_posting("key-999")

        fake_payload = {
            "evaluations": [
                {
                    "job_key": "key-999",
                    "match_score": 93,
                    "fit_level": "Strong Fit",
                    "experience_alignment": "0-1 years — aligns with 2026 internships",
                    "matching_skills": ["Java 21", "Spring Boot", "React.js", "MySQL"],
                    "missing_skills": [],
                    "reason": "Direct overlap with candidate's full-stack Java/React internships.",
                    "tailored_pitch": "Highlight Flowra e-commerce and CloudFront deployment.",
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
        self.assertEqual(results[0].fit_level, "Strong Fit")
        self.assertEqual(results[0].scored_by, cfg.gemini_model)

    def test_seen_jobs_and_report_writing(self) -> None:
        job = self._sample_posting(build_job_key("https://example.com/1", "Dev", "Co", "IN"))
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
                min_score=60,
                total_scraped=1,
                run_date="2026-12-10",
            )
            self.assertTrue(md_path.exists())
            self.assertTrue(csv_path.exists())
            self.assertTrue((out_dir / "latest_digest.md").exists())
            self.assertIn("Acme Software", digest)


class NotifierTests(unittest.TestCase):
    def _matched_list(self):
        job = JobPosting(
            job_key="smtp-1",
            title="Java Developer",
            company="TestCo",
            location="Chennai, India",
            site="indeed",
            job_url="https://example.com/job/smtp-1",
            date_posted="2026-12-10",
            is_remote=False,
            salary="",
            description="Java 21 Spring Boot",
            search_term="Java",
            pre_score=80,
        )
        return [heuristic_evaluate_job(job)]

    def test_gmail_starttls_587_strips_app_password_whitespace(self) -> None:
        cfg = RadarConfig(
            smtp_email="sender@gmail.com",
            smtp_app_password=" abcd efgh ijkl mnop \n",
            notify_email="dest@gmail.com",
        )
        events = []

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

        with patch("notifier.smtplib.SMTP", _FakeSMTP), patch("notifier.smtplib.SMTP_SSL") as ssl_mock:
            ok = send_email_notification(cfg, self._matched_list(), "Digest", None, "2026-12-10")

        self.assertTrue(ok)
        ssl_mock.assert_not_called()
        self.assertIn(("init", "smtp.gmail.com", 587, 30), events)
        self.assertIn(("starttls", True), events)
        self.assertIn(("login", "sender@gmail.com", "abcdefghijklmnop"), events)
        self.assertIn(("send", "dest@gmail.com"), events)

    def test_gmail_falls_back_to_465_on_587_disconnect(self) -> None:
        cfg = RadarConfig(
            smtp_email="sender@gmail.com",
            smtp_app_password="abcd efgh ijkl mnop",
            notify_email="dest@gmail.com",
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
            ok = send_email_notification(cfg, self._matched_list(), "Digest", None, "2026-12-10")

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
            ok = send_email_notification(cfg, self._matched_list(), "Digest", None, "2026-12-10")

        self.assertFalse(ok)
        ssl_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
