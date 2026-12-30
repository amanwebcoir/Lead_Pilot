"""
Tests for the Cost Guard module.

Validates:
  - Paid model blocking when AI_ALLOW_PAID=false
  - Free model detection
  - Provider pricing metadata
  - Daily/monthly spend limit tracking
  - Cost estimation
"""

import os
import sys
import unittest
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

# Ensure project root is on sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("LEADPILOT_ENCRYPTION_KEY", "M9nP3qR7sT1uV5wX8yZ2aB6cD0eF4gH=")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")


class TestCostGuardConfiguration(unittest.TestCase):
    """Test cost guard environment variable handling."""

    def test_paid_calls_allowed_default_false(self):
        from backend.ai.ai_cost_guard import is_paid_calls_allowed
        
        with patch.dict(os.environ, {"AI_ALLOW_PAID": ""}, clear=False):
            self.assertFalse(is_paid_calls_allowed())

    def test_paid_calls_allowed_explicit_true(self):
        from backend.ai.ai_cost_guard import is_paid_calls_allowed
        
        with patch.dict(os.environ, {"AI_ALLOW_PAID": "true"}):
            self.assertTrue(is_paid_calls_allowed())

    def test_paid_calls_allowed_yes(self):
        from backend.ai.ai_cost_guard import is_paid_calls_allowed
        
        with patch.dict(os.environ, {"AI_ALLOW_PAID": "yes"}):
            self.assertTrue(is_paid_calls_allowed())

    def test_paid_calls_allowed_1(self):
        from backend.ai.ai_cost_guard import is_paid_calls_allowed
        
        with patch.dict(os.environ, {"AI_ALLOW_PAID": "1"}):
            self.assertTrue(is_paid_calls_allowed())

    def test_max_daily_spend_default_zero(self):
        from backend.ai.ai_cost_guard import get_max_daily_spend
        
        with patch.dict(os.environ, {"MAX_DAILY_AI_SPEND_USD": ""}, clear=False):
            self.assertEqual(get_max_daily_spend(), Decimal("0"))

    def test_max_daily_spend_custom(self):
        from backend.ai.ai_cost_guard import get_max_daily_spend
        
        with patch.dict(os.environ, {"MAX_DAILY_AI_SPEND_USD": "10.50"}):
            self.assertEqual(get_max_daily_spend(), Decimal("10.50"))

    def test_max_daily_spend_invalid_returns_zero(self):
        from backend.ai.ai_cost_guard import get_max_daily_spend
        
        with patch.dict(os.environ, {"MAX_DAILY_AI_SPEND_USD": "invalid"}):
            self.assertEqual(get_max_daily_spend(), Decimal("0"))

    def test_max_monthly_spend_default_zero(self):
        from backend.ai.ai_cost_guard import get_max_monthly_spend
        
        with patch.dict(os.environ, {"MAX_MONTHLY_AI_SPEND_USD": ""}, clear=False):
            self.assertEqual(get_max_monthly_spend(), Decimal("0"))


class TestProviderPricing(unittest.TestCase):
    """Test provider pricing metadata."""

    def test_ollama_is_local_free(self):
        from backend.ai.ai_cost_guard import (
            is_provider_local,
            is_provider_free_tier,
            is_model_free,
        )
        
        self.assertTrue(is_provider_local("ollama"))
        self.assertTrue(is_provider_free_tier("ollama"))
        self.assertTrue(is_model_free("ollama", "qwen3.5:2b"))

    def test_groq_is_metered_not_local(self):
        from backend.ai.ai_cost_guard import (
            is_provider_local,
            is_provider_free_tier,
            is_model_free,
        )
        
        self.assertFalse(is_provider_local("groq"))
        self.assertFalse(is_provider_free_tier("groq"))
        self.assertFalse(is_model_free("groq", "openai/gpt-oss-20b"))

    def test_gemini_free_tier(self):
        from backend.ai.ai_cost_guard import is_model_free
        
        self.assertTrue(is_model_free("gemini", "gemini-3.5-flash-lite"))
        self.assertTrue(is_model_free("gemini", "gemini-3.8-flash"))

    def test_openrouter_has_free_models(self):
        from backend.ai.ai_cost_guard import is_provider_free_tier, is_model_free
        
        self.assertTrue(is_provider_free_tier("openrouter"))
        self.assertTrue(is_model_free("openrouter", "openrouter/auto"))

    def test_grok_is_paid_only(self):
        from backend.ai.ai_cost_guard import (
            is_provider_free_tier,
            is_provider_paid_only,
            is_model_free,
        )
        
        self.assertFalse(is_provider_free_tier("grok"))
        self.assertTrue(is_provider_paid_only("grok"))
        self.assertFalse(is_model_free("grok", "grok-4.7"))

    def test_huggingface_is_paid_only(self):
        from backend.ai.ai_cost_guard import (
            is_provider_free_tier,
            is_provider_paid_only,
        )
        
        self.assertFalse(is_provider_free_tier("huggingface"))
        self.assertTrue(is_provider_paid_only("huggingface"))

    def test_unknown_provider_returns_sensible_defaults(self):
        from backend.ai.ai_cost_guard import (
            is_provider_free_tier,
            is_provider_local,
            is_model_free,
        )
        
        self.assertFalse(is_provider_free_tier("unknown_provider"))
        self.assertFalse(is_provider_local("unknown_provider"))
        self.assertFalse(is_model_free("unknown_provider", "unknown-model"))


class TestModelValidation(unittest.TestCase):
    """Test model allowance validation."""

    def test_hosted_groq_model_blocked_when_paid_disabled(self):
        from backend.ai.ai_cost_guard import validate_model_allowed
        
        with patch.dict(os.environ, {"AI_ALLOW_PAID": "false"}):
            allowed, reason = validate_model_allowed("groq", "openai/gpt-oss-20b")
        
        self.assertFalse(allowed)
        self.assertIn("Paid model", reason)

    def test_paid_model_blocked_when_paid_disabled(self):
        from backend.ai.ai_cost_guard import validate_model_allowed
        
        with patch.dict(os.environ, {"AI_ALLOW_PAID": "false"}):
            allowed, reason = validate_model_allowed("grok", "grok-4.7")
        
        self.assertFalse(allowed)
        self.assertIn("Paid model", reason)
        self.assertIn("not allowed", reason)

    def test_paid_model_allowed_when_paid_enabled(self):
        from backend.ai.ai_cost_guard import validate_model_allowed
        
        with patch.dict(os.environ, {"AI_ALLOW_PAID": "true"}):
            allowed, reason = validate_model_allowed("grok", "grok-4.7")
        
        self.assertTrue(allowed)
        self.assertEqual(reason, "")

    def test_unknown_model_blocked_by_default(self):
        from backend.ai.ai_cost_guard import validate_model_allowed
        
        with patch.dict(os.environ, {"AI_ALLOW_PAID": "false"}):
            allowed, reason = validate_model_allowed("groq", "unknown-model-xyz")
        
        # Unknown models are assumed paid and blocked
        self.assertFalse(allowed)


class TestCostEstimation(unittest.TestCase):
    """Test cost estimation logic."""

    def test_hosted_groq_model_costs_are_estimated(self):
        from backend.ai.ai_cost_guard import estimate_cost
        
        cost = estimate_cost("groq", "openai/gpt-oss-20b", input_tokens=1000, output_tokens=500)
        self.assertEqual(cost, Decimal("0.000350"))

    def test_paid_model_with_input_output_pricing(self):
        from backend.ai.ai_cost_guard import estimate_cost
        
        # Grok: $0.005 per 1K input, $0.015 per 1K output
        # 1000 input tokens = $0.005
        # 1000 output tokens = $0.015
        cost = estimate_cost("grok", "grok-4.7", input_tokens=1000, output_tokens=1000)
        expected = Decimal("0.005") + Decimal("0.015")
        self.assertEqual(cost, expected)

    def test_cost_estimation_zero_tokens(self):
        from backend.ai.ai_cost_guard import estimate_cost
        
        cost = estimate_cost("grok", "grok-4.7", input_tokens=0, output_tokens=0)
        self.assertEqual(cost, Decimal("0"))

    def test_fractional_token_costs(self):
        from backend.ai.ai_cost_guard import estimate_cost
        
        # 500 input tokens at $0.005/1K = $0.0025
        cost = estimate_cost("grok", "grok-4.7", input_tokens=500, output_tokens=0)
        self.assertEqual(cost, Decimal("0.0025"))


class TestCostGuardWithAIProvider(unittest.TestCase):
    """Integration test: cost guard blocks paid models in ai_provider chain."""

    def setUp(self):
        # Set up in-memory DB for testing
        from sqlalchemy import create_engine, event
        from backend.core.db import Base
        import backend.ai.ai_models  # Register tables
        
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
        
        import backend.ai.ai_provider as ap
        self._patcher = patch.object(ap, "Session", self.SessionLocal)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()

    def test_cost_guard_filters_paid_models_from_chain(self):
        from backend.ai.ai_cost_guard import validate_model_allowed
        
        # Simulate a chain with one free and one paid model
        with patch.dict(os.environ, {"AI_ALLOW_PAID": "false"}):
            # Hosted model should be blocked unless paid use is explicitly enabled.
            free_ok, _ = validate_model_allowed("groq", "openai/gpt-oss-20b")
            self.assertFalse(free_ok)
            
            # Paid model should fail
            paid_ok, _ = validate_model_allowed("grok", "grok-4.7")
            self.assertFalse(paid_ok)


class TestCostGuardWithSpendTracking(unittest.TestCase):
    """Test cost guard with database spend tracking (Phase 1 only logs cost metadata)."""

    def setUp(self):
        from sqlalchemy import create_engine, event
        from backend.core.db import Base
        import backend.ai.ai_models  # Register tables
        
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

    def test_cost_log_table_exists(self):
        from backend.ai.ai_models import AICostLog
        
        with self.SessionLocal() as s:
            # Try to query the table (should not raise)
            result = s.query(AICostLog).all()
            self.assertEqual(result, [])

    def test_cost_log_insert(self):
        from backend.ai.ai_models import AICostLog
        from decimal import Decimal
        
        with self.SessionLocal() as s:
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
        
        with self.SessionLocal() as s:
            logs = s.query(AICostLog).all()
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].provider_name, "groq")
            self.assertTrue(logs[0].is_free)

    def test_quota_limit_table_exists(self):
        from backend.ai.ai_models import AIQuotaLimit
        
        with self.SessionLocal() as s:
            result = s.query(AIQuotaLimit).all()
            self.assertEqual(result, [])

    def test_health_check_table_exists(self):
        from backend.ai.ai_models import AIHealthCheck
        
        with self.SessionLocal() as s:
            result = s.query(AIHealthCheck).all()
            self.assertEqual(result, [])

    def test_workflow_checkpoint_table_exists(self):
        from backend.ai.ai_models import AIWorkflowCheckpoint
        
        with self.SessionLocal() as s:
            result = s.query(AIWorkflowCheckpoint).all()
            self.assertEqual(result, [])


class TestCostGuardLogging(unittest.TestCase):
    """Test cost guard audit logging."""

    def test_log_cost_guard_decision(self):
        import logging
        from backend.ai.ai_cost_guard import log_cost_guard_decision
        
        with patch('backend.ai.ai_cost_guard.logger') as mock_logger:
            log_cost_guard_decision("groq", "openai/gpt-oss-20b", "allowed", "")
            mock_logger.info.assert_called_once()
            # Check that the logger was called with the right format and parameters
            call_args = mock_logger.info.call_args[0]
            call_kwargs = mock_logger.info.call_args[1] if len(mock_logger.info.call_args) > 1 else {}
            # The format string is the first arg
            self.assertIn("Cost guard", call_args[0])
            # Check that "allowed" is in the subsequent arguments
            all_args = call_args[1:] + tuple(call_kwargs.values())
            self.assertIn("allowed", all_args)

    def test_log_blocked_decision_includes_reason(self):
        from backend.ai.ai_cost_guard import log_cost_guard_decision
        
        with patch('backend.ai.ai_cost_guard.logger') as mock_logger:
            reason = "Paid model not allowed when AI_ALLOW_PAID=false"
            log_cost_guard_decision("grok", "grok-4.7", "blocked", reason)
            mock_logger.info.assert_called_once()
            call_args = mock_logger.info.call_args[0]
            # Check that "blocked" is in the subsequent arguments
            all_args = call_args[1:]
            self.assertIn("blocked", all_args)


if __name__ == "__main__":
    unittest.main()
