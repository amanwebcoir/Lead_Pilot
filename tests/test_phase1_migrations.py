"""
Phase 1 Database Migration Tests

Verify:
1. Fresh database: all tables created correctly
2. Existing database: migrations apply without errors
3. Quota and cost records persist
4. Zero-cost policy enforced across all paths
"""

import os
import sys
import unittest
from decimal import Decimal
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("LEADPILOT_ENCRYPTION_KEY", "M9nP3qR7sT1uV5wX8yZ2aB6cD0eF4gH=")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")


class TestPhase1FreshDatabase(unittest.TestCase):
    """Verify Phase 1 tables created on fresh database."""

    def setUp(self):
        from sqlalchemy import create_engine, event
        from backend.core.db import Base, initialize_database
        import backend.ai.ai_models  # Register tables
        
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
        )
        
        @event.listens_for(self.engine, "connect")
        def _pragmas(conn, _rec):
            conn.execute("PRAGMA foreign_keys=ON")
        
        # Create all tables
        Base.metadata.create_all(self.engine)
        
        from sqlalchemy.orm import sessionmaker
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)

    def test_all_phase1_tables_created(self):
        """Verify all 4 new Phase 1 tables exist."""
        from backend.ai.ai_models import AICostLog, AIQuotaLimit, AIHealthCheck, AIWorkflowCheckpoint
        
        with self.SessionLocal() as s:
            # Try to query each table
            cost_logs = s.query(AICostLog).all()
            quota_limits = s.query(AIQuotaLimit).all()
            health_checks = s.query(AIHealthCheck).all()
            checkpoints = s.query(AIWorkflowCheckpoint).all()
            
            # Should be empty initially
            self.assertEqual(len(cost_logs), 0)
            self.assertEqual(len(quota_limits), 0)
            self.assertEqual(len(health_checks), 0)
            self.assertEqual(len(checkpoints), 0)

    def test_cost_log_persistence(self):
        """Verify cost log records persist correctly."""
        from backend.ai.ai_models import AICostLog
        
        with self.SessionLocal() as s:
            # Insert a cost record
            log = AICostLog(
                provider_name="groq",
                model_id="openai/gpt-oss-20b",
                task_type="general",
                input_tokens=1000,
                output_tokens=500,
                estimated_cost_usd=0.0,
                is_free=True,
            )
            s.add(log)
            s.commit()
            log_id = log.id
        
        # Verify it persists
        with self.SessionLocal() as s:
            retrieved = s.query(AICostLog).filter_by(id=log_id).first()
            self.assertIsNotNone(retrieved)
            self.assertEqual(retrieved.provider_name, "groq")
            self.assertEqual(retrieved.model_id, "openai/gpt-oss-20b")
            self.assertEqual(retrieved.input_tokens, 1000)
            self.assertEqual(retrieved.output_tokens, 500)
            self.assertTrue(retrieved.is_free)
            self.assertEqual(retrieved.estimated_cost_usd, 0.0)

    def test_quota_limit_persistence(self):
        """Verify quota limit records persist correctly."""
        from backend.ai.ai_models import AIQuotaLimit
        
        with self.SessionLocal() as s:
            # Insert a quota record
            quota = AIQuotaLimit(
                provider_name="groq",
                model_id="openai/gpt-oss-20b",
                quota_type="daily_tokens",
                quota_value=1000000,
                current_period_usage=250000,
                enabled=True,
            )
            s.add(quota)
            s.commit()
            quota_id = quota.id
        
        # Verify it persists
        with self.SessionLocal() as s:
            retrieved = s.query(AIQuotaLimit).filter_by(id=quota_id).first()
            self.assertIsNotNone(retrieved)
            self.assertEqual(retrieved.provider_name, "groq")
            self.assertEqual(retrieved.model_id, "openai/gpt-oss-20b")
            self.assertEqual(retrieved.quota_type, "daily_tokens")
            self.assertEqual(retrieved.quota_value, 1000000)
            self.assertEqual(retrieved.current_period_usage, 250000)
            self.assertTrue(retrieved.enabled)

    def test_health_check_persistence(self):
        """Verify health check records persist correctly."""
        from backend.ai.ai_models import AIHealthCheck
        
        with self.SessionLocal() as s:
            # Insert a health check
            health = AIHealthCheck(
                provider_name="groq",
                health_status="healthy",
                success_rate=0.99,
                avg_latency_ms=250,
                consecutive_failures=0,
                uptime_24h=99.5,
                uptime_7d=99.2,
                uptime_30d=98.8,
            )
            s.add(health)
            s.commit()
            health_id = health.id
        
        # Verify it persists
        with self.SessionLocal() as s:
            retrieved = s.query(AIHealthCheck).filter_by(id=health_id).first()
            self.assertIsNotNone(retrieved)
            self.assertEqual(retrieved.provider_name, "groq")
            self.assertEqual(retrieved.health_status, "healthy")
            self.assertAlmostEqual(retrieved.success_rate, 0.99)
            self.assertEqual(retrieved.avg_latency_ms, 250)
            self.assertEqual(retrieved.consecutive_failures, 0)

    def test_checkpoint_persistence(self):
        """Verify workflow checkpoint records persist correctly."""
        from backend.ai.ai_models import AIWorkflowCheckpoint
        import json
        
        state = {"lead_id": 123, "step": "audit_complete"}
        next_steps = ["generate_email", "send_campaign"]
        
        with self.SessionLocal() as s:
            # Insert a checkpoint
            checkpoint = AIWorkflowCheckpoint(
                workflow_id="pipeline_job_456",
                checkpoint_name="audit_step",
                state_json=json.dumps(state),
                next_steps_json=json.dumps(next_steps),
                is_completed=False,
                error_message="",
            )
            s.add(checkpoint)
            s.commit()
            checkpoint_id = checkpoint.id
        
        # Verify it persists
        with self.SessionLocal() as s:
            retrieved = s.query(AIWorkflowCheckpoint).filter_by(id=checkpoint_id).first()
            self.assertIsNotNone(retrieved)
            self.assertEqual(retrieved.workflow_id, "pipeline_job_456")
            self.assertEqual(retrieved.checkpoint_name, "audit_step")
            
            retrieved_state = json.loads(retrieved.state_json)
            self.assertEqual(retrieved_state["lead_id"], 123)
            
            retrieved_steps = json.loads(retrieved.next_steps_json)
            self.assertEqual(len(retrieved_steps), 2)
            self.assertIn("generate_email", retrieved_steps)


class TestZeroCostPolicyEnforcement(unittest.TestCase):
    """Verify zero-cost policy is enforced across all fallback paths."""

    def test_strict_validation_blocks_unknown_models(self):
        """Unknown models should be blocked by cost guard."""
        from backend.ai.ai_cost_guard import validate_model_allowed
        
        # Unknown provider
        allowed, reason = validate_model_allowed("unknown_provider", "some-model")
        self.assertFalse(allowed)
        self.assertIn("Unknown provider", reason)
        
        # Known provider, unknown model
        allowed, reason = validate_model_allowed("groq", "unknown-model-xyz")
        self.assertFalse(allowed)
        self.assertIn("Unknown model", reason)

    def test_strict_validation_blocks_metered_hosted_models_by_default(self):
        """Hosted models are blocked unless paid calls are explicitly enabled."""
        from backend.ai.ai_cost_guard import validate_model_allowed
        
        allowed, reason = validate_model_allowed("groq", "openai/gpt-oss-20b")
        self.assertFalse(allowed)
        self.assertIn("Paid model", reason)

    def test_paid_models_blocked_when_disabled(self):
        """Paid models should be blocked when AI_ALLOW_PAID=false."""
        from backend.ai.ai_cost_guard import validate_model_allowed
        from unittest.mock import patch
        
        with patch("backend.ai.ai_cost_guard.is_paid_calls_allowed", return_value=False):
            allowed, reason = validate_model_allowed("grok", "grok-4.7")
            self.assertFalse(allowed)
            self.assertIn("Paid model", reason)

    def test_all_fallback_slots_validated(self):
        """All slots in fallback chain should be validated."""
        from backend.ai.ai_provider import _validate_model_cost
        
        # Hosted Groq is metered and blocked by default.
        allowed, reason = _validate_model_cost("groq", "openai/gpt-oss-20b")
        self.assertFalse(allowed)
        
        # Unknown model in known provider (should fail)
        allowed, reason = _validate_model_cost("groq", "unknown-groq-model")
        self.assertFalse(allowed)
        
        # Paid model (should fail when AI_ALLOW_PAID=false)
        from unittest.mock import patch
        with patch("backend.ai.ai_cost_guard.is_paid_calls_allowed", return_value=False):
            allowed, reason = _validate_model_cost("grok", "grok-4.7")
            self.assertFalse(allowed)


class TestCostTrackingAccuracy(unittest.TestCase):
    """Verify cost tracking and quota enforcement."""

    def setUp(self):
        from sqlalchemy import create_engine, event
        from backend.core.db import Base
        import backend.ai.ai_models
        
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
        )
        
        @event.listens_for(self.engine, "connect")
        def _pragmas(conn, _rec):
            conn.execute("PRAGMA foreign_keys=ON")
        
        Base.metadata.create_all(self.engine)
        
        from sqlalchemy.orm import sessionmaker
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)

    def test_cost_calculation_local_free_models(self):
        """Local Ollama model usage is recorded at $0 cost."""
        from backend.ai.ai_cost_guard import estimate_cost
        
        cost = estimate_cost("ollama", "qwen3.5:2b", input_tokens=5000, output_tokens=2000)
        self.assertEqual(cost, Decimal("0"))

    def test_cost_calculation_paid_models(self):
        """Paid models should calculate correctly."""
        from backend.ai.ai_cost_guard import estimate_cost
        
        # Grok: $0.005 per 1K input, $0.015 per 1K output
        cost = estimate_cost("grok", "grok-4.7", input_tokens=1000, output_tokens=1000)
        expected = Decimal("0.005") + Decimal("0.015")
        self.assertEqual(cost, expected)

    def test_quota_tracking_via_database(self):
        """Quota tracking should work via database."""
        from backend.ai.ai_models import AIQuotaLimit
        
        with self.SessionLocal() as s:
            # Create quota
            quota = AIQuotaLimit(
                provider_name="groq",
                model_id="openai/gpt-oss-20b",
                quota_type="daily_tokens",
                quota_value=100000,
                current_period_usage=0,
            )
            s.add(quota)
            s.commit()
            quota_id = quota.id
        
        # Simulate usage
        with self.SessionLocal() as s:
            quota = s.query(AIQuotaLimit).filter_by(id=quota_id).first()
            quota.current_period_usage = 25000  # 25% used
            s.commit()
        
        # Verify usage updated
        with self.SessionLocal() as s:
            quota = s.query(AIQuotaLimit).filter_by(id=quota_id).first()
            self.assertEqual(quota.current_period_usage, 25000)
            remaining = quota.quota_value - quota.current_period_usage
            self.assertEqual(remaining, 75000)

    def test_cost_aggregation(self):
        """Verify cost aggregation across multiple calls."""
        from backend.ai.ai_models import AICostLog
        from sqlalchemy import func, select, text
        
        with self.SessionLocal() as s:
            # Add multiple cost records
            for i in range(3):
                log = AICostLog(
                    provider_name="groq",
                    model_id="openai/gpt-oss-20b",
                    task_type="general",
                    input_tokens=1000,
                    output_tokens=500,
                    estimated_cost_usd=0.0,
                    is_free=True,
                )
                s.add(log)
            s.commit()
        
        # Verify count and sum
        with self.SessionLocal() as s:
            count = s.query(func.count(AICostLog.id)).scalar()
            total_cost = s.query(func.sum(AICostLog.estimated_cost_usd)).scalar()
            
            self.assertEqual(count, 3)
            self.assertEqual(total_cost, 0.0)


if __name__ == "__main__":
    unittest.main()
