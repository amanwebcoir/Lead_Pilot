"""
Email infrastructure database models for LeadPilot.

Tables:
- EmailSender: SMTP accounts with encrypted credentials
- SMTPRotationState: Persistent round-robin pointer
- EmailCampaign: Email campaigns
- EmailQueue: Pending/failed emails
- EmailLog: Send attempt records
- EmailSuppression: Suppression list
"""

from datetime import datetime
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.core.db import Base


class EmailSender(Base):
    """SMTP account with encrypted credentials and health tracking."""

    __tablename__ = "email_senders"

    id: Mapped[int] = mapped_column(primary_key=True)
    smtp_host: Mapped[str] = mapped_column(String(255), nullable=False)
    smtp_port: Mapped[int] = mapped_column(Integer, default=587)
    encryption_type: Mapped[str] = mapped_column(String(20), default="starttls")  # none, ssl, starttls
    username: Mapped[str] = mapped_column(String(255), nullable=False)
    encrypted_password: Mapped[str] = mapped_column(Text, nullable=False)
    sender_name: Mapped[str] = mapped_column(String(255), default="")
    sender_email: Mapped[str] = mapped_column(String(255), nullable=False)

    priority: Mapped[int] = mapped_column(Integer, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    production_active: Mapped[bool] = mapped_column(Boolean, default=False)

    hourly_limit: Mapped[int] = mapped_column(Integer, default=100)
    daily_limit: Mapped[int] = mapped_column(Integer, default=1000)

    health_status: Mapped[str] = mapped_column(String(30), default="untested")  # untested, healthy, warning, failed
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    total_sent: Mapped[int] = mapped_column(Integer, default=0)
    total_failed: Mapped[int] = mapped_column(Integer, default=0)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_success: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_error: Mapped[str] = mapped_column(String(500), default="")
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # IMAP configuration for reply synchronization
    imap_host: Mapped[str] = mapped_column(String(255), default="")
    imap_port: Mapped[int] = mapped_column(Integer, default=993)
    imap_username: Mapped[str] = mapped_column(String(255), default="")
    imap_encrypted_password: Mapped[str] = mapped_column(Text, default="")
    imap_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    last_imap_sync_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("ix_email_senders_enabled_production", "enabled", "production_active"),
        Index("ix_email_senders_priority", "priority"),
    )


class SMTPRotationState(Base):
    """Persistent round-robin rotation pointer."""

    __tablename__ = "smtp_rotation_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)  # e.g., "default"
    last_sender_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class EmailCampaign(Base):
    """Email campaign."""

    __tablename__ = "email_campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_campaign_id: Mapped[int | None] = mapped_column(
        ForeignKey("campaigns.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), default="")
    body: Mapped[str] = mapped_column(Text, default="")

    status: Mapped[str] = mapped_column(String(30), default="draft")  # draft, scheduled, running, paused, completed, stopped
    total_leads: Mapped[int] = mapped_column(Integer, default=0)
    queued_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0)
    no_email_count: Mapped[int] = mapped_column(Integer, default=0)
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_email_campaigns_status", "status"),
    )


class EmailQueue(Base):
    """Email to be sent."""

    __tablename__ = "email_queue"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("email_campaigns.id", ondelete="CASCADE"))
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"))

    recipient_email: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), default="")
    body: Mapped[str] = mapped_column(Text, default="")

    status: Mapped[str] = mapped_column(String(30), default="pending")  # pending, processing, sent, failed, cancelled, retry_scheduled, quota_deferred, outcome_unknown
    sender_id: Mapped[int | None] = mapped_column(ForeignKey("email_senders.id"), nullable=True)

    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_from_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    send_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    quota_deferred_from_status: Mapped[str | None] = mapped_column(String(30), nullable=True)

    __table_args__ = (
        Index("ix_email_queue_status_retry", "status", "retry_at"),
        Index("ix_email_queue_campaign", "campaign_id"),
        Index("uq_email_queue_campaign_lead", "campaign_id", "lead_id", unique=True),
    )


class EmailLog(Base):
    """Email send attempt record."""

    __tablename__ = "email_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("email_campaigns.id", ondelete="SET NULL"), nullable=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"), nullable=True)
    queue_id: Mapped[int | None] = mapped_column(ForeignKey("email_queue.id", ondelete="SET NULL"), nullable=True)

    recipient: Mapped[str] = mapped_column(String(255), default="")
    sender_id: Mapped[int | None] = mapped_column(ForeignKey("email_senders.id"), nullable=True)

    subject: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(30), default="")  # sent, failed, etc

    attempt: Mapped[int] = mapped_column(Integer, default=1)
    smtp_response: Mapped[str] = mapped_column(Text, default="")
    error_message: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("ix_email_logs_campaign", "campaign_id"),
        Index("ix_email_logs_created", "created_at"),
        Index("ix_email_logs_queue", "queue_id"),
    )


class SMTPQuotaPause(Base):
    """Persistent provider-quota pause without storing SMTP credentials."""

    __tablename__ = "smtp_quota_pauses"

    id: Mapped[int] = mapped_column(primary_key=True)
    sender_key: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    sender_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    sender_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sender_label: Mapped[str] = mapped_column(String(255), default="")
    reason: Mapped[str] = mapped_column(String(255), default="Daily sending quota exceeded")
    is_paused: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    paused_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_smtp_quota_pauses_active", "is_paused"),
    )


class EmailSuppression(Base):
    """Suppression list."""

    __tablename__ = "email_suppression"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    reason: Mapped[str] = mapped_column(String(100), default="")
    added_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
