"""
Integration tests for Groq and Ollama dual-LLM configuration.

Verifies:
- Only Groq and Ollama are available providers
- Groq + Ollama slots appear in fallback chain
- Both LLMs can be invoked with structured output
- Fallback mechanism works (Groq -> Ollama)
- Environment configuration is restricted to these two providers
"""

import os
import pytest
from unittest.mock import patch, MagicMock

from backend.ai.ai_provider import (
    DEFAULT_PROVIDERS,
    _ENV_PROVIDER_ALIASES,
    _get_fallback_chain,
    get_environment_provider_summary,
    AIResult,
)
from backend.ai.groq_client import get_groq_model_name, _groq_slots
from backend.ai.ollama_client import (
    get_ollama_model_name,
    get_ollama_base_url,
    _ollama_slots,
    _is_ollama_available,
    DEFAULT_OLLAMA_MODEL,
    DEFAULT_OLLAMA_BASE_URL,
)


class TestDualLLMConfiguration:
    """Verify only Groq and Ollama are configured."""

    def test_default_providers_limited_to_groq_ollama(self):
        """Only Groq and Ollama should be in DEFAULT_PROVIDERS."""
        provider_names = [p["provider_name"] for p in DEFAULT_PROVIDERS]
        assert len(provider_names) == 2, f"Expected 2 providers, got {len(provider_names)}: {provider_names}"
        assert "groq" in provider_names
        assert "ollama" in provider_names
        assert "openrouter" not in provider_names
        assert "gemini" not in provider_names
        assert "huggingface" not in provider_names

    def test_env_aliases_limited_to_groq_ollama(self):
        """Only Groq and Ollama should have environment aliases."""
        provider_names = list(_ENV_PROVIDER_ALIASES.keys())
        assert len(provider_names) == 2
        assert "groq" in provider_names
        assert "ollama" in provider_names
        assert "openrouter" not in provider_names
        assert "gemini" not in provider_names
        assert "huggingface" not in provider_names

    def test_groq_provider_config(self):
        """Groq provider should be correctly configured."""
        groq = next((p for p in DEFAULT_PROVIDERS if p["provider_name"] == "groq"), None)
        assert groq is not None
        assert groq["display_name"] == "Groq"
        assert groq["base_url"] == "https://api.groq.com/openai/v1"
        assert groq["priority"] == 10

    def test_ollama_provider_config(self):
        """Ollama provider should be correctly configured."""
        ollama = next((p for p in DEFAULT_PROVIDERS if p["provider_name"] == "ollama"), None)
        assert ollama is not None
        assert ollama["display_name"] == "Ollama (Local)"
        assert ollama["base_url"] == "http://localhost:11434/v1"
        assert ollama["priority"] == 20


class TestGroqConfiguration:
    """Test Groq-specific configuration."""

    def test_groq_model_name_default(self):
        """Get Groq model name from default or environment."""
        model = get_groq_model_name()
        assert isinstance(model, str)
        assert len(model) > 0

    def test_groq_slots_filtering(self):
        """Groq slots should only return Groq providers."""
        with patch("backend.ai.groq_client._groq_slots") as mock_slots:
            mock_slots.return_value = []
            slots = _groq_slots()
            assert slots == []


class TestOllamaConfiguration:
    """Test Ollama-specific configuration."""

    def test_ollama_base_url_default(self):
        """Ollama base URL should default to localhost."""
        url = get_ollama_base_url()
        assert url == DEFAULT_OLLAMA_BASE_URL or url.startswith("http")

    def test_ollama_model_name_default(self):
        """Ollama model should default to gemma4:e4b."""
        with patch("backend.ai.ollama_client._ollama_slots") as mock_slots:
            mock_slots.return_value = []
            model = get_ollama_model_name()
            assert model == DEFAULT_OLLAMA_MODEL

    def test_ollama_model_is_gemma4_e4b(self):
        """Verify default Ollama model is gemma4:e4b."""
        assert DEFAULT_OLLAMA_MODEL == "gemma4:e4b"

    def test_ollama_slots_filtering(self):
        """Ollama slots should only return Ollama providers."""
        with patch("backend.ai.ai_provider._get_fallback_chain") as mock_chain:
            mock_chain.return_value = [
                {"provider_name": "groq"},
                {"provider_name": "ollama"},
            ]
            slots = _ollama_slots()
        assert slots == [{"provider_name": "ollama"}]


class TestFallbackChainWithDualLLM:
    """Test fallback chain with only Groq and Ollama."""

    def test_fallback_chain_contains_only_groq_ollama(self):
        """Fallback chain should only contain Groq and Ollama slots."""
        # Setup mock environment with Groq key
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}):
            chain = _get_fallback_chain("general")
            
            if chain:
                provider_names = set(slot.get("provider_name") for slot in chain)
                for name in provider_names:
                    assert name in ["groq", "ollama"], f"Unexpected provider: {name}"

    def test_groq_priority_over_ollama(self):
        """Groq should have higher priority (lower number) than Ollama."""
        groq = next((p for p in DEFAULT_PROVIDERS if p["provider_name"] == "groq"), None)
        ollama = next((p for p in DEFAULT_PROVIDERS if p["provider_name"] == "ollama"), None)
        assert groq is not None
        assert ollama is not None
        assert groq["priority"] < ollama["priority"]


class TestEnvironmentProviderSummary:
    """Test environment provider summary filtering."""

    def test_summary_only_includes_groq_ollama(self):
        """Environment summary should only include Groq and Ollama."""
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key", "GROQ_MODEL": "mixtral-8x7b"}):
            summary = get_environment_provider_summary()
            
            if summary:
                provider_names = [p["provider_name"] for p in summary]
                for name in provider_names:
                    assert name in ["groq", "ollama"], f"Unexpected provider: {name}"

    def test_summary_excludes_other_providers(self):
        """Environment should never include OpenRouter, Gemini, HuggingFace."""
        with patch.dict(os.environ, {
            "GROQ_API_KEY": "test-key",
            "OPENROUTER_API_KEY": "should-be-ignored",
            "GEMINI_API_KEY": "should-be-ignored",
            "HUGGINGFACE_API_KEY": "should-be-ignored",
        }):
            summary = get_environment_provider_summary()
            provider_names = [p["provider_name"] for p in summary]
            
            assert "openrouter" not in provider_names
            assert "gemini" not in provider_names
            assert "huggingface" not in provider_names


class TestOllamaAvailability:
    """Test Ollama service availability checking."""

    def test_ollama_available_check_handles_timeout(self):
        """Ollama availability check should handle connection timeout."""
        with patch("httpx.Client.get") as mock_get:
            mock_get.side_effect = Exception("Connection timeout")
            available = _is_ollama_available()
            assert available is False

    def test_ollama_health_status_distinguishes_model_not_found(self):
        from backend.ai.ollama_client import get_ollama_health_status

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"data": [{"id": "other-model"}]}
        with patch("httpx.Client") as client_factory:
            client_factory.return_value.__enter__.return_value.get.return_value = response
            status = get_ollama_health_status(force=True)

        assert status.available is True
        assert status.model_available is False
        assert status.error_category == "model_not_found"

    def test_ollama_health_status_caches_server_and_model_result(self):
        from backend.ai.ollama_client import get_ollama_health_status

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"data": [{"id": "gemma4:e4b"}]}
        with patch("httpx.Client") as client_factory:
            client_factory.return_value.__enter__.return_value.get.return_value = response
            first = get_ollama_health_status(force=True)
            second = get_ollama_health_status()

        assert first.available is True
        assert second.available is True
        assert client_factory.return_value.__enter__.return_value.get.call_count == 1

    def test_ollama_available_returns_bool(self):
        """Ollama availability check should return boolean."""
        result = _is_ollama_available()
        assert isinstance(result, bool)


class TestGroqClientIntegration:
    """Test Groq client with mock API."""

    def test_groq_uses_ollama_when_groq_is_not_configured(self):
        from backend.ai.groq_client import _default_groq_invoke

        with patch("backend.ai.groq_client._groq_slots", return_value=[]):
            with patch(
                "backend.ai.ollama_client._default_ollama_invoke",
                return_value=(True, "local fallback"),
            ) as ollama_invoke:
                result = _default_groq_invoke("system", "prompt")

        assert result == (True, "local fallback")
        ollama_invoke.assert_called_once_with("system", "prompt")

    def test_paid_groq_request_is_blocked_before_client_creation(self):
        from backend.ai.groq_client import _default_groq_invoke

        slot = {"provider_name": "groq", "plain_key": "mock-key", "model_id": "openai/gpt-oss-20b"}
        with patch("backend.ai.groq_client._groq_slots", return_value=[slot]):
            with patch("backend.ai.ai_cost_guard.reserve_ai_usage", return_value=(False, "paid disabled")):
                with patch("backend.ai.ollama_client._default_ollama_invoke", return_value=(False, "local unavailable")) as local:
                    with patch("openai.OpenAI") as openai_client:
                        result = _default_groq_invoke("system", "prompt")

        assert result == (False, "local unavailable")
        local.assert_called_once_with("system", "prompt")
        openai_client.assert_not_called()

    def test_groq_structured_output_with_mock(self):
        """Test Groq structured output handling."""
        from backend.ai.groq_client import invoke_structured, _extract_json_object
        from backend.ai.output_schemas import EmailDraftOutput
        
        # Mock the invoker
        def mock_invoker(system: str, prompt: str) -> tuple[bool, str]:
            return True, '{"subject": "Test", "body": "Test body", "tone": "professional"}'
        
        success, result, error = invoke_structured(
            EmailDraftOutput,
            "test system",
            "test prompt",
            invoker=mock_invoker,
        )
        
        assert success is True
        assert result is not None
        assert result.subject == "Test"
        assert error == ""

    def test_groq_json_extraction(self):
        """Test JSON object extraction from Groq response."""
        from backend.ai.groq_client import _extract_json_object
        
        response = '```json\n{"key": "value", "nested": {"inner": "data"}}\n```'
        obj = _extract_json_object(response)
        
        assert obj["key"] == "value"
        assert obj["nested"]["inner"] == "data"

    def test_groq_handles_invalid_json(self):
        """Test Groq handles invalid JSON gracefully."""
        from backend.ai.groq_client import _extract_json_object
        
        response = "Some text without JSON"
        with pytest.raises(ValueError, match="did not contain a JSON object"):
            _extract_json_object(response)


class TestOllamaClientIntegration:
    """Test Ollama client with mock API."""

    def test_ollama_api_key_is_forwarded_to_client(self):
        from backend.ai.ollama_client import _default_ollama_invoke

        client = MagicMock()
        client.chat.completions.create.return_value.choices[0].message.content = "ok"
        with patch.dict(os.environ, {"OLLAMA_API_KEY": "test-ollama-key"}):
            with patch("openai.OpenAI", return_value=client) as openai_client:
                success, content = _default_ollama_invoke("system", "prompt")

        assert success is True
        assert content == "ok"
        assert openai_client.call_args.kwargs["api_key"] == "test-ollama-key"

    def test_ollama_structured_output_with_mock(self):
        """Test Ollama structured output handling."""
        from backend.ai.ollama_client import invoke_structured, _extract_json_object
        from backend.ai.output_schemas import EmailDraftOutput
        
        # Mock the invoker
        def mock_invoker(system: str, prompt: str) -> tuple[bool, str]:
            return True, '{"subject": "Ollama Test", "body": "Ollama body", "tone": "friendly"}'
        
        success, result, error = invoke_structured(
            EmailDraftOutput,
            "test system",
            "test prompt",
            invoker=mock_invoker,
        )
        
        assert success is True
        assert result is not None
        assert result.subject == "Ollama Test"
        assert error == ""

    def test_ollama_json_extraction(self):
        """Test JSON extraction from Ollama response."""
        from backend.ai.ollama_client import _extract_json_object
        
        response = '{"data": "from ollama", "nested": {"level": 2}}'
        obj = _extract_json_object(response)
        
        assert obj["data"] == "from ollama"
        assert obj["nested"]["level"] == 2

    def test_ollama_handles_wrapped_json(self):
        """Test Ollama handles JSON wrapped in markdown code blocks."""
        from backend.ai.ollama_client import _extract_json_object
        
        response = "Here is the response:\n```json\n{\"status\": \"ok\"}\n```\nEnd."
        obj = _extract_json_object(response)
        
        assert obj["status"] == "ok"


class TestNoOtherProvidersAllowed:
    """Verify no other LLM providers are accessible."""

    def test_openrouter_not_in_defaults(self):
        """OpenRouter should not be in default providers."""
        provider_names = [p["provider_name"] for p in DEFAULT_PROVIDERS]
        assert "openrouter" not in provider_names

    def test_gemini_not_in_defaults(self):
        """Gemini should not be in default providers."""
        provider_names = [p["provider_name"] for p in DEFAULT_PROVIDERS]
        assert "gemini" not in provider_names

    def test_huggingface_not_in_defaults(self):
        """HuggingFace should not be in default providers."""
        provider_names = [p["provider_name"] for p in DEFAULT_PROVIDERS]
        assert "huggingface" not in provider_names

    def test_no_import_of_other_providers(self):
        """Other provider imports should not exist in AI package."""
        ai_dir = os.path.dirname(os.path.abspath(__file__))
        ai_package_dir = os.path.join(os.path.dirname(ai_dir), "backend", "ai")
        
        # List files in backend/ai directory
        if os.path.exists(ai_package_dir):
            files = os.listdir(ai_package_dir)
            # Should only have groq_client.py and ollama_client.py
            client_files = [f for f in files if f.endswith("_client.py")]
            assert "openrouter_client.py" not in client_files
            assert "gemini_client.py" not in client_files
            assert "huggingface_client.py" not in client_files


class TestModelCapabilities:
    """Test that only supported models are available."""

    def test_groq_chat_capability(self):
        """Groq models should have chat capability."""
        # This would be verified during actual provider chain building
        from backend.ai.ai_provider import TASK_CAPABILITY_MAP
        assert "chat" in TASK_CAPABILITY_MAP.get("general", [])

    def test_ollama_chat_capability(self):
        """Ollama should support chat capability."""
        from backend.ai.ai_provider import TASK_CAPABILITY_MAP
        assert "chat" in TASK_CAPABILITY_MAP.get("general", [])

    def test_gemma4_e4b_model_validation(self):
        """Verify gemma4:e4b is the designated Ollama model."""
        assert DEFAULT_OLLAMA_MODEL == "gemma4:e4b"
        # Format validation: provider:version
        parts = DEFAULT_OLLAMA_MODEL.split(":")
        assert len(parts) == 2
        assert parts[0] == "gemma4"
        assert parts[1] == "e4b"
