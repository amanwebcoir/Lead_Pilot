import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _subprocess_env(database_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHON_DOTENV_DISABLED"] = "1"
    env["DATABASE_URL"] = f"sqlite:///{database_path.as_posix()}"
    return env


def test_importing_database_models_does_not_create_or_migrate_database():
    with tempfile.TemporaryDirectory(prefix="leadpilot-import-") as directory:
        database_path = Path(directory) / "not-created.sqlite"
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import backend.core.db",
            ],
            cwd=PROJECT_ROOT,
            env=_subprocess_env(database_path),
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert not database_path.exists()


def test_fastapi_application_starts_and_stops_with_isolated_database():
    with tempfile.TemporaryDirectory(prefix="leadpilot-startup-") as directory:
        database_path = Path(directory) / "startup.sqlite"
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
from fastapi.testclient import TestClient
from app import app
with TestClient(app, base_url='http://127.0.0.1') as client:
    response = client.get('/')
    assert response.status_code == 200
from backend.email.email_runner import _email_runner_thread
assert _email_runner_thread is None
""",
            ],
            cwd=PROJECT_ROOT,
            env=_subprocess_env(database_path),
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr


def test_versioned_migration_preserves_existing_rows_and_adds_schema():
    with tempfile.TemporaryDirectory(prefix="leadpilot-migration-") as directory:
        database_path = Path(directory) / "legacy.sqlite"
        connection = sqlite3.connect(database_path)
        try:
            connection.execute(
                """
                CREATE TABLE email_campaigns (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    subject VARCHAR(500),
                    body TEXT,
                    status VARCHAR(30),
                    total_leads INTEGER,
                    queued_count INTEGER,
                    sent_count INTEGER,
                    failed_count INTEGER,
                    created_at DATETIME,
                    started_at DATETIME,
                    finished_at DATETIME
                )
                """
            )
            connection.execute(
                """
                INSERT INTO email_campaigns
                    (id, name, subject, body, status, total_leads, queued_count,
                     sent_count, failed_count)
                VALUES (7, 'Existing campaign', 'Subject', 'Body', 'paused', 4, 2, 1, 1)
                """
            )
            connection.commit()
        finally:
            connection.close()

        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
from sqlalchemy import inspect, text
from backend.core.db import engine, initialize_database
initialize_database()
columns = {column['name'] for column in inspect(engine).get_columns('email_campaigns')}
tables = set(inspect(engine).get_table_names())
queue_columns = {column['name'] for column in inspect(engine).get_columns('email_queue')}
pause_columns = {column['name'] for column in inspect(engine).get_columns('smtp_quota_pauses')}
with engine.connect() as connection:
    row = connection.execute(
        text('SELECT id, name, status FROM email_campaigns WHERE id=7')
    ).one()
    versions = connection.execute(
        text('SELECT version FROM leadpilot_schema_migrations')
    ).scalars().all()
assert {'source_campaign_id', 'skipped_count', 'no_email_count'} <= columns
assert {'claimed_from_status', 'send_started_at', 'quota_deferred_from_status'} <= queue_columns
assert {'sender_key', 'is_paused', 'resumed_at'} <= pause_columns
assert 'smtp_quota_pauses' in tables
assert row == (7, 'Existing campaign', 'paused')
assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9]
""",
            ],
            cwd=PROJECT_ROOT,
            env=_subprocess_env(database_path),
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        connection = sqlite3.connect(database_path)
        try:
            row = connection.execute(
                "SELECT id, name, status, total_leads, queued_count FROM email_campaigns WHERE id=7"
            ).fetchone()
            migration_versions = connection.execute(
                "SELECT version FROM leadpilot_schema_migrations"
            ).fetchall()
        finally:
            connection.close()
        assert row == (7, "Existing campaign", "paused", 4, 2)
        assert migration_versions == [(1,), (2,), (3,), (4,), (5,), (6,), (7,), (8,), (9,)]


def test_legacy_scrape_jobs_migrate_additively_and_remain_readable():
    with tempfile.TemporaryDirectory(prefix="leadpilot-legacy-scrape-jobs-") as directory:
        database_path = Path(directory) / "legacy-scrape.sqlite"
        connection = sqlite3.connect(database_path)
        try:
            connection.execute("CREATE TABLE campaigns (id INTEGER PRIMARY KEY, name VARCHAR(180) NOT NULL UNIQUE)")
            connection.execute("INSERT INTO campaigns (id, name) VALUES (4, 'Legacy campaign')")
            connection.execute(
                "CREATE TABLE scrape_jobs ("
                "id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL, query VARCHAR(300) NOT NULL, "
                "target_count INTEGER DEFAULT 20, status VARCHAR(30) DEFAULT 'queued', "
                "found_count INTEGER DEFAULT 0, saved_count INTEGER DEFAULT 0, "
                "skipped_count INTEGER DEFAULT 0, error TEXT DEFAULT '', progress_json TEXT DEFAULT '[]', "
                "claimed_at DATETIME, claim_token VARCHAR(64), created_at DATETIME, "
                "started_at DATETIME, finished_at DATETIME)"
            )
            connection.execute(
                "INSERT INTO scrape_jobs (id, campaign_id, query, target_count, status, found_count, saved_count) "
                "VALUES (12, 4, 'Dentists in Pune', 17, 'completed', 8, 6)"
            )
            connection.commit()
        finally:
            connection.close()

        script = """
from sqlalchemy import inspect
from backend.core.db import Session, ScrapeJob, engine, initialize_database
initialize_database()
expected = {'scraper_source', 'fallback_attempted', 'fallback_reason'}
assert expected <= {column['name'] for column in inspect(engine).get_columns('scrape_jobs')}
with Session() as session:
    job = session.get(ScrapeJob, 12)
    assert job is not None
    assert (job.campaign_id, job.query, job.status, job.found_count, job.saved_count) == (4, 'Dentists in Pune', 'completed', 8, 6)
    assert (job.scraper_source, job.fallback_attempted, job.fallback_reason) == ('serper', False, '')
initialize_database()
with Session() as session:
    job = session.get(ScrapeJob, 12)
    assert job is not None and job.query == 'Dentists in Pune'
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=PROJECT_ROOT,
            env=_subprocess_env(database_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr

        connection = sqlite3.connect(database_path)
        try:
            row = connection.execute(
                "SELECT id, campaign_id, query, status, found_count, saved_count FROM scrape_jobs WHERE id=12"
            ).fetchone()
        finally:
            connection.close()
        assert row == (12, 4, "Dentists in Pune", "completed", 8, 6)


def test_duplicate_queue_migration_fails_without_deleting_existing_rows():
    with tempfile.TemporaryDirectory(prefix="leadpilot-duplicate-migration-") as directory:
        database_path = Path(directory) / "duplicates.sqlite"
        script = """
from sqlalchemy import text
from backend.core.db import Campaign, Lead, Session, engine, initialize_database
from backend.email.email_models import EmailCampaign, EmailQueue

initialize_database()
with engine.begin() as connection:
    connection.execute(text('DROP INDEX uq_email_queue_campaign_lead'))
with Session() as session:
    source = Campaign(name='Duplicate migration source')
    session.add(source)
    session.flush()
    lead = Lead(campaign_id=source.id, business_name='Duplicate migration lead', address='1 Main')
    campaign = EmailCampaign(name='Duplicate migration campaign', status='draft')
    session.add_all([lead, campaign])
    session.flush()
    session.add_all([
        EmailQueue(campaign_id=campaign.id, lead_id=lead.id, recipient_email='one@example.com'),
        EmailQueue(campaign_id=campaign.id, lead_id=lead.id, recipient_email='two@example.com'),
    ])
    session.commit()
with engine.begin() as connection:
    connection.execute(text('DELETE FROM leadpilot_schema_migrations WHERE version IN (2, 3)'))
try:
    initialize_database()
except RuntimeError as error:
    assert 'existing duplicate' in str(error)
else:
    raise AssertionError('duplicate migration should fail safely')
with engine.connect() as connection:
    rows = connection.execute(text('SELECT COUNT(*) FROM email_queue')).scalar_one()
    print(f'preserved_queue_rows={rows}')
"""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
            ],
            cwd=PROJECT_ROOT,
            env=_subprocess_env(database_path),
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert "preserved_queue_rows=2" in result.stdout


def test_legacy_leads_missing_place_id_migrate_before_index_creation():
    with tempfile.TemporaryDirectory(prefix="leadpilot-legacy-leads-") as directory:
        database_path = Path(directory) / "legacy-leads.sqlite"
        connection = sqlite3.connect(database_path)
        try:
            connection.execute("CREATE TABLE campaigns (id INTEGER PRIMARY KEY, name VARCHAR(180) NOT NULL UNIQUE, category VARCHAR(120), location VARCHAR(180), created_at DATETIME)")
            connection.execute("INSERT INTO campaigns (id, name) VALUES (1, 'Legacy')")
            connection.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL, business_name VARCHAR(220) NOT NULL, category VARCHAR(120), email VARCHAR(220), phone VARCHAR(80), website VARCHAR(500), address VARCHAR(500), status VARCHAR(40), score INTEGER, pain_points TEXT, recommendations TEXT, subject VARCHAR(500), email_body TEXT)")
            connection.execute("INSERT INTO leads (id, campaign_id, business_name, address) VALUES (8, 1, 'Legacy lead', '1 Main')")
            connection.commit()
        finally:
            connection.close()

        result = subprocess.run(
            [sys.executable, "-c", "from backend.core.db import initialize_database, engine; from sqlalchemy import inspect, text; initialize_database(); cols={c['name'] for c in inspect(engine).get_columns('leads')}; indexes={i['name'] for i in inspect(engine).get_indexes('leads')}; row=engine.connect().execute(text('SELECT id,business_name,place_id FROM leads WHERE id=8')).one(); assert 'place_id' in cols; assert 'uq_leads_campaign_place_id' in indexes; assert row == (8,'Legacy lead','')"],
            cwd=PROJECT_ROOT,
            env=_subprocess_env(database_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
