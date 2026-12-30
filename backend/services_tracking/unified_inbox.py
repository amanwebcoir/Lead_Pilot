"""
Unified Gmail-like Email Inbox service for managing up to ~100 email accounts.

Provides:
- Account listing with per-account unread/sent/reply/bounced counts
- Filtered message listing (all, inbox, sent, replies, unread, bounced, followups)
- Full conversation thread retrieval
- Outbound message recording tied to sender account, campaign, and lead
- Inbound reply matching, deduplication, Groq AI classification, and auto-cancellation
- Delivery / bounce event recording with suppression on hard bounce
- Honest spam/reputation visibility note (never fabricates inbox/spam placement)
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import func, or_, select

from backend.ai.groq_client import classify_reply
from backend.automation.automation_models import (
    DeliveryEvent,
    EmailMessage,
    EmailReply,
    EmailThread,
    FollowUpSchedule,
)
from backend.core.db import Lead, Session
from backend.email.email_models import EmailSender, EmailSuppression
from backend.services_tracking.followup_service import cancel_followups_for_lead
from backend.services_tracking.contact_safety import suppress_contact_if_needed

VALID_DELIVERY_STATUSES = frozenset({
    "smtp_accepted",
    "delivered",
    "bounced",
    "deferred",
    "failed",
    "unknown",
})

SPAM_VISIBILITY_NOTE = (
    "Individual Inbox vs. Spam folder placement cannot be verified by SMTP alone. "
    "Only provider-supplied delivery, bounce, and reputation events are shown."
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _normalize_sentiment(category: str) -> str:
    """Map detailed Groq classification to positive/negative/neutral/question."""
    low = (category or "").lower()
    if any(k in low for k in ("interested", "positive", "meeting")):
        return "positive"
    if any(k in low for k in ("not interested", "negative", "unsubscribe")):
        return "negative"
    if "question" in low or "unclear" in low:
        return "question"
    return "neutral"


def record_outbound_message(
    message_id: str,
    sender_account_id: int | None,
    sender_account_email: str,
    recipient_email: str,
    subject: str,
    body: str,
    campaign_id: int | None = None,
    lead_id: int | None = None,
    delivery_status: str = "smtp_accepted",
    smtp_response: str = "",
) -> int:
    """Record an outbound email inside a thread with full account/campaign/lead links."""
    status = delivery_status if delivery_status in VALID_DELIVERY_STATUSES else "unknown"
    clean_mid = (message_id or "").strip()
    now = _utcnow()

    with Session() as s:
        existing = s.scalar(select(EmailMessage).where(EmailMessage.message_id == clean_mid))
        if existing:
            return existing.id

        thread = EmailThread(
            subject=(subject or "")[:500],
            participant_emails=f"{sender_account_email},{recipient_email}".strip(","),
            last_message_at=now,
            message_count=1,
            has_unread=False,
            has_reply=False,
            campaign_id=campaign_id,
            lead_id=lead_id,
            sender_account_id=sender_account_id,
        )
        s.add(thread)
        s.flush()

        msg = EmailMessage(
            message_id=clean_mid,
            thread_id=thread.id,
            direction="outbound",
            sender_email=(sender_account_email or "").strip().lower(),
            recipient_email=(recipient_email or "").strip().lower(),
            subject=(subject or "")[:500],
            body=body or "",
            sender_account_id=sender_account_id,
            sender_account_email=(sender_account_email or "").strip().lower(),
            campaign_id=campaign_id,
            lead_id=lead_id,
            delivery_status=status,
            smtp_response=smtp_response or "",
            is_read=True,
        )
        s.add(msg)
        s.flush()

        s.add(
            DeliveryEvent(
                message_id=clean_mid,
                event_type=status,
                provider="smtp",
                detail=(smtp_response or "")[:500],
            )
        )
        s.commit()
        return msg.id


def record_inbound_reply_message(
    message_id: str,
    sender_email: str,
    recipient_email: str,
    subject: str,
    body: str,
    in_reply_to: str = "",
    sender_account_id: int | None = None,
    classifier_invoker: Callable[[str, str], tuple[bool, str]] | None = None,
) -> dict:
    """
    Sync an incoming reply into Unified Inbox:
    - Deduplicate by message_id
    - Match to original outbound thread (via in_reply_to) or Lead email
    - Classify via Groq/LangChain
    - Cancel pending follow-ups on reply or negative response
    """
    clean_mid = (message_id or "").strip()
    clean_sender = (sender_email or "").strip().lower()
    clean_recipient = (recipient_email or "").strip().lower()
    now = _utcnow()

    with Session() as s:
        existing = s.scalar(select(EmailMessage).where(EmailMessage.message_id == clean_mid))
        if existing:
            return {"created": False, "message_id": existing.id, "duplicate": True}

        parent = None
        if in_reply_to:
            parent = s.scalar(
                select(EmailMessage).where(EmailMessage.message_id == in_reply_to.strip())
            )

        lead = None
        if parent and parent.lead_id:
            lead = s.get(Lead, parent.lead_id)
        elif clean_sender:
            lead = s.scalar(
                select(Lead).where(func.lower(func.trim(Lead.email)) == clean_sender).limit(1)
            )

        thread_id = parent.thread_id if parent else None
        campaign_id = parent.campaign_id if parent else None
        account_id = sender_account_id or (parent.sender_account_id if parent else None)

        if thread_id is None:
            thread = EmailThread(
                subject=(subject or "")[:500],
                participant_emails=f"{clean_sender},{clean_recipient}".strip(","),
                last_message_at=now,
                message_count=1,
                has_unread=True,
                has_reply=True,
                campaign_id=campaign_id,
                lead_id=lead.id if lead else None,
                sender_account_id=account_id,
            )
            s.add(thread)
            s.flush()
            thread_id = thread.id
        else:
            thread = s.get(EmailThread, thread_id)
            if thread:
                thread.last_message_at = now
                thread.message_count = (thread.message_count or 0) + 1
                thread.has_unread = True
                thread.has_reply = True

        classification = "Unclear"
        sentiment = "neutral"
        confidence = 0
        summary = ""
        recommended_action = "Review reply manually."

        ok, parsed, _err = classify_reply(
            subject=subject,
            sender_email=clean_sender,
            body=body,
            invoker=classifier_invoker,
        )
        if ok and parsed is not None:
            classification = parsed.category
            sentiment = _normalize_sentiment(classification)
            confidence = parsed.confidence
            summary = parsed.summary
            recommended_action = parsed.recommended_action

        if parent:
            parent.reply_status = sentiment
            parent.followup_status = "cancelled"

        msg = EmailMessage(
            message_id=clean_mid,
            thread_id=thread_id,
            direction="inbound",
            sender_email=clean_sender,
            recipient_email=clean_recipient,
            subject=(subject or "")[:500],
            body=body or "",
            sender_account_id=account_id,
            sender_account_email=clean_recipient,
            campaign_id=campaign_id,
            lead_id=lead.id if lead else None,
            in_reply_to=(in_reply_to or "").strip(),
            delivery_status="delivered",
            reply_status=sentiment,
            is_read=False,
        )
        s.add(msg)

        existing_reply = s.scalar(select(EmailReply).where(EmailReply.message_id == clean_mid))
        if not existing_reply:
            s.add(
                EmailReply(
                    lead_id=lead.id if lead else None,
                    campaign_id=campaign_id,
                    message_id=clean_mid,
                    original_message_id=(in_reply_to or "").strip(),
                    in_reply_to=(in_reply_to or "").strip(),
                    sender_email=clean_sender,
                    subject=(subject or "")[:500],
                    body_snippet=(body or "")[:4000],
                    classification=classification,
                    confidence=confidence,
                    summary=summary,
                    recommended_action=recommended_action,
                    received_at=now,
                )
            )
        suppress_contact_if_needed(s, clean_sender, classification, body)
        s.commit()
        created_id = msg.id
        matched_lead_id = lead.id if lead else None

    cancelled = 0
    if matched_lead_id is not None:
        cancelled = cancel_followups_for_lead(
            lead_id=matched_lead_id,
            reason=f"Reply received ({sentiment}: {classification})",
        )

    return {
        "created": True,
        "message_id": created_id,
        "thread_id": thread_id,
        "lead_id": matched_lead_id,
        "campaign_id": campaign_id,
        "classification": classification,
        "sentiment": sentiment,
        "followups_cancelled": cancelled,
    }


def record_delivery_event(
    message_id: str,
    event_type: str,
    provider: str = "smtp",
    detail: str = "",
) -> dict:
    """
    Record a delivery/bounce/defer event.
    On hard bounce: mark message bounced, suppress recipient, and cancel follow-ups.
    """
    clean_mid = (message_id or "").strip()
    ev = (event_type or "").strip().lower()
    if ev not in VALID_DELIVERY_STATUSES:
        ev = "unknown"
    now = _utcnow()

    with Session() as s:
        s.add(
            DeliveryEvent(
                message_id=clean_mid,
                event_type=ev,
                provider=provider or "smtp",
                detail=(detail or "")[:1000],
            )
        )
        msg = s.scalar(select(EmailMessage).where(EmailMessage.message_id == clean_mid))
        lead_id = None
        if msg:
            msg.delivery_status = ev
            lead_id = msg.lead_id
            if ev == "delivered":
                msg.delivered_at = now
            elif ev == "bounced":
                msg.bounced_at = now
                msg.bounce_reason = (detail or "")[:1000]
                if msg.recipient_email:
                    sup = s.scalar(
                        select(EmailSuppression).where(
                            EmailSuppression.email == msg.recipient_email.lower()
                        )
                    )
                    if not sup:
                        s.add(
                            EmailSuppression(
                                email=msg.recipient_email.lower(),
                                reason="hard_bounce",
                            )
                        )
        s.commit()

    cancelled = 0
    if ev == "bounced" and lead_id is not None:
        cancelled = cancel_followups_for_lead(lead_id=lead_id, reason="Hard bounce detected")

    return {"ok": True, "message_id": clean_mid, "event_type": ev, "followups_cancelled": cancelled}


def list_accounts_summary() -> list[dict]:
    """Return all configured email accounts with Inbox/Sent/Unread/Reply counts."""
    with Session() as s:
        senders = s.scalars(select(EmailSender).order_by(EmailSender.priority.asc(), EmailSender.id.asc())).all()
        result = []
        for snd in senders:
            unread = s.scalar(
                select(func.count(EmailMessage.id)).where(
                    EmailMessage.sender_account_id == snd.id,
                    EmailMessage.direction == "inbound",
                    EmailMessage.is_read.is_(False),
                )
            ) or 0
            sent = s.scalar(
                select(func.count(EmailMessage.id)).where(
                    EmailMessage.sender_account_id == snd.id,
                    EmailMessage.direction == "outbound",
                )
            ) or 0
            replies = s.scalar(
                select(func.count(EmailMessage.id)).where(
                    EmailMessage.sender_account_id == snd.id,
                    EmailMessage.direction == "inbound",
                )
            ) or 0
            result.append({
                "id": snd.id,
                "sender_email": snd.sender_email,
                "sender_name": snd.sender_name,
                "enabled": snd.enabled,
                "imap_enabled": bool(snd.imap_enabled),
                "health_status": snd.health_status,
                "unread_count": unread,
                "sent_count": sent,
                "reply_count": replies,
                "last_imap_sync_at": snd.last_imap_sync_at.isoformat() if snd.last_imap_sync_at else None,
            })
        return result


def list_inbox_messages(
    folder: str = "all",
    account_id: int | None = None,
    q: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """List Unified Inbox messages with account/folder/search filters."""
    safe_limit = max(1, min(int(limit), 200))
    safe_offset = max(0, int(offset))
    folder_key = (folder or "all").strip().lower()

    with Session() as s:
        stmt = select(EmailMessage).order_by(EmailMessage.created_at.desc())
        if account_id:
            stmt = stmt.where(EmailMessage.sender_account_id == account_id)

        if folder_key == "inbox":
            stmt = stmt.where(EmailMessage.direction == "inbound")
        elif folder_key == "sent":
            stmt = stmt.where(EmailMessage.direction == "outbound")
        elif folder_key == "replies":
            stmt = stmt.where(EmailMessage.direction == "inbound")
        elif folder_key == "unread":
            stmt = stmt.where(EmailMessage.is_read.is_(False))
        elif folder_key == "bounced":
            stmt = stmt.where(EmailMessage.delivery_status == "bounced")
        elif folder_key == "followups":
            stmt = stmt.where(EmailMessage.followup_status.in_(["scheduled", "awaiting_approval"]))

        search = (q or "").strip()
        if search:
            like = f"%{search}%"
            stmt = stmt.where(
                or_(
                    EmailMessage.subject.ilike(like),
                    EmailMessage.sender_email.ilike(like),
                    EmailMessage.recipient_email.ilike(like),
                    EmailMessage.body.ilike(like),
                )
            )

        rows = s.scalars(stmt.offset(safe_offset).limit(safe_limit)).all()
        return {
            "folder": folder_key,
            "spam_visibility_note": SPAM_VISIBILITY_NOTE,
            "messages": [
                {
                    "id": m.id,
                    "message_id": m.message_id,
                    "thread_id": m.thread_id,
                    "direction": m.direction,
                    "sender_email": m.sender_email,
                    "recipient_email": m.recipient_email,
                    "sender_account_id": m.sender_account_id,
                    "sender_account_email": m.sender_account_email,
                    "campaign_id": m.campaign_id,
                    "lead_id": m.lead_id,
                    "subject": m.subject,
                    "snippet": (m.body or "")[:180],
                    "delivery_status": m.delivery_status,
                    "reply_status": m.reply_status,
                    "is_read": m.is_read,
                    "followup_status": m.followup_status,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                }
                for m in rows
            ],
        }


def get_thread_conversation(thread_id: int) -> dict | None:
    """Return full conversation history for a thread."""
    with Session() as s:
        thread = s.get(EmailThread, thread_id)
        if not thread:
            return None
        msgs = s.scalars(
            select(EmailMessage)
            .where(EmailMessage.thread_id == thread_id)
            .order_by(EmailMessage.created_at.asc())
        ).all()
        return {
            "thread": {
                "id": thread.id,
                "subject": thread.subject,
                "participant_emails": thread.participant_emails,
                "campaign_id": thread.campaign_id,
                "lead_id": thread.lead_id,
                "has_reply": thread.has_reply,
                "message_count": len(msgs),
            },
            "messages": [
                {
                    "id": m.id,
                    "message_id": m.message_id,
                    "direction": m.direction,
                    "sender_email": m.sender_email,
                    "recipient_email": m.recipient_email,
                    "sender_account_email": m.sender_account_email,
                    "subject": m.subject,
                    "body": m.body,
                    "delivery_status": m.delivery_status,
                    "smtp_response": m.smtp_response,
                    "bounce_reason": m.bounce_reason,
                    "reply_status": m.reply_status,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                }
                for m in msgs
            ],
        }


def approve_followup(followup_id: int) -> tuple[bool, str]:
    """Approve a manually-held AI follow-up and queue it for delivery."""
    from backend.email.email_models import EmailCampaign, EmailQueue
    from backend.core.db import Lead

    with Session() as s:
        row = s.get(FollowUpSchedule, followup_id)
        if not row:
            return False, "Follow-up not found."
        if row.status != "awaiting_approval":
            return False, f"Follow-up is {row.status} and cannot be approved."

        lead = s.get(Lead, row.lead_id)
        if not lead or not lead.email:
            row.status = "cancelled"
            row.cancelled_reason = "Lead missing or has no email"
            s.commit()
            return False, "Lead not found or has no email."

        # Get or create email campaign for this lead's campaign
        email_campaign_id = row.campaign_id
        if not email_campaign_id and lead.campaign_id:
            existing = s.scalar(
                select(EmailCampaign.id).where(
                    EmailCampaign.source_campaign_id == lead.campaign_id
                )
            )
            if existing:
                email_campaign_id = existing
            else:
                # Create new email campaign
                from backend.core.db import Campaign
                campaign = s.get(Campaign, lead.campaign_id)
                new_campaign = EmailCampaign(
                    name=f"{campaign.name if campaign else 'Lead'} - Follow-ups",
                    source_campaign_id=lead.campaign_id,
                    status="active",
                )
                s.add(new_campaign)
                s.flush()
                email_campaign_id = new_campaign.id

        if not email_campaign_id:
            row.status = "cancelled"
            row.cancelled_reason = "No email campaign available"
            s.commit()
            return False, "No email campaign available."

        # Check for existing queue item for this lead
        existing_queue = s.scalar(
            select(EmailQueue.id).where(
                EmailQueue.lead_id == lead.id,
                EmailQueue.campaign_id == email_campaign_id,
                EmailQueue.status.in_(["pending", "processing", "retry_scheduled"]),
            )
        )
        if existing_queue:
            row.status = "sent"
            row.cancelled_reason = "Already queued"
            s.commit()
            return True, f"Follow-up #{followup_id} - already queued."

        # Create EmailQueue item for the approved follow-up
        queue_item = EmailQueue(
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
        s.commit()
        return True, f"Follow-up #{followup_id} approved and queued for delivery."
