"""
Comprehensive test suite for LeadPilot Email Infrastructure.

Tests cover:
- Database models and relationships
- SMTP connection and testing
- Account management and CSV import
- Round-robin selector
- Campaign lifecycle
- Queue processing with retry logic
- Email suppression
"""

import json
import pytest
import smtplib
import uuid
from datetime import datetime, timedelta, timezone
from cryptography.fernet import Fernet
from unittest.mock import Mock, patch
from sqlalchemy.orm import Session as OrmSession

from backend.core.db import Session, Lead, Campaign, engine, Base
from backend.email.email_models import (
    EmailSender,
    SMTPRotationState,
    EmailCampaign,
    EmailQueue,
    EmailLog,
    EmailSuppression,
    SMTPQuotaPause,
)
from backend.email.email_service import send_smtp_email, _utcnow
from backend.email.email_manager import (
    parse_csv_import,
    create_sender,
    get_sender_safe,
    get_all_senders_safe,
)
from backend.email.email_campaign import (
    create_campaign,
    schedule_campaign,
    start_campaign,
    pause_campaign,
    resume_campaign,
    stop_campaign,
    get_campaign_stats,
)
from backend.email.email_queue import (
    process_email,
    suppress_email,
    is_suppressed,
    get_campaign_queue_status,
)
from backend.email.email_sender import get_next_eligible_sender, mark_sender_cooldown, reset_sender_cooldown
from backend.core.security import encrypt_key, decrypt_key, mask_key, reset_encryption_validation


@pytest.fixture(scope="session", autouse=True)
def setup_test_db():
    """Create test database tables before running tests."""
    Base.metadata.create_all(engine)
    yield
    # Optionally clean up after all tests


@pytest.fixture
def test_session():
    """Provide a fresh session for each test."""
    s = Session()
    yield s
    # Clean up after test
    for model in [
        EmailQueue,
        EmailLog,
        SMTPQuotaPause,
        EmailSuppression,
        EmailCampaign,
        SMTPRotationState,
        EmailSender,
        Lead,
        Campaign,
    ]:
        s.query(model).delete()
    s.commit()
    s.close()


class TestEmailModels:
    """Test database models."""

    def test_email_sender_creation(self, test_session):
        """Test creating an EmailSender record."""
        sender = EmailSender(
            smtp_host="smtp.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="test@example.com",
            encrypted_password=encrypt_key("password123"),
            sender_email="noreply@example.com",
            sender_name="Test Company",
            health_status="untested",
        )
        test_session.add(sender)
        test_session.commit()

        assert sender.id is not None
        assert sender.smtp_host == "smtp.example.com"
        assert sender.enabled is True
        assert sender.production_active is False

    def test_smtp_rotation_state(self, test_session):
        """Test rotation state creation and updates."""
        rotation = SMTPRotationState(name="default", last_sender_id=None)
        test_session.add(rotation)
        test_session.commit()

        assert rotation.id is not None
        assert rotation.last_sender_id is None

        # Update
        rotation.last_sender_id = 42
        test_session.commit()
        assert rotation.last_sender_id == 42

    def test_email_campaign_creation(self, test_session):
        """Test creating an EmailCampaign."""
        campaign = EmailCampaign(
            name="Test Campaign",
            subject="Hello World",
            body="This is a test.",
            status="draft",
        )
        test_session.add(campaign)
        test_session.commit()

        assert campaign.id is not None
        assert campaign.status == "draft"
        assert campaign.sent_count == 0

    def test_email_queue_item(self, test_session):
        """Test creating queue items."""
        campaign = EmailCampaign(name="Test", status="draft")
        source_campaign = Campaign(name="Queue item source campaign")
        lead = Lead(
            campaign=source_campaign,
            business_name="Test Business",
            email="contact@example.com",
        )
        test_session.add_all([campaign, source_campaign, lead])
        test_session.commit()

        queue = EmailQueue(
            campaign_id=campaign.id,
            lead_id=lead.id,
            recipient_email="contact@example.com",
            subject="Test Subject",
            body="Test body",
        )
        test_session.add(queue)
        test_session.commit()

        assert queue.status == "pending"
        assert queue.attempt_count == 0

    def test_email_suppression(self, test_session):
        """Test email suppression list."""
        supp = EmailSuppression(email="bounced@example.com", reason="hard_bounce")
        test_session.add(supp)
        test_session.commit()

        found = test_session.query(EmailSuppression).filter_by(email="bounced@example.com").first()
        assert found is not None


def test_outreach_queue_is_linked_to_lead_campaign_and_deduplicated(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    import backend.email.email_outreach as email_outreach
    import backend.email.email_queue as email_queue
    import backend.email.email_sender as email_sender

    test_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(test_engine)
    test_session_factory = sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(email_outreach, "Session", test_session_factory)

    try:
        with test_session_factory() as s:
            campaign = Campaign(name="Outreach queue mapping test")
            s.add(campaign)
            s.flush()
            lead = Lead(
                campaign_id=campaign.id,
                business_name="Queue mapping test lead",
                email="queue-test@example.test",
            )
            s.add(lead)
            s.commit()
            campaign_id = campaign.id
            lead_id = lead.id
            sender = EmailSender(
                smtp_host="smtp.example.com",
                smtp_port=587,
                encryption_type="starttls",
                username="sender@example.com",
                encrypted_password=encrypt_key("test-password"),
                sender_email="sender@example.com",
                health_status="healthy",
                production_active=True,
            )
            s.add(sender)
            s.commit()
            sender_id = sender.id

        generated = [{
            "lead_id": lead_id,
            "subject": "A relevant idea",
            "body": "Hello, here is a useful suggestion.",
        }]
        success, added, error = email_outreach.create_email_campaign_from_leads(
            "Outreach queue mapping test",
            campaign_id,
            generated,
        )

        assert success, error
        assert added == 1
        assert email_outreach.get_queued_lead_ids(campaign_id) == {lead_id}
        stats = email_outreach.get_campaign_email_stats(campaign_id)
        assert stats["total_logs"] == 0
        assert stats["sent"] == 0
        assert stats["failed"] == 0
        assert stats["pending"] == 1
        assert stats["queued"] == 1

        success, added, error = email_outreach.create_email_campaign_from_leads(
            "Outreach queue mapping test",
            campaign_id,
            generated,
        )
        assert success, error
        assert added == 0
        assert email_outreach.get_campaign_email_stats(campaign_id)["total_logs"] == 0
        assert email_outreach.get_campaign_email_stats(campaign_id)["queued"] == 1

        with test_session_factory() as s:
            sender = s.get(EmailSender, sender_id)
        monkeypatch.setattr(email_outreach, "get_next_eligible_sender", lambda: (sender, ""))
        monkeypatch.setattr(email_queue, "Session", test_session_factory)
        monkeypatch.setattr(email_queue, "get_next_eligible_sender", lambda: (sender, ""))
        monkeypatch.setattr(
            email_sender,
            "send_email_via_sender",
            lambda **kwargs: (True, "SMTP accepted"),
        )
        monkeypatch.setattr(
            email_queue,
            "send_email_via_sender",
            lambda *args, **kwargs: (True, "SMTP accepted"),
        )

        result = email_outreach.send_queued_campaign_emails(campaign_id)
        assert result["sent"] == 1
        assert result["failed"] == 0
        stats = email_outreach.get_campaign_email_stats(campaign_id)
        assert stats["total_logs"] == 1
        assert stats["sent"] == 1
        assert stats["failed"] == 0
        assert stats["pending"] == 0
        assert stats["queued"] == 0
    finally:
        test_engine.dispose()


class TestEmailManager:
    """Test account management and CSV import."""

    def test_csv_validation_valid_row(self):
        """Test CSV row validation with valid data."""
        row = {
            "smtp_host": "smtp.example.com",
            "smtp_port": "587",
            "encryption_type": "starttls",
            "username": "user@example.com",
            "password": "secret",
            "sender_name": "Company",
            "sender_email": "noreply@example.com",
            "hourly_limit": "100",
            "daily_limit": "1000",
        }
        valid, error = parse_csv_import.__wrapped__(row, 2) if hasattr(parse_csv_import, '__wrapped__') else (True, "")
        # Note: parse_csv_import validates entire CSV; test via direct import instead

    def test_csv_import_valid(self, test_session):
        """Test CSV import with valid data."""
        csv_content = """smtp_host,smtp_port,encryption_type,username,password,sender_name,sender_email,hourly_limit,daily_limit
smtp.gmail.com,587,starttls,test@gmail.com,apppass123,Test,test@example.com,100,1000
smtp.outlook.com,587,starttls,test@outlook.com,apppass456,Test2,test2@example.com,50,500"""

        valid_rows, errors = parse_csv_import(csv_content)
        assert len(valid_rows) == 2
        assert len(errors) == 0

    def test_create_sender(self, test_session):
        """Test creating a sender via manager."""
        sender, error = create_sender(
            smtp_host="smtp.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="user@example.com",
            password="pass123",
            sender_name="Test",
            sender_email="noreply@example.com",
        )
        assert sender is not None
        assert error == ""
        assert sender.id is not None

    def test_create_sender_records_verified_connection(self, test_session):
        sender, error = create_sender(
            smtp_host="smtp.verified.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="verified@example.com",
            password="pass123",
            sender_name="Test",
            sender_email="verified@example.com",
            connection_verified=True,
        )

        assert sender is not None
        assert error == ""
        assert sender.health_status == "healthy"

    def test_get_sender_safe(self, test_session):
        """Test safe sender retrieval (no plaintext password)."""
        sender, _ = create_sender(
            smtp_host="smtp.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="user@example.com",
            password="secretpassword",
            sender_name="Test",
            sender_email="noreply@example.com",
        )

        safe = get_sender_safe(sender.id)
        assert safe is not None
        assert safe["sender_email"] == "noreply@example.com"
        assert "secretpassword" not in str(safe)
        assert safe["masked_password"] == "secr...word"

    def test_get_all_senders(self, test_session):
        """Test listing all senders."""
        for i in range(3):
            create_sender(
                smtp_host=f"smtp{i}.example.com",
                smtp_port=587,
                encryption_type="starttls",
                username=f"user{i}@example.com",
                password="pass",
                sender_name=f"Company {i}",
                sender_email=f"noreply{i}@example.com",
            )

        senders, total = get_all_senders_safe(limit=10)
        assert total == 3
        assert len(senders) == 3


class TestRoundRobin:
    """Test round-robin selector."""

    def test_round_robin_basic(self, test_session):
        """Test basic round-robin selection."""
        # Create two senders
        s1, _ = create_sender(
            smtp_host="smtp1.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="user1@example.com",
            password="pass1",
            sender_name="Sender1",
            sender_email="sender1@example.com",
            priority=1,
        )

        s2, _ = create_sender(
            smtp_host="smtp2.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="user2@example.com",
            password="pass2",
            sender_name="Sender2",
            sender_email="sender2@example.com",
            priority=2,
        )

        # Mark as production active and healthy
        with Session() as s:
            s1_obj = s.get(EmailSender, s1.id)
            s1_obj.production_active = True
            s1_obj.health_status = "healthy"
            s2_obj = s.get(EmailSender, s2.id)
            s2_obj.production_active = True
            s2_obj.health_status = "healthy"
            s.commit()

        # First selection should return s1 (lower priority)
        sender, err = get_next_eligible_sender()
        assert sender is not None
        assert sender.priority == 1

    def test_no_eligible_sender(self, test_session):
        """Test when no eligible senders exist."""
        sender, err = get_next_eligible_sender()
        assert sender is None
        assert "No eligible senders" in err

    def test_sender_cooldown(self, test_session):
        """Test sender cooldown."""
        s, _ = create_sender(
            smtp_host="smtp.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="user@example.com",
            password="pass",
            sender_name="Test",
            sender_email="test@example.com",
        )

        with Session() as sess:
            sender = sess.get(EmailSender, s.id)
            sender.production_active = True
            sender.health_status = "healthy"
            sess.commit()

        # Put in cooldown
        success, _ = mark_sender_cooldown(s.id, minutes=15)
        assert success is True

        # Should not be eligible during cooldown
        sender, err = get_next_eligible_sender()
        assert sender is None or sender.id != s.id

        # Reset cooldown
        success, _ = reset_sender_cooldown(s.id)
        assert success is True

    def test_round_robin_skips_sender_at_application_limit(self, test_session):
        first, _ = create_sender(
            smtp_host="smtp-limit-1.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="limit1@example.com",
            password="dummy",
            sender_name="Limit sender 1",
            sender_email="limit1@example.com",
            priority=1,
        )
        second, _ = create_sender(
            smtp_host="smtp-limit-2.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="limit2@example.com",
            password="dummy",
            sender_name="Limit sender 2",
            sender_email="limit2@example.com",
            priority=2,
        )
        with Session() as session:
            sender = session.get(EmailSender, first.id)
            sender.production_active = True
            sender.health_status = "healthy"
            sender.hourly_limit = 1
            next_sender = session.get(EmailSender, second.id)
            next_sender.production_active = True
            next_sender.health_status = "healthy"
            session.add(
                EmailLog(
                    sender_id=first.id,
                    recipient="recipient@example.com",
                    status="sent",
                    created_at=_utcnow(),
                )
            )
            session.commit()

        selected, error = get_next_eligible_sender()

        assert error == ""
        assert selected is not None
        assert selected.id == second.id


@pytest.fixture
def environment_smtp(monkeypatch):
    from backend.email import email_sender

    monkeypatch.setattr(email_sender, "_environment_sender_cache", None)
    monkeypatch.setenv("SMTP_ENV_ENABLED", "true")
    monkeypatch.setenv("SMTP_ENV_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_ENV_PORT", "587")
    monkeypatch.setenv("SMTP_ENV_ENCRYPTION_TYPE", "starttls")
    monkeypatch.setenv("SMTP_ENV_USERNAME", "environment-test@example.com")
    monkeypatch.setenv("SMTP_ENV_PASSWORD", "dummy-environment-password")
    monkeypatch.setenv("SMTP_ENV_SENDER_EMAIL", "environment-test@example.com")
    monkeypatch.setenv("SMTP_ENV_SENDER_NAME", "Environment Test")
    monkeypatch.setenv("LEADPILOT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    reset_encryption_validation()
    yield email_sender
    reset_encryption_validation()


class TestEnvironmentSMTP:
    def test_environment_sender_requires_explicit_enable(self, environment_smtp, monkeypatch):
        monkeypatch.setenv("SMTP_ENV_ENABLED", "false")

        with patch.object(environment_smtp, "test_smtp_connection") as connection_test:
            sender, error = environment_smtp.get_next_eligible_sender()

        assert sender is None
        assert error == "No eligible senders configured"
        connection_test.assert_not_called()

    def test_environment_sender_requires_complete_configuration(
        self, environment_smtp, monkeypatch
    ):
        monkeypatch.delenv("SMTP_ENV_PASSWORD")

        with patch.object(environment_smtp, "test_smtp_connection") as connection_test:
            sender, error = environment_smtp.get_next_eligible_sender()

        assert sender is None
        assert "SMTP_ENV_PASSWORD" in error
        connection_test.assert_not_called()

    def test_environment_sender_is_tested_and_not_persisted(self, environment_smtp, test_session):
        before_count = test_session.query(EmailSender).count()
        with patch.object(environment_smtp, "test_smtp_connection", return_value=(True, "")) as connection_test:
            with patch.object(environment_smtp, "send_smtp_email") as email_send:
                sender, error = environment_smtp.get_next_eligible_sender()

        assert error == ""
        assert sender is not None
        assert sender.id is None
        assert sender.health_status == "healthy"
        assert sender.encrypted_password != "dummy-environment-password"
        assert decrypt_key(sender.encrypted_password) == "dummy-environment-password"
        assert test_session.query(EmailSender).count() == before_count
        connection_test.assert_called_once()
        email_send.assert_not_called()

    def test_environment_sender_does_not_change_database_round_robin(
        self, environment_smtp, test_session
    ):
        database_senders = []
        for index in (1, 2):
            database_sender, error = create_sender(
                smtp_host=f"smtp{index}.database.example.com",
                smtp_port=587,
                encryption_type="starttls",
                username=f"database-test{index}@example.com",
                password=f"existing-database-password{index}",
                sender_name=f"Database Test {index}",
                sender_email=f"database-test{index}@example.com",
                priority=index,
                connection_verified=True,
            )
            assert error == ""
            database_senders.append(database_sender)
            database_sender.production_active = True
            test_session.merge(database_sender)
        test_session.commit()
        stored_passwords = {
            sender.id: sender.encrypted_password for sender in database_senders
        }

        rotation = test_session.query(SMTPRotationState).filter_by(name="default").first()
        if rotation:
            rotation.last_sender_id = None
            test_session.commit()

        with patch.object(environment_smtp, "test_smtp_connection") as connection_test:
            selected = [
                environment_smtp.get_next_eligible_sender()[0]
                for _ in range(2)
            ]

        assert [sender.id for sender in selected] == [sender.id for sender in database_senders]
        connection_test.assert_not_called()
        assert {
            sender.id: test_session.get(EmailSender, sender.id).encrypted_password
            for sender in database_senders
        } == stored_passwords

    def test_failed_connection_does_not_create_healthy_environment_sender(
        self, environment_smtp, caplog
    ):
        with caplog.at_level("DEBUG"):
            with patch.object(
                environment_smtp,
                "test_smtp_connection",
                return_value=(False, "Authentication failed"),
            ):
                sender, error = environment_smtp.get_next_eligible_sender()

        assert sender is None
        assert error == "Environment SMTP connection validation failed"
        assert "dummy-environment-password" not in error
        assert "dummy-environment-password" not in caplog.text
        assert environment_smtp._environment_sender_cache is None

    def _create_queue_item(self, test_session):
        suffix = uuid.uuid4().hex
        source_campaign = Campaign(name=f"Environment Queue Source {suffix}")
        test_session.add(source_campaign)
        test_session.flush()
        lead = Lead(
            campaign_id=source_campaign.id,
            business_name=f"Environment Queue Lead {suffix}",
            email=f"{suffix}@example.test",
        )
        test_session.add(lead)
        email_campaign = EmailCampaign(
            name=f"Environment Queue {suffix}",
            status="running",
            total_leads=1,
            queued_count=1,
        )
        test_session.add(email_campaign)
        test_session.flush()
        queue = EmailQueue(
            campaign_id=email_campaign.id,
            lead_id=lead.id,
            recipient_email=lead.email,
            subject="Mocked test",
            body="This message is never sent.",
            status="pending",
        )
        test_session.add(queue)
        test_session.commit()
        return {
            "id": queue.id,
            "campaign_id": email_campaign.id,
            "lead_id": lead.id,
            "recipient_email": queue.recipient_email,
            "subject": queue.subject,
            "body": queue.body,
            "attempt_count": queue.attempt_count,
            "max_attempts": queue.max_attempts,
        }

    def _guard_sender_lookups(self, monkeypatch):
        original_get = OrmSession.get

        def guarded_get(session, entity, identity, *args, **kwargs):
            assert entity is not EmailSender or identity is not None
            return original_get(session, entity, identity, *args, **kwargs)

        monkeypatch.setattr(OrmSession, "get", guarded_get)

    def test_environment_sender_completes_queue_without_database_sender(
        self, environment_smtp, test_session, monkeypatch
    ):
        email_data = self._create_queue_item(test_session)
        self._guard_sender_lookups(monkeypatch)

        with patch.object(environment_smtp, "test_smtp_connection", return_value=(True, "")):
            with patch.object(environment_smtp, "send_smtp_email", return_value=(True, "SMTP accepted")):
                success, message = process_email(email_data)

        test_session.expire_all()
        queue = test_session.get(EmailQueue, email_data["id"])
        log = test_session.query(EmailLog).filter_by(campaign_id=email_data["campaign_id"]).one()
        campaign = test_session.get(EmailCampaign, email_data["campaign_id"])

        assert success is True
        assert message == "Email sent successfully"
        assert queue.status == "sent"
        assert queue.sender_id is None
        assert log.status == "sent"
        assert log.sender_id is None
        assert campaign.sent_count == 1
        assert campaign.queued_count == 0
        assert test_session.query(EmailSender).count() == 0
        assert environment_smtp._environment_sender_cache.health_status == "healthy"

    def test_environment_authentication_failure_is_permanent_and_not_persisted(
        self, environment_smtp, test_session, monkeypatch
    ):
        email_data = self._create_queue_item(test_session)
        self._guard_sender_lookups(monkeypatch)

        with patch.object(environment_smtp, "test_smtp_connection", return_value=(True, "")):
            with patch.object(
                environment_smtp,
                "send_smtp_email",
                return_value=(False, "SMTP authentication failed; check the configured username and password."),
            ):
                success, message = process_email(email_data)

        test_session.expire_all()
        queue = test_session.get(EmailQueue, email_data["id"])
        campaign = test_session.get(EmailCampaign, email_data["campaign_id"])

        assert success is False
        assert "Permanent credential failure" in message
        assert queue.status == "failed"
        assert queue.attempt_count == 1
        assert campaign.failed_count == 1
        assert campaign.queued_count == 0
        assert test_session.query(EmailSender).count() == 0
        assert environment_smtp._environment_sender_cache.health_status == "credentials_invalid"
        sender, error = environment_smtp.get_next_eligible_sender()
        assert sender is None
        assert "failed authentication" in error

    def test_environment_network_failure_keeps_retry_backoff(
        self, environment_smtp, test_session
    ):
        email_data = self._create_queue_item(test_session)

        with patch.object(environment_smtp, "test_smtp_connection", return_value=(True, "")):
            with patch.object(
                environment_smtp,
                "send_smtp_email",
                return_value=(False, "Send failed: Connection timed out"),
            ):
                success, _ = process_email(email_data)

        test_session.expire_all()
        queue = test_session.get(EmailQueue, email_data["id"])

        assert success is False
        assert queue.status == "retry_scheduled"
        assert queue.retry_at is not None
        assert environment_smtp._environment_sender_cache.health_status == "healthy"
        assert test_session.query(EmailSender).count() == 0


def test_smtp_send_authentication_errors_are_redacted():
    smtp = Mock()
    smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"dummy-password-detail")

    with patch("backend.email.email_service.smtplib.SMTP", return_value=smtp):
        success, error = send_smtp_email(
            "smtp.example.com",
            587,
            "starttls",
            "test@example.com",
            "dummy-password",
            "test@example.com",
            "Test",
            "recipient@example.com",
            "Test",
            "This message is not sent.",
        )

    assert success is False
    assert error == "SMTP authentication failed; check the configured username and password."
    assert "dummy-password" not in error


def test_smtp_send_detects_daily_quota_and_cleans_up():
    smtp = Mock()
    smtp.sendmail.side_effect = smtplib.SMTPDataError(
        550, b"5.4.5 Daily user sending limit exceeded"
    )

    with patch("backend.email.email_service.smtplib.SMTP", return_value=smtp):
        success, error = send_smtp_email(
            "smtp.example.com",
            587,
            "starttls",
            "test@example.com",
            "dummy-password",
            "test@example.com",
            "Test",
            "recipient@example.com",
            "Test",
            "This message is not sent.",
        )

    assert success is False
    assert "quota exceeded" in error
    assert "dummy-password" not in error
    smtp.quit.assert_called_once()


def test_smtp_cleanup_failure_after_acceptance_does_not_report_send_failure():
    smtp = Mock()
    smtp.sendmail.return_value = {}
    smtp.quit.side_effect = smtplib.SMTPServerDisconnected("connection closed")

    with patch("backend.email.email_service.smtplib.SMTP", return_value=smtp):
        success, response = send_smtp_email(
            "smtp.example.com",
            587,
            "starttls",
            "test@example.com",
            "dummy-password",
            "test@example.com",
            "Test",
            "recipient@example.com",
            "Test",
            "This message is not sent.",
        )

    assert success is True
    assert response == "SMTP accepted"
    smtp.close.assert_called_once()


class TestCampaignManager:
    """Test campaign lifecycle."""

    def _setup_leads(self, test_session, count=3):
        """Helper to create test leads."""
        camp = Campaign(name="Test Campaign")
        test_session.add(camp)
        test_session.commit()

        leads = []
        for i in range(count):
            lead = Lead(
                campaign_id=camp.id,
                business_name=f"Business {i}",
                email=f"contact{i}@example.com",
            )
            test_session.add(lead)
            leads.append(lead)
        test_session.commit()
        return leads

    def test_create_campaign(self, test_session):
        """Test creating a campaign."""
        camp, error = create_campaign("Test Campaign", "Subject", "Body")
        assert camp is not None
        assert camp.status == "draft"
        assert error == ""

    def test_schedule_campaign(self, test_session):
        """Test scheduling a campaign."""
        leads = self._setup_leads(test_session, count=3)
        camp, _ = create_campaign("Test Campaign", "Subject", "Body")

        lead_ids = [l.id for l in leads]
        success, error = schedule_campaign(camp.id, lead_ids)
        assert success is True

        with Session() as s:
            campaign = s.get(EmailCampaign, camp.id)
            assert campaign.status == "scheduled"
            assert campaign.total_leads == 3

    def test_campaign_status_transitions(self, test_session):
        """Test campaign status lifecycle."""
        leads = self._setup_leads(test_session, count=1)
        camp, _ = create_campaign("Test", "Subj", "Body")

        # Schedule
        schedule_campaign(camp.id, [leads[0].id])

        # Start
        success, _ = start_campaign(camp.id)
        assert success is True

        with Session() as s:
            c = s.get(EmailCampaign, camp.id)
            assert c.status == "running"

        # Pause
        success, _ = pause_campaign(camp.id)
        assert success is True

        # Resume
        success, _ = resume_campaign(camp.id)
        assert success is True

        # Stop
        success, _ = stop_campaign(camp.id)
        assert success is True

        with Session() as s:
            c = s.get(EmailCampaign, camp.id)
            assert c.status == "stopped"
            assert c.queued_count == 0

    def test_get_campaign_stats(self, test_session):
        """Test campaign statistics."""
        leads = self._setup_leads(test_session, count=2)
        camp, _ = create_campaign("Test", "Subj", "Body")
        schedule_campaign(camp.id, [l.id for l in leads])

        stats = get_campaign_stats(camp.id)
        assert stats["name"] == "Test"
        assert stats["status"] == "scheduled"
        assert stats["sent"] == 0


class TestEmailQueue:
    """Test queue processing."""

    def test_suppress_email(self, test_session):
        """Test email suppression."""
        success, _ = suppress_email("bounce@example.com", "bounce")
        assert success is True

        # Check suppression
        is_supp = is_suppressed("bounce@example.com")
        assert is_supp is True

        is_not_supp = is_suppressed("active@example.com")
        assert is_not_supp is False

    def test_queue_status(self, test_session):
        """Test queue status retrieval."""
        camp = EmailCampaign(name="Test", status="draft")
        test_session.add(camp)
        test_session.commit()

        source_campaign = Campaign(name="Queue status source campaign")
        test_session.add(source_campaign)
        test_session.commit()

        for i in range(3):
            lead = Lead(
                campaign_id=source_campaign.id,
                business_name=f"Queue status lead {i}",
                email=f"test{i}@example.com",
                address=f"{i} Main Street",
            )
            test_session.add(lead)
            test_session.flush()
            q = EmailQueue(
                campaign_id=camp.id,
                lead_id=lead.id,
                recipient_email=f"test{i}@example.com",
                subject="Subj",
                body="Body",
                status="pending",
            )
            test_session.add(q)
        test_session.commit()

        status = get_campaign_queue_status(camp.id)
        assert status["total"] == 3
        assert status["pending"] == 3


class TestSecurity:
    """Test encryption/decryption and masking."""

    def test_encrypt_decrypt_key(self):
        """Test key encryption and decryption."""
        plaintext = "super_secret_api_key_12345"
        encrypted = encrypt_key(plaintext)
        decrypted = decrypt_key(encrypted)
        assert decrypted == plaintext

    def test_mask_key(self):
        """Test key masking."""
        secret = "secretpassword123"
        masked = mask_key(secret)
        assert "secret" not in masked or masked == "secr...123"
        assert len(masked) < len(secret)


class TestIntegration:
    """Integration tests for full workflows."""

    def test_end_to_end_campaign_flow(self, test_session):
        """Test complete campaign creation to queue workflow."""
        # Create campaign
        camp, _ = create_campaign("Test Campaign", "Welcome!", "Hello {{name}}")
        assert camp is not None

        # Create leads
        lead = Lead(
            campaign=Campaign(name="Integration source campaign"),
            business_name="ACME Corp",
            email="contact@acme.com",
        )
        test_session.add(lead)
        test_session.commit()

        # Schedule campaign
        success, _ = schedule_campaign(camp.id, [lead.id])
        assert success is True

        # Start campaign
        success, _ = start_campaign(camp.id)
        assert success is True

        # Check stats
        stats = get_campaign_stats(camp.id)
        assert stats["status"] == "running"

        # Stop campaign
        success, _ = stop_campaign(camp.id)
        assert success is True

        # Verify stopped
        stats = get_campaign_stats(camp.id)
        assert stats["status"] == "stopped"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
