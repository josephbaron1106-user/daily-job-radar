# Daily Job Radar

A zero-cost automated job search & AI matching assistant built with `python-jobspy`, `google-genai` (Gemini free tier), `pandas`, and GitHub Actions.

It scrapes fresh job listings across **Indeed, LinkedIn, Naukri, and Google Jobs**, filters out senior/irrelevant roles, deduplicates against previously seen postings, scores each job against `resume.txt` using **Gemini AI** (with a local heuristic fallback), exports Markdown + CSV reports, and optionally sends free alerts via **GitHub Step Summary, Gmail SMTP, Discord, or Telegram**.

---

## Project Structure

```text
.
├── .github/workflows/job_radar.yml        # Daily scheduled GitHub Actions workflow
├── data/seen_jobs.json                    # Deduplication history (auto-created)
├── output/                                # Daily Markdown & CSV reports (auto-created)
├── tests/test_radar.py                    # Unit tests (stdlib unittest)
├── .env.example                           # Local environment variable template
├── .gitignore
├── config.py                              # Settings & default search profile
├── main.py                                # CLI runner & orchestration
├── matcher.py                             # Gemini AI evaluation + heuristic fallback
├── notifier.py                            # Step Summary, Gmail SMTP, Discord, Telegram
├── requirements.txt                       # Dependencies
├── resume.txt                             # Candidate resume
└── scraper.py                             # JobSpy wrapper, filters, and pre-scoring
```

---

## 1. Run Locally (Zero Cost)

1. **Create and activate a virtual environment:**
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # macOS / Linux:
   source .venv/bin/activate
   ```

2. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Configure your free Gemini API key:**
   - Get a free API key from [Google AI Studio](https://aistudio.google.com/apikey).
   - Copy `.env.example` to `.env` and set `GEMINI_API_KEY`:
     ```bash
     cp .env.example .env
     ```

4. **Test offline first (no scraping or external notifications):**
   ```bash
   python main.py --sample --skip-ai
   ```
   Or test Gemini scoring on the built-in sample jobs:
   ```bash
   python main.py --sample
   ```

5. **Run the live Daily Job Radar:**
   ```bash
   python main.py
   ```

### Useful CLI Options

| Flag | Description |
| :--- | :--- |
| `--dry-run` | Run without updating `data/seen_jobs.json` or sending notifications |
| `--skip-ai` | Score jobs locally using keyword overlap (no Gemini API calls) |
| `--ignore-seen` | Re-evaluate jobs even if already recorded in `data/seen_jobs.json` |
| `--hours-old 24` | Scrape only jobs posted in the last 24 hours |
| `--results-per-query 10` | Limit listings fetched per search term/location pair |
| `--min-score 65` | Override the minimum match percentage for top recommendations |
| `--sample` | Run an offline smoke test with built-in sample postings |

---

## 2. Automate via GitHub Actions (Zero Cost)

1. Push this repository to GitHub (public or private — GitHub Actions gives 2,000 free minutes/month on private repos and unlimited on public repos).
2. Go to **Repository Settings → Secrets and variables → Actions → New repository secret** and add:
   - `GEMINI_API_KEY` *(Required for AI scoring)*
3. **Optional free notification secrets:**
   - **Gmail Digest:** `SMTP_EMAIL`, `SMTP_APP_PASSWORD` (create a [Google App Password](https://myaccount.google.com/apppasswords)), `NOTIFY_EMAIL`
   - **Discord:** `DISCORD_WEBHOOK_URL`
   - **Telegram:** `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
4. Open the **Actions** tab → **Daily Job Radar** → **Run workflow** to trigger your first cloud run immediately.
   - The cloud schedule runs every **15 minutes** from **8:30 AM to 9:15 PM IST** (`*/15 3-15 * * *`) and commits `data/seen_jobs.json` back to `main` so you never get duplicate alerts.
   - Locally on Windows, `run_radar_silent.vbs` + the `DailyJobRadar15Min` Task Scheduler job can also run in the background (logs are written to `data/radar.log`).
   - Zero-spam alerts: emails/notifications are sent only when new unseen roles in **Chennai** score **>= 75%**.
   - Reports appear right inside the **Workflow Run Summary**, as downloadable artifacts (`daily-job-radar-reports`), and in `output/latest_digest.md`.

---

## 3. Running Unit Tests

```bash
python -m unittest discover -s tests -v
```
