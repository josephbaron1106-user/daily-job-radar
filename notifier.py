"""Zero-cost notification channels (GitHub Step Summary, Gmail SMTP, Discord, Telegram)."""

from __future__ import annotations

import html
import json
import logging
import os
import smtplib
import ssl
import urllib.request
from email.message import EmailMessage
from pathlib import Path

from config import RadarConfig
from matcher import MatchedJob

logger = logging.getLogger(__name__)


def write_github_summary(digest_md: str) -> bool:
    """Append the Markdown digest to GitHub Actions Step Summary if running in CI."""
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return False
    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(digest_md)
            fh.write("\n")
        logger.info("Wrote job digest to GITHUB_STEP_SUMMARY.")
        return True
    except Exception as exc:
        logger.warning("Failed writing GITHUB_STEP_SUMMARY: %s", exc)
        return False


def _build_html_email(matches: list[MatchedJob], min_score: int, run_date: str) -> str:
    recommended = [m for m in matches if m.match_score >= min_score]
    if not recommended:
        return (
            f"<h2>Daily Job Radar — {html.escape(run_date)}</h2>"
            f"<p>No new jobs scored &gt;= {min_score}% in this run.</p>"
        )

    cards: list[str] = []
    for idx, m in enumerate(recommended, start=1):
        skills = ", ".join(m.matching_skills) or "N/A"
        cards.append(
            f"""
            <div style="border:1px solid #e2e8f0;border-radius:8px;padding:14px;margin-bottom:12px;">
              <h3 style="margin:0 0 6px 0;">
                {idx}. <a href="{html.escape(m.job.job_url)}">{html.escape(m.job.title)}</a>
                — {html.escape(m.job.company)}
              </h3>
              <p style="margin:0 0 8px 0;color:#475569;font-size:14px;">
                <strong>Score:</strong> {m.match_score}/100 ({html.escape(m.fit_level)}) |
                <strong>Location:</strong> {html.escape(m.job.location)} |
                <strong>Source:</strong> {html.escape(m.job.site)}
              </p>
              <p style="margin:0 0 6px 0;font-size:14px;"><strong>Matching Skills:</strong> {html.escape(skills)}</p>
              <p style="margin:0 0 6px 0;font-size:14px;"><strong>Why it fits:</strong> {html.escape(m.reason)}</p>
              <p style="margin:0;font-size:14px;"><strong>Pitch:</strong> {html.escape(m.tailored_pitch)}</p>
            </div>
            """
        )

    return (
        f"<h2>Daily Job Radar — {html.escape(run_date)}</h2>"
        f"<p>Found <strong>{len(recommended)}</strong> recommended match(es) "
        f"(score &gt;= {min_score}%):</p>"
        + "\n".join(cards)
    )


def send_email_notification(
    config: RadarConfig,
    matches: list[MatchedJob],
    digest_md: str,
    csv_path: Path | None,
    run_date: str,
) -> bool:
    """Send digest email via Gmail SMTP when credentials are configured."""
    smtp_email = config.smtp_email.strip()
    app_password = "".join(config.smtp_app_password.split())
    notify_email = config.notify_email.strip()

    if not (smtp_email and app_password and notify_email):
        return False

    if len(app_password) != 16:
        logger.warning(
            "SMTP_APP_PASSWORD has %d character(s) after stripping whitespace; "
            "Google App Passwords are normally 16 characters.",
            len(app_password),
        )

    recommended = [m for m in matches if m.match_score >= config.min_match_score]
    msg = EmailMessage()
    msg["Subject"] = f"Daily Job Radar ({run_date}): {len(recommended)} Match(es) >= {config.min_match_score}%"
    msg["From"] = smtp_email
    msg["To"] = notify_email
    msg.set_content(digest_md)
    msg.add_alternative(_build_html_email(matches, config.min_match_score, run_date), subtype="html")

    if csv_path and csv_path.exists():
        msg.add_attachment(
            csv_path.read_bytes(),
            maintype="text",
            subtype="csv",
            filename=csv_path.name,
        )

    ssl_context = ssl.create_default_context()

    # Prefer standard Gmail STARTTLS on port 587; fall back to implicit SSL on 465.
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
            server.ehlo()
            server.starttls(context=ssl_context)
            server.ehlo()
            server.login(smtp_email, app_password)
            server.send_message(msg)
        logger.info("Sent email digest to %s via smtp.gmail.com:587 (STARTTLS).", notify_email)
        return True
    except smtplib.SMTPAuthenticationError as exc:
        logger.error(
            "Gmail SMTP authentication failed on port 587 (%s: %s). "
            "Verify SMTP_EMAIL and that SMTP_APP_PASSWORD is a valid 16-character Google App Password.",
            type(exc).__name__,
            exc,
        )
        return False
    except Exception as exc_587:
        logger.warning(
            "Gmail SMTP STARTTLS on smtp.gmail.com:587 failed (%s: %s); falling back to SMTP_SSL on port 465.",
            type(exc_587).__name__,
            exc_587,
        )

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30, context=ssl_context) as server:
            server.login(smtp_email, app_password)
            server.send_message(msg)
        logger.info("Sent email digest to %s via smtp.gmail.com:465 (SMTP_SSL).", notify_email)
        return True
    except smtplib.SMTPAuthenticationError as exc:
        logger.error(
            "Gmail SMTP authentication failed on port 465 (%s: %s). "
            "Verify SMTP_EMAIL and that SMTP_APP_PASSWORD is a valid 16-character Google App Password.",
            type(exc).__name__,
            exc,
        )
        return False
    except Exception as exc_465:
        logger.error(
            "Email notification failed on both port 587 and port 465 (%s: %s).",
            type(exc_465).__name__,
            exc_465,
        )
        return False


def _format_short_alert(matches: list[MatchedJob], min_score: int, run_date: str) -> str:
    recommended = [m for m in matches if m.match_score >= min_score]
    if not recommended:
        return f"Daily Job Radar ({run_date}): No new jobs >= {min_score}% today."

    lines = [f"Daily Job Radar ({run_date}) — {len(recommended)} Top Match(es):", ""]
    for idx, m in enumerate(recommended[:10], start=1):
        lines.append(
            f"{idx}. [{m.match_score}%] {m.job.title} @ {m.job.company} ({m.job.location})\n{m.job.job_url}"
        )
    return "\n".join(lines)


def send_discord_notification(
    config: RadarConfig,
    matches: list[MatchedJob],
    run_date: str,
) -> bool:
    """Post top matches to a Discord webhook if DISCORD_WEBHOOK_URL is set."""
    if not config.discord_webhook_url:
        return False

    text = _format_short_alert(matches, config.min_match_score, run_date)[:1900]
    payload = json.dumps({"content": text}).encode("utf-8")
    req = urllib.request.Request(
        config.discord_webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "DailyJobRadar/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if 200 <= resp.status < 300:
                logger.info("Sent Discord webhook notification.")
                return True
    except Exception as exc:
        logger.warning("Discord notification failed: %s", exc)
    return False


def send_telegram_notification(
    config: RadarConfig,
    matches: list[MatchedJob],
    run_date: str,
) -> bool:
    """Post top matches to Telegram if bot token and chat ID are configured."""
    if not (config.telegram_bot_token and config.telegram_chat_id):
        return False

    text = _format_short_alert(matches, config.min_match_score, run_date)[:4000]
    url = f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": config.telegram_chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if 200 <= resp.status < 300:
                logger.info("Sent Telegram notification.")
                return True
    except Exception as exc:
        logger.warning("Telegram notification failed: %s", exc)
    return False


def dispatch_notifications(
    config: RadarConfig,
    matches: list[MatchedJob],
    digest_md: str,
    csv_path: Path | None,
    run_date: str,
    dry_run: bool = False,
) -> None:
    """Trigger all configured zero-cost notifications."""
    write_github_summary(digest_md)
    if dry_run:
        logger.info("Dry run enabled — skipping email/Discord/Telegram notifications.")
        return

    send_email_notification(config, matches, digest_md, csv_path, run_date)
    send_discord_notification(config, matches, run_date)
    send_telegram_notification(config, matches, run_date)
