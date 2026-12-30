import sqlite3
import uuid

import pytest
from sqlalchemy import create_engine, func, select

from backend.core.backup import (
    backup_status,
    create_sqlite_backup,
    restore_sqlite_backup_to_new_file,
    verify_sqlite_backup,
)
from fastapi.testclient import TestClient

from app import app
from backend.core.db import Campaign, Lead, RejectedLead, Session
from backend.email.email_models import EmailCampaign, EmailQueue


def test_sqlite_online_backup_is_verified_and_preserves_rows(tmp_path):
    source_path = tmp_path / "source.sqlite3"
    engine = create_engine(f"sqlite:///{source_path.as_posix()}")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT)")
            connection.exec_driver_sql("INSERT INTO sample(value) VALUES ('preserve me')")

        result = create_sqlite_backup(engine, tmp_path / "backups")
        assert result["created"] is True
        assert result["verification"]["valid"] is True
        assert verify_sqlite_backup(result["path"])["valid"] is True
        with sqlite3.connect(result["path"]) as connection:
            assert connection.execute("SELECT value FROM sample").fetchone()[0] == "preserve me"
        assert backup_status(engine, tmp_path / "backups")["backups"][0]["valid"] is True
    finally:
        engine.dispose()


def test_restore_requires_new_non_active_destination(tmp_path):
    active = tmp_path / "active.sqlite3"
    source = create_engine(f"sqlite:///{active.as_posix()}")
    try:
        with source.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE sample (value TEXT)")
            connection.exec_driver_sql("INSERT INTO sample VALUES ('ok')")
        backup = create_sqlite_backup(source, tmp_path / "backups")["path"]
        with pytest.raises(ValueError, match="active"):
            restore_sqlite_backup_to_new_file(backup, active, source)
        destination = tmp_path / "restored.sqlite3"
        result = restore_sqlite_backup_to_new_file(backup, destination, source)
        assert result["verification"]["valid"] is True
        with sqlite3.connect(destination) as connection:
            assert connection.execute("SELECT value FROM sample").fetchone()[0] == "ok"
        with pytest.raises(FileExistsError):
            restore_sqlite_backup_to_new_file(backup, destination, source)
    finally:
        source.dispose()


def test_postgres_backup_status_documents_supported_strategy():
    class Dialect:
        name = "postgresql"

    class StubEngine:
        dialect = Dialect()

    result = backup_status(StubEngine(), "unused")
    assert result["supported"] is False
    assert "pg_dump" in result["message"]


def test_admin_routes_reject_non_loopback_remote_clients():
    client = TestClient(app, base_url="http://10.20.30.40")
    response = client.get("/admin/backups")
    assert response.status_code == 403


def test_admin_allowlist_accepts_trusted_office_network(monkeypatch):
    monkeypatch.setenv("LEADPILOT_ADMIN_ALLOWLIST", "10.20.0.0/16")
    client = TestClient(app, base_url="http://10.20.1.8", client=("10.20.1.8", 50000))
    response = client.get("/admin/backups")
    assert response.status_code == 200


def test_admin_routes_allow_loopback_and_duplicate_cleanup_defaults_to_dry_run():
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    response = client.post("/admin/backfill-cleanup-duplicates")
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is True
    assert payload["records_deleted"] == 0


def test_destructive_duplicate_cleanup_requires_explicit_confirmation():
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    response = client.post("/admin/backfill-cleanup-duplicates?dry_run=false")
    assert response.status_code == 400


def test_lead_deletion_is_loopback_restricted_and_requires_server_confirmation():
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"phase3-delete-{suffix}")
        session.add(campaign)
        session.flush()
        lead = Lead(campaign_id=campaign.id, business_name=f"Protected {suffix}")
        session.add(lead)
        session.commit()
        lead_id = lead.id

    remote = TestClient(app, base_url="http://10.0.0.9", client=("10.0.0.9", 50000))
    assert remote.post(f"/leads/{lead_id}/delete", data={"confirm": "true"}).status_code == 403
    local = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000), follow_redirects=False)
    assert local.post(f"/leads/{lead_id}/delete").status_code == 303
    with Session() as session:
        assert session.get(Lead, lead_id) is not None


def test_operations_api_reports_database_counts_without_secrets():
    client = TestClient(app, base_url="http://127.0.0.1")
    before = client.get("/api/operations").json()
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"phase3-{suffix}")
        session.add(campaign)
        session.flush()
        lead = Lead(campaign_id=campaign.id, business_name=f"Synthetic {suffix}", status="WON", email=f"lead-{suffix}@example.invalid")
        session.add(lead)
        session.flush()
        session.add(RejectedLead(campaign_id=campaign.id, rejection_category="DUPLICATE", duplicate_of_lead_id=lead.id))
        email_campaign = EmailCampaign(name=f"phase3-email-{suffix}", status="draft")
        session.add(email_campaign)
        session.flush()
        session.add(EmailQueue(campaign_id=email_campaign.id, lead_id=lead.id, recipient_email=lead.email, status="pending"))
        session.commit()

    after = client.get("/api/operations").json()
    assert after["leads"]["total"] == before["leads"]["total"] + 1
    assert after["leads"]["successful"] == before["leads"]["successful"] + 1
    assert after["leads"]["duplicates"] == before["leads"]["duplicates"] + 1
    assert after["smtp"]["queue"].get("pending", 0) == before["smtp"]["queue"].get("pending", 0) + 1
    assert "password" not in str(after).lower()
    assert "api_key" not in str(after).lower()


def test_lead_list_uses_bounded_pages_and_preserves_run_all_scope():
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"phase3-page-{suffix}")
        session.add(campaign)
        session.flush()
        session.add_all([
            Lead(campaign_id=campaign.id, business_name=f"First {suffix}", status="NEW"),
            Lead(campaign_id=campaign.id, business_name=f"Second {suffix}", status="NEW"),
        ])
        session.commit()

    client = TestClient(app, base_url="http://127.0.0.1")
    first = client.get(f"/leads?campaign_id={campaign.id}&page_num=1&page_size=1")
    second = client.get(f"/leads?campaign_id={campaign.id}&page_num=2&page_size=1")
    assert first.status_code == second.status_code == 200
    assert f"Second {suffix}" in first.text
    assert f"First {suffix}" not in first.text
    assert f"First {suffix}" in second.text
    assert 'name="scope" value="all"' in first.text
    assert "Run ALL-IN-ONE (2)" in first.text
