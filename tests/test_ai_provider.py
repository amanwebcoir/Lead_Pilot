"""
Tests for the Multi-Key + Multi-Model AI Provider Manager.

All external API calls are mocked. The tests use an in-memory SQLite DB
so they never touch the production data file.
"""

import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch, PropertyMock

# ---------------------------------------------------------------------------
# Ensure the project root is on sys.path before any project imports
# ---------------------------------------------------------------------------
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Set a stable encryption key so security.py doesn't generate a random one
os.environ.setdefault("LEADPILOT_ENCRYPTION_KEY", "M9nP3qR7sT1uV5wX8yZ2aB6cD0eF4gH=")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("GROQ_API_KEY", "")


# ---------------------------------------------------------------------------
# Helpers — build a fresh in-memory engine + session for each test
# ---------------------------------------------------------------------------

def _make_in_memory_session():
    """Return a fresh Session bound to an in-memory SQLite DB."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from backend.core.db import Base

    # Import ai_models so the tables are registered with Base
    import backend.ai.ai_models  # noqa: F401

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _pragmas(conn, _rec):
        conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


# ---------------------------------------------------------------------------
# Tests: backend/core/security.py
# ---------------------------------------------------------------------------

class TestSecurity(unittest.TestCase):
    def test_round_trip(self):
        from backend.core.security import encrypt_key, decrypt_key

        original = "sk-test-secret-key-1234"
        token = encrypt_key(original)
        self.assertNotEqual(token, original)
        self.assertEqual(decrypt_key(token), original)

    def test_empty_string(self):
        from backend.core.security import encrypt_key, decrypt_key

        self.assertEqual(encrypt_key(""), "")
        self.assertEqual(decrypt_key(""), "")

    def test_invalid_token_returns_empty(self):
        from backend.core.security import decrypt_key

        result = decrypt_key("not-a-valid-fernet-token")
        self.assertEqual(result, "")

    def test_mask_key_normal(self):
        from backend.core.security import mask_key

        self.assertEqual(mask_key("sk-abcdef1234"), "sk-a...1234")

    def test_mask_key_short(self):
        from backend.core.security import mask_key

        self.assertEqual(mask_key("ab"), "****")

    def test_mask_key_empty(self):
        from backend.core.security import mask_key

        self.assertEqual(mask_key(""), "")


# ---------------------------------------------------------------------------
# Tests: error classification
# ---------------------------------------------------------------------------

class TestClassifyError(unittest.TestCase):
    def test_rate_limit_by_status(self):
        from backend.ai.ai_provider import classify_error

        exc = Exception("too many requests")
        exc.status_code = 429
        self.assertEqual(classify_error(exc), "rate_limit")

    def test_rate_limit_by_message(self):
        from backend.ai.ai_provider import classify_error

        self.assertEqual(classify_error(Exception("Rate limit exceeded")), "rate_limit")

    def test_auth_error(self):
        from backend.ai.ai_provider import classify_error

        exc = Exception("Unauthorized")
        exc.status_code = 401
        self.assertEqual(classify_error(exc), "auth_error")

    def test_model_not_found(self):
        from backend.ai.ai_provider import classify_error

        exc = Exception("model not found")
        exc.status_code = 404
        self.assertEqual(classify_error(exc), "model_not_found")

    def test_server_error(self):
        from backend.ai.ai_provider import classify_error

        exc = Exception("Internal server error")
        exc.status_code = 500
        self.assertEqual(classify_error(exc), "server_error")

    def test_timeout_by_message(self):
        from backend.ai.ai_provider import classify_error

        self.assertEqual(classify_error(Exception("read timeout")), "timeout")

    def test_unknown(self):
        from backend.ai.ai_provider import classify_error

        self.assertEqual(classify_error(Exception("something unexpected")), "unknown_error")


# ---------------------------------------------------------------------------
# Tests: in-memory cooldown helpers
# ---------------------------------------------------------------------------

class TestCooldowns(unittest.TestCase):
    def setUp(self):
        import backend.ai.ai_provider as ap
        # Reset in-memory caches before each test
        with ap._cooldown_lock:
            ap._key_cooldowns.clear()
            ap._model_cooldowns.clear()

    def test_key_not_in_cooldown_initially(self):
        from backend.ai.ai_provider import _is_key_in_cooldown
        self.assertFalse(_is_key_in_cooldown(999))

    def test_key_in_cooldown_after_set(self):
        from backend.ai.ai_provider import _set_key_cooldown, _is_key_in_cooldown
        _set_key_cooldown(1, minutes=5)
        self.assertTrue(_is_key_in_cooldown(1))

    def test_key_cooldown_zero_does_nothing(self):
        from backend.ai.ai_provider import _set_key_cooldown, _is_key_in_cooldown
        _set_key_cooldown(2, minutes=0)
        self.assertFalse(_is_key_in_cooldown(2))

    def test_model_in_cooldown_after_set(self):
        from backend.ai.ai_provider import _set_model_cooldown, _is_model_in_cooldown
        _set_model_cooldown(10, minutes=10)
        self.assertTrue(_is_model_in_cooldown(10))


# ---------------------------------------------------------------------------
# Tests: fallback chain construction (using in-memory DB)
# ---------------------------------------------------------------------------

class TestFallbackChain(unittest.TestCase):
    def setUp(self):
        self._Session = _make_in_memory_session()
        # Patch Session in ai_provider to use our in-memory version
        import backend.ai.ai_provider as ap
        import backend.ai.ai_models as am

        self._ap = ap
        self._am = am
        self._patcher = patch.object(ap, "Session", self._Session)
        self._patcher.start()
        # These tests exercise database routing independently of the default
        # local Ollama environment slot.
        self._env_patcher = patch.object(ap, "_get_environment_provider_slots", return_value=[])
        self._env_patcher.start()

        import backend.ai.ai_provider as _ap2
        with _ap2._cooldown_lock:
            _ap2._key_cooldowns.clear()
            _ap2._model_cooldowns.clear()

    def tearDown(self):
        self._env_patcher.stop()
        self._patcher.stop()

    def _add_provider_key_model(self, session_factory, pname="groq"):
        from backend.core.security import encrypt_key
        with session_factory() as s:
            prov = self._am.AIProvider(
                provider_name=pname,
                display_name=pname.title(),
                base_url="https://api.example.com/v1",
                enabled=True,
                priority=10,
            )
            s.add(prov)
            s.flush()

            key = self._am.AIProviderKey(
                provider_id=prov.id,
                friendly_name="Test key",
                encrypted_api_key=encrypt_key("sk-test-key"),
                enabled=True,
                priority=100,
                health_status="unknown",
            )
            s.add(key)

            model = self._am.AIModel(
                provider_id=prov.id,
                model_id="test-model-v1",
                display_name="Test Model",
                enabled=True,
                priority=100,
                capabilities='["chat"]',
                max_tokens=4096,
                health_status="unknown",
            )
            s.add(model)
            s.commit()

    def test_empty_chain_when_no_providers(self):
        chain = self._ap._get_fallback_chain("general")
        self.assertEqual(chain, [])

    def test_environment_keys_and_models_build_safe_priority_slots(self):
        variables = {
            f"{provider}_{suffix}": ""
            for provider in ("GROQ", "OLLAMA", "OPENROUTER", "GEMINI", "HUGGINGFACE")
            for suffix in ("API_KEY", "API_KEYS", "MODEL", "MODELS")
        }
        variables["HF_TOKEN"] = ""
        variables.update(
            {
                "GROQ_API_KEYS": "dummy-groq-one,dummy-groq-two",
                "GROQ_MODELS": "groq-model-one,groq-model-two",
                "OLLAMA_API_KEY": "ollama-key",
                "OLLAMA_MODEL": "gemma4:e4b",
            }
        )
        self._add_provider_key_model(self._Session)

        with patch.dict(os.environ, variables):
            self._env_patcher.stop()
            chain = self._ap._get_fallback_chain("general")
            summary = self._ap.get_environment_provider_summary()
            self._env_patcher.start()

        # Groq: 2 keys × 2 models = 4 slots, Ollama: 1 key × 1 model = 1 slot, Total = 5
        self.assertEqual(len(chain), 5)
        self.assertEqual(chain[0]["provider_name"], "groq")
        self.assertEqual(chain[0]["plain_key"], "dummy-groq-one")
        self.assertEqual(chain[0]["model_id"], "groq-model-one")
        self.assertTrue(all(slot["source"] == "environment" for slot in chain))
        self.assertTrue(all(slot["key_id"] is None for slot in chain))
        self.assertEqual(
            [(provider["provider_name"], provider["api_key_count"]) for provider in summary],
            [("groq", 2), ("ollama", 1)],
        )
        self.assertNotIn("dummy-groq-one", json.dumps(summary))
        self.assertNotIn("ollama-key", json.dumps(summary))

    def test_chain_built_correctly(self):
        self._add_provider_key_model(self._Session)
        chain = self._ap._get_fallback_chain("general")
        self.assertEqual(len(chain), 1)
        slot = chain[0]
        self.assertEqual(slot["provider_name"], "groq")
        self.assertEqual(slot["model_id"], "test-model-v1")
        self.assertEqual(slot["plain_key"], "sk-test-key")

    def test_disabled_provider_excluded(self):
        from backend.core.security import encrypt_key
        with self._Session() as s:
            prov = self._am.AIProvider(
                provider_name="disabled_prov",
                display_name="Disabled",
                base_url="https://api.example.com/v1",
                enabled=False,
                priority=10,
            )
            s.add(prov)
            s.flush()
            key = self._am.AIProviderKey(
                provider_id=prov.id,
                friendly_name="K1",
                encrypted_api_key=encrypt_key("sk-x"),
                enabled=True,
                priority=100,
                health_status="unknown",
            )
            s.add(key)
            model = self._am.AIModel(
                provider_id=prov.id,
                model_id="m1",
                enabled=True,
                priority=100,
                capabilities='["chat"]',
                max_tokens=4096,
                health_status="unknown",
            )
            s.add(model)
            s.commit()

        chain = self._ap._get_fallback_chain("general")
        self.assertEqual(chain, [])

    def test_disabled_key_excluded(self):
        from backend.core.security import encrypt_key
        with self._Session() as s:
            prov = self._am.AIProvider(
                provider_name="p_disabled_key",
                display_name="P",
                base_url="https://x",
                enabled=True,
                priority=10,
            )
            s.add(prov)
            s.flush()
            key = self._am.AIProviderKey(
                provider_id=prov.id,
                friendly_name="K",
                encrypted_api_key=encrypt_key("sk-k"),
                enabled=False,
                priority=100,
                health_status="unknown",
            )
            s.add(key)
            model = self._am.AIModel(
                provider_id=prov.id,
                model_id="m-x",
                enabled=True,
                priority=100,
                capabilities='["chat"]',
                max_tokens=4096,
                health_status="unknown",
            )
            s.add(model)
            s.commit()

        chain = self._ap._get_fallback_chain("general")
        self.assertEqual(chain, [])

    def test_key_in_cooldown_excluded(self):
        self._add_provider_key_model(self._Session)
        chain_before = self._ap._get_fallback_chain("general")
        self.assertEqual(len(chain_before), 1)

        key_id = chain_before[0]["key_id"]
        self._ap._set_key_cooldown(key_id, minutes=10)

        chain_after = self._ap._get_fallback_chain("general")
        self.assertEqual(chain_after, [])

    def test_model_without_chat_excluded(self):
        from backend.core.security import encrypt_key
        with self._Session() as s:
            prov = self._am.AIProvider(
                provider_name="no_chat_prov",
                display_name="NC",
                base_url="https://nc",
                enabled=True,
                priority=10,
            )
            s.add(prov)
            s.flush()
            key = self._am.AIProviderKey(
                provider_id=prov.id,
                friendly_name="K",
                encrypted_api_key=encrypt_key("sk-nc"),
                enabled=True,
                priority=100,
                health_status="unknown",
            )
            s.add(key)
            model = self._am.AIModel(
                provider_id=prov.id,
                model_id="embed-only",
                enabled=True,
                priority=100,
                capabilities='["embeddings"]',
                max_tokens=4096,
                health_status="unknown",
            )
            s.add(model)
            s.commit()

        chain = self._ap._get_fallback_chain("general")
        self.assertEqual(chain, [])


# ---------------------------------------------------------------------------
# Tests: execute_ai_request with mocked OpenAI client
# ---------------------------------------------------------------------------

def _make_mock_choice(content: str):
    msg = MagicMock()
    msg.content = content
    choice = MagicMock()
    choice.message = msg
    return choice


def _make_mock_resp(content: str):
    resp = MagicMock()
    resp.choices = [_make_mock_choice(content)]
    return resp


class TestExecuteAIRequest(unittest.TestCase):
    def setUp(self):
        self._Session = _make_in_memory_session()
        import backend.ai.ai_provider as ap
        import backend.ai.ai_models as am

        self._ap = ap
        self._am = am
        self._sess_patcher = patch.object(ap, "Session", self._Session)
        self._sess_patcher.start()
        self._env_patcher = patch.object(ap, "_get_environment_provider_slots", return_value=[])
        self._env_patcher.start()

        with ap._cooldown_lock:
            ap._key_cooldowns.clear()
            ap._model_cooldowns.clear()

        # Suppress throttle delay
        self._throttle_patcher = patch.object(ap, "_wait_provider_slot", return_value=None)
        self._throttle_patcher.start()

        # Suppress DB logging
        self._log_patcher = patch.object(ap, "_log_request", return_value=None)
        self._log_patcher.start()

        # Suppress DB record callbacks to keep tests fast
        self._rks_patcher = patch.object(ap, "_record_key_success", return_value=None)
        self._rks_patcher.start()
        self._rms_patcher = patch.object(ap, "_record_model_success", return_value=None)
        self._rms_patcher.start()
        self._rkf_patcher = patch.object(ap, "_record_key_failure", return_value=None)
        self._rkf_patcher.start()
        self._rmf_patcher = patch.object(ap, "_record_model_failure", return_value=None)
        self._rmf_patcher.start()

        # AI provider tests use mocked requests. Explicitly allow their test
        # slots and bypass persistent spend writes; no hosted call is made.
        self._paid_guard_patcher = patch("backend.ai.ai_cost_guard.is_paid_calls_allowed", return_value=True)
        self._paid_guard_patcher.start()
        self._reservation_patcher = patch("backend.ai.ai_cost_guard.reserve_ai_usage", return_value=(True, ""))
        self._reservation_patcher.start()
        self._model_guard_patcher = patch.object(ap, "_validate_model_cost", return_value=(True, ""))
        self._model_guard_patcher.start()

        self._add_slot()

    def _add_slot(self, pname="groq"):
        from backend.core.security import encrypt_key
        with self._Session() as s:
            prov = self._am.AIProvider(
                provider_name=pname,
                display_name=pname.title(),
                base_url="https://api.example.com/v1",
                enabled=True,
                priority=10,
            )
            s.add(prov)
            s.flush()
            key = self._am.AIProviderKey(
                provider_id=prov.id,
                friendly_name="K1",
                encrypted_api_key=encrypt_key("sk-k1"),
                enabled=True,
                priority=100,
                health_status="unknown",
            )
            s.add(key)
            model = self._am.AIModel(
                provider_id=prov.id,
                model_id="fast-model",
                display_name="Fast",
                enabled=True,
                priority=100,
                capabilities='["chat"]',
                max_tokens=4096,
                health_status="unknown",
            )
            s.add(model)
            s.commit()

    def tearDown(self):
        self._env_patcher.stop()
        self._sess_patcher.stop()
        self._throttle_patcher.stop()
        self._log_patcher.stop()
        self._rks_patcher.stop()
        self._rms_patcher.stop()
        self._rkf_patcher.stop()
        self._rmf_patcher.stop()
        self._paid_guard_patcher.stop()
        self._reservation_patcher.stop()
        self._model_guard_patcher.stop()

    def test_success_path(self):
        with patch("backend.ai.ai_provider._attempt_request", return_value=(True, "Hello world", "")):
            result = self._ap.execute_ai_request("test prompt")
        self.assertTrue(result.success)
        self.assertEqual(result.content, "Hello world")
        self.assertFalse(result.fallback_used)
        self.assertEqual(result.attempts, 1)

    def test_environment_request_is_logged_without_database_health_updates(self):
        from backend.ai.ai_models import AIRequestLog

        self._log_patcher.stop()
        self._log_patcher = patch.object(
            self._ap, "_log_request", wraps=self._ap._log_request
        )
        self._log_patcher.start()
        slot = {
            "provider_name": "gemini",
            "display_name": "Google Gemini",
            "base_url": "https://example.test/v1",
            "key_id": None,
            "plain_key": "dummy-env-key",
            "model_db_id": None,
            "model_id": "gemini-test-model",
            "capabilities": ["chat"],
            "max_tokens": 4096,
            "source": "environment",
            "key_label": ".env key 1",
        }

        with patch.object(self._ap, "_get_fallback_chain", return_value=[slot]):
            with patch(
                "backend.ai.ai_provider._attempt_request",
                return_value=(True, "mocked response", ""),
            ):
                result = self._ap.execute_ai_request("test prompt")

        self.assertTrue(result.success)
        self.assertIsNone(result.provider_key_id)
        self._ap._record_key_success.assert_not_called()
        self._ap._record_model_success.assert_not_called()
        with self._Session() as session:
            log = session.query(AIRequestLog).one()
            self.assertEqual(log.provider_name, "gemini")
            self.assertEqual(log.model_id, "gemini-test-model")
            self.assertIsNone(log.provider_key_id)
            self.assertTrue(log.success)
        stats = self._ap.get_ai_stats()
        self.assertEqual(stats["by_provider"]["gemini"]["total"], 1)
        self.assertEqual(stats["by_model"]["gemini-test-model"]["success"], 1)
        recent_logs = self._ap.get_recent_ai_logs()
        self.assertEqual(recent_logs[0]["source"], "environment")
        self.assertEqual(recent_logs[0]["model"], "gemini-test-model")
        self.assertNotIn("dummy-env-key", json.dumps(recent_logs))

    def test_environment_auth_failure_does_not_update_database_health(self):
        slot = {
            "provider_name": "groq",
            "display_name": "Groq",
            "base_url": "https://example.test/v1",
            "key_id": None,
            "plain_key": "dummy-env-key",
            "model_db_id": None,
            "model_id": "groq-test-model",
            "capabilities": ["chat"],
            "max_tokens": 4096,
            "source": "environment",
            "key_label": ".env key 1",
        }
        with patch.object(self._ap, "_get_fallback_chain", return_value=[slot]):
            with patch(
                "backend.ai.ai_provider._attempt_request",
                return_value=(False, "Invalid API key", "auth_error"),
            ):
                result = self._ap.execute_ai_request("test prompt")

        self.assertFalse(result.success)
        self._ap._record_key_failure.assert_not_called()
        self._ap._record_model_failure.assert_not_called()

    def test_provider_error_redacts_environment_api_key(self):
        secret = "dummy-env-key"
        slot = {
            "plain_key": secret,
            "base_url": "https://example.test/v1",
            "model_id": "test-model",
            "max_tokens": 16,
        }

        with patch("openai.OpenAI", side_effect=RuntimeError(f"request failed with {secret}")):
            success, message, _ = self._ap._attempt_request(
                "test prompt", "system", slot
            )

        self.assertFalse(success)
        self.assertNotIn(secret, message)
        self.assertIn("[REDACTED]", message)

    def test_failure_no_chain(self):
        # Temporarily clear all providers
        with patch.object(self._ap, "_get_fallback_chain", return_value=[]):
            result = self._ap.execute_ai_request("test prompt")
        self.assertFalse(result.success)
        self.assertEqual(result.error_category, "no_providers")

    def test_rate_limit_breaks_slot(self):
        """Rate limit should break out of the slot loop and try next slot (none here)."""
        with patch("backend.ai.ai_provider._attempt_request", return_value=(False, "429 rate limit", "rate_limit")):
            result = self._ap.execute_ai_request("test prompt")
        self.assertFalse(result.success)
        self.assertEqual(result.error_category, "rate_limit")

    def test_auth_error_breaks_slot(self):
        with patch("backend.ai.ai_provider._attempt_request", return_value=(False, "Invalid API key", "auth_error")):
            result = self._ap.execute_ai_request("test prompt")
        self.assertFalse(result.success)
        self.assertEqual(result.error_category, "auth_error")

    def test_model_not_found_breaks_slot(self):
        with patch("backend.ai.ai_provider._attempt_request", return_value=(False, "model not found", "model_not_found")):
            result = self._ap.execute_ai_request("test prompt")
        self.assertFalse(result.success)
        self.assertEqual(result.error_category, "model_not_found")

    def test_transient_retries_then_fails(self):
        """Transient errors should retry up to MAX_RETRY_TRANSIENT times."""
        call_count = 0

        def fake_attempt(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return False, "server error", "server_error"

        with patch("backend.ai.ai_provider._attempt_request", side_effect=fake_attempt):
            with patch("time.sleep", return_value=None):
                result = self._ap.execute_ai_request("test prompt")

        self.assertFalse(result.success)
        # 1 initial + MAX_RETRY_TRANSIENT retries
        self.assertEqual(call_count, 1 + self._ap.MAX_RETRY_TRANSIENT)

    def test_empty_response_retries_once(self):
        """Empty response should retry once then give up on that slot."""
        call_count = 0

        def fake_attempt(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return False, "AI returned an empty response.", "empty_response"

        with patch("backend.ai.ai_provider._attempt_request", side_effect=fake_attempt):
            result = self._ap.execute_ai_request("test prompt")

        self.assertFalse(result.success)
        self.assertEqual(call_count, 2)  # 1 initial + 1 retry

    def test_fallback_to_second_provider(self):
        """When first slot fails with rate_limit, second slot succeeds."""
        self._add_slot(pname="ollama")  # adds the supported local fallback

        attempts = []

        def fake_attempt(prompt, system, slot, temperature=0.35):
            attempts.append(slot["provider_name"])
            if slot["provider_name"] == "groq":
                return False, "rate limited", "rate_limit"
            return True, "Fallback success", ""

        with patch("backend.ai.ai_provider._validate_model_cost", return_value=(True, "")):
            with patch("backend.ai.ai_provider._attempt_request", side_effect=fake_attempt):
                result = self._ap.execute_ai_request("test prompt")

        self.assertTrue(result.success)
        self.assertEqual(result.content, "Fallback success")
        self.assertTrue(result.fallback_used)
        self.assertIn("groq", attempts)
        self.assertIn("ollama", attempts)


# ---------------------------------------------------------------------------
# Tests: ai_with_fallback backward-compatible wrapper
# ---------------------------------------------------------------------------

class TestAiWithFallback(unittest.TestCase):
    def test_returns_tuple_on_success(self):
        from backend.ai.ai_provider import ai_with_fallback

        with patch("backend.ai.ai_provider.execute_ai_request") as mock_exec:
            from backend.ai.ai_provider import AIResult
            mock_exec.return_value = AIResult(success=True, content="Result text")
            ok, text = ai_with_fallback("prompt")

        self.assertTrue(ok)
        self.assertEqual(text, "Result text")

    def test_returns_tuple_on_failure(self):
        from backend.ai.ai_provider import ai_with_fallback

        with patch("backend.ai.ai_provider.execute_ai_request") as mock_exec:
            from backend.ai.ai_provider import AIResult
            mock_exec.return_value = AIResult(
                success=False,
                error_message="All providers failed.",
                error_category="rate_limit",
            )
            ok, text = ai_with_fallback("prompt")

        self.assertFalse(ok)
        self.assertIn("failed", text.lower())


# ---------------------------------------------------------------------------
# Tests: services.ai() backward compatibility
# ---------------------------------------------------------------------------

class TestServicesAI(unittest.TestCase):
    def test_falls_back_to_legacy_when_no_chain(self):
        """
        When the multi-provider manager has no chain, services.ai() should
        fall through to the legacy Groq path (or return a sensible error).
        """
        with patch("backend.ai.ai_provider._get_fallback_chain", return_value=[]):
            with patch.dict(os.environ, {"GROQ_API_KEY": ""}):
                from backend.services.services import ai
                ok, msg = ai("test prompt")

        self.assertFalse(ok)
        self.assertIn("API key", msg)

    def test_uses_new_manager_when_chain_available(self):
        from backend.ai.ai_provider import AIResult

        with patch("backend.ai.ai_provider._get_fallback_chain", return_value=[{"dummy": True}]):
            with patch("backend.ai.ai_provider.ai_with_fallback", return_value=(True, "Manager result")):
                from backend.services.services import ai
                ok, msg = ai("test prompt")

        self.assertTrue(ok)
        self.assertEqual(msg, "Manager result")


# ---------------------------------------------------------------------------
# Tests: AIModel.get_capabilities()
# ---------------------------------------------------------------------------

class TestAIModelCapabilities(unittest.TestCase):
    def test_valid_json_list(self):
        from backend.ai.ai_models import AIModel
        m = AIModel()
        m.capabilities = '["chat", "json_output"]'
        self.assertEqual(m.get_capabilities(), ["chat", "json_output"])

    def test_invalid_json_returns_default(self):
        from backend.ai.ai_models import AIModel
        m = AIModel()
        m.capabilities = "not json"
        self.assertEqual(m.get_capabilities(), ["chat"])

    def test_non_list_json_returns_default(self):
        from backend.ai.ai_models import AIModel
        m = AIModel()
        m.capabilities = '{"key": "val"}'
        self.assertEqual(m.get_capabilities(), ["chat"])


# ---------------------------------------------------------------------------
# Tests: get_ai_stats (empty DB returns zeros)
# ---------------------------------------------------------------------------

class TestAIStats(unittest.TestCase):
    def setUp(self):
        self._Session = _make_in_memory_session()
        import backend.ai.ai_provider as ap
        self._ap = ap
        self._patcher = patch.object(ap, "Session", self._Session)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()

    def test_empty_db_returns_zeros(self):
        stats = self._ap.get_ai_stats(limit_hours=24)
        self.assertEqual(stats["total"], 0)
        self.assertEqual(stats["success"], 0)
        self.assertEqual(stats["failed"], 0)


# ---------------------------------------------------------------------------
# Tests: provider health summary
# ---------------------------------------------------------------------------

class TestProviderHealthSummary(unittest.TestCase):
    def setUp(self):
        self._Session = _make_in_memory_session()
        import backend.ai.ai_provider as ap
        import backend.ai.ai_models as am
        self._ap = ap
        self._am = am
        self._patcher = patch.object(ap, "Session", self._Session)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()

    def test_empty_db(self):
        result = self._ap.get_provider_health_summary()
        self.assertEqual(result, [])

    def test_provider_appears_in_summary(self):
        from backend.core.security import encrypt_key
        with self._Session() as s:
            prov = self._am.AIProvider(
                provider_name="test_summary",
                display_name="Test Summary",
                base_url="https://test",
                enabled=True,
                priority=10,
            )
            s.add(prov)
            s.flush()
            key = self._am.AIProviderKey(
                provider_id=prov.id,
                friendly_name="K",
                encrypted_api_key=encrypt_key("sk-test"),
                enabled=True,
                priority=100,
                health_status="healthy",
            )
            s.add(key)
            s.commit()

        summary = self._ap.get_provider_health_summary()
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["provider_name"], "test_summary")
        self.assertEqual(summary[0]["total_keys"], 1)
        self.assertEqual(summary[0]["healthy_keys"], 1)
        # Plaintext key must NOT appear in the summary
        key_entry = summary[0]["keys"][0]
        self.assertNotIn("sk-test", key_entry.get("masked_key", ""))
        self.assertNotIn("plain_key", key_entry)


if __name__ == "__main__":
    unittest.main(verbosity=2)
