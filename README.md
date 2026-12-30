# LeadPilot In-house

LeadPilot is a FastAPI application for discovering and managing business leads. It uses Jinja2 templates for its web interface, SQLAlchemy with SQLite by default, and background workers for scraping and lead-processing jobs.

## Features

- Create campaigns and discover businesses using Serper Maps or the Google Maps browser scraper.
- Review leads, avoid duplicates, and enrich contact details from publicly accessible business websites.
- Run website intelligence and prepare outreach drafts using configured AI providers.
- Manage email senders, campaigns, delivery queues, and inbox/reply workflows.
- Track scraping and pipeline job status in the dashboard.

Email extraction is website enrichment; the lead-discovery feature does not scrape Gmail.

## Requirements

- Python and pip
- A virtual environment is recommended.
- Serper API credentials are required for the Serper scraper. The browser scraper is an alternative and may require Playwright's browser binaries.
- AI and SMTP credentials are optional until you use those integrations.

## Setup on Windows

From the project directory:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Create a local `.env` file in the project directory. The encryption key is required to start the application. Generate a Fernet key with:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Add it to `.env`:

```dotenv
LEADPILOT_ENCRYPTION_KEY=paste-generated-key-here
```

Keep the key safe and stable. Changing it after credentials have been saved prevents the application from decrypting those existing credentials. Do not commit `.env` or share its contents.

Add the integrations you plan to use:

```dotenv
# Required only for Serper-based Google Maps search
SERPER_API_KEY=your-serper-key

# Optional remote AI provider
GROQ_API_KEY=your-groq-key

# Optional database override. By default, SQLite is stored in data/leadpilot.db.
# DATABASE_URL=sqlite:///data/leadpilot.db
```

For browser-based Google Maps scraping, install the Playwright browser if it is not already available:

```powershell
python -m playwright install chromium
```

Do not use production API keys or SMTP credentials for local testing.

## Run the application

```powershell
.\.venv\Scripts\Activate.ps1
python -m uvicorn app:app --reload
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The default database is created under `data/leadpilot.db`; set `DATABASE_URL` to use another supported SQLAlchemy database URL.

### Discover leads

1. Open **Campaigns** and create a campaign with a category and location.
2. Start a scrape from the campaign or open **Sources** to manage scraping jobs.
3. Select **Serper API** (requires `SERPER_API_KEY`) or **Google Maps Browser**.
4. Enter a query/lead target and launch the job.
5. Review saved records under **Leads**.

Scraping is subject to provider terms, quotas, and applicable privacy laws. Use conservative targets and only process business contact information you are permitted to use.

## Run tests

Install pytest in the active environment if it is not already available, then run:

```powershell
python -m pytest -q
```

The test suite uses isolated test configuration; do not point it at a production database or real email accounts.

## Project layout

```text
app.py                  FastAPI app, routes, and template rendering
backend/
  admin/                Administrative safety helpers
  ai/                   AI providers, schemas, and prompts
  automation/            Inbox and follow-up persistence models
  core/                 Database, security, backups, and job runner
  email/                Email senders, campaigns, queue, and workers
  scrapers/             Serper and browser scraper implementations
  services/              Lead enrichment and intelligence services
  services_tracking/     Deduplication, scoring, inbox, and tracking services
  workflows/             Lead workflow graph, state, and routing
templates/               Jinja2 pages
static/                  Static assets
tests/                   Pytest suite
scripts/                 Operational and diagnostic scripts
```

## Production readiness and audit

The evidence-based audit covered the API and frontend, database and migrations, security, AI integrations and cost controls, Serper/browser scraping, SMTP campaigns and workers, pipeline recovery, performance, and deployment configuration. Its verdict is **NOT READY FOR PRODUCTION**.

Key blockers include:

- Authentication and authorization are not implemented across the application.
- Some frontend code renders untrusted values through `innerHTML`, creating stored-XSS risk.
- Failed pipeline leads are marked complete and can be skipped during resume.
- Follow-up processing does not reliably hand approved messages to the email queue.
- Live provider behavior and production-scale throughput have not been verified.

Do not expose the application to the public internet or use it for real email campaigns until the blockers are addressed and verified. The detailed findings, feature statuses, test evidence, and release gates are in:

- [Production readiness report](audit_reports/PRODUCTION_READINESS_REPORT.md)
- [Feature completion matrix](audit_reports/FEATURE_COMPLETION_MATRIX.md)
- [Bugs and security findings](audit_reports/BUGS_AND_SECURITY_FINDINGS.md)
- [Test execution report](audit_reports/TEST_EXECUTION_REPORT.md)
- [Deployment blockers](audit_reports/DEPLOYMENT_BLOCKERS.md)
