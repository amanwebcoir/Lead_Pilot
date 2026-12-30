"""Tests for the Unified Email Management System database foundation (Phase 1)."""

import uuid

from backend.core.db import Base, Campaign, Lead, Session, engine
from backend.email.email_models import EmailCampaign, EmailSender
from backend.core.security import encrypt_key
from backend.automation.automation_models import (
    EmailMessage,
    EmailThread,
    DeliveryEvent,
    EmailReply,
    InboxSyncState,
    FollowUpSchedule,
)

Base.metadata.create_all(engine)


def test_email_sender_has_imap_fields():
    sender = EmailSender(
        smtp_host="smtp.example.com",
        smtp_port=587,
        encryption_type="starttls",
        username="user@example.com",
        encrypted_password=encrypt_key("secret"),
        sender_email="user@example.com",
        imap_host="imap.example.com",
        imap_port=993,
        imap_username="user@example.com",
        imap_encrypted_password=encrypt_key("imap-secret"),
        imap_enabled=True,
    )
    with Session() as session:
        session.add(sender)
        session.commit()
        loaded = session.get(EmailSender, sender.id)
        assert loaded.imap_host == "imap.example.com"
        assert loaded.imap_port == 993
        assert loaded.imap_username == "user@example.com"
        assert loaded.imap_enabled is True
        assert loaded.last_imap_sync_at is None


def test_email_message_tracks_sender_account_and_campaign_and_lead():
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"Unified Test Campaign {suffix}")
        session.add(campaign)
        session.flush()
        email_campaign = EmailCampaign(name=f"Email Test Campaign {suffix}", source_campaign_id=campaign.id)
        session.add(email_campaign)
        session.flush()
        lead = Lead(campaign_id=campaign.id, business_name=f"Lead {suffix}", email=f"{suffix}@example.com")
        session.add(lead)
        session.flush()
        sender = EmailSender(
            smtp_host="smtp.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username="sender@example.com",
            encrypted_password=encrypt_key("secret"),
            sender_email="sender@example.com",
            health_status="healthy",
            production_active=True,
        )
        session.add(sender)
        session.flush()
        session.commit()

        message = EmailMessage(
            message_id=f"<msg-{suffix}@example.com>",
            direction="outbound",
            sender_email="sender@example.com",
            recipient_email=f"{suffix}@example.com",
            subject="Hello",
            body="Body",
            sender_account_id=sender.id,
            sender_account_email="sender@example.com",
            campaign_id=email_campaign.id,
            lead_id=lead.id,
            delivery_status="smtp_accepted",
            smtp_response="250 OK",
        )
        session.add(message)
        session.commit()
        message_id = message.id

    with Session() as session:
        loaded = session.get(EmailMessage, message_id)
        assert loaded.sender_account_id is not None
        assert loaded.sender_account_email == "sender@example.com"
        assert loaded.campaign_id is not None
        assert loaded.lead_id is not None
        assert loaded.delivery_status == "smtp_accepted"
        assert loaded.smtp_response == "250 OK"
        assert loaded.reply_status == "none"
        assert loaded.followup_status == "none"


def test_email_thread_and_delivery_event_created():
    suffix = uuid.uuid4().hex
    with Session() as session:
        thread = EmailThread(subject=f"Re: Hello {suffix}")
        session.add(thread)
        session.flush()
        thread_id = thread.id
        message = EmailMessage(
            message_id=f"<thread-{suffix}@example.com>",
            direction="inbound",
            sender_email=f"lead-{suffix}@example.com",
            recipient_email="sender@example.com",
            subject=f"Re: Hello {suffix}",
            body="Reply",
            thread_id=thread_id,
            delivery_status="unknown",
        )
        session.add(message)
        session.add(
            DeliveryEvent(message_id=message.message_id, event_type="delivered", provider="smtp")
        )
        session.commit()

    with Session() as session:
        loaded = session.get(EmailThread, thread_id)
        assert loaded.message_count == 0  # not auto-incremented here
        events = session.query(DeliveryEvent).filter_by(message_id=message.message_id).all()
        assert len(events) == 1
        assert events[0].event_type == "delivered"


def test_inbox_sync_state_and_followup_schedule_created():
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"Inbox Sync Test {suffix}")
        session.add(campaign)
        session.flush()
        email_campaign = EmailCampaign(name=f"Email Inbox Sync {suffix}", source_campaign_id=campaign.id)
        session.add(email_campaign)
        session.flush()
        lead = Lead(campaign_id=campaign.id, business_name=f"Sync Lead {suffix}", email=f"{suffix}@example.com")
        session.add(lead)
        session.flush()
        lead_id = lead.id
        campaign_id = email_campaign.id
        sync_id = None
        followup_id = None

        sync = InboxSyncState(account_key=f"imap@example.com-{suffix}", last_uid="12345")
        session.add(sync)
        followup = FollowUpSchedule(
            lead_id=lead_id,
            campaign_id=campaign_id,
            sequence_number=1,
            max_followups=2,
            delay_days=3,
            scheduled_for=__import__("datetime").datetime.utcnow(),
            status="scheduled",
        )
        session.add(followup)
        session.commit()
        sync_id = sync.id
        followup_id = followup.id

    try:
        with Session() as session:
            loaded = session.get(InboxSyncState, sync_id)
            assert loaded.account_key.endswith(suffix)
            assert loaded.last_uid == "12345"
            followups = session.query(FollowUpSchedule).filter_by(lead_id=lead_id).all()
            assert len(followups) == 1
            assert followups[0].status == "scheduled"
    finally:
        with Session() as session:
            if followup_id:
                f = session.get(FollowUpSchedule, followup_id)
                if f:
                    session.delete(f)
            if sync_id:
                s = session.get(InboxSyncState, sync_id)
                if s:
                    session.delete(s)
            session.query(Lead).filter_by(id=lead_id).delete()
            session.query(EmailCampaign).filter_by(id=campaign_id).delete()
            session.query(Campaign).filter(Campaign.name.like(f"Inbox Sync Test%")).delete()
            session.commit()


def test_email_reply_unique_message_id():
    from sqlalchemy.exc import IntegrityError

    suffix = uuid.uuid4().hex
    with Session() as session:
        reply = EmailReply(
            message_id=f"<reply-{suffix}@example.com>",
            original_message_id=f"<orig-{suffix}@example.com>",
            sender_email=f"lead-{suffix}@example.com",
            subject="Re: Hello",
            body_snippet="Thanks",
        )
        session.add(reply)
        session.commit()

    with Session() as session:
        duplicate = EmailReply(
            message_id=f"<reply-{suffix}@example.com>",
            original_message_id=f"<orig-{suffix}@example.com>",
            sender_email=f"lead-{suffix}@example.com",
            subject="Re: Hello",
            body_snippet="Duplicate",
        )
        session.add(duplicate)
        try:
            session.commit()
            raise AssertionError("Expected IntegrityError for duplicate message_id")
        except IntegrityError:
            session.rollback()
