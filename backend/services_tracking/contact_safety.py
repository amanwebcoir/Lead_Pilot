"""Shared contact-suppression rules for inbound replies and outbound work."""

import re

from sqlalchemy import func, select

from backend.email.email_models import EmailSuppression

_UNSUBSCRIBE_RE = re.compile(
    r"\b(?:unsubscribe|opt[\s-]?out|remove me|remove my email|take me off "
    r"(?:your )?(?:mailing )?list|stop (?:sending|emailing|contacting)|"
    r"do not (?:contact|email)|don't (?:contact|email)|no further emails?)\b",
    re.IGNORECASE,
)

_REJECTION_RE = re.compile(
    r"\b(?:not interested|no thanks|not a fit|decline|please pass|"
    r"don't want|do not want)\b",
    re.IGNORECASE,
)

_DO_NOT_CONTACT_STATUSES = {
    "DNC",
    "DO NOT CONTACT",
    "DO_NOT_CONTACT",
    "UNSUBSCRIBED",
    "OPTED OUT",
    "OPTED_OUT",
    "BOUNCED",
    "HARD BOUNCE",
    "HARD_BOUNCE",
    "REJECTED",
    "NOT INTERESTED",
}


def contact_suppression_reason(category: str, body: str) -> str:
    """Return a suppression reason for clear opt-outs, rejections, or DNC requests."""
    text = body or ""
    if _UNSUBSCRIBE_RE.search(text):
        return "unsubscribe"
    if _REJECTION_RE.search(text) or (category or "").strip().casefold() in {
        "not interested",
        "negative",
    }:
        return "negative_reply"
    return ""


def suppress_contact_if_needed(session, email: str, category: str, body: str) -> bool:
    """Persist an explicit or classified opt-out in the existing suppression table."""
    reason = contact_suppression_reason(category, body)
    normalized_email = (email or "").strip().casefold()
    if not reason or not normalized_email:
        return False

    existing = session.scalar(
        select(EmailSuppression.id).where(
            func.lower(func.trim(EmailSuppression.email)) == normalized_email
        )
    )
    if existing is None:
        session.add(EmailSuppression(email=normalized_email, reason=reason))
    return True


def is_do_not_contact_status(status: str) -> bool:
    """Recognize legacy lead status values without requiring a database migration."""
    normalized = re.sub(r"[\s-]+", "_", (status or "").strip().upper())
    return normalized in {
        re.sub(r"[\s-]+", "_", value)
        for value in _DO_NOT_CONTACT_STATUSES
    }
