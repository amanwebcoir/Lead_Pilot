"""
SQLAlchemy models for the Multi-Key + Multi-Model AI Provider Manager.

These tables are registered against the shared Base from backend.core.db.
backend/core/db.py does NOT import this module — the import is done at
app startup (app.py) so that Base.metadata.create_all() picks them up
without creating a circular import.
"""

import json
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.core.db import Base  # reuses the existing declarative Base


# ---------------------------------------------------------------------------
# AIProvider — one row per AI service (Groq, OpenRouter, Gemini, HuggingFace…)
# ---------------------------------------------------------------------------

class AIProvider(Base):
    __tablename__ = "ai_providers"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), default="")
    base_url: Mapped[str] = mapped_column(String(300), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    keys = relationship("AIProviderKey", back_populates="provider", cascade="all, delete-orphan")
    models = relationship("AIModel", back_populates="provider", cascade="all, delete-orphan")


# ---------------------------------------------------------------------------
# AIProviderKey — one or more encrypted API keys per provider
# ---------------------------------------------------------------------------

class AIProviderKey(Base):
    __tablename__ = "ai_provider_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int] = mapped_column(
        ForeignKey("ai_providers.id", ondelete="CASCADE")
    )
    friendly_name: Mapped[str] = mapped_column(String(120), default="")
    encrypted_api_key: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    # health_status: unknown / healthy / degraded / failed
    health_status: Mapped[str] = mapped_column(String(30), default="unknown")
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error_category: Mapped[str] = mapped_column(String(60), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    provider = relationship("AIProvider", back_populates="keys")

    __table_args__ = (
        Index("ix_ai_provider_keys_provider_priority", "provider_id", "priority"),
    )


# ---------------------------------------------------------------------------
# AIModel — one or more model strings per provider
# ---------------------------------------------------------------------------

class AIModel(Base):
    __tablename__ = "ai_models"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int] = mapped_column(
        ForeignKey("ai_providers.id", ondelete="CASCADE")
    )
    model_id: Mapped[str] = mapped_column(String(200), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    # capabilities is a JSON list, e.g. ["chat"] or ["chat", "json_output"]
    capabilities: Mapped[str] = mapped_column(Text, default='["chat"]')
    max_tokens: Mapped[int] = mapped_column(Integer, default=4096)
    # health_status: unknown / healthy / degraded / failed
    health_status: Mapped[str] = mapped_column(String(30), default="unknown")
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error_category: Mapped[str] = mapped_column(String(60), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    provider = relationship("AIProvider", back_populates="models")

    __table_args__ = (
        UniqueConstraint("provider_id", "model_id", name="uq_ai_model_provider_model"),
        Index("ix_ai_models_provider_priority", "provider_id", "priority"),
    )

    def get_capabilities(self) -> list[str]:
        try:
            result = json.loads(self.capabilities or '["chat"]')
            return result if isinstance(result, list) else ["chat"]
        except Exception:
            return ["chat"]


# ---------------------------------------------------------------------------
# AIRequestLog — append-only audit trail (no prompt data stored)
# ---------------------------------------------------------------------------

class AIRequestLog(Base):
    __tablename__ = "ai_request_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_name: Mapped[str] = mapped_column(String(80), default="")
    provider_key_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model_id: Mapped[str] = mapped_column(String(200), default="")
    task_type: Mapped[str] = mapped_column(String(80), default="")
    success: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    fallback_used: Mapped[bool] = mapped_column(Boolean, default=False)
    execution_time_ms: Mapped[int] = mapped_column(Integer, default=0)
    error_category: Mapped[str] = mapped_column(String(60), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("ix_ai_request_logs_created", "created_at"),
    )


# ---------------------------------------------------------------------------
# AICostLog — cost tracking for spending limits
# ---------------------------------------------------------------------------

class AICostLog(Base):
    __tablename__ = "ai_cost_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_name: Mapped[str] = mapped_column(String(80), default="")
    model_id: Mapped[str] = mapped_column(String(200), default="")
    task_type: Mapped[str] = mapped_column(String(80), default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost_usd: Mapped[Float] = mapped_column(Float, default=0.0)
    is_free: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("ix_ai_cost_logs_created", "created_at"),
        Index("ix_ai_cost_logs_provider", "provider_name"),
    )


# ---------------------------------------------------------------------------
# AIQuotaLimit — user-defined quota rules per provider/model
# ---------------------------------------------------------------------------

class AIQuotaLimit(Base):
    __tablename__ = "ai_quota_limits"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_name: Mapped[str] = mapped_column(String(80), nullable=False)
    model_id: Mapped[str] = mapped_column(String(200), nullable=False)
    # Quota type: "daily_tokens", "monthly_tokens", "daily_requests", "monthly_requests"
    quota_type: Mapped[str] = mapped_column(String(30), default="daily_tokens")
    quota_value: Mapped[int] = mapped_column(Integer, default=0)
    current_period_usage: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint("provider_name", "model_id", "quota_type", name="uq_quota_per_provider_model_type"),
        Index("ix_quota_limits_provider", "provider_name"),
    )


# ---------------------------------------------------------------------------
# AIHealthCheck — provider health monitoring (latency, uptime, success rate)
# ---------------------------------------------------------------------------

class AIHealthCheck(Base):
    __tablename__ = "ai_health_checks"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_name: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    # Health status: "healthy", "degraded", "unhealthy", "unknown"
    health_status: Mapped[str] = mapped_column(String(30), default="unknown")
    success_rate: Mapped[Float] = mapped_column(Float, default=0.0)  # 0.0 to 1.0
    avg_latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    # Availability window: last 24 hours, 7 days, 30 days (percentage)
    uptime_24h: Mapped[Float] = mapped_column(Float, default=0.0)
    uptime_7d: Mapped[Float] = mapped_column(Float, default=0.0)
    uptime_30d: Mapped[Float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_health_checks_updated", "updated_at"),
    )


# ---------------------------------------------------------------------------
# AIWorkflowCheckpoint — LangGraph workflow state persistence
# ---------------------------------------------------------------------------

class AIWorkflowCheckpoint(Base):
    __tablename__ = "ai_workflow_checkpoints"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[str] = mapped_column(String(80), nullable=False)  # e.g., "enrich_pipeline_123"
    checkpoint_name: Mapped[str] = mapped_column(String(200), nullable=False)  # e.g., "extract_contacts"
    # Checkpoint state as JSON: {"lead_id": 456, "step": "done", "result": {...}}
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    # Next steps: array of pending steps
    next_steps_json: Mapped[str] = mapped_column(Text, default="[]")
    is_completed: Mapped[bool] = mapped_column(Boolean, default=False)
    error_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_workflow_checkpoints_workflow_id", "workflow_id"),
        Index("ix_workflow_checkpoints_updated", "updated_at"),
    )
