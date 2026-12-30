"""
Modular inbox reply tracking service.

Supports IMAP integration when configured via environment variables:
  IMAP_HOST, IMAP_PORT (default 993), IMAP_USER, IMAP_PASSWORD

If not configured, clearly reports a `disconnected` status and never fabricates replies.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import func, select

from backend.ai.groq_client import classify_reply
from backend.automation.automation_models import EmailReply, InboxSyncState
from backend.core.db import Lead, Session
from backend.services_tracking.contact_safety import suppress_contact_if_needed
from backend.services_tracking.followup_service import cancel_followups_for_lead


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_imap_configured() -> bool:
    return bool(
        (os.getenv("IMAP_HOST") or "").strip()
        and (os.getenv("IMAP_USER") or "").strip()
        and (os.getenv("IMAP_PASSWORD") or "").strip()
    )


def get_inbox_status(account_key: str = "default_imap") -> dict:
    """Return honest inbox connection status without exposing credentials."""
    if not is_imap_configured():
        return {
            "provider": "imap",
            "status": "disconnected",
            "message": "Inbox not configured. Set IMAP_HOST, IMAP_USER, and IMAP_PASSWORD in .env to enable automatic reply tracking.",
            "last_synced_at": None,
        }
    with Session() as s:
        state = s.scalar(
            select(InboxSyncState).where(InboxSyncState.account_key == account_key)
        )
        if not state:
            return {
                "provider": "imap",
                "status": "configured",
                "message": "IMAP credentials detected. Ready to sync replies.",
                "last_synced_at": None,
            }
        return {
            "provider": state.provider,
            "status": state.status,
            "message": state.last_error or "Connected",
            "last_uid": state.last_uid,
            "last_synced_at": state.last_synced_at.isoformat() if state.last_synced_at else None,
        }


def record_incoming_reply(
    message_id: str,
    sender_email: str,
    subject: str,
    body_snippet: str,
    in_reply_to: str = "",
    received_at: datetime | None = None,
    campaign_id: int | None = None,
    classifier_invoker: Callable[[str, str], tuple[bool, str]] | None = None,
) -> tuple[bool, int | None, str]:
    """
    Match an actual incoming reply to a Lead, prevent duplicates, classify with
    Groq/LangChain, and automatically cancel pending follow-ups.
    Returns (created, reply_id, message).
    """
    clean_mid = (message_id or "").strip()
    clean_sender = (sender_email or "").strip().lower()
    if not clean_mid:
        return False, None, "message_id is required."

    with Session() as s:
        existing = s.scalar(
            select(EmailReply).where(EmailReply.message_id == clean_mid)
        )
        if existing:
            return False, existing.id, "Duplicate reply ignored."

        lead = None
        if clean_sender:
            lead = s.scalar(
                select(Lead).where(func.lower(func.trim(Lead.email)) == clean_sender).limit(1)
            )

        classification = "Unclear"
        confidence = 0
        summary = ""
        recommended_action = "Review reply manually."

        ok, parsed, _err = classify_reply(
            subject=subject,
            sender_email=clean_sender,
            body=body_snippet,
            invoker=classifier_invoker,
        )
        if ok and parsed is not None:
            classification = parsed.category
            confidence = parsed.confidence
            summary = parsed.summary
            recommended_action = parsed.recommended_action

        reply = EmailReply(
            lead_id=lead.id if lead else None,
            campaign_id=campaign_id,
            message_id=clean_mid,
            in_reply_to=(in_reply_to or "").strip(),
            sender_email=clean_sender,
            subject=(subject or "")[:500],
            body_snippet=(body_snippet or "")[:4000],
            classification=classification,
            confidence=confidence,
            summary=summary,
            recommended_action=recommended_action,
            received_at=received_at or _utcnow(),
        )
        s.add(reply)
        suppress_contact_if_needed(s, clean_sender, classification, body_snippet)
        s.flush()
        reply_id = reply.id
        matched_lead_id = lead.id if lead else None
        s.commit()

    if matched_lead_id is not None:
        cancel_followups_for_lead(
            lead_id=matched_lead_id,
            reason=f"Reply received ({classification})",
        )

    return True, reply_id, f"Reply recorded and classified as {classification}."
