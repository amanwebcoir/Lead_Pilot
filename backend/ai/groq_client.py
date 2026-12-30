"""
Groq LangChain client wrapper with Pydantic structured-output validation.

Uses ``langchain_groq.ChatGroq`` when installed, otherwise the Groq SDK. A Groq
configuration, cost-guard, or request failure falls back to the configured
local Ollama client. Structured parsing and task prompts live in
``backend.ai.service``. Provider selection still comes from the existing
provider manager, and hosted calls still reserve usage before execution.
Never logs or exposes API keys.

ChatGroq clients are reused by model and key fingerprint inside this process.
The cache is bounded and does not store the raw key.
"""

from __future__ import annotations

import atexit
import hashlib
import logging
import os
import threading
import time
from typing import Callable, TypeVar

from pydantic import BaseModel

from backend.ai.output_schemas import (
    EmailDraftOutput,
    FollowUpRecommendationOutput,
    LeadIntelligenceOutput,
    ReplyClassificationOutput,
)
from backend.ai.service import (
    Invoker,
    clear_provider_fallback,
    extract_json_object,
    invoke_structured as _invoke_structured,
    mark_provider_fallback,
    note_structured_usage,
)

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"
_CLIENT_CACHE_LIMIT = 8
_groq_client_lock = threading.Lock()
_groq_clients: dict[tuple, object] = {}


def get_groq_model_name() -> str:
    slots = _groq_slots()
    if slots:
        return str(slots[0].get("model_id") or DEFAULT_GROQ_MODEL)
    return (os.getenv("GROQ_MODEL") or DEFAULT_GROQ_MODEL).strip()


def _groq_slots() -> list[dict]:
    """Return configured Groq slots only; never route these prompts elsewhere."""
    from backend.ai.ai_provider import _get_fallback_chain

    return [
        slot
        for slot in _get_fallback_chain("general")
        if slot.get("provider_name") == "groq"
    ]


def _extract_json_object(raw: str) -> dict:
    """Backward-compatible alias for the shared JSON extractor."""
    return extract_json_object(raw)


def _key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def _store_groq_client(cache_key: tuple, client: object) -> None:
    stale: list[object] = []
    with _groq_client_lock:
        _groq_clients[cache_key] = client
        while len(_groq_clients) > _CLIENT_CACHE_LIMIT:
            _, old = _groq_clients.popitem() if False else (None, None)
            oldest = next(iter(_groq_clients))
            stale.append(_groq_clients.pop(oldest))
    for old in stale:
        _close_one(old)


def _close_one(client: object) -> None:
    closer = getattr(client, "close", None)
    if not callable(closer):
        return
    try:
        closer()
    except Exception:
        logger.debug("Groq client close failed.", exc_info=True)


def close_groq_clients() -> None:
    """Close cached Groq clients. Safe during interpreter shutdown."""
    with _groq_client_lock:
        clients = list(_groq_clients.values())
        _groq_clients.clear()
    for client in clients:
        _close_one(client)


def _cached_chat_groq(api_key: str, model: str):
    from langchain_core.messages import HumanMessage, SystemMessage  # type: ignore
    from langchain_groq import ChatGroq  # type: ignore

    cache_key = ("chat", _key_fingerprint(api_key), model)
    with _groq_client_lock:
        existing = _groq_clients.get(cache_key)
    if existing is not None:
        return existing, HumanMessage, SystemMessage

    client = ChatGroq(
        api_key=api_key,
        model=model,
        temperature=0.3,
        timeout=30,
        max_retries=0,
    )
    _store_groq_client(cache_key, client)
    return client, HumanMessage, SystemMessage


def _cached_groq_sdk(api_key: str):
    from groq import Groq

    cache_key = ("sdk", _key_fingerprint(api_key))
    with _groq_client_lock:
        existing = _groq_clients.get(cache_key)
    if existing is not None:
        return existing
    client = Groq(api_key=api_key, timeout=30, max_retries=0)
    _store_groq_client(cache_key, client)
    return client


def _fallback_to_ollama(system: str, prompt: str) -> tuple[bool, str]:
    from backend.ai.ollama_client import _default_ollama_invoke

    mark_provider_fallback()
    try:
        return _default_ollama_invoke(system, prompt)
    finally:
        clear_provider_fallback()


def _default_groq_invoke(system: str, prompt: str) -> tuple[bool, str]:
    """Invoke Groq using LangChain ChatGroq, or the Groq SDK when unavailable."""
    started = time.monotonic()
    clear_provider_fallback()
    slots = _groq_slots()
    if not slots:
        return _fallback_to_ollama(system, prompt)

    slot = slots[0]
    api_key = str(slot.get("plain_key") or "")
    model = str(slot.get("model_id") or DEFAULT_GROQ_MODEL)
    from backend.ai.ai_cost_guard import reserve_ai_usage

    try:
        allowed, reason = reserve_ai_usage("groq", model, "general", prompt, system, 4096)
    except Exception as exc:
        allowed, reason = False, f"usage guard unavailable ({type(exc).__name__})"
    if not allowed:
        logger.info("Hosted Groq request blocked by cost guard; trying configured local Ollama fallback.")
        from backend.ai.ai_provider import log_direct_provider_result
        log_direct_provider_result("groq", model, False, int((time.monotonic() - started) * 1000), error_category="cost_guard")
        return _fallback_to_ollama(system, prompt)
    try:
        llm, human_message, system_message = _cached_chat_groq(api_key, model)
        response = llm.invoke([system_message(content=system), human_message(content=prompt)])
        content = str(getattr(response, "content", "") or "").strip()
    except ImportError:
        try:
            response = _cached_groq_sdk(api_key).chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.3,
            )
            content = (response.choices[0].message.content or "").strip()
        except Exception as exc:
            logger.warning("Groq SDK call failed (%s).", type(exc).__name__)
            from backend.ai.ai_provider import log_direct_provider_result
            log_direct_provider_result("groq", model, False, int((time.monotonic() - started) * 1000), error_category="provider_error")
            return _fallback_to_ollama(system, prompt)
    except Exception as exc:
        logger.warning("ChatGroq call failed (%s).", type(exc).__name__)
        from backend.ai.ai_provider import log_direct_provider_result
        log_direct_provider_result("groq", model, False, int((time.monotonic() - started) * 1000), error_category="provider_error")
        return _fallback_to_ollama(system, prompt)

    if not content:
        from backend.ai.ai_provider import log_direct_provider_result
        log_direct_provider_result("groq", model, False, int((time.monotonic() - started) * 1000), error_category="empty_response")
        return _fallback_to_ollama(system, prompt)
    from backend.ai.ai_provider import log_direct_provider_result
    log_direct_provider_result("groq", model, True, int((time.monotonic() - started) * 1000))
    note_structured_usage(provider="groq", model_id=model, success=True, fallback_used=False)
    return True, content


def invoke_structured(
    schema=None,
    system: str | None = None,
    prompt: str | None = None,
    invoker: Callable[[str, str], tuple[bool, str]] | None = None,
    **kwargs,
):
    """Preserve the historical Groq structured-call signature."""
    if invoker is None and kwargs.get("task") is None:
        from backend.ai.service import invoke_provider_manager

        invoker = invoke_provider_manager
    return _invoke_structured(schema, system, prompt, invoker=invoker, **kwargs)


def analyze_lead_intelligence(
    business_name: str,
    category: str,
    website: str,
    facts: str,
    invoker: Invoker | None = None,
) -> tuple[bool, LeadIntelligenceOutput | None, str]:
    from backend.ai.service import analyze_lead_intelligence as _analyze
    from backend.ai.service import invoke_provider_manager

    return _analyze(
        business_name,
        category,
        website,
        facts,
        invoker=invoker or invoke_provider_manager,
    )


def generate_email_draft_structured(
    business_name: str,
    category: str,
    website: str,
    pain_points: str,
    recommendations: str,
    invoker: Invoker | None = None,
) -> tuple[bool, EmailDraftOutput | None, str]:
    from backend.ai.service import generate_email_draft_structured as _generate
    from backend.ai.service import invoke_provider_manager

    return _generate(
        business_name,
        category,
        website,
        pain_points,
        recommendations,
        invoker=invoker or invoke_provider_manager,
    )


def classify_reply(
    subject: str,
    sender_email: str,
    body: str,
    invoker: Invoker | None = None,
) -> tuple[bool, ReplyClassificationOutput | None, str]:
    from backend.ai.service import classify_reply as _classify
    from backend.ai.service import invoke_provider_manager

    return _classify(
        subject,
        sender_email,
        body,
        invoker=invoker or invoke_provider_manager,
    )


def generate_followup_copy(
    business_name: str,
    previous_subject: str,
    sequence_number: int,
    delay_days: int,
    invoker: Invoker | None = None,
    conversation_history: str = "",
) -> tuple[bool, FollowUpRecommendationOutput | None, str]:
    from backend.ai.service import generate_followup_copy as _followup
    from backend.ai.service import invoke_provider_manager

    return _followup(
        business_name,
        previous_subject,
        sequence_number,
        delay_days,
        invoker=invoker or invoke_provider_manager,
        conversation_history=conversation_history,
    )


atexit.register(close_groq_clients)
