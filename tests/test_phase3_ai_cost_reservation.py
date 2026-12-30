from decimal import Decimal

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.ai.ai_models import AICostLog, AIQuotaLimit
from backend.ai.ai_cost_guard import reserve_ai_usage
from backend.core.db import Base


def test_paid_reservation_requires_explicit_enable_and_limits(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'ai-budget.sqlite3').as_posix()}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr("backend.core.db.Session", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setenv("AI_ALLOW_PAID", "false")
    monkeypatch.setenv("MAX_DAILY_AI_SPEND_USD", "1")
    monkeypatch.setenv("MAX_MONTHLY_AI_SPEND_USD", "5")
    try:
        ok, message = reserve_ai_usage("groq", "openai/gpt-oss-20b", "test", "prompt", "system", 10)
        assert not ok
        assert "disabled" in message
        with sessionmaker(bind=engine)() as session:
            assert session.scalars(select(AICostLog)).all() == []
    finally:
        engine.dispose()


def test_paid_reservation_records_metered_usage_and_blocks_over_limit(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'ai-budget.sqlite3').as_posix()}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr("backend.core.db.Session", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setenv("AI_ALLOW_PAID", "true")
    monkeypatch.setenv("MAX_DAILY_AI_SPEND_USD", "0.001")
    monkeypatch.setenv("MAX_MONTHLY_AI_SPEND_USD", "0.01")
    try:
        ok, _ = reserve_ai_usage("groq", "openai/gpt-oss-20b", "test", "p" * 400, "s", 10)
        assert ok
        with sessionmaker(bind=engine)() as session:
            entry = session.scalars(select(AICostLog)).one()
            assert entry.is_free is False
            assert entry.input_tokens > 0
            assert entry.output_tokens == 10
            assert Decimal(str(entry.estimated_cost_usd)) > Decimal("0")
        monkeypatch.setenv("MAX_DAILY_AI_SPEND_USD", "0")
        ok, reason = reserve_ai_usage("groq", "openai/gpt-oss-20b", "test", "prompt", "system", 10)
        assert not ok
        assert "positive" in reason
    finally:
        engine.dispose()


def test_local_ollama_reservation_is_zero_cost_without_paid_permission(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'ai-budget.sqlite3').as_posix()}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr("backend.core.db.Session", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setenv("AI_ALLOW_PAID", "false")
    try:
        ok, reason = reserve_ai_usage("ollama", "gemma4:e4b", "test", "prompt", "system", 10)
        assert ok, reason
        with sessionmaker(bind=engine)() as session:
            entry = session.scalars(select(AICostLog)).one()
            assert entry.is_free is True
            assert entry.estimated_cost_usd == 0
    finally:
        engine.dispose()


def test_configured_request_quota_blocks_excess_usage(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'ai-budget.sqlite3').as_posix()}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr("backend.core.db.Session", factory)
    monkeypatch.setenv("AI_ALLOW_PAID", "false")
    try:
        with factory() as session:
            session.add(AIQuotaLimit(
                provider_name="ollama",
                model_id="gemma4:e4b",
                quota_type="daily_requests",
                quota_value=0,
                enabled=True,
            ))
            session.commit()
        ok, reason = reserve_ai_usage("ollama", "gemma4:e4b", "test", "prompt", "system", 10)
        assert not ok
        assert "quota is exhausted" in reason
        with factory() as session:
            assert session.scalars(select(AICostLog)).all() == []
    finally:
        engine.dispose()


def test_ai_request_logs_update_provider_health_without_credentials(tmp_path, monkeypatch):
    from backend.ai.ai_models import AIHealthCheck
    from backend.ai.ai_provider import AIResult, _log_request

    engine = create_engine(f"sqlite:///{(tmp_path / 'ai-health.sqlite3').as_posix()}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr("backend.ai.ai_provider.Session", factory)
    try:
        _log_request(AIResult(success=True, provider="ollama", model_id="gemma4:e4b", execution_time_ms=75), "test")
        _log_request(AIResult(success=False, provider="ollama", model_id="gemma4:e4b", execution_time_ms=125, error_category="timeout"), "test")
        with factory() as session:
            health = session.scalars(select(AIHealthCheck)).one()
            assert health.health_status == "degraded"
            assert health.success_rate == 0.5
            assert health.avg_latency_ms == 100
            assert health.consecutive_failures == 1
    finally:
        engine.dispose()
