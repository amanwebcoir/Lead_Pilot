"""
Multi-Key + Multi-Model AI Provider Manager for LeadPilot.

Provides:
  - Fallback chain: provider → key → model, in priority order
  - Per-key and per-model cooldowns (in-memory + DB)
  - Smart failure classification (rate_limit, auth_error, model_not_found,
    bad_request, server_error, timeout, connection_error, empty_response)
  - Task-based model capability filtering
  - Backward-compatible ai_with_fallback() wrapper
  - Thread-safe operation with short-lived DB sessions
"""

import json
import hashlib
import logging
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from backend.core.db import Session
from backend.core.security import decrypt_key, mask_key

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_PROVIDERS = [
    {
        "provider_name": "groq",
        "display_name": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "priority": 10,
    },
    {
        "provider_name": "ollama",
        "display_name": "Ollama (Local)",
        "base_url": "http://localhost:11434/v1",
        "priority": 20,
    },
]

_ENV_PROVIDER_ALIASES = {
    "groq": {"api_keys": ("GROQ_API_KEYS", "GROQ_API_KEY")},
    "ollama": {"api_keys": ("OLLAMA_API_KEYS", "OLLAMA_API_KEY")},
}

# Maps task identifiers to the minimum capabilities a model must expose.
# "json_output" is treated as best-effort — a model is NOT excluded for
# lacking it; it's used for preferential ordering only.
TASK_CAPABILITY_MAP: dict[str, list[str]] = {
    "website_audit": ["chat", "json_output"],
    "lead_enrichment": ["chat"],
    "contact_selection": ["chat", "json_output"],
    "intelligence_report": ["chat", "json_output"],
    "outreach_email": ["chat"],
    "general": ["chat"],
}

MAX_RETRY_TRANSIENT = 2       # max extra attempts on 5xx / timeout for a single slot
DEFAULT_COOLDOWN_MIN = 5.0
RATE_LIMIT_COOLDOWN_MIN = 15.0
AUTH_COOLDOWN_MIN = 60.0
REQUEST_TIMEOUT = 60          # seconds for the OpenAI client
_MIN_PROVIDER_GAP_SEC = 1.0   # minimum gap between calls to the same provider
_OPENAI_CLIENT_CACHE_LIMIT = 8
_openai_client_lock = threading.Lock()
_openai_clients: dict[tuple, object] = {}


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class AIResult:
    success: bool
    content: str = ""
    provider: str = ""
    provider_key_id: int | None = None
    model_id: str = ""
    attempts: int = 0
    fallback_used: bool = False
    execution_time_ms: int = 0
    error_category: str = ""
    error_message: str = ""
    metadata: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------

def classify_error(exc: Exception) -> str:
    """Map an exception to a stable error category string."""
    # Try direct status code attribute first (httpx, requests, openai SDK all set it)
    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        if resp is not None:
            status = getattr(resp, "status_code", None)

    if status == 429:
        return "rate_limit"
    if status in (401, 403):
        return "auth_error"
    if status == 404:
        return "model_not_found"
    if status == 400:
        return "bad_request"
    if status in (500, 502, 503, 504):
        return "server_error"

    msg = str(exc).lower()
    if "429" in msg or "rate_limit" in msg or "rate limit" in msg or "too many requests" in msg:
        return "rate_limit"
    if (
        "401" in msg
        or "403" in msg
        or "unauthorized" in msg
        or "invalid api key" in msg
        or "authentication" in msg
        or "api key" in msg
    ):
        return "auth_error"
    if "404" in msg or "model not found" in msg or "no such model" in msg:
        return "model_not_found"
    if "timeout" in msg or "timed out" in msg or "read timeout" in msg:
        return "timeout"
    if "connection" in msg or "connectionerror" in msg or "network" in msg:
        return "connection_error"
    if "400" in msg or "bad request" in msg:
        return "bad_request"
    return "unknown_error"


def _extract_retry_after(exc: Exception) -> float | None:
    """Read Retry-After header or parse it from the error message text."""
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp is not None else None
    if headers:
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw:
            try:
                return max(1.0, min(float(raw), 300.0))
            except (TypeError, ValueError):
                pass
    match = re.search(r"try again in\s+([\d.]+)\s*(ms|s|m)", str(exc), re.IGNORECASE)
    if match:
        val = float(match.group(1))
        unit = match.group(2).lower()
        if unit == "ms":
            val /= 1000.0
        elif unit == "m":
            val *= 60.0
        return max(1.0, min(val, 300.0))
    return None


# ---------------------------------------------------------------------------
# In-memory cooldown cache (avoids a DB round-trip on every request)
# ---------------------------------------------------------------------------

_cooldown_lock = threading.Lock()
_key_cooldowns: dict[int, datetime] = {}    # key_id  -> cooldown_until (UTC naive)
_model_cooldowns: dict[int, datetime] = {}  # model pk -> cooldown_until (UTC naive)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _is_key_in_cooldown(key_id: int) -> bool:
    with _cooldown_lock:
        until = _key_cooldowns.get(key_id)
    return until is not None and _utcnow() < until


def _is_model_in_cooldown(model_pk: int) -> bool:
    with _cooldown_lock:
        until = _model_cooldowns.get(model_pk)
    return until is not None and _utcnow() < until


def _set_key_cooldown(key_id: int, minutes: float) -> None:
    if minutes <= 0:
        return
    until = _utcnow() + timedelta(minutes=minutes)
    with _cooldown_lock:
        _key_cooldowns[key_id] = until


def _set_model_cooldown(model_pk: int, minutes: float) -> None:
    if minutes <= 0:
        return
    until = _utcnow() + timedelta(minutes=minutes)
    with _cooldown_lock:
        _model_cooldowns[model_pk] = until


# ---------------------------------------------------------------------------
# Provider throttle (shared across threads, per provider name)
# ---------------------------------------------------------------------------

_throttle_lock = threading.Lock()
_next_provider_time: dict[str, float] = {}  # provider_name -> monotonic time


def _wait_provider_slot(provider_name: str) -> None:
    """Enforce a minimum gap between consecutive calls to the same provider."""
    with _throttle_lock:
        now = time.monotonic()
        next_t = _next_provider_time.get(provider_name, 0.0)
        wait = next_t - now
        if wait > 0:
            time.sleep(wait)
        _next_provider_time[provider_name] = time.monotonic() + _MIN_PROVIDER_GAP_SEC


# ---------------------------------------------------------------------------
# DB helpers — always use short-lived sessions, never held during API calls
# ---------------------------------------------------------------------------

def _ensure_default_providers() -> None:
    """Idempotently create the four default provider rows if they don't exist."""
    from backend.ai.ai_models import AIProvider

    with Session() as s:
        for pdata in DEFAULT_PROVIDERS:
            existing = s.query(AIProvider).filter_by(provider_name=pdata["provider_name"]).first()
            if not existing:
                s.add(AIProvider(**pdata))
        s.commit()


def _split_env_values(value: str | None) -> list[str]:
    if not value:
        return []
    return list(dict.fromkeys(part.strip() for part in re.split(r"[,;\r\n]+", value) if part.strip()))


def _get_environment_provider_slots() -> list[dict]:
    """Build priority-ordered provider slots from private process environment."""
    slots = []
    for provider in DEFAULT_PROVIDERS:
        provider_name = provider["provider_name"]
        prefix = provider_name.upper()
        aliases = _ENV_PROVIDER_ALIASES[provider_name]["api_keys"]

        keys = []
        for variable in aliases:
            keys.extend(_split_env_values(os.getenv(variable)))
        keys = list(dict.fromkeys(keys))
        if not keys and provider_name != "ollama":
            continue

        models = _split_env_values(os.getenv(f"{prefix}_MODELS"))
        models.extend(_split_env_values(os.getenv(f"{prefix}_MODEL")))
        models = list(dict.fromkeys(models))
        if not models and provider_name == "groq":
            models = ["openai/gpt-oss-20b"]
        if not models and provider_name == "ollama":
            models = ["gemma4:e4b"]
        if not models:
            continue

        # Ollama is local and does not require credentials. Use one empty-key
        # slot when a model is configured so it can participate in fallback.
        if provider_name == "ollama" and not keys:
            keys = [""]

        for key_index, plain_key in enumerate(keys, start=1):
            for model_id in models:
                slots.append(
                    {
                        "provider_name": provider_name,
                        "display_name": provider["display_name"],
                        "base_url": (
                            os.getenv("OLLAMA_BASE_URL", provider["base_url"]).strip()
                            if provider_name == "ollama"
                            else provider["base_url"]
                        ),
                        "key_id": None,
                        "plain_key": plain_key,
                        "model_db_id": None,
                        "model_id": model_id,
                        "capabilities": ["chat"],
                        "max_tokens": 4096,
                        "source": "environment",
                        "key_label": f".env key {key_index}",
                    }
                )
    return slots


def get_environment_provider_summary() -> list[dict]:
    """Return configured environment provider names and models, never key values."""
    providers = {}
    for slot in _get_environment_provider_slots():
        provider = providers.setdefault(
            slot["provider_name"],
            {
                "provider_name": slot["provider_name"],
                "display_name": slot["display_name"],
                "key_labels": set(),
                "models": [],
            },
        )
        provider["key_labels"].add(slot["key_label"])
        if slot["model_id"] not in provider["models"]:
            provider["models"].append(slot["model_id"])
    return [
        {
            "provider_name": provider["provider_name"],
            "display_name": provider["display_name"],
            "api_key_count": len(provider["key_labels"]),
            "models": provider["models"],
        }
        for provider in providers.values()
    ]


def _get_fallback_chain(task_type: str = "general") -> list[dict]:
    """
    Build a priority-ordered list of (provider, key, model) slots.

    A valid environment configuration is authoritative. Database slots are
    used only when no complete environment provider/model pair is configured.
    Each slot contains:
        provider_name, display_name, base_url,
        key_id, plain_key,
        model_db_id, model_id (string), capabilities, max_tokens

    Filters out: disabled providers, disabled keys, disabled models,
    keys/models currently in cooldown.
    """
    from backend.ai.ai_models import AIProvider, AIProviderKey, AIModel

    environment_chain = _get_environment_provider_slots()
    if environment_chain:
        return environment_chain

    now = _utcnow()
    chain: list[dict] = []

    with Session() as s:
        providers = (
            s.query(AIProvider)
            .filter(AIProvider.enabled == True)  # noqa: E712
            .filter(AIProvider.provider_name.in_(["groq", "ollama"]))
            .order_by(AIProvider.priority.asc(), AIProvider.id.asc())
            .all()
        )
        for provider in providers:
            keys = (
                s.query(AIProviderKey)
                .filter(
                    AIProviderKey.provider_id == provider.id,
                    AIProviderKey.enabled == True,  # noqa: E712
                )
                .order_by(AIProviderKey.priority.asc(), AIProviderKey.id.asc())
                .all()
            )
            models = (
                s.query(AIModel)
                .filter(
                    AIModel.provider_id == provider.id,
                    AIModel.enabled == True,  # noqa: E712
                )
                .order_by(AIModel.priority.asc(), AIModel.id.asc())
                .all()
            )

            # Keep models that expose at least "chat" capability
            compatible_models = [m for m in models if "chat" in m.get_capabilities()]

            for key in keys:
                # Fast in-memory check first
                if _is_key_in_cooldown(key.id):
                    continue
                # Sync DB-stored cooldown into memory
                if key.cooldown_until and now < key.cooldown_until:
                    remaining_min = (key.cooldown_until - now).total_seconds() / 60
                    _set_key_cooldown(key.id, remaining_min)
                    continue

                try:
                    plain_key = decrypt_key(key.encrypted_api_key)
                except Exception:
                    plain_key = ""
                if not plain_key:
                    continue

                for model in compatible_models:
                    if _is_model_in_cooldown(model.id):
                        continue
                    if model.cooldown_until and now < model.cooldown_until:
                        remaining_min = (model.cooldown_until - now).total_seconds() / 60
                        _set_model_cooldown(model.id, remaining_min)
                        continue

                    chain.append(
                        {
                            "provider_name": provider.provider_name,
                            "display_name": provider.display_name,
                            "base_url": provider.base_url,
                            "key_id": key.id,
                            "plain_key": plain_key,
                            "model_db_id": model.id,
                            "model_id": model.model_id,
                            "capabilities": model.get_capabilities(),
                            "max_tokens": model.max_tokens,
                            "source": "database",
                            "key_label": f"Database key {key.id}",
                        }
                    )

    return chain


def _record_key_success(key_id: int) -> None:
    from backend.ai.ai_models import AIProviderKey

    now = _utcnow()
    with _cooldown_lock:
        _key_cooldowns.pop(key_id, None)
    try:
        with Session() as s:
            key = s.get(AIProviderKey, key_id)
            if key:
                key.last_success_at = now
                key.health_status = "healthy"
                key.cooldown_until = None
                key.last_error_category = ""
                s.commit()
    except Exception as e:
        logger.warning("Failed to record key success for key %d: %s", key_id, e)


def _validate_model_cost(provider_name: str, model_id: str) -> tuple[bool, str]:
    """
    Validate that model is allowed based on cost guard settings.
    
    STRICT VALIDATION: 
    - Only verified free models allowed when AI_ALLOW_PAID=false
    - Unknown models blocked (fail safe)
    - Unverified pricing blocked (fail safe)
    
    Returns (allowed: bool, reason: str).
    """
    from backend.ai.ai_cost_guard import validate_model_allowed, log_cost_guard_decision
    
    allowed, reason = validate_model_allowed(provider_name, model_id)
    if not allowed:
        log_cost_guard_decision(provider_name, model_id, "blocked", reason)
    return allowed, reason


def _record_key_failure(key_id: int, error_category: str, cooldown_minutes: float) -> None:
    from backend.ai.ai_models import AIProviderKey

    now = _utcnow()
    _set_key_cooldown(key_id, cooldown_minutes)

    health = "failed" if error_category == "auth_error" else "degraded"
    cooldown_until = now + timedelta(minutes=cooldown_minutes) if cooldown_minutes > 0 else None
    try:
        with Session() as s:
            key = s.get(AIProviderKey, key_id)
            if key:
                key.last_failure_at = now
                key.last_error_category = error_category
                key.health_status = health
                if cooldown_until:
                    key.cooldown_until = cooldown_until
                s.commit()
    except Exception as e:
        logger.warning("Failed to record key failure for key %d: %s", key_id, e)


def _record_model_success(model_pk: int) -> None:
    from backend.ai.ai_models import AIModel

    now = _utcnow()
    with _cooldown_lock:
        _model_cooldowns.pop(model_pk, None)
    try:
        with Session() as s:
            model = s.get(AIModel, model_pk)
            if model:
                model.last_success_at = now
                model.health_status = "healthy"
                model.cooldown_until = None
                model.last_error_category = ""
                s.commit()
    except Exception as e:
        logger.warning("Failed to record model success for model %d: %s", model_pk, e)


def _record_model_failure(model_pk: int, error_category: str, cooldown_minutes: float) -> None:
    from backend.ai.ai_models import AIModel

    now = _utcnow()
    _set_model_cooldown(model_pk, cooldown_minutes)

    health = "failed" if error_category == "model_not_found" else "degraded"
    cooldown_until = now + timedelta(minutes=cooldown_minutes) if cooldown_minutes > 0 else None
    try:
        with Session() as s:
            model = s.get(AIModel, model_pk)
            if model:
                model.last_failure_at = now
                model.last_error_category = error_category
                model.health_status = health
                if cooldown_until:
                    model.cooldown_until = cooldown_until
                s.commit()
    except Exception as e:
        logger.warning("Failed to record model failure for model %d: %s", model_pk, e)


def _log_request(result: "AIResult", task_type: str = "") -> None:
    from sqlalchemy import case, func, select
    from backend.ai.ai_models import AIHealthCheck, AIRequestLog

    try:
        with Session() as s:
            s.add(
                AIRequestLog(
                    provider_name=result.provider,
                    provider_key_id=result.provider_key_id,
                    model_id=result.model_id,
                    task_type=task_type or "general",
                    success=result.success,
                    attempts=result.attempts,
                    fallback_used=result.fallback_used,
                    execution_time_ms=result.execution_time_ms,
                    error_category=result.error_category,
                )
            )
            s.commit()
            if result.provider:
                now = _utcnow()
                cutoff = now - timedelta(hours=24)
                total = s.scalar(
                    select(func.count(AIRequestLog.id)).where(
                        AIRequestLog.provider_name == result.provider,
                        AIRequestLog.created_at >= cutoff,
                    )
                ) or 0
                successes = s.scalar(
                    select(func.sum(case((AIRequestLog.success.is_(True), 1), else_=0))).where(
                        AIRequestLog.provider_name == result.provider,
                        AIRequestLog.created_at >= cutoff,
                    )
                ) or 0
                average_latency = s.scalar(
                    select(func.avg(AIRequestLog.execution_time_ms)).where(
                        AIRequestLog.provider_name == result.provider,
                        AIRequestLog.created_at >= cutoff,
                    )
                ) or 0
                health = s.scalar(
                    select(AIHealthCheck).where(AIHealthCheck.provider_name == result.provider)
                )
                if health is None:
                    health = AIHealthCheck(provider_name=result.provider)
                    s.add(health)
                health.success_rate = float(successes / total) if total else 0.0
                health.avg_latency_ms = int(average_latency)
                health.last_check_at = now
                health.consecutive_failures = 0 if result.success else (health.consecutive_failures or 0) + 1
                if health.consecutive_failures >= 3:
                    health.health_status = "unhealthy"
                elif health.success_rate < 0.8:
                    health.health_status = "degraded"
                else:
                    health.health_status = "healthy"
                s.commit()
    except Exception as e:
        logger.warning("Failed to log AI request: %s", e)


def log_direct_provider_result(provider_name: str, model_id: str, success: bool, elapsed_ms: int, task_type: str = "general", error_category: str = "") -> None:
    """Record a provider result from the structured legacy client adapters."""
    _log_request(AIResult(
        success=success,
        provider=provider_name,
        model_id=model_id,
        attempts=1,
        execution_time_ms=max(0, elapsed_ms),
        error_category=error_category,
    ), task_type)


# ---------------------------------------------------------------------------
# Single-slot API call (one provider / key / model combination)
# ---------------------------------------------------------------------------

def _cached_openai_client(api_key: str, base_url: str):
    """Reuse bounded OpenAI-compatible clients without caching raw credentials."""
    from openai import OpenAI

    key_fingerprint = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]
    cache_key = ("openai", base_url, key_fingerprint)
    with _openai_client_lock:
        existing = _openai_clients.get(cache_key)
    if existing is not None:
        return existing

    client = OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=REQUEST_TIMEOUT,
        max_retries=0,
    )
    stale: list[object] = []
    with _openai_client_lock:
        _openai_clients[cache_key] = client
        while len(_openai_clients) > _OPENAI_CLIENT_CACHE_LIMIT:
            oldest = next(iter(_openai_clients))
            stale.append(_openai_clients.pop(oldest))
    for old in stale:
        closer = getattr(old, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                logger.debug("Provider client close failed.", exc_info=True)
    return client


def close_provider_clients() -> None:
    """Close cached OpenAI-compatible provider manager clients."""
    with _openai_client_lock:
        clients = list(_openai_clients.values())
        _openai_clients.clear()
    for client in clients:
        closer = getattr(client, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                logger.debug("Provider client close failed.", exc_info=True)


def _attempt_request(
    prompt: str,
    system: str,
    slot: dict,
    temperature: float = 0.35,
) -> tuple[bool, str, str]:
    """
    Make one OpenAI-compatible chat completion call.
    Returns (success, content_or_error_message, error_category).
    Never raises.
    """
    semaphore = None
    semaphore_acquired = False
    try:
        api_key = slot["plain_key"] or (
            "ollama" if slot.get("provider_name") == "ollama" else ""
        )
        client = _cached_openai_client(api_key, slot["base_url"])
        if slot.get("provider_name") == "ollama":
            from backend.ai.ollama_client import _get_ollama_semaphore

            semaphore = _get_ollama_semaphore()
            try:
                acquisition_timeout = max(
                    0.1,
                    float(os.getenv("OLLAMA_ACQUIRE_TIMEOUT_SECONDS", "30").strip()),
                )
            except (TypeError, ValueError):
                acquisition_timeout = 30.0
            if not semaphore.acquire(timeout=acquisition_timeout):
                return False, "Ollama local inference concurrency limit was reached.", "concurrency_timeout"
            semaphore_acquired = True
        resp = client.chat.completions.create(
            model=slot["model_id"],
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            temperature=temperature,
            max_tokens=slot.get("max_tokens") or 4096,
        )
        content = ""
        if resp.choices:
            content = (resp.choices[0].message.content or "").strip()
        if not content:
            return False, "AI returned an empty response.", "empty_response"
        return True, content, ""
    except Exception as e:
        category = classify_error(e)
        message = str(e)
        api_key = slot.get("plain_key")
        if api_key:
            message = message.replace(api_key, "[REDACTED]")
        return False, message, category
    finally:
        if semaphore is not None and semaphore_acquired:
            semaphore.release()


# ---------------------------------------------------------------------------
# Main execution engine
# ---------------------------------------------------------------------------

def execute_ai_request(
    prompt: str,
    system: str = "You are a practical B2B growth analyst. Be specific, concise and honest.",
    task_type: str = "general",
    temperature: float = 0.35,
) -> AIResult:
    """
    Execute an AI request through the full provider/key/model fallback chain.
    Returns an AIResult with metadata about what succeeded or failed.
    
    Before execution, validates:
      - Model is not paid-only if AI_ALLOW_PAID=false
      - Daily/monthly spend limits not exceeded
    """
    start_time = time.monotonic()
    total_attempts = 0
    is_first_slot = True
    last_error_category = ""
    last_error_message = ""

    chain = _get_fallback_chain(task_type)

    if not chain:
        return AIResult(
            success=False,
            error_category="no_providers",
            error_message=(
                "No enabled AI providers/keys/models are configured. "
                "Set a supported provider key and model in .env or configure one in Settings."
            ),
            execution_time_ms=int((time.monotonic() - start_time) * 1000),
        )

    # Pre-flight cost guard check: filter out blocked models
    # For database slots with known providers, apply strict validation
    # For environment slots, trust the configuration
    from backend.ai.ai_cost_guard import log_cost_guard_decision
    
    allowed_chain = []
    for slot in chain:
        # Database slots from known production providers: apply strict validation
        if slot["provider_name"] in ("ollama", "groq"):
            allowed, reason = _validate_model_cost(slot["provider_name"], slot["model_id"])
            if not allowed:
                log_cost_guard_decision(slot["provider_name"], slot["model_id"], "blocked", reason)
                logger.debug("Filtered out %s/%s: %s", slot["provider_name"], slot["model_id"], reason)
                continue
        # Environment slots: allow (already validated by construction)
        # Unknown provider slots (tests): allow to pass through
        
        allowed_chain.append(slot)
    
    if not allowed_chain:
        return AIResult(
            success=False,
            error_category="cost_guard",
            error_message=(
                "All configured models are blocked by cost guard. "
                "Set AI_ALLOW_PAID=true to enable paid models, or add free-tier providers."
            ),
            execution_time_ms=int((time.monotonic() - start_time) * 1000),
        )

    for slot in allowed_chain:
        key_id = slot["key_id"]
        model_pk = slot["model_db_id"]
        provider_name = slot["provider_name"]
        fallback_used = not is_first_slot
        is_first_slot = False

        slot_attempt = 0  # attempt counter for this specific slot

        while slot_attempt <= MAX_RETRY_TRANSIENT:
            if provider_name in ("ollama", "groq"):
                from backend.ai.ai_cost_guard import reserve_ai_usage

                try:
                    reserved, reserve_reason = reserve_ai_usage(
                        provider_name,
                        slot["model_id"],
                        task_type,
                        prompt,
                        system,
                        slot.get("max_tokens") or 4096,
                    )
                except Exception as exc:
                    reserved = False
                    reserve_reason = f"AI usage guard unavailable ({type(exc).__name__}); request blocked safely."
                if not reserved:
                    last_error_category = "cost_guard"
                    last_error_message = reserve_reason
                    break
            total_attempts += 1
            slot_attempt += 1

            _wait_provider_slot(provider_name)

            ok, content, error_category = _attempt_request(
                prompt, system, slot, temperature
            )

            if ok:
                elapsed = int((time.monotonic() - start_time) * 1000)
                result = AIResult(
                    success=True,
                    content=content,
                    provider=provider_name,
                    provider_key_id=key_id,
                    model_id=slot["model_id"],
                    attempts=total_attempts,
                    fallback_used=fallback_used,
                    execution_time_ms=elapsed,
                )
                if key_id is not None:
                    _record_key_success(key_id)
                if model_pk is not None:
                    _record_model_success(model_pk)
                _log_request(result, task_type)
                return result

            last_error_category = error_category
            last_error_message = content

            if error_category == "rate_limit":
                # Back off and try the next key/provider immediately
                delay = min(60.0, (2.0 ** slot_attempt) + random.uniform(0.5, 2.0))
                if key_id is not None:
                    _record_key_failure(key_id, error_category, RATE_LIMIT_COOLDOWN_MIN)
                logger.info(
                    "Rate limit hit on %s (%s). Cooling down the key for %.0f min, moving on.",
                    provider_name, slot["key_label"], RATE_LIMIT_COOLDOWN_MIN,
                )
                break  # do NOT retry the same key

            elif error_category == "auth_error":
                if key_id is not None:
                    _record_key_failure(key_id, error_category, AUTH_COOLDOWN_MIN)
                logger.warning(
                    "Auth error on %s (%s). Moving to the next key.",
                    provider_name, slot["key_label"],
                )
                break

            elif error_category == "model_not_found":
                # Permanent until admin re-enables it
                if model_pk is not None:
                    _record_model_failure(model_pk, error_category, 0)
                logger.warning(
                    "Model '%s' not found on %s. Disabling model slot.",
                    slot["model_id"], provider_name,
                )
                break

            elif error_category == "bad_request":
                # A bad request won't improve on retry
                logger.warning(
                    "Bad request on %s / %s: %.200s",
                    provider_name, slot["model_id"], content,
                )
                break

            elif error_category in ("server_error", "timeout", "connection_error"):
                if slot_attempt <= MAX_RETRY_TRANSIENT:
                    delay = 1.5 * slot_attempt + random.uniform(0.3, 1.0)
                    logger.info(
                        "Transient error (%s) on %s, attempt %d. Retrying in %.1fs…",
                        error_category, provider_name, slot_attempt, delay,
                    )
                    time.sleep(delay)
                    continue
                else:
                    if key_id is not None:
                        _record_key_failure(key_id, error_category, DEFAULT_COOLDOWN_MIN)
                    if model_pk is not None:
                        _record_model_failure(model_pk, error_category, DEFAULT_COOLDOWN_MIN)
                    break

            elif error_category == "empty_response":
                # Try once more then give up on this slot
                if slot_attempt <= 1:
                    continue
                break

            else:
                # Unknown — don't get stuck
                break

    elapsed = int((time.monotonic() - start_time) * 1000)
    result = AIResult(
        success=False,
        provider=provider_name if "provider_name" in locals() else "",
        model_id=slot.get("model_id", "") if "slot" in locals() else "",
        attempts=total_attempts,
        fallback_used=len(chain) > 1,
        execution_time_ms=elapsed,
        error_category=last_error_category,
        error_message=last_error_message or "All configured AI providers failed.",
    )
    _log_request(result, task_type)
    return result


# ---------------------------------------------------------------------------
# Backward-compatible wrapper (drop-in for the original ai() in services.py)
# ---------------------------------------------------------------------------

def ai_with_fallback(
    prompt: str,
    system: str = "You are a practical B2B growth analyst. Be specific, concise and honest.",
    task_type: str = "general",
    retries: int = 4,  # kept for signature compatibility; the chain handles retries
) -> tuple[bool, str]:
    """
    Drop-in replacement for the original ai() function.
    Returns (success, content_or_error_message).
    """
    result = execute_ai_request(prompt=prompt, system=system, task_type=task_type)
    if result.success:
        return True, result.content
    return False, result.error_message or "AI request failed."


# ---------------------------------------------------------------------------
# Provider / key / model management helpers (used by API routes in app.py)
# ---------------------------------------------------------------------------

def get_provider_health_summary() -> list[dict]:
    """Return a safe (no plaintext keys) health summary for all providers."""
    from backend.ai.ai_models import AIProvider, AIProviderKey, AIModel

    now = _utcnow()
    result: list[dict] = []

    with Session() as s:
        providers = (
            s.query(AIProvider)
            .order_by(AIProvider.priority.asc(), AIProvider.id.asc())
            .all()
        )
        for p in providers:
            keys = (
                s.query(AIProviderKey)
                .filter_by(provider_id=p.id)
                .order_by(AIProviderKey.priority.asc(), AIProviderKey.id.asc())
                .all()
            )
            models = (
                s.query(AIModel)
                .filter_by(provider_id=p.id)
                .order_by(AIModel.priority.asc(), AIModel.id.asc())
                .all()
            )

            enabled_keys = sum(1 for k in keys if k.enabled)
            healthy_keys = sum(1 for k in keys if k.health_status == "healthy")
            enabled_models = sum(1 for m in models if m.enabled)

            key_list = []
            for k in keys:
                in_cd = bool(k.cooldown_until and now < k.cooldown_until)
                masked = ""
                if k.encrypted_api_key:
                    try:
                        masked = mask_key(decrypt_key(k.encrypted_api_key))
                    except Exception:
                        masked = "****"
                key_list.append(
                    {
                        "id": k.id,
                        "friendly_name": k.friendly_name,
                        "masked_key": masked or "****",
                        "enabled": k.enabled,
                        "priority": k.priority,
                        "health_status": k.health_status,
                        "in_cooldown": in_cd,
                        "cooldown_until": (
                            k.cooldown_until.isoformat() if in_cd and k.cooldown_until else None
                        ),
                        "last_success_at": (
                            k.last_success_at.isoformat() if k.last_success_at else None
                        ),
                        "last_failure_at": (
                            k.last_failure_at.isoformat() if k.last_failure_at else None
                        ),
                        "last_error_category": k.last_error_category,
                    }
                )

            model_list = []
            for m in models:
                in_cd = bool(m.cooldown_until and now < m.cooldown_until)
                model_list.append(
                    {
                        "id": m.id,
                        "model_id": m.model_id,
                        "display_name": m.display_name,
                        "enabled": m.enabled,
                        "priority": m.priority,
                        "capabilities": m.get_capabilities(),
                        "max_tokens": m.max_tokens,
                        "health_status": m.health_status,
                        "in_cooldown": in_cd,
                        "cooldown_until": (
                            m.cooldown_until.isoformat() if in_cd and m.cooldown_until else None
                        ),
                        "last_success_at": (
                            m.last_success_at.isoformat() if m.last_success_at else None
                        ),
                        "last_failure_at": (
                            m.last_failure_at.isoformat() if m.last_failure_at else None
                        ),
                        "last_error_category": m.last_error_category,
                    }
                )

            result.append(
                {
                    "id": p.id,
                    "provider_name": p.provider_name,
                    "display_name": p.display_name,
                    "base_url": p.base_url,
                    "enabled": p.enabled,
                    "priority": p.priority,
                    "total_keys": len(keys),
                    "enabled_keys": enabled_keys,
                    "healthy_keys": healthy_keys,
                    "total_models": len(models),
                    "enabled_models": enabled_models,
                    "keys": key_list,
                    "models": model_list,
                }
            )

    return result


def get_fallback_chain_preview(task_type: str = "general") -> list[dict]:
    """Return the live fallback chain as a safe (no plaintext keys) list."""
    chain = _get_fallback_chain(task_type)
    return [
        {
            "step": i + 1,
            "provider": slot["provider_name"],
            "display_name": slot["display_name"],
            "key_id": slot["key_id"],
            "key_source": slot["key_label"],
            "source": slot["source"],
            "model_id": slot["model_id"],
            "capabilities": slot["capabilities"],
        }
        for i, slot in enumerate(chain)
    ]


def get_ai_stats(limit_hours: int = 24) -> dict:
    """Return lightweight usage statistics (no prompt data, no keys)."""
    from backend.ai.ai_models import AIRequestLog

    cutoff = _utcnow() - timedelta(hours=limit_hours)
    result: dict = {
        "total": 0,
        "success": 0,
        "failed": 0,
        "fallback_count": 0,
        "rate_limit_count": 0,
        "timeout_count": 0,
        "avg_time_ms": 0,
        "by_provider": {},
        "by_model": {},
    }

    try:
        with Session() as s:
            logs = (
                s.query(AIRequestLog)
                .filter(AIRequestLog.created_at >= cutoff)
                .order_by(AIRequestLog.created_at.desc())
                .limit(5000)  # cap to avoid memory spikes
                .all()
            )
            if not logs:
                return result

            total_time = 0
            for log in logs:
                result["total"] += 1
                if log.success:
                    result["success"] += 1
                else:
                    result["failed"] += 1
                if log.fallback_used:
                    result["fallback_count"] += 1
                if log.error_category == "rate_limit":
                    result["rate_limit_count"] += 1
                if log.error_category == "timeout":
                    result["timeout_count"] += 1
                total_time += log.execution_time_ms or 0

                p = log.provider_name or "unknown"
                if p not in result["by_provider"]:
                    result["by_provider"][p] = {"total": 0, "success": 0}
                result["by_provider"][p]["total"] += 1
                if log.success:
                    result["by_provider"][p]["success"] += 1

                m = log.model_id or "unknown"
                if m not in result["by_model"]:
                    result["by_model"][m] = {"total": 0, "success": 0}
                result["by_model"][m]["total"] += 1
                if log.success:
                    result["by_model"][m]["success"] += 1

            if result["total"] > 0:
                result["avg_time_ms"] = total_time // result["total"]
    except Exception as e:
        logger.warning("Failed to gather AI stats: %s", e)

    return result


def get_recent_ai_logs(limit: int = 50) -> list[dict]:
    """Return recent request metadata without prompts, credentials, or raw errors."""
    from backend.ai.ai_models import AIRequestLog

    try:
        with Session() as s:
            logs = (
                s.query(AIRequestLog)
                .order_by(AIRequestLog.created_at.desc(), AIRequestLog.id.desc())
                .limit(max(1, min(limit, 200)))
                .all()
            )
            return [
                {
                    "timestamp": (
                        log.created_at.strftime("%Y-%m-%d %H:%M:%S")
                        if log.created_at
                        else ""
                    ),
                    "provider": log.provider_name or "unknown",
                    "model": log.model_id or "unknown",
                    "task": log.task_type or "general",
                    "source": "environment" if log.provider_key_id is None else "settings",
                    "success": bool(log.success),
                    "attempts": log.attempts,
                    "fallback_used": bool(log.fallback_used),
                    "execution_time_ms": log.execution_time_ms or 0,
                    "error_category": log.error_category or "",
                }
                for log in logs
            ]
    except Exception as e:
        logger.warning("Failed to retrieve recent AI request logs: %s", e)
        return []


def test_key(key_id: int) -> dict:
    """
    Test a single API key with its first enabled model.
    Returns a safe result dict (no plaintext key in response).
    """
    from backend.ai.ai_models import AIProviderKey, AIModel, AIProvider

    with Session() as s:
        key = s.get(AIProviderKey, key_id)
        if not key:
            return {"success": False, "error": "Key not found."}
        if not key.enabled:
            return {"success": False, "error": "Key is disabled."}

        provider = s.get(AIProvider, key.provider_id)
        if not provider:
            return {"success": False, "error": "Provider not found."}

        model = (
            s.query(AIModel)
            .filter(
                AIModel.provider_id == key.provider_id,
                AIModel.enabled == True,  # noqa: E712
            )
            .order_by(AIModel.priority.asc(), AIModel.id.asc())
            .first()
        )
        if not model:
            return {"success": False, "error": "No enabled models for this provider."}

        plain_key = decrypt_key(key.encrypted_api_key)
        if not plain_key:
            return {"success": False, "error": "Failed to decrypt API key."}

        slot = {
            "plain_key": plain_key,
            "base_url": provider.base_url,
            "model_id": model.model_id,
            "max_tokens": min(model.max_tokens, 16),  # tiny limit for test call
        }
        model_pk = model.id

    ok, content, error_category = _attempt_request(
        "Reply with exactly: OK",
        "Reply with exactly: OK",
        slot,
        temperature=0.0,
    )

    if ok:
        _record_key_success(key_id)
        _record_model_success(model_pk)
        return {
            "success": True,
            "model_tested": slot["model_id"],
            "response_preview": content[:100],
        }
    else:
        # Manual test — don't apply auto-cooldown so the user can retry immediately
        _record_key_failure(key_id, error_category, 0)
        return {
            "success": False,
            "error_category": error_category,
            "error": content[:300],
        }
