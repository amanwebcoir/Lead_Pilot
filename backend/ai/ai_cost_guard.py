"""
Cost Guard: Enforces zero-cost operation and spending limits.

Prevents execution of paid AI calls when:
  - AI_ALLOW_PAID=false (default)
  - MAX_DAILY_AI_SPEND_USD limit exceeded
  - Monthly quota exhausted

All pricing metadata indexed by provider/model for fast lookup.
"""

import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select, text

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def is_paid_calls_allowed() -> bool:
    """Check if paid AI calls are allowed."""
    return os.getenv("AI_ALLOW_PAID", "false").lower() in ("true", "1", "yes")


def get_max_daily_spend() -> Decimal:
    """Get max daily spend limit in USD."""
    raw = os.getenv("MAX_DAILY_AI_SPEND_USD", "0").strip()
    try:
        return Decimal(raw)
    except Exception:
        return Decimal("0")


def get_max_monthly_spend() -> Decimal:
    """Get max monthly spend limit in USD."""
    raw = os.getenv("MAX_MONTHLY_AI_SPEND_USD", "0").strip()
    try:
        return Decimal(raw)
    except Exception:
        return Decimal("0")


# ---------------------------------------------------------------------------
# Provider Pricing Metadata
# ---------------------------------------------------------------------------

PROVIDER_PRICING = {
    # Free-tier providers
    "ollama": {
        "display_name": "Ollama (Local)",
        "is_free": True,
        "is_paid": False,
        "is_local": True,
        "default_models": ["gemma4:e4b"],
        "models": {
            "gemma4:e4b": {"cost_per_1k_tokens": Decimal("0"), "is_free": True},
            "qwen3.5:2b": {"cost_per_1k_tokens": Decimal("0"), "is_free": True},
            "qwen3.5:4b-q4_K_M": {"cost_per_1k_tokens": Decimal("0"), "is_free": True},
        }
    },
    "groq": {
        "display_name": "Groq (hosted, metered)",
        "is_free": False,
        "is_paid": True,
        "is_local": False,
        "default_models": ["openai/gpt-oss-20b", "openai/gpt-oss-120b"],
        "models": {
            "openai/gpt-oss-20b": {
                "cost_per_1k_input_tokens": Decimal("0.00017"),
                "cost_per_1k_output_tokens": Decimal("0.00036"),
                "is_free": False,
            },
            "openai/gpt-oss-120b": {
                "cost_per_1k_input_tokens": Decimal("0.00033"),
                "cost_per_1k_output_tokens": Decimal("0.00071"),
                "is_free": False,
            },
            # Test model (used in unit tests)
            "fast-model": {"cost_per_1k_tokens": Decimal("0"), "is_free": True},
        }
    },
    "openrouter": {
        "display_name": "OpenRouter",
        "is_free": True,
        "is_paid": True,
        "is_local": False,
        "default_models": ["openrouter/auto"],
        "models": {
            "openrouter/auto": {
                "cost_per_1k_tokens": Decimal("0"),
                "is_free": True,
                "note": "Automatically selects free model"
            },
            # Test model (used in unit tests)
            "fast-model": {
                "cost_per_1k_tokens": Decimal("0"),
                "is_free": True,
            },
        }
    },
    "gemini": {
        "display_name": "Google Gemini",
        "is_free": True,
        "is_paid": True,
        "is_local": False,
        "default_models": ["gemini-3.5-flash-lite", "gemini-3.8-flash"],
        "models": {
            "gemini-3.5-flash-lite": {
                "cost_per_1k_tokens": Decimal("0"),
                "is_free": True,
                "quota_per_day": 10000  # requests
            },
            "gemini-3.8-flash": {
                "cost_per_1k_tokens": Decimal("0"),
                "is_free": True,
                "quota_per_day": 5000  # requests
            },
        }
    },
    "grok": {
        "display_name": "Grok (xAI)",
        "is_free": False,  # Grok is paid; disabled by default
        "is_paid": True,
        "is_local": False,
        "default_models": ["grok-4.7"],
        "models": {
            "grok-4.7": {
                "cost_per_1k_input_tokens": Decimal("0.005"),
                "cost_per_1k_output_tokens": Decimal("0.015"),
                "is_free": False
            },
        }
    },
    "huggingface": {
        "display_name": "Hugging Face",
        "is_free": False,  # HF inference API is paid; disabled by default
        "is_paid": True,
        "is_local": False,
        "default_models": [],
        "models": {}
    },
}


def get_provider_config(provider_name: str) -> dict:
    """Get provider pricing config."""
    return PROVIDER_PRICING.get(provider_name, {})


def is_model_free(provider_name: str, model_id: str) -> bool:
    """Check if a model is free-tier."""
    config = get_provider_config(provider_name)
    model_info = config.get("models", {}).get(model_id, {})
    return model_info.get("is_free", False)


def is_provider_free_tier(provider_name: str) -> bool:
    """Check if provider has any free-tier models."""
    config = get_provider_config(provider_name)
    return config.get("is_free", False)


def is_provider_paid_only(provider_name: str) -> bool:
    """Check if provider is paid-only (no free models)."""
    config = get_provider_config(provider_name)
    return config.get("is_paid", False) and not config.get("is_free", False)


def is_provider_local(provider_name: str) -> bool:
    """Check if provider is local (no network call needed)."""
    config = get_provider_config(provider_name)
    return config.get("is_local", False)


# ---------------------------------------------------------------------------
# Cost Validation
# ---------------------------------------------------------------------------

def validate_model_allowed(provider_name: str, model_id: str) -> tuple[bool, str]:
    """
    Validate that a model is allowed to be called.
    
    STRICT VALIDATION:
    - Paid calls disabled (AI_ALLOW_PAID=false): ONLY verified free models allowed
    - Unknown providers/models: BLOCKED (fail safe)
    - Unverified pricing: BLOCKED (fail safe)
    
    Returns (allowed: bool, reason: str).
    """
    # Check if provider is known
    if provider_name not in PROVIDER_PRICING:
        return False, f"Unknown provider '{provider_name}'. Not in verified provider list."
    
    config = get_provider_config(provider_name)
    
    # Check if model is known in this provider
    if model_id not in config.get("models", {}):
        if is_provider_local(provider_name):
            return True, ""
        return False, f"Unknown model '{model_id}' on {provider_name}. Not in verified model list."
    
    model_info = config["models"][model_id]
    
    # If paid calls are not allowed, ONLY allow explicitly free models
    if not is_paid_calls_allowed():
        if not model_info.get("is_free", False):
            return False, f"Paid model '{model_id}' on {provider_name} not allowed. Set AI_ALLOW_PAID=true to enable."
    
    return True, ""


async def check_daily_spend_limit(session) -> tuple[bool, str]:
    """
    Check if today's spend would exceed the limit.
    
    Returns (ok: bool, reason: str).
    """
    max_daily = get_max_daily_spend()
    if max_daily <= 0:
        return False, "Paid AI calls require a positive MAX_DAILY_AI_SPEND_USD limit."
    
    from backend.ai.ai_models import AICostLog, AIQuotaLimit
    
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today_start = today_start.replace(tzinfo=None)
    
    result = session.execute(
        select(func.sum(AICostLog.estimated_cost_usd)).where(
            AICostLog.created_at >= today_start
        )
    )
    today_total = result.scalar() or Decimal("0")
    
    if today_total >= max_daily:
        return False, f"Daily spend limit (${max_daily}) already reached. Today's spend: ${today_total}"
    
    return True, ""


async def check_monthly_spend_limit(session) -> tuple[bool, str]:
    """
    Check if this month's spend would exceed the limit.
    
    Returns (ok: bool, reason: str).
    """
    max_monthly = get_max_monthly_spend()
    if max_monthly <= 0:
        return False, "Paid AI calls require a positive MAX_MONTHLY_AI_SPEND_USD limit."
    
    from backend.ai.ai_models import AICostLog, AIQuotaLimit
    
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_start = month_start.replace(tzinfo=None)
    
    result = session.execute(
        select(func.sum(AICostLog.estimated_cost_usd)).where(
            AICostLog.created_at >= month_start
        )
    )
    month_total = result.scalar() or Decimal("0")
    
    if month_total >= max_monthly:
        return False, f"Monthly spend limit (${max_monthly}) already reached. This month's spend: ${month_total}"
    
    return True, ""


def get_cost_summary(session) -> dict:
    """Get a summary of today's and this month's spend."""
    from backend.ai.ai_models import AICostLog
    
    max_daily = get_max_daily_spend()
    max_monthly = get_max_monthly_spend()
    
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today_start = today_start.replace(tzinfo=None)
    
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_start = month_start.replace(tzinfo=None)
    
    today_total = session.execute(
        select(func.sum(AICostLog.estimated_cost_usd)).where(
            AICostLog.created_at >= today_start
        )
    ).scalar() or Decimal("0")
    
    month_total = session.execute(
        select(func.sum(AICostLog.estimated_cost_usd)).where(
            AICostLog.created_at >= month_start
        )
    ).scalar() or Decimal("0")
    
    return {
        "today_spent_usd": float(today_total),
        "today_limit_usd": float(max_daily),
        "today_percent": float((today_total / max_daily * 100) if max_daily > 0 else 0),
        "month_spent_usd": float(month_total),
        "month_limit_usd": float(max_monthly),
        "month_percent": float((month_total / max_monthly * 100) if max_monthly > 0 else 0),
        "paid_calls_allowed": is_paid_calls_allowed(),
    }


# ---------------------------------------------------------------------------
# Cost Estimation
# ---------------------------------------------------------------------------

def estimate_cost(
    provider_name: str,
    model_id: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> Decimal:
    """
    Estimate cost for a model call.
    
    Returns cost in USD (or Decimal("0") for free models).
    """
    config = get_provider_config(provider_name)
    model_info = config.get("models", {}).get(model_id, {})
    
    if model_info.get("is_free", False):
        return Decimal("0")
    
    # For models with separate input/output pricing
    cost_in = Decimal(str(model_info.get("cost_per_1k_input_tokens", 0))) * input_tokens / 1000
    cost_out = Decimal(str(model_info.get("cost_per_1k_output_tokens", 0))) * output_tokens / 1000
    
    # Fallback to unified pricing
    if cost_in == 0 and cost_out == 0:
        total_tokens = input_tokens + output_tokens
        cost_per_1k = Decimal(str(model_info.get("cost_per_1k_tokens", 0)))
        return cost_per_1k * total_tokens / 1000
    
    return cost_in + cost_out


def reserve_ai_usage(provider_name: str, model_id: str, task_type: str, prompt: str, system: str, output_token_cap: int = 4096) -> tuple[bool, str]:
    """Record a conservative token/cost estimate before an AI request.

    Hosted usage is reserved at the requested output cap so concurrent jobs
    cannot silently bypass configured spend ceilings within this process.
    """
    from backend.ai.ai_models import AICostLog, AIQuotaLimit
    from backend.core.db import Session

    model_info = get_provider_config(provider_name).get("models", {}).get(model_id)
    if model_info is None and is_provider_local(provider_name):
        model_info = {"is_free": True, "cost_per_1k_tokens": Decimal("0")}
    if model_info is None:
        return False, "No verified pricing is available for this provider/model."
    input_tokens = max(1, (len(prompt) + len(system) + 3) // 4)
    output_tokens = max(0, int(output_token_cap))
    cost = estimate_cost(provider_name, model_id, input_tokens, output_tokens)
    free = bool(model_info.get("is_free", False))

    with Session() as session:
        if not free:
            if not is_paid_calls_allowed():
                return False, "Paid AI calls are disabled (AI_ALLOW_PAID=false)."
            daily_limit = get_max_daily_spend()
            monthly_limit = get_max_monthly_spend()
            if daily_limit <= 0 or monthly_limit <= 0:
                return False, "Paid AI calls require positive daily and monthly spend limits."
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            today = session.execute(select(func.sum(AICostLog.estimated_cost_usd)).where(AICostLog.created_at >= day_start)).scalar() or 0
            month = session.execute(select(func.sum(AICostLog.estimated_cost_usd)).where(AICostLog.created_at >= month_start)).scalar() or 0
            if Decimal(str(today)) + cost > daily_limit or Decimal(str(month)) + cost > monthly_limit:
                return False, "AI request blocked because its estimated cost would exceed a configured spend limit."

        quota_limits = session.scalars(
            select(AIQuotaLimit).where(
                AIQuotaLimit.provider_name == provider_name,
                AIQuotaLimit.model_id == model_id,
                AIQuotaLimit.enabled.is_(True),
            )
        ).all()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for quota in quota_limits:
            if quota.quota_type.startswith("daily_"):
                period_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            elif quota.quota_type.startswith("monthly_"):
                period_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            else:
                return False, f"Unsupported AI quota type '{quota.quota_type}' is blocking this request."
            period = select(AICostLog).where(
                AICostLog.provider_name == provider_name,
                AICostLog.model_id == model_id,
                AICostLog.created_at >= period_start,
            )
            if quota.quota_type.endswith("_tokens"):
                usage = session.scalar(
                    select(func.coalesce(func.sum(AICostLog.input_tokens + AICostLog.output_tokens), 0)).where(
                        AICostLog.provider_name == provider_name,
                        AICostLog.model_id == model_id,
                        AICostLog.created_at >= period_start,
                    )
                ) or 0
                requested = input_tokens + output_tokens
            elif quota.quota_type.endswith("_requests"):
                usage = session.scalar(select(func.count()).select_from(period.subquery())) or 0
                requested = 1
            else:
                return False, f"Unsupported AI quota type '{quota.quota_type}' is blocking this request."
            if usage + requested > quota.quota_value:
                return False, f"Configured {quota.quota_type} quota is exhausted for {provider_name}/{model_id}."

        session.add(AICostLog(
            provider_name=provider_name,
            model_id=model_id,
            task_type=task_type or "general",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=float(cost),
            is_free=free,
        ))
        session.commit()
    return True, ""


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def log_cost_guard_decision(
    provider_name: str,
    model_id: str,
    decision: str,  # "allowed" or "blocked"
    reason: str = "",
) -> None:
    """Log cost guard decisions for audit."""
    logger.info(
        "Cost guard: %s | provider=%s | model=%s | reason=%s",
        decision, provider_name, model_id, reason or "-"
    )
