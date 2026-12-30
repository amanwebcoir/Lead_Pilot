"""
Ollama-only LLM client wrapper with Pydantic structured-output validation.

Uses Ollama local API endpoint (http://localhost:11434/v1) with gemma4:e4b model.

Never logs or exposes API keys.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable, Type, TypeVar

import httpx
from pydantic import BaseModel

from backend.ai.output_schemas import (
    EmailDraftOutput,
    FollowUpRecommendationOutput,
    LeadIntelligenceOutput,
    ReplyClassificationOutput,
)

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

DEFAULT_OLLAMA_MODEL = "gemma4:e4b"
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434/v1"

_HEALTH_CACHE: dict[str, tuple[float, "OllamaHealthStatus"]] = {}
_HEALTH_LOCK = threading.Lock()
_CLIENT_CACHE: dict[tuple, object] = {}
_CLIENT_LOCK = threading.Lock()
_CLIENT_CACHE_LIMIT = 8
_CONCURRENCY_LOCK = threading.Lock()
_CONCURRENCY_LIMIT = None
_OLLAMA_SEMAPHORE = None


@dataclass(frozen=True)
class OllamaHealthStatus:
    available: bool
    model_available: bool
    error_category: str = ""
    message: str = ""


def get_ollama_base_url() -> str:
    """Get Ollama base URL from environment or default."""
    return (os.getenv("OLLAMA_BASE_URL") or DEFAULT_OLLAMA_BASE_URL).strip()


def get_ollama_model_name() -> str:
    """Get Ollama model name from configuration or default."""
    slots = _ollama_slots()
    if slots:
        return str(slots[0].get("model_id") or DEFAULT_OLLAMA_MODEL)
    return (os.getenv("OLLAMA_MODEL") or DEFAULT_OLLAMA_MODEL).strip()


def _ollama_slots() -> list[dict]:
    """Return configured Ollama slots only."""
    from backend.ai.ai_provider import _get_fallback_chain

    return [
        slot
        for slot in _get_fallback_chain("general")
        if slot.get("provider_name") == "ollama"
    ]


def _extract_json_object(raw: str) -> dict:
    """Backward-compatible alias for the shared JSON extractor."""
    from backend.ai.service import extract_json_object

    return extract_json_object(raw)


def _health_ttl_seconds() -> float:
    try:
        return max(1.0, float(os.getenv("OLLAMA_HEALTH_TTL_SECONDS", "30").strip()))
    except (TypeError, ValueError):
        return 30.0


def get_ollama_health_status(force: bool = False) -> OllamaHealthStatus:
    """Check Ollama server and model availability with a short-lived cache."""
    base_url = get_ollama_base_url()
    model_name = get_ollama_model_name()
    cache_key = f"{base_url}|{model_name}"
    now = time.monotonic()
    with _HEALTH_LOCK:
        cached = _HEALTH_CACHE.get(cache_key)
    if not force and cached and now - cached[0] < _health_ttl_seconds():
        return cached[1]

    try:
        with httpx.Client(timeout=3.0) as client:
            response = client.get(f"{base_url.rstrip('/')}/models")
        if response.status_code == 404:
            status = OllamaHealthStatus(
                available=False,
                model_available=False,
                error_category="model_not_found",
                message="Ollama-compatible models endpoint was not found.",
            )
        elif response.status_code != 200:
            status = OllamaHealthStatus(
                available=False,
                model_available=False,
                error_category="server_error",
                message=f"Ollama health check returned HTTP {response.status_code}.",
            )
        else:
            try:
                payload = response.json()
                model_ids = {
                    str(item.get("id") or item.get("name") or "")
                    for item in (payload.get("data") or payload.get("models") or [])
                    if isinstance(item, dict)
                }
            except Exception:
                model_ids = set()
            model_available = not model_ids or model_name in model_ids
            status = OllamaHealthStatus(
                available=True,
                model_available=model_available,
                error_category="" if model_available else "model_not_found",
                message="" if model_available else f"Ollama model '{model_name}' is not available.",
            )
    except httpx.TimeoutException:
        status = OllamaHealthStatus(
            available=False,
            model_available=False,
            error_category="timeout",
            message="Ollama health check timed out.",
        )
    except httpx.ConnectError:
        status = OllamaHealthStatus(
            available=False,
            model_available=False,
            error_category="connection_error",
            message="Configured Ollama service is unavailable.",
        )
    except Exception as exc:
        status = OllamaHealthStatus(
            available=False,
            model_available=False,
            error_category="server_error",
            message=f"Ollama health check failed: {type(exc).__name__}",
        )

    with _HEALTH_LOCK:
        _HEALTH_CACHE[cache_key] = (now, status)
    return status


def invalidate_ollama_health() -> None:
    """Invalidate all cached Ollama health observations."""
    with _HEALTH_LOCK:
        _HEALTH_CACHE.clear()


def _is_ollama_available() -> bool:
    """Backward-compatible boolean Ollama availability check."""
    status = get_ollama_health_status()
    return status.available and status.model_available


def _get_ollama_semaphore():
    global _CONCURRENCY_LIMIT, _OLLAMA_SEMAPHORE
    try:
        limit = max(1, int(os.getenv("OLLAMA_MAX_CONCURRENCY", "1").strip()))
    except (TypeError, ValueError):
        limit = 1
    with _CONCURRENCY_LOCK:
        if limit != _CONCURRENCY_LIMIT:
            _CONCURRENCY_LIMIT = limit
            _OLLAMA_SEMAPHORE = threading.BoundedSemaphore(limit)
        return _OLLAMA_SEMAPHORE


def _close_one(client: object) -> None:
    closer = getattr(client, "close", None)
    if not callable(closer):
        return
    try:
        closer()
    except Exception:
        logger.debug("Ollama client close failed.", exc_info=True)


def close_ollama_clients() -> None:
    """Close cached Ollama clients. Safe to call more than once."""
    with _CLIENT_LOCK:
        clients = list(_CLIENT_CACHE.values())
        _CLIENT_CACHE.clear()
    for client in clients:
        _close_one(client)


def _cached_ollama_client(base_url: str, api_key: str):
    import openai

    cache_key = (
        "openai",
        base_url,
        hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16],
    )
    with _CLIENT_LOCK:
        existing = _CLIENT_CACHE.get(cache_key)
    if existing is not None:
        return existing

    client = openai.OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=120.0,
        max_retries=0,
    )
    stale: list[object] = []
    with _CLIENT_LOCK:
        _CLIENT_CACHE[cache_key] = client
        while len(_CLIENT_CACHE) > _CLIENT_CACHE_LIMIT:
            oldest = next(iter(_CLIENT_CACHE))
            stale.append(_CLIENT_CACHE.pop(oldest))
    for old in stale:
        _close_one(old)
    return client


def _default_ollama_invoke(system: str, prompt: str) -> tuple[bool, str]:
    """Invoke Ollama local LLM using OpenAI-compatible endpoint."""
    started = time.monotonic()
    base_url = get_ollama_base_url()
    model_name = get_ollama_model_name()
    from backend.ai.service import fallback_in_progress, note_structured_usage
    from backend.ai.ai_cost_guard import reserve_ai_usage

    try:
        allowed, reason = reserve_ai_usage("ollama", model_name, "general", prompt, system, 4096)
    except Exception as exc:
        allowed, reason = False, f"AI usage guard unavailable ({type(exc).__name__})."
    if not allowed:
        from backend.ai.ai_provider import log_direct_provider_result
        log_direct_provider_result("ollama", model_name, False, int((time.monotonic() - started) * 1000), error_category="cost_guard")
        return False, reason

    try:
        acquisition_timeout = max(0.1, float(os.getenv("OLLAMA_ACQUIRE_TIMEOUT_SECONDS", "30").strip()))
    except (TypeError, ValueError):
        acquisition_timeout = 30.0
    semaphore = _get_ollama_semaphore()
    if not semaphore.acquire(timeout=acquisition_timeout):
        invalidate_ollama_health()
        from backend.ai.ai_provider import log_direct_provider_result
        log_direct_provider_result("ollama", model_name, False, int((time.monotonic() - started) * 1000), error_category="concurrency_timeout")
        note_structured_usage(
            provider="ollama",
            model_id=model_name,
            success=False,
            fallback_used=fallback_in_progress(),
            error_category="concurrency_timeout",
        )
        return False, "Ollama local inference concurrency limit was reached before the request could start."

    try:
        api_key = os.getenv("OLLAMA_API_KEY", "").strip() or "ollama"
        client = _cached_ollama_client(base_url, api_key)
        response = client.chat.completions.create(
            model=model_name,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            timeout=120,  # Ollama might be slower
        )
        content = (response.choices[0].message.content or "").strip()
        if not content:
            from backend.ai.ai_provider import log_direct_provider_result
            log_direct_provider_result("ollama", model_name, False, int((time.monotonic() - started) * 1000), error_category="empty_response")
            invalidate_ollama_health()
            note_structured_usage(
                provider="ollama",
                model_id=model_name,
                success=False,
                fallback_used=fallback_in_progress(),
                error_category="empty_response",
            )
            return False, "Ollama returned an empty response."
        from backend.ai.ai_provider import log_direct_provider_result
        log_direct_provider_result("ollama", model_name, True, int((time.monotonic() - started) * 1000))
        note_structured_usage(
            provider="ollama",
            model_id=model_name,
            success=True,
            fallback_used=fallback_in_progress(),
        )
        return True, content

    except Exception as exc:
        status = getattr(exc, "status_code", None)
        message = str(exc).lower()
        if status == 404 or "model not found" in message or "no such model" in message:
            category = "model_not_found"
            error_message = f"Ollama model '{model_name}' was not found. It must be installed on the configured server."
        elif isinstance(exc, (httpx.ConnectError, ConnectionError)) or "connection" in message:
            category = "connection_error"
            error_message = "Configured Ollama service is unavailable."
        elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or "timeout" in message or "timed out" in message:
            category = "timeout"
            error_message = "Ollama request timed out."
        elif status in (500, 502, 503, 504):
            category = "server_error"
            error_message = "Ollama server is unavailable."
        elif not getattr(exc, "choices", None) and not message:
            category = "empty_response"
            error_message = "Ollama returned an invalid or empty response."
        else:
            category = "provider_error"
            error_message = f"Ollama request failed: {type(exc).__name__}"
        logger.warning("Configured Ollama endpoint is unavailable.")
        from backend.ai.ai_provider import log_direct_provider_result
        log_direct_provider_result("ollama", model_name, False, int((time.monotonic() - started) * 1000), error_category=category)
        invalidate_ollama_health()
        note_structured_usage(
            provider="ollama",
            model_id=model_name,
            success=False,
            fallback_used=fallback_in_progress(),
            error_category=category,
        )
        return False, error_message
    finally:
        semaphore.release()


def invoke_structured(
    schema: Type[T],
    system: str,
    prompt: str,
    invoker: Callable[[str, str], tuple[bool, str]] | None = None,
) -> tuple[bool, T | None, str]:
    """Preserve the Ollama structured-call wrapper using the shared service."""
    from backend.ai.service import invoke_structured as _invoke_structured

    return _invoke_structured(
        schema,
        system,
        prompt,
        invoker=invoker or _default_ollama_invoke,
    )


def analyze_lead_intelligence(
    business_name: str,
    category: str,
    website: str,
    facts: str,
    invoker: Callable[[str, str], tuple[bool, str]] | None = None,
) -> tuple[bool, LeadIntelligenceOutput | None, str]:
    """Analyze lead using Ollama."""
    from backend.ai.service import analyze_lead_intelligence as _analyze

    return _analyze(
        business_name,
        category,
        website,
        facts,
        invoker=invoker or _default_ollama_invoke,
    )


def generate_email_draft_structured(
    business_name: str,
    category: str,
    website: str,
    pain_points: str,
    recommendations: str,
    invoker: Callable[[str, str], tuple[bool, str]] | None = None,
) -> tuple[bool, EmailDraftOutput | None, str]:
    """Generate email draft using Ollama."""
    from backend.ai.service import generate_email_draft_structured as _generate

    return _generate(
        business_name,
        category,
        website,
        pain_points,
        recommendations,
        invoker=invoker or _default_ollama_invoke,
    )


def classify_reply(
    subject: str,
    sender_email: str,
    body: str,
    invoker: Callable[[str, str], tuple[bool, str]] | None = None,
) -> tuple[bool, ReplyClassificationOutput | None, str]:
    """Classify reply using Ollama."""
    from backend.ai.service import classify_reply as _classify

    return _classify(
        subject,
        sender_email,
        body,
        invoker=invoker or _default_ollama_invoke,
    )


def generate_followup_copy(
    business_name: str,
    previous_subject: str,
    sequence_number: int,
    delay_days: int,
    invoker: Callable[[str, str], tuple[bool, str]] | None = None,
    conversation_history: str = "",
) -> tuple[bool, FollowUpRecommendationOutput | None, str]:
    """Generate follow-up copy using Ollama."""
    from backend.ai.service import generate_followup_copy as _followup

    return _followup(
        business_name,
        previous_subject,
        sequence_number,
        delay_days,
        invoker=invoker or _default_ollama_invoke,
        conversation_history=conversation_history,
    )


import atexit

atexit.register(close_ollama_clients)
