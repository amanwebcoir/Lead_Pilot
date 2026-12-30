import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from backend.core.db import Campaign, Lead, Session
from backend.email.email_models import EmailCampaign, EmailLog, EmailQueue
from backend.email.email_outreach import send_queued_campaign_emails
from backend.email.email_runner import (
    get_email_send_stats,
    resolve_ambiguous_email,
    retry_failed_email,
)


def _create_queue_records(count=1, status="failed"):
    suffix = uuid.uuid4().hex
    with Session() as session:
        source = Campaign(name=f"Runner source {suffix}")
        session.add(source)
        session.flush()
        campaign = EmailCampaign(
            name=f"Runner campaign {suffix}",
            source_campaign_id=source.id,
            status="active",
            total_leads=count,
            queued_count=count if status != "failed" else 0,
            failed_count=count if status == "failed" else 0,
        )
        session.add(campaign)
        session.flush()
        queue_items = []
        leads = []
        for index in range(count):
            lead = Lead(
                campaign_id=source.id,
                business_name=f"Runner lead {suffix}-{index}",
                email=f"{suffix}-{index}@example.com",
                address=f"{index} Runner Road",
            )
            session.add(lead)
            session.flush()
            leads.append(lead)
            queue_items.append(
                EmailQueue(
                    campaign_id=campaign.id,
                    lead_id=lead.id,
                    recipient_email=lead.email,
                    subject="Subject",
                    body="Body",
                    status=status,
                )
            )
        session.add_all(queue_items)
        session.commit()
        ids = {
            "source": source.id,
            "campaign": campaign.id,
            "leads": [lead.id for lead in leads],
            "queues": [item.id for item in queue_items],
        }

    return ids


def _delete_records(ids):
    with Session() as session:
        session.query(EmailLog).filter(EmailLog.queue_id.in_(ids["queues"])).delete(
            synchronize_session=False
        )
        session.query(EmailQueue).filter(EmailQueue.id.in_(ids["queues"])).delete(
            synchronize_session=False
        )
        session.query(EmailCampaign).filter_by(id=ids["campaign"]).delete(
            synchronize_session=False
        )
        session.query(Lead).filter(Lead.id.in_(ids["leads"])).delete(
            synchronize_session=False
        )
        session.query(Campaign).filter_by(id=ids["source"]).delete(
            synchronize_session=False
        )
        session.commit()


def test_manual_retry_requeues_failed_item_once_and_updates_counters():
    ids = _create_queue_records()
    queue_id = ids["queues"][0]
    try:
        barrier = threading.Barrier(3)

        def retry():
            barrier.wait()
            return retry_failed_email(queue_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(retry) for _ in range(2)]
            barrier.wait()
            results = [future.result(timeout=10) for future in futures]

        assert sum(success for success, _ in results) == 1
        with Session() as session:
            queue = session.get(EmailQueue, queue_id)
            campaign = session.get(EmailCampaign, ids["campaign"])
            assert queue.status == "pending"
            assert campaign.failed_count == 0
            assert campaign.queued_count == 1
    finally:
        _delete_records(ids)


def test_global_email_stats_use_queue_rows_and_include_deferred_statuses():
    ids = _create_queue_records(count=2, status="quota_deferred")
    try:
        stats = get_email_send_stats()
        assert "error" not in stats
        assert stats["queue_status"]["quota_deferred"] == 2
        assert stats["total_queued"] >= 2
        assert stats["total_items"] >= 2
    finally:
        _delete_records(ids)


def test_send_all_reports_a_clear_batch_limit_and_remaining_queue(monkeypatch):
    ids = _create_queue_records(count=21, status="pending")
    from backend.email import email_outreach

    def mark_sent(email_data):
        with Session() as session:
            queue = session.get(EmailQueue, email_data["id"])
            queue.status = "sent"
            campaign = session.get(EmailCampaign, queue.campaign_id)
            campaign.sent_count += 1
            campaign.queued_count = max(0, campaign.queued_count - 1)
            session.commit()
        return True, "Mock accepted"

    monkeypatch.setattr(email_outreach, "process_email", mark_sent)
    try:
        first = send_queued_campaign_emails(ids["source"])
        assert first["success"] is True
        assert first["processed"] == 20
        assert first["sent"] == 20
        assert first["remaining"] == 1
        assert first["complete"] is False

        second = send_queued_campaign_emails(ids["source"])
        assert second["processed"] == 1
        assert second["remaining"] == 0
        assert second["complete"] is True
    finally:
        _delete_records(ids)


def test_send_all_does_not_report_success_for_paused_pending_campaign():
    ids = _create_queue_records(status="pending")
    with Session() as session:
        campaign = session.get(EmailCampaign, ids["campaign"])
        campaign.status = "paused"
        session.commit()
    try:
        result = send_queued_campaign_emails(ids["source"])
        assert result["success"] is False
        assert result["processed"] == 0
        assert result["remaining"] == 1
        assert "No eligible queue items" in result["errors"][0]
    finally:
        _delete_records(ids)


def test_outreach_queue_api_exposes_failed_items_for_manual_recovery():
    ids = _create_queue_records(status="failed")
    try:
        import app as app_module

        response = app_module.api_outreach_queue_items(ids["source"])
        assert len(response["items"]) == 1
        item = response["items"][0]
        assert item["id"] == ids["queues"][0]
        assert item["recipient"].endswith("@example.com")
        assert item["status"] == "failed"
        assert item["attempt_count"] == 0
    finally:
        _delete_records(ids)


def test_outreach_send_api_does_not_report_failed_sends_as_success(monkeypatch):
    import app as app_module
    from backend.email import email_outreach

    monkeypatch.setattr(
        email_outreach,
        "send_queued_campaign_emails",
        lambda campaign_id: {
            "success": False,
            "complete": False,
            "processed": 1,
            "sent": 0,
            "failed": 1,
            "remaining": 1,
            "errors": ["Queue item 1 failed."],
        },
    )

    response = app_module.api_outreach_send(123)

    assert response.status_code == 409
    assert b'"success":false' in response.body


def test_ambiguous_delivery_requires_explicit_resolution():
    ids = _create_queue_records(status="outcome_unknown")
    queue_id = ids["queues"][0]
    try:
        success, message = resolve_ambiguous_email(queue_id, "retry_with_duplicate_risk")
        assert success is True
        assert "duplicate-delivery risk" in message
        with Session() as session:
            assert session.get(EmailQueue, queue_id).status == "pending"
            log = session.query(EmailLog).filter_by(queue_id=queue_id).one()
            assert log.status == "manual_retry_authorized"
    finally:
        _delete_records(ids)


def test_email_worker_stops_and_restarts_without_executor_reuse(monkeypatch):
    from backend.email import email_runner

    monkeypatch.setattr(email_runner, "get_pending_emails", lambda batch_size=1: [])
    monkeypatch.setattr(email_runner, "get_retry_emails", lambda batch_size=1: [])

    email_runner.stop_email_worker()
    email_runner.start_email_worker()
    first_thread = email_runner._email_runner_thread
    assert first_thread is not None and first_thread.is_alive()
    email_runner.stop_email_worker()
    assert not first_thread.is_alive()

    email_runner.start_email_worker()
    second_thread = email_runner._email_runner_thread
    assert second_thread is not None and second_thread.is_alive()
    email_runner.stop_email_worker()
    assert not second_thread.is_alive()
