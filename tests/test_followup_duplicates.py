"""
Verification test: process_due_followups should not create duplicates
when called multiple times on the same schedule.
"""
import json
import uuid
from datetime import timedelta

import pytest

from backend.automation.automation_models import EmailMessage, FollowUpSchedule
from backend.core.db import Campaign, Lead, Session
from backend.email.email_queue import _utcnow
from backend.services_tracking.followup_service import process_due_followups


def test_process_due_followups_does_not_duplicate_on_repeated_execution():
    """
    Verify that calling process_due_followups multiple times does not
    create duplicate approval records for the same schedule.
    """
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"Duplicate Test {suffix}")
        session.add(campaign)
        session.flush()
        lead = Lead(
            campaign_id=campaign.id,
            business_name=f"Lead {suffix}",
            email=f"{suffix}@example.test",
            subject="Website review",
        )
        session.add(lead)
        session.flush()
        schedule = FollowUpSchedule(
            lead_id=lead.id,
            sequence_number=1,
            max_followups=2,
            delay_days=3,
            scheduled_for=_utcnow() - timedelta(minutes=1),
            status="scheduled",
            subject="Website review",
        )
        session.add(schedule)
        message = EmailMessage(
            message_id=f"<{suffix}@example.test>",
            lead_id=lead.id,
            direction="outbound",
            sender_email="team@webcoir.com",
            recipient_email=lead.email,
            subject="Website review",
            body="I noticed the mobile viewport is missing.",
            created_at=_utcnow() - timedelta(days=1),
        )
        session.add(message)
        session.commit()
        lead_id, schedule_id, campaign_id = lead.id, schedule.id, campaign.id

    try:
        def invoker(system, prompt):
            return True, json.dumps({
                "should_send": True,
                "subject": "Following up on the website review",
                "body": "Would it be useful to discuss a mobile-friendly update?",
                "reason": "No reply is recorded.",
            })
        
        # First call to process_due_followups
        result1 = process_due_followups(require_approval=True, ai_invoker=invoker)
        assert result1["awaiting_approval"] == 1, f"Expected 1 awaiting_approval, got {result1['awaiting_approval']}"
        
        # Verify schedule status changed
        with Session() as session:
            schedule = session.get(FollowUpSchedule, schedule_id)
            assert schedule.status == "awaiting_approval", f"Expected awaiting_approval, got {schedule.status}"
            all_schedules = session.query(FollowUpSchedule).filter_by(lead_id=lead_id).all()
            assert len(all_schedules) == 1, f"Expected 1 schedule, found {len(all_schedules)}"
        
        # Second call to process_due_followups
        # Should NOT pick up the schedule again since it's already awaiting_approval
        result2 = process_due_followups(require_approval=True, ai_invoker=invoker)
        assert result2["awaiting_approval"] == 0, f"Expected 0 awaiting_approval on second call, got {result2['awaiting_approval']}"
        
        # Verify no duplicates were created
        with Session() as session:
            all_schedules = session.query(FollowUpSchedule).filter_by(lead_id=lead_id).all()
            assert len(all_schedules) == 1, f"Expected 1 schedule after second call, found {len(all_schedules)}"
            assert all_schedules[0].status == "awaiting_approval", f"Schedule status changed to {all_schedules[0].status}"
            
    finally:
        with Session() as session:
            session.query(EmailMessage).filter_by(lead_id=lead_id).delete()
            session.query(FollowUpSchedule).filter_by(lead_id=lead_id).delete()
            session.query(Lead).filter_by(id=lead_id).delete()
            session.query(Campaign).filter_by(id=campaign_id).delete()
            session.commit()


def test_process_due_followups_respects_scheduled_status_filter():
    """
    Verify that process_due_followups only processes schedules with status='scheduled',
    not 'awaiting_approval' or other statuses.
    """
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"Status Filter Test {suffix}")
        session.add(campaign)
        session.flush()
        lead = Lead(
            campaign_id=campaign.id,
            business_name=f"Lead {suffix}",
            email=f"{suffix}@example.test",
        )
        session.add(lead)
        session.flush()
        
        # Create a schedule with awaiting_approval status (simulating already processed)
        schedule_approval = FollowUpSchedule(
            lead_id=lead.id,
            sequence_number=1,
            max_followups=2,
            delay_days=3,
            scheduled_for=_utcnow() - timedelta(minutes=1),
            status="awaiting_approval",
            subject="Already approved",
        )
        session.add(schedule_approval)
        
        # Create another schedule with scheduled status (should be picked up)
        schedule_scheduled = FollowUpSchedule(
            lead_id=lead.id,
            sequence_number=2,
            max_followups=2,
            delay_days=3,
            scheduled_for=_utcnow() - timedelta(minutes=1),
            status="scheduled",
            subject="To be processed",
        )
        session.add(schedule_scheduled)
        
        message = EmailMessage(
            message_id=f"<{suffix}@example.test>",
            lead_id=lead.id,
            direction="outbound",
            sender_email="team@webcoir.com",
            recipient_email=lead.email,
            subject="Website review",
            body="I noticed issues.",
            created_at=_utcnow() - timedelta(days=1),
        )
        session.add(message)
        session.commit()
        lead_id, campaign_id = lead.id, campaign.id
        approval_id = schedule_approval.id
        scheduled_id = schedule_scheduled.id

    try:
        def invoker(system, prompt):
            return True, json.dumps({
                "should_send": True,
                "subject": "Following up",
                "body": "Let's discuss this further.",
                "reason": "No reply recorded.",
            })
        
        result = process_due_followups(require_approval=True, ai_invoker=invoker)
        
        # Only one scheduled item should be processed
        assert result["awaiting_approval"] == 1, f"Expected 1 awaiting_approval, got {result['awaiting_approval']}"
        
        # Verify the awaiting_approval one wasn't touched
        with Session() as session:
            s1 = session.get(FollowUpSchedule, approval_id)
            s2 = session.get(FollowUpSchedule, scheduled_id)
            assert s1.status == "awaiting_approval", f"Schedule 1 status changed: {s1.status}"
            assert s2.status == "awaiting_approval", f"Schedule 2 should be awaiting_approval, got {s2.status}"
            
    finally:
        with Session() as session:
            session.query(EmailMessage).filter_by(lead_id=lead_id).delete()
            session.query(FollowUpSchedule).filter_by(lead_id=lead_id).delete()
            session.query(Lead).filter_by(id=lead_id).delete()
            session.query(Campaign).filter_by(id=campaign_id).delete()
            session.commit()
