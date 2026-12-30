import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from backend.core.db import Base, Campaign, Lead, Session, engine
from backend.email.email_models import (
    EmailCampaign,
    EmailLog,
    EmailQueue,
    EmailSender,
    SMTPQuotaPause,
)
from backend.email.email_queue import (
    _PROCESSING_LOCK_TIMEOUT,
    _utcnow,
    get_pending_emails,
    get_retry_emails,
    _mark_send_started,
    process_email,
)
from backend.email.email_campaign import stop_campaign
from backend.email.email_sender import resume_smtp_quota_pause

Base.metadata.create_all(engine)


@pytest.fixture
def queue_item():
    suffix = uuid.uuid4().hex
    with Session() as session:
        source_campaign = Campaign(name=f"Claim Source {suffix}")
        session.add(source_campaign)
        session.flush()
        lead = Lead(
            campaign_id=source_campaign.id,
            business_name=f"Claim Lead {suffix}",
            email=f"{suffix}@example.test",
        )
        session.add(lead)
        email_campaign = EmailCampaign(
            name=f"Claim Campaign {suffix}",
            status="running",
            total_leads=1,
            queued_count=1,
        )
        session.add(email_campaign)
        session.flush()
        queue = EmailQueue(
            campaign_id=email_campaign.id,
            lead_id=lead.id,
            recipient_email=lead.email,
            subject="Atomic claim test",
            body="Mock only",
        )
        session.add(queue)
        session.commit()
        item = {
            "id": queue.id,
            "campaign_id": email_campaign.id,
            "lead_id": lead.id,
            "recipient_email": queue.recipient_email,
            "subject": queue.subject,
            "body": queue.body,
            "attempt_count": queue.attempt_count,
            "max_attempts": queue.max_attempts,
        }
        queue_id = queue.id
        email_campaign_id = email_campaign.id
        lead_id = lead.id
        source_campaign_id = source_campaign.id

    yield item

    with Session() as session:
        session.query(EmailLog).filter_by(campaign_id=email_campaign_id).delete(
            synchronize_session=False
        )
        session.query(EmailQueue).filter_by(id=queue_id).delete(synchronize_session=False)
        session.query(EmailCampaign).filter_by(id=email_campaign_id).delete(
            synchronize_session=False
        )
        session.query(EmailSender).delete(synchronize_session=False)
        session.query(SMTPQuotaPause).delete(synchronize_session=False)
        session.query(Lead).filter_by(id=lead_id).delete(synchronize_session=False)
        session.query(Campaign).filter_by(id=source_campaign_id).delete(
            synchronize_session=False
        )
        session.commit()


def test_concurrent_workers_cannot_claim_the_same_pending_item(queue_item):
    barrier = threading.Barrier(3)

    def claim():
        barrier.wait()
        return get_pending_emails(batch_size=1)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(claim) for _ in range(2)]
        barrier.wait()
        results = [future.result(timeout=10) for future in futures]

    claimed = [item for batch in results for item in batch]
    assert len(claimed) == 1
    assert claimed[0]["id"] == queue_item["id"]
    assert claimed[0]["claim_token"]


def test_expired_processing_claim_can_be_recovered(queue_item):
    first_claim = get_pending_emails(batch_size=1)[0]
    with Session() as session:
        queue = session.get(EmailQueue, queue_item["id"])
        queue.claimed_at = _utcnow() - _PROCESSING_LOCK_TIMEOUT - timedelta(seconds=1)
        session.commit()

    recovered = get_pending_emails(batch_size=1)

    assert len(recovered) == 1
    assert recovered[0]["id"] == queue_item["id"]
    assert recovered[0]["claim_token"] != first_claim["claim_token"]
    assert recovered[0]["claimed_from_status"] == "pending"


def test_retry_claims_are_atomic_and_do_not_claim_pending_items(queue_item):
    with Session() as session:
        queue = session.get(EmailQueue, queue_item["id"])
        queue.status = "retry_scheduled"
        queue.retry_at = _utcnow() - timedelta(seconds=1)
        session.commit()

    claimed = get_retry_emails(batch_size=1)

    assert len(claimed) == 1
    assert claimed[0]["id"] == queue_item["id"]
    assert claimed[0]["claimed_from_status"] == "retry_scheduled"
    assert get_pending_emails(batch_size=1) == []


def test_concurrent_process_calls_send_only_once(queue_item, monkeypatch):
    from backend.email import email_sender

    monkeypatch.setenv("SMTP_ENV_ENABLED", "true")
    monkeypatch.setenv("SMTP_ENV_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_ENV_PORT", "587")
    monkeypatch.setenv("SMTP_ENV_ENCRYPTION_TYPE", "starttls")
    monkeypatch.setenv("SMTP_ENV_USERNAME", "queue-test@example.com")
    monkeypatch.setenv("SMTP_ENV_PASSWORD", "dummy-queue-password")
    monkeypatch.setenv("SMTP_ENV_SENDER_EMAIL", "queue-test@example.com")
    monkeypatch.setattr(email_sender, "_environment_sender_cache", None)

    send_started = threading.Event()
    allow_send_to_finish = threading.Event()
    barrier = threading.Barrier(3)
    send_calls = []

    def mocked_send(*args, **kwargs):
        send_calls.append(True)
        send_started.set()
        assert allow_send_to_finish.wait(timeout=5)
        return True, "SMTP accepted"

    monkeypatch.setattr(email_sender, "test_smtp_connection", lambda *args: (True, ""))
    monkeypatch.setattr(email_sender, "send_smtp_email", mocked_send)

    def process_copy():
        barrier.wait()
        return process_email(dict(queue_item))

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(process_copy) for _ in range(2)]
        barrier.wait()
        assert send_started.wait(timeout=5)
        allow_send_to_finish.set()
        results = [future.result(timeout=10) for future in futures]

    assert sum(success for success, _ in results) == 1
    assert send_started.is_set()
    assert len(send_calls) == 1
    with Session() as session:
        queue = session.get(EmailQueue, queue_item["id"])
        assert queue.status == "sent"
        assert queue.attempt_count == 1


def _create_database_sender():
    from backend.core.security import encrypt_key

    with Session() as session:
        sender = EmailSender(
            smtp_host="smtp.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="database-sender@example.com",
            encrypted_password=encrypt_key("dummy-database-password"),
            sender_email="database-sender@example.com",
            health_status="healthy",
            enabled=True,
            production_active=True,
        )
        session.add(sender)
        session.commit()
        return sender.id


def test_database_sender_authentication_failure_marks_sender_invalid(
    queue_item, monkeypatch
):
    from backend.email import email_queue, email_sender

    sender_id = _create_database_sender()
    with Session() as session:
        sender = session.get(EmailSender, sender_id)
    monkeypatch.setattr(email_queue, "get_next_eligible_sender", lambda: (sender, ""))
    monkeypatch.setattr(
        email_sender,
        "send_smtp_email",
        lambda **kwargs: (
            False,
            "SMTP authentication failed; check the configured username and password.",
        ),
    )

    success, message = process_email(queue_item)

    assert success is False
    assert "Permanent credential failure" in message
    with Session() as session:
        assert session.get(EmailQueue, queue_item["id"]).status == "failed"
        assert session.get(EmailSender, sender_id).health_status == "credentials_invalid"
        log = session.query(EmailLog).filter_by(campaign_id=queue_item["campaign_id"]).one()
        assert log.sender_id == sender_id


def test_database_sender_network_failure_retries_without_invalidating_credentials(
    queue_item, monkeypatch
):
    from backend.email import email_queue, email_sender

    sender_id = _create_database_sender()
    with Session() as session:
        sender = session.get(EmailSender, sender_id)
    monkeypatch.setattr(email_queue, "get_next_eligible_sender", lambda: (sender, ""))
    monkeypatch.setattr(
        email_sender,
        "send_smtp_email",
        lambda **kwargs: (False, "Send failed: Connection timed out"),
    )

    success, _ = process_email(queue_item)

    assert success is False
    with Session() as session:
        queue = session.get(EmailQueue, queue_item["id"])
        sender = session.get(EmailSender, sender_id)
        assert queue.status == "retry_scheduled"
        assert queue.attempt_count == 1
        assert sender.health_status == "healthy"
        assert sender.total_failed == 1


def test_paused_or_stopped_campaigns_are_not_claimed(queue_item):
    with Session() as session:
        campaign = session.get(EmailCampaign, queue_item["campaign_id"])
        campaign.status = "paused"
        session.commit()

    assert get_pending_emails(batch_size=1) == []
    success, message = process_email(dict(queue_item))
    assert success is False
    assert "already claimed or unavailable" in message

    with Session() as session:
        queue = session.get(EmailQueue, queue_item["id"])
        assert queue.status == "pending"
        campaign = session.get(EmailCampaign, queue_item["campaign_id"])
        campaign.status = "stopped"
        session.commit()
    assert get_pending_emails(batch_size=1) == []


def test_pause_after_claim_prevents_smtp_start(queue_item, monkeypatch):
    from backend.email import email_queue

    claimed = get_pending_emails(batch_size=1)[0]
    with Session() as session:
        campaign = session.get(EmailCampaign, queue_item["campaign_id"])
        campaign.status = "paused"
        session.commit()
    monkeypatch.setattr(
        email_queue,
        "get_next_eligible_sender",
        lambda: (_ for _ in ()).throw(AssertionError("SMTP sender must not be selected")),
    )

    success, message = process_email(claimed)

    assert success is False
    assert "not active" in message
    with Session() as session:
        queue = session.get(EmailQueue, queue_item["id"])
        assert queue.status == "pending"
        assert queue.claim_token is None


def test_stop_preserves_an_inflight_smtp_claim_until_result(queue_item, monkeypatch):
    from backend.email import email_queue

    sender = EmailSender(
        smtp_host="smtp.example.com",
        smtp_port=587,
        encryption_type="starttls",
        username="mock@example.com",
        encrypted_password="unused",
        sender_email="mock@example.com",
        health_status="healthy",
    )
    monkeypatch.setattr(email_queue, "get_next_eligible_sender", lambda: (sender, ""))
    entered_send = threading.Event()
    finish_send = threading.Event()

    def mocked_send(*args):
        entered_send.set()
        assert finish_send.wait(timeout=5)
        return True, "SMTP accepted"

    monkeypatch.setattr(email_queue, "send_email_via_sender", mocked_send)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(process_email, dict(queue_item))
        assert entered_send.wait(timeout=5)
        assert stop_campaign(queue_item["campaign_id"])[0] is True
        with Session() as session:
            queue = session.get(EmailQueue, queue_item["id"])
            assert queue.status == "processing"
            assert queue.send_started_at is not None
        finish_send.set()
        assert future.result(timeout=10)[0] is True

    with Session() as session:
        assert session.get(EmailQueue, queue_item["id"]).status == "sent"


def test_quota_response_pauses_delivery_and_defers_without_retry(queue_item, monkeypatch):
    from backend.email import email_queue

    sender = EmailSender(
        smtp_host="smtp.example.com",
        smtp_port=587,
        encryption_type="starttls",
        username="env@example.com",
        encrypted_password="encrypted-dummy",
        sender_email="env@example.com",
    )
    monkeypatch.setattr(email_queue, "get_next_eligible_sender", lambda: (sender, ""))
    monkeypatch.setattr(
        email_queue,
        "send_email_via_sender",
        lambda *args: (False, "SMTP daily sending quota exceeded (550 5.4.5)."),
    )

    success, message = process_email(dict(queue_item))

    assert success is False
    assert "paused" in message
    with Session() as session:
        queue = session.get(EmailQueue, queue_item["id"])
        pause = session.query(SMTPQuotaPause).filter_by(is_paused=True).one()
        assert queue.status == "quota_deferred"
        assert queue.attempt_count == 0
        assert pause.sender_kind == "environment"
        assert pause.sender_key.startswith("env:")
        assert not hasattr(pause, "encrypted_password")

    from backend.email import email_sender

    monkeypatch.setattr(
        email_sender,
        "_get_environment_sender",
        lambda: (_ for _ in ()).throw(AssertionError("Quota pause must prevent fallback")),
    )
    selected, pause_message = email_sender.get_next_eligible_sender()
    assert selected is None
    assert "paused" in pause_message

    assert resume_smtp_quota_pause(pause.id)[0] is True
    with Session() as session:
        assert session.get(EmailQueue, queue_item["id"]).status == "pending"


def test_send_started_expiry_becomes_unknown_not_retry(queue_item):
    claimed = get_pending_emails(batch_size=1)[0]
    assert _mark_send_started(queue_item["id"], claimed["claim_token"])
    with Session() as session:
        queue = session.get(EmailQueue, queue_item["id"])
        queue.claimed_at = _utcnow() - _PROCESSING_LOCK_TIMEOUT - timedelta(seconds=1)
        session.commit()

    assert get_pending_emails(batch_size=1) == []
    with Session() as session:
        queue = session.get(EmailQueue, queue_item["id"])
        log = session.query(EmailLog).filter_by(queue_id=queue_item["id"]).one()
        assert queue.status == "outcome_unknown"
        assert log.status == "outcome_unknown"
