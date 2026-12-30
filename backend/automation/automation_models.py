"""
Additive SQLAlchemy models for LeadPilot transformation:
- WorkflowCheckpoint: Persistent LangGraph-compatible workflow state (never stores secrets)
- EmailReply: Detected incoming email replies with AI classification
- InboxSyncState: Per-account inbox sync checkpoints
- FollowUpSchedule: Automated follow-up scheduling and cancellation tracking
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.core.db import Base


class WorkflowCheckpoint(Base):
    """Persistent checkpoint for resumable lead-processing workflows."""

    __tablename__ = "workflow_checkpoints"

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(120), unique=True, nullable=False, index=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), nullable=True, index=True)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=True)
    current_node: Mapped[str] = mapped_column(String(60), default="lead_discovery")
    status: Mapped[str] = mapped_column(String(30), default="running")  # running, paused, waiting_approval, completed, skipped, failed
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("ix_workflow_checkpoints_status", "status"),
    )


class EmailReply(Base):
    """Incoming email reply matched to a lead and classified by Groq/LangChain."""

    __tablename__ = "email_replies"

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"), nullable=True, index=True)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("email_campaigns.id", ondelete="SET NULL"), nullable=True)
    message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    original_message_id: Mapped[str] = mapped_column(String(255), default="")
    in_reply_to: Mapped[str] = mapped_column(String(255), default="")
    sender_email: Mapped[str] = mapped_column(String(255), default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    body_snippet: Mapped[str] = mapped_column(Text, default="")
    # Categories: Interested, Not Interested, Positive, Negative, Meeting Requested, Out of Office, Unclear
    classification: Mapped[str] = mapped_column(String(40), default="Unclear")
    confidence: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[str] = mapped_column(Text, default="")
    recommended_action: Mapped[str] = mapped_column(Text, default="")
    received_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("message_id", name="uq_email_replies_message_id"),
        Index("ix_email_replies_classification", "classification"),
    )


class InboxSyncState(Base):
    """Persistent checkpoint for IMAP / Gmail reply tracking."""

    __tablename__ = "inbox_sync_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_key: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(30), default="imap")  # imap, gmail_api
    last_uid: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(30), default="disconnected")  # disconnected, connected, error
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class FollowUpSchedule(Base):
    """Scheduled follow-up email with automatic cancellation rules."""

    __tablename__ = "follow_up_schedules"

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("email_campaigns.id", ondelete="SET NULL"), nullable=True)
    sequence_number: Mapped[int] = mapped_column(Integer, default=1)
    max_followups: Mapped[int] = mapped_column(Integer, default=2)
    delay_days: Mapped[int] = mapped_column(Integer, default=3)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # status: scheduled, awaiting_approval, sent, cancelled, skipped
    status: Mapped[str] = mapped_column(String(30), default="scheduled", index=True)
    reason: Mapped[str] = mapped_column(String(255), default="No reply received")
    subject: Mapped[str] = mapped_column(String(500), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    cancelled_reason: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("ix_followup_status_scheduled_for", "status", "scheduled_for"),
    )


class EmailMessage(Base):
    """Unified email message (outgoing or incoming) with full tracking."""

    __tablename__ = "email_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(String(500), unique=True, index=True, nullable=False)
    thread_id: Mapped[int | None] = mapped_column(ForeignKey("email_threads.id", ondelete="SET NULL"), nullable=True, index=True)

    direction: Mapped[str] = mapped_column(String(10), nullable=False, default="outbound")
    sender_email: Mapped[str] = mapped_column(String(255), default="")
    recipient_email: Mapped[str] = mapped_column(String(255), default="", index=True)
    subject: Mapped[str] = mapped_column(String(500), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    body_html: Mapped[str] = mapped_column(Text, default="")

    sender_account_id: Mapped[int | None] = mapped_column(ForeignKey("email_senders.id", ondelete="SET NULL"), nullable=True, index=True)
    sender_account_email: Mapped[str] = mapped_column(String(255), default="")

    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("email_campaigns.id", ondelete="SET NULL"), nullable=True, index=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"), nullable=True, index=True)
    queue_id: Mapped[int | None] = mapped_column(ForeignKey("email_queue.id", ondelete="SET NULL"), nullable=True)
    log_id: Mapped[int | None] = mapped_column(ForeignKey("email_logs.id", ondelete="SET NULL"), nullable=True)

    delivery_status: Mapped[str] = mapped_column(String(30), default="unknown")
    smtp_response: Mapped[str] = mapped_column(Text, default="")
    bounce_reason: Mapped[str] = mapped_column(Text, default="")
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    bounced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    reply_status: Mapped[str] = mapped_column(String(20), default="none")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    is_starred: Mapped[bool] = mapped_column(Boolean, default=False)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)

    followup_status: Mapped[str] = mapped_column(String(20), default="none")
    followup_scheduled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    in_reply_to: Mapped[str] = mapped_column(String(500), default="")
    references: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("ix_email_messages_direction_status", "direction", "delivery_status"),
        Index("ix_email_messages_sender_recipient", "sender_email", "recipient_email"),
        Index("ix_email_messages_campaign_lead", "campaign_id", "lead_id"),
    )


class EmailThread(Base):
    """Email conversation thread."""

    __tablename__ = "email_threads"

    id: Mapped[int] = mapped_column(primary_key=True)
    subject: Mapped[str] = mapped_column(String(500), default="")
    participant_emails: Mapped[str] = mapped_column(Text, default="")
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    has_unread: Mapped[bool] = mapped_column(Boolean, default=False)
    has_reply: Mapped[bool] = mapped_column(Boolean, default=False)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("email_campaigns.id", ondelete="SET NULL"), nullable=True, index=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"), nullable=True, index=True)
    sender_account_id: Mapped[int | None] = mapped_column(ForeignKey("email_senders.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("ix_email_threads_last_message", "last_message_at"),
    )


class DeliveryEvent(Base):
    """Provider delivery/bounce event."""

    __tablename__ = "delivery_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(String(500), index=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    event_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("ix_delivery_events_message", "message_id"),
        Index("ix_delivery_events_type", "event_type"),
    )
