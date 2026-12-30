"""
Automated follow-up scheduling service with conservative defaults.

Automatically cancels pending follow-ups when:
- A reply is received
- A lead unsubscribes
- A hard bounce is detected
- A campaign is paused
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from backend.automation.automation_models import EmailMessage, FollowUpSchedule
from backend.core.db import Session
from backend.services_tracking.contact_safety import is_do_not_contact_status

DEFAULT_DELAY_DAYS = 3
DEFAULT_MAX_FOLLOWUPS = 2


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def schedule_followup(
    lead_id: int,
    campaign_id: int | None = None,
    delay_days: int = DEFAULT_DELAY_DAYS,
    max_followups: int = DEFAULT_MAX_FOLLOWUPS,
    sequence_number: int = 1,
    reason: str = "No reply received",
    subject: str = "",
    body: str = "",
) -> tuple[bool, int | None, str]:
    """Schedule a follow-up while enforcing the maximum follow-up cap."""
    if max_followups < 1:
        return False, None, "Follow-ups disabled (max_followups < 1)."
    if sequence_number > max_followups:
        return False, None, f"Maximum follow-up count ({max_followups}) reached."
    safe_delay = max(1, int(delay_days))

    with Session() as s:
        existing = s.scalar(
            select(FollowUpSchedule).where(
                FollowUpSchedule.lead_id == lead_id,
                FollowUpSchedule.sequence_number == sequence_number,
                FollowUpSchedule.status.in_(["scheduled", "awaiting_approval"]),
            )
        )
        if existing:
            return False, existing.id, "Follow-up already scheduled for this lead and step."

        item = FollowUpSchedule(
            lead_id=lead_id,
            campaign_id=campaign_id,
            sequence_number=sequence_number,
            max_followups=max_followups,
            delay_days=safe_delay,
            scheduled_for=_utcnow() + timedelta(days=safe_delay),
            status="scheduled",
            reason=reason,
            subject=subject[:500],
            body=body,
        )
        s.add(item)
        s.commit()
        return True, item.id, f"Follow-up #{sequence_number} scheduled in {safe_delay} day(s)."


def cancel_followups_for_lead(lead_id: int, reason: str = "Cancelled") -> int:
    """Cancel all pending follow-ups for a lead. Returns number cancelled."""
    with Session() as s:
        rows = s.scalars(
            select(FollowUpSchedule).where(
                FollowUpSchedule.lead_id == lead_id,
                FollowUpSchedule.status.in_(["scheduled", "awaiting_approval"]),
            )
        ).all()
        count = 0
        for row in rows:
            row.status = "cancelled"
            row.cancelled_reason = reason[:255]
            count += 1
        if count:
            s.commit()
        return count


def get_due_followups(limit: int = 50) -> list[dict]:
    """Return follow-ups whose scheduled time has arrived."""
    now = _utcnow()
    with Session() as s:
        rows = s.scalars(
            select(FollowUpSchedule)
            .where(
                FollowUpSchedule.status == "scheduled",
                FollowUpSchedule.scheduled_for <= now,
            )
            .order_by(FollowUpSchedule.scheduled_for.asc())
            .limit(limit)
        ).all()
        return [
            {
                "id": r.id,
                "lead_id": r.lead_id,
                "campaign_id": r.campaign_id,
                "sequence_number": r.sequence_number,
                "scheduled_for": r.scheduled_for.isoformat(),
                "reason": r.reason,
                "subject": r.subject,
                "status": r.status,
            }
            for r in rows
        ]


def process_due_followups(
    limit: int = 20,
    require_approval: bool = True,
    ai_invoker=None,
) -> dict:
    """
    Process due follow-ups safely:
    - Skip/cancel if lead is suppressed (unsubscribe / hard bounce)
    - Skip/cancel if lead already replied
    - Skip if campaign is paused/stopped
    - Respect active SMTP quota pauses
    - Generate contextual copy with Groq/LangChain
    - Respect manual approval default (`awaiting_approval` when require_approval=True)
    """
    from backend.ai.groq_client import generate_followup_copy
    from backend.automation.automation_models import EmailReply
    from backend.core.db import Lead
    from backend.email.email_models import EmailCampaign, EmailSuppression, SMTPQuotaPause

    now = _utcnow()
    summary = {"processed": 0, "awaiting_approval": 0, "ready_to_send": 0, "cancelled": 0, "skipped_quota": False}

    with Session() as s:
        quota_paused = s.scalar(
            select(SMTPQuotaPause.id).where(SMTPQuotaPause.is_paused.is_(True)).limit(1)
        )
        if quota_paused is not None:
            summary["skipped_quota"] = True
            return summary

        due_rows = s.scalars(
            select(FollowUpSchedule)
            .where(
                FollowUpSchedule.status == "scheduled",
                FollowUpSchedule.scheduled_for <= now,
            )
            .order_by(FollowUpSchedule.scheduled_for.asc())
            .limit(max(1, min(int(limit), 100)))
        ).all()

        for row in due_rows:
            summary["processed"] += 1
            lead = s.get(Lead, row.lead_id)
            if not lead or not (lead.email or "").strip():
                row.status = "cancelled"
                row.cancelled_reason = "Lead missing or has no email"
                summary["cancelled"] += 1
                continue

            if is_do_not_contact_status(lead.status):
                row.status = "cancelled"
                row.cancelled_reason = f"Lead status suppresses outreach ({lead.status})"
                summary["cancelled"] += 1
                continue

            # Campaign pause check
            if row.campaign_id:
                camp = s.get(EmailCampaign, row.campaign_id)
                if camp and camp.status in ("paused", "stopped"):
                    continue

            # Suppression (unsubscribe / hard bounce) check
            sup = s.scalar(
                select(EmailSuppression).where(
                    func.lower(func.trim(EmailSuppression.email))
                    == lead.email.strip().casefold()
                )
            )
            if sup:
                row.status = "cancelled"
                row.cancelled_reason = f"Suppressed ({sup.reason or 'suppressed'})"
                summary["cancelled"] += 1
                continue

            # Reply check (stop after any reply or negative response)
            reply = s.scalar(
                select(EmailReply).where(EmailReply.lead_id == lead.id).limit(1)
            )
            inbound_message = s.scalar(
                select(EmailMessage.id)
                .where(
                    EmailMessage.lead_id == lead.id,
                    EmailMessage.direction == "inbound",
                )
                .limit(1)
            )
            if reply or inbound_message:
                row.status = "cancelled"
                row.cancelled_reason = (
                    f"Reply received ({reply.classification})"
                    if reply
                    else "Reply received (Unified Inbox message)"
                )
                summary["cancelled"] += 1
                continue

            # Generate contextual follow-up copy via Groq/LangChain if empty
            if not row.body:
                history_query = select(EmailMessage).where(
                    EmailMessage.lead_id == lead.id
                )
                if row.campaign_id is not None:
                    history_query = history_query.where(
                        EmailMessage.campaign_id == row.campaign_id
                    )
                history_rows = s.scalars(
                    history_query.order_by(EmailMessage.created_at.asc())
                ).all()
                conversation_history = "\n\n".join(
                    (
                        f"{message.direction.upper()} | "
                        f"From: {message.sender_email} | To: {message.recipient_email} | "
                        f"Subject: {message.subject}\n{message.body}"
                    )
                    for message in history_rows
                )
                ok, parsed, error = generate_followup_copy(
                    business_name=lead.business_name,
                    previous_subject=lead.subject or row.subject or "Following up",
                    sequence_number=row.sequence_number,
                    delay_days=row.delay_days,
                    invoker=ai_invoker,
                    conversation_history=conversation_history,
                )
                if not ok or parsed is None:
                    row.status = "cancelled"
                    row.cancelled_reason = (
                        f"Groq follow-up generation failed: {error or 'invalid response'}"
                    )[:255]
                    summary["cancelled"] += 1
                    continue
                if not parsed.should_send:
                    row.status = "cancelled"
                    row.cancelled_reason = (
                        parsed.reason or "Groq recommended not sending a follow-up."
                    )[:255]
                    summary["cancelled"] += 1
                    continue
                if not parsed.body.strip():
                    row.status = "cancelled"
                    row.cancelled_reason = "Groq returned an empty follow-up body."
                    summary["cancelled"] += 1
                    continue

                row.subject = (parsed.subject or f"Following up: {lead.business_name}")[:500]
                row.body = parsed.body.strip()
                row.reason = (parsed.reason or row.reason)[:255]

            if require_approval:
                row.status = "awaiting_approval"
                summary["awaiting_approval"] += 1
            else:
                # Auto-approve: create EmailQueue item for the follow-up
                from backend.email.email_models import EmailQueue as EmailQueueModel

                # Get or create email campaign for this lead
                email_campaign_id = row.campaign_id
                if not email_campaign_id and lead.campaign_id:
                    existing = s.scalar(
                        select(EmailCampaign.id).where(
                            EmailCampaign.source_campaign_id == lead.campaign_id
                        )
                    )
                    if not existing:
                        from backend.core.db import Campaign
                        campaign = s.get(Campaign, lead.campaign_id)
                        new_campaign = EmailCampaign(
                            name=f"{campaign.name if campaign else 'Lead'} - Follow-ups",
                            source_campaign_id=lead.campaign_id,
                            status="active",
                        )
                        s.add(new_campaign)
                        s.flush()
                        existing = new_campaign.id
                    email_campaign_id = existing

                if email_campaign_id:
                    # Check for existing queue item
                    existing_queue = s.scalar(
                        select(EmailQueueModel.id).where(
                            EmailQueueModel.lead_id == lead.id,
                            EmailQueueModel.campaign_id == email_campaign_id,
                            EmailQueueModel.status.in_(["pending", "processing", "retry_scheduled"]),
                        )
                    )
                    if not existing_queue:
                        queue_item = EmailQueueModel(
                            campaign_id=email_campaign_id,
                            lead_id=lead.id,
                            recipient_email=lead.email,
                            subject=row.subject or f"Following up: {lead.business_name}",
                            body=row.body,
                            status="pending",
                            attempt_count=0,
                            max_attempts=5,
                        )
                        s.add(queue_item)
                    row.status = "sent"
                    row.cancelled_reason = "Queued for delivery"
                summary["ready_to_send"] += 1

        s.commit()

    return summary

