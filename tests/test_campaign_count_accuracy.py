import uuid
import threading
from concurrent.futures import ThreadPoolExecutor

from backend.core.db import Base, Campaign, Lead, Session, engine
from backend.email.email_campaign import create_campaign, get_campaign_stats, schedule_campaign
from backend.email.email_models import EmailCampaign, EmailQueue
from backend.email.email_outreach import create_email_campaign_from_leads, get_campaign_email_stats

Base.metadata.create_all(engine)


def _create_leads():
    suffix = uuid.uuid4().hex
    with Session() as session:
        source = Campaign(name=f"Count source {suffix}")
        session.add(source)
        session.flush()
        leads = [
            Lead(campaign_id=source.id, business_name=f"Has email {suffix}", email=f"{suffix}@example.test"),
            Lead(campaign_id=source.id, business_name=f"No email one {suffix}", email=""),
            Lead(campaign_id=source.id, business_name=f"No email two {suffix}", email=""),
        ]
        session.add_all(leads)
        session.commit()
        result = source.id, [lead.id for lead in leads]
    return suffix, result


def _cleanup(source_id, lead_ids, email_campaign_id=None):
    with Session() as session:
        if email_campaign_id is not None:
            session.query(EmailQueue).filter_by(campaign_id=email_campaign_id).delete(
                synchronize_session=False
            )
            session.query(EmailCampaign).filter_by(id=email_campaign_id).delete(
                synchronize_session=False
            )
        session.query(Lead).filter(Lead.id.in_(lead_ids)).delete(synchronize_session=False)
        session.query(Campaign).filter_by(id=source_id).delete(synchronize_session=False)
        session.commit()


def test_scheduled_queued_count_matches_created_queue_rows():
    _, (source_id, lead_ids) = _create_leads()
    campaign, error = create_campaign(f"Scheduled count {uuid.uuid4().hex}", "Subject", "Body")
    assert error == ""
    try:
        requested = [lead_ids[0], lead_ids[0], lead_ids[1], 999999999]
        assert schedule_campaign(campaign.id, requested) == (True, "")

        with Session() as session:
            queue_rows = session.query(EmailQueue).filter_by(campaign_id=campaign.id).count()
        stats = get_campaign_stats(campaign.id)

        assert queue_rows == 1
        assert stats["queued"] == queue_rows
        assert stats["total_leads"] == 3
        assert stats["without_email"] == 1
        assert stats["skipped"] == 1
    finally:
        with Session() as session:
            session.query(EmailQueue).filter_by(campaign_id=campaign.id).delete(
                synchronize_session=False
            )
            session.query(EmailCampaign).filter_by(id=campaign.id).delete(
                synchronize_session=False
            )
            session.commit()
        _cleanup(source_id, lead_ids)


def test_outreach_stats_report_queued_skipped_and_source_leads_without_email():
    _, (source_id, lead_ids) = _create_leads()
    try:
        ok, queued, error = create_email_campaign_from_leads(
            "Outreach Count Test",
            source_id,
            [
                {"lead_id": lead_ids[0], "subject": "One", "body": "Body"},
                {"lead_id": lead_ids[0], "subject": "Duplicate", "body": "Body"},
                {"lead_id": lead_ids[1], "subject": "No recipient", "body": "Body"},
                {"lead_id": 999999999, "subject": "Invalid lead", "body": "Body"},
            ],
        )
        assert ok is True
        assert queued == 1
        assert error == ""

        with Session() as session:
            email_campaign = session.query(EmailCampaign).filter_by(
                source_campaign_id=source_id
            ).one()
            email_campaign_id = email_campaign.id
            queue_rows = session.query(EmailQueue).filter_by(
                campaign_id=email_campaign_id
            ).count()

        stats = get_campaign_email_stats(source_id)

        assert queue_rows == 1
        assert stats["queued"] == queue_rows
        assert stats["total_leads"] == 3
        assert stats["without_email"] == 2
        assert stats["skipped"] == 2
    finally:
        with Session() as session:
            campaign = session.query(EmailCampaign).filter_by(
                source_campaign_id=source_id
            ).first()
            email_campaign_id = campaign.id if campaign else None
        _cleanup(source_id, lead_ids, email_campaign_id)


def test_outreach_without_email_stats_work_before_queue_campaign_exists():
    _, (source_id, lead_ids) = _create_leads()
    try:
        stats = get_campaign_email_stats(source_id)

        assert stats["total_leads"] == 3
        assert stats["without_email"] == 2
        assert stats["queued"] == 0
    finally:
        _cleanup(source_id, lead_ids)


def test_concurrent_campaign_scheduling_creates_one_queue_record():
    _, (source_id, lead_ids) = _create_leads()
    campaign, error = create_campaign(f"Concurrent schedule {uuid.uuid4().hex}", "Subject", "Body")
    assert error == ""
    barrier = threading.Barrier(3)

    def schedule():
        barrier.wait()
        return schedule_campaign(campaign.id, [lead_ids[0]])

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(schedule) for _ in range(2)]
            barrier.wait()
            results = [future.result(timeout=15) for future in futures]

        assert sum(success for success, _ in results) == 1
        with Session() as session:
            rows = session.query(EmailQueue).filter_by(campaign_id=campaign.id).all()
            assert len(rows) == 1
    finally:
        with Session() as session:
            session.query(EmailQueue).filter_by(campaign_id=campaign.id).delete(
                synchronize_session=False
            )
            session.query(EmailCampaign).filter_by(id=campaign.id).delete(
                synchronize_session=False
            )
            session.commit()
        _cleanup(source_id, lead_ids)
