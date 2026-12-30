import os
from datetime import datetime
from pathlib import Path
from sqlalchemy import (
    create_engine,
    event,
    inspect,
    text,
    Boolean,
    String,
    Text,
    Integer,
    Float,
    ForeignKey,
    DateTime,
    Index,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker, relationship

BASE_DIR = Path(__file__).resolve().parent.parent
DB_DIR = BASE_DIR / "data"
DB_DIR.mkdir(parents=True, exist_ok=True)


def _resolve_db_url() -> str:
    raw = os.getenv("DATABASE_URL", "").strip()
    if not raw:
        return f"sqlite:///{(DB_DIR / 'leadpilot.db').as_posix()}"
    if raw.startswith("sqlite:///"):
        db_path = raw[len("sqlite:///"):]
        if db_path and db_path != ":memory:" and not Path(db_path).is_absolute():
            resolved = (BASE_DIR / db_path).resolve()
            resolved.parent.mkdir(parents=True, exist_ok=True)
            return f"sqlite:///{resolved.as_posix()}"
    return raw


URL = _resolve_db_url()

engine = create_engine(
    URL,
    connect_args={"check_same_thread": False, "timeout": 30} if URL.startswith("sqlite") else {},
    pool_pre_ping=not URL.startswith("sqlite"),
)

if URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

Session = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class AppUser(Base):
    __tablename__ = "app_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(180), unique=True)
    category: Mapped[str] = mapped_column(String(120), default="")
    location: Mapped[str] = mapped_column(String(180), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    leads = relationship("Lead", back_populates="campaign", cascade="all, delete-orphan")
    jobs = relationship("ScrapeJob", back_populates="campaign", cascade="all, delete-orphan")


class Lead(Base):
    __tablename__ = "leads"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    business_name: Mapped[str] = mapped_column(String(220))
    category: Mapped[str] = mapped_column(String(120), default="")
    email: Mapped[str] = mapped_column(String(220), default="")
    phone: Mapped[str] = mapped_column(String(80), default="")
    website: Mapped[str] = mapped_column(String(500), default="")
    address: Mapped[str] = mapped_column(String(500), default="")
    rating: Mapped[float] = mapped_column(Float, default=0.0)
    reviews: Mapped[int] = mapped_column(Integer, default=0)
    place_id: Mapped[str] = mapped_column(String(200), default="")
    source: Mapped[str] = mapped_column(String(80), default="google_maps")
    status: Mapped[str] = mapped_column(String(40), default="NEW")
    score: Mapped[int] = mapped_column(Integer, default=0)
    pain_points: Mapped[str] = mapped_column(Text, default="")
    recommendations: Mapped[str] = mapped_column(Text, default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    email_body: Mapped[str] = mapped_column(Text, default="")

    campaign = relationship("Campaign", back_populates="leads")

    __table_args__ = (
        Index(
            "uq_leads_campaign_place_id",
            "campaign_id",
            "place_id",
            unique=True,
            sqlite_where=text("trim(place_id) <> ''"),
            postgresql_where=text("trim(place_id) <> ''"),
        ),
        Index(
            "uq_leads_campaign_name_address",
            "campaign_id",
            func.lower(func.trim(business_name)),
            func.lower(func.trim(address)),
            unique=True,
            sqlite_where=text("trim(business_name) <> ''"),
            postgresql_where=text("trim(business_name) <> ''"),
        ),
        Index("ix_leads_campaign_id_id", "campaign_id", "id"),
        Index("ix_leads_campaign_email_norm", "campaign_id", func.lower(func.trim(email))),
        Index("ix_leads_campaign_phone_norm", "campaign_id", func.lower(func.trim(phone))),
    )


class ScrapeJob(Base):
    __tablename__ = "scrape_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    query: Mapped[str] = mapped_column(String(300))
    target_count: Mapped[int] = mapped_column(Integer, default=20)
    scraper_source: Mapped[str] = mapped_column(String(30), default="serper")
    status: Mapped[str] = mapped_column(String(30), default="queued")
    found_count: Mapped[int] = mapped_column(Integer, default=0)
    saved_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    fallback_attempted: Mapped[bool] = mapped_column(Boolean, default=False)
    fallback_reason: Mapped[str] = mapped_column(Text, default="")
    progress_json: Mapped[str] = mapped_column(Text, default="[]")
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    campaign = relationship("Campaign", back_populates="jobs")

    __table_args__ = (Index("ix_scrape_jobs_status_created", "status", "created_at", "id"),)


class PipelineJob(Base):
    __tablename__ = "pipeline_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=True)
    mode: Mapped[str] = mapped_column(String(40), default="full")
    status: Mapped[str] = mapped_column(String(30), default="queued")
    total_count: Mapped[int] = mapped_column(Integer, default=0)
    done_count: Mapped[int] = mapped_column(Integer, default=0)
    success_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    current_lead: Mapped[str] = mapped_column(String(220), default="")
    lead_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    completed_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    failed_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    error: Mapped[str] = mapped_column(Text, default="")
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    campaign = relationship("Campaign")

    __table_args__ = (Index("ix_pipeline_jobs_status_created", "status", "created_at", "id"),)


class IntelligenceReport(Base):
    __tablename__ = "intelligence_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), unique=True)
    score: Mapped[int] = mapped_column(Integer, default=0)
    checks_json: Mapped[str] = mapped_column(Text, default="{}")
    pain_points: Mapped[str] = mapped_column(Text, default="")
    insights: Mapped[str] = mapped_column(Text, default="")
    recommendations: Mapped[str] = mapped_column(Text, default="")
    outreach_suggestions: Mapped[str] = mapped_column(Text, default="")
    raw_report: Mapped[str] = mapped_column(Text, default="")
    model_used: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    lead = relationship("Lead")


class LeadQualityScore(Base):
    """Phase 2: Lead quality scoring with breakdown of factors."""
    __tablename__ = "lead_quality_scores"

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), unique=True)
    overall_score: Mapped[int] = mapped_column(Integer, default=0)
    contact_validity_score: Mapped[int] = mapped_column(Integer, default=0)
    business_relevance_score: Mapped[int] = mapped_column(Integer, default=0)
    website_info_score: Mapped[int] = mapped_column(Integer, default=0)
    service_opportunity_score: Mapped[int] = mapped_column(Integer, default=0)
    data_completeness_score: Mapped[int] = mapped_column(Integer, default=0)
    score_breakdown_json: Mapped[str] = mapped_column(Text, default="{}")
    scoring_notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    lead = relationship("Lead")


class RejectedLead(Base):
    """Phase 2: Track rejected leads with reason and timestamp."""
    __tablename__ = "rejected_leads"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    source_data_json: Mapped[str] = mapped_column(Text, default="{}")
    rejection_reason: Mapped[str] = mapped_column(String(200), default="")
    rejection_category: Mapped[str] = mapped_column(String(50), default="")
    invalid_email: Mapped[str] = mapped_column(String(220), default="")
    invalid_phone: Mapped[str] = mapped_column(String(80), default="")
    duplicate_of_lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"), nullable=True)
    scrape_job_id: Mapped[int | None] = mapped_column(ForeignKey("scrape_jobs.id", ondelete="SET NULL"), nullable=True)
    validation_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    campaign = relationship("Campaign")
    duplicate_lead = relationship("Lead")
    scrape_job = relationship("ScrapeJob")


def _run_schema_migrations() -> None:
    """Apply versioned, additive schema migrations without dropping existing data."""
    migrations: dict[int, list[tuple[str, str, str]]] = {
        1: [
            ("leads", "rating", "ALTER TABLE leads ADD COLUMN rating FLOAT DEFAULT 0.0"),
            ("leads", "reviews", "ALTER TABLE leads ADD COLUMN reviews INTEGER DEFAULT 0"),
            ("leads", "place_id", "ALTER TABLE leads ADD COLUMN place_id VARCHAR(200) DEFAULT ''"),
            (
                "pipeline_jobs",
                "lead_ids_json",
                "ALTER TABLE pipeline_jobs ADD COLUMN lead_ids_json TEXT DEFAULT '[]'",
            ),
            (
                "pipeline_jobs",
                "completed_ids_json",
                "ALTER TABLE pipeline_jobs ADD COLUMN completed_ids_json TEXT DEFAULT '[]'",
            ),
            (
                "email_campaigns",
                "source_campaign_id",
                "ALTER TABLE email_campaigns ADD COLUMN source_campaign_id INTEGER "
                "REFERENCES campaigns(id) ON DELETE SET NULL",
            ),
            ("email_queue", "claimed_at", "ALTER TABLE email_queue ADD COLUMN claimed_at TIMESTAMP"),
            ("email_queue", "claim_token", "ALTER TABLE email_queue ADD COLUMN claim_token VARCHAR(64)"),
            (
                "email_campaigns",
                "skipped_count",
                "ALTER TABLE email_campaigns ADD COLUMN skipped_count INTEGER DEFAULT 0",
            ),
            (
                "email_campaigns",
                "no_email_count",
                "ALTER TABLE email_campaigns ADD COLUMN no_email_count INTEGER DEFAULT 0",
            ),
            (
                "scrape_jobs",
                "progress_json",
                "ALTER TABLE scrape_jobs ADD COLUMN progress_json TEXT DEFAULT '[]'",
            ),
            ("scrape_jobs", "claimed_at", "ALTER TABLE scrape_jobs ADD COLUMN claimed_at TIMESTAMP"),
            ("scrape_jobs", "claim_token", "ALTER TABLE scrape_jobs ADD COLUMN claim_token VARCHAR(64)"),
            ("pipeline_jobs", "claimed_at", "ALTER TABLE pipeline_jobs ADD COLUMN claimed_at TIMESTAMP"),
            ("pipeline_jobs", "claim_token", "ALTER TABLE pipeline_jobs ADD COLUMN claim_token VARCHAR(64)"),
        ],
        2: [
            (
                "email_queue",
                "claimed_from_status",
                "ALTER TABLE email_queue ADD COLUMN claimed_from_status VARCHAR(30)",
            ),
            (
                "email_queue",
                "send_started_at",
                "ALTER TABLE email_queue ADD COLUMN send_started_at TIMESTAMP",
            ),
            (
                "email_queue",
                "quota_deferred_from_status",
                "ALTER TABLE email_queue ADD COLUMN quota_deferred_from_status VARCHAR(30)",
            ),
            (
                "email_logs",
                "queue_id",
                "ALTER TABLE email_logs ADD COLUMN queue_id INTEGER "
                "REFERENCES email_queue(id) ON DELETE SET NULL",
            ),
        ],
        3: [],
        4: [
            (
                "email_queue",
                "approval_status",
                "ALTER TABLE email_queue ADD COLUMN approval_status VARCHAR(30) DEFAULT 'approved'",
            ),
        ],
        5: [
            ('email_senders', 'imap_host', "ALTER TABLE email_senders ADD COLUMN imap_host VARCHAR(255) DEFAULT ''"),
            ('email_senders', 'imap_port', 'ALTER TABLE email_senders ADD COLUMN imap_port INTEGER DEFAULT 993'),
            ('email_senders', 'imap_username', "ALTER TABLE email_senders ADD COLUMN imap_username VARCHAR(255) DEFAULT ''"),
            ('email_senders', 'imap_encrypted_password', "ALTER TABLE email_senders ADD COLUMN imap_encrypted_password TEXT DEFAULT ''"),
            ('email_senders', 'imap_enabled', 'ALTER TABLE email_senders ADD COLUMN imap_enabled BOOLEAN DEFAULT FALSE'),
            ('email_senders', 'last_imap_sync_at', 'ALTER TABLE email_senders ADD COLUMN last_imap_sync_at TIMESTAMP'),
        ],
        6: [
            # Phase 1: Cost Guard & Quota Tracking Tables
            # These are created by SQLAlchemy's create_all() since ai_models.py is imported
            # This migration is a no-op but marks version 6 as applied
        ],
        7: [
            # Phase 2: Lead Quality Scoring and Rejection Tracking
            # These tables are created by SQLAlchemy's create_all() since they're defined in db.py
            # This migration is a no-op but marks version 7 as applied
        ],
        8: [
            # Failed pipeline lead tracking for reliable resume
            (
                "pipeline_jobs",
                "failed_ids_json",
                "ALTER TABLE pipeline_jobs ADD COLUMN failed_ids_json TEXT DEFAULT '[]'",
            ),
        ],
        9: [
            (
                "scrape_jobs",
                "scraper_source",
                "ALTER TABLE scrape_jobs ADD COLUMN scraper_source VARCHAR(30) DEFAULT 'serper'",
            ),
            (
                "scrape_jobs",
                "fallback_attempted",
                "ALTER TABLE scrape_jobs ADD COLUMN fallback_attempted BOOLEAN DEFAULT FALSE",
            ),
            (
                "scrape_jobs",
                "fallback_reason",
                "ALTER TABLE scrape_jobs ADD COLUMN fallback_reason TEXT DEFAULT ''",
            ),
        ],
    }

    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS leadpilot_schema_migrations "
                "(version INTEGER PRIMARY KEY, applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        applied = {
            row[0]
            for row in conn.execute(
                text("SELECT version FROM leadpilot_schema_migrations")
            ).all()
        }

        for version in sorted(migrations):
            if version in applied:
                continue
            inspector = inspect(conn)
            existing_tables = set(inspector.get_table_names())
            existing_columns = {
                table: {column["name"] for column in inspector.get_columns(table)}
                for table in {name for name, _, _ in migrations[version]}
                if table in existing_tables
            }
            for table, column, ddl in migrations[version]:
                if table in existing_columns and column not in existing_columns[table]:
                    conn.execute(text(ddl))
                    existing_columns[table].add(column)

            if version == 2:
                queue_duplicates = conn.execute(
                    text(
                        "SELECT COUNT(*) FROM ("
                        "SELECT campaign_id, lead_id FROM email_queue "
                        "GROUP BY campaign_id, lead_id HAVING COUNT(*) > 1)"
                    )
                ).scalar_one()
                place_duplicates = conn.execute(
                    text(
                        "SELECT COUNT(*) FROM ("
                        "SELECT campaign_id, place_id FROM leads "
                        "WHERE trim(place_id) <> '' "
                        "GROUP BY campaign_id, place_id HAVING COUNT(*) > 1)"
                    )
                ).scalar_one()
                name_address_duplicates = conn.execute(
                    text(
                        "SELECT COUNT(*) FROM ("
                        "SELECT campaign_id, lower(trim(business_name)), lower(trim(address)) "
                        "FROM leads WHERE trim(business_name) <> '' "
                        "GROUP BY campaign_id, lower(trim(business_name)), lower(trim(address)) "
                        "HAVING COUNT(*) > 1)"
                    )
                ).scalar_one()
                if queue_duplicates or place_duplicates or name_address_duplicates:
                    raise RuntimeError(
                        "Cannot enable duplicate-prevention indexes: existing duplicate "
                        "queue or lead records need manual review. No records were removed."
                    )

                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_email_queue_campaign_lead "
                        "ON email_queue (campaign_id, lead_id)"
                    )
                )
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_leads_campaign_place_id "
                        "ON leads (campaign_id, place_id) WHERE trim(place_id) <> ''"
                    )
                )
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_leads_campaign_name_address "
                        "ON leads (campaign_id, lower(trim(business_name)), lower(trim(address))) "
                        "WHERE trim(business_name) <> ''"
                    )
                )

            if version == 3:
                conn.execute(
                    text(
                        "CREATE TABLE IF NOT EXISTS smtp_quota_pauses ("
                        "id INTEGER PRIMARY KEY, "
                        "sender_key VARCHAR(80) NOT NULL UNIQUE, "
                        "sender_kind VARCHAR(20) NOT NULL, "
                        "sender_id INTEGER, "
                        "sender_label VARCHAR(255) NOT NULL DEFAULT '', "
                        "reason VARCHAR(255) NOT NULL DEFAULT 'Daily sending quota exceeded', "
                        "is_paused BOOLEAN NOT NULL DEFAULT 1, "
                        "paused_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                        "resumed_at TIMESTAMP)"
                    )
                )
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_smtp_quota_pauses_active "
                        "ON smtp_quota_pauses (is_paused)"
                    )
                )
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_email_logs_queue "
                        "ON email_logs (queue_id)"
                    )
                )

            if "email_campaigns" in existing_tables:
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_email_campaigns_source_campaign_id "
                        "ON email_campaigns (source_campaign_id)"
                    )
                )
            conn.execute(
                text(
                    "INSERT INTO leadpilot_schema_migrations (version) VALUES (:version)"
                ),
                {"version": version},
            )


def _prepare_existing_schema_for_metadata_indexes() -> None:
    """Add legacy columns referenced by metadata indexes before create_all.

    SQLAlchemy can create indexes for an existing table before the additive
    versioned migrations run. `place_id` is the one such Phase 1 column.
    """
    inspector = inspect(engine)
    if "leads" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("leads")}
    if "place_id" not in columns:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE leads ADD COLUMN place_id VARCHAR(200) DEFAULT ''"))


def initialize_database() -> None:
    """Register all application models, create missing tables, and migrate additively."""
    from backend.ai import ai_models as _ai_models_module  # noqa: F401
    from backend.email import email_models as _email_models_module  # noqa: F401
    from backend.automation import automation_models as _automation_models_module  # noqa: F401

    _prepare_existing_schema_for_metadata_indexes()
    Base.metadata.create_all(engine)
    _run_schema_migrations()
