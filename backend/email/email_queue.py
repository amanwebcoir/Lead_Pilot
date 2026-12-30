"""
Email queue workers with retry logic for LeadPilot.

Handles:
- Dequeuing pending emails
- Retrying failed emails with backoff
- Logging send attempts
- Updating campaign statistics
- Round-robin sender selection
"""

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Tuple

from sqlalchemy import and_, func, or_, select, update

from backend.core.db import Lead, Session
from backend.email.email_models import (
    EmailQueue,
    EmailLog,
    EmailCampaign,
    EmailSender,
    EmailSuppression,
    SMTPQuotaPause,
)
from backend.email.email_sender import (
    get_next_eligible_sender,
    send_email_via_sender,
    has_active_quota_pause,
    record_smtp_quota_pause,
)
from backend.email.email_service import _utcnow
from backend.services_tracking.contact_safety import is_do_not_contact_status
from backend.services_tracking.lead_quality import normalize_email

_PROCESSING_LOCK_TIMEOUT = timedelta(minutes=15)
logger = logging.getLogger(__name__)


def _claimable_filter(
    now: datetime,
    include_pending: bool,
    include_retries: bool,
    include_expired: bool,
):
    states = []
    if include_pending:
        states.append(EmailQueue.status == "pending")
    if include_retries:
        states.append(
            and_(
                EmailQueue.status == "retry_scheduled",
                EmailQueue.retry_at.is_not(None),
                EmailQueue.retry_at <= now,
            )
        )
    if include_expired:
        states.append(
            and_(
                EmailQueue.status == "processing",
                EmailQueue.send_started_at.is_(None),
                or_(
                    EmailQueue.claimed_at.is_(None),
                    EmailQueue.claimed_at <= now - _PROCESSING_LOCK_TIMEOUT,
                ),
            )
        )
    return or_(*states)


def _active_campaign_filter(campaign_id: int | None = None):
    active_campaigns = select(EmailCampaign.id).where(
        EmailCampaign.status.in_(("running", "active"))
    )
    if campaign_id is not None:
        active_campaigns = active_campaigns.where(EmailCampaign.id == campaign_id)
    return EmailQueue.campaign_id.in_(active_campaigns)


def _recover_expired_send_outcomes(now: datetime) -> None:
    cutoff = now - _PROCESSING_LOCK_TIMEOUT
    with Session() as s:
        expired = (
            s.query(EmailQueue)
            .filter(
                EmailQueue.status == "processing",
                EmailQueue.send_started_at.is_not(None),
                or_(
                    EmailQueue.claimed_at.is_(None),
                    EmailQueue.claimed_at <= cutoff,
                ),
            )
            .all()
        )
        for queue in expired:
            queue.status = "outcome_unknown"
            queue.claimed_at = None
            queue.claim_token = None
            queue.claimed_from_status = None
            queue.send_started_at = None
            s.add(
                EmailLog(
                    campaign_id=queue.campaign_id,
                    lead_id=queue.lead_id,
                    queue_id=queue.id,
                    recipient=queue.recipient_email,
                    sender_id=queue.sender_id,
                    subject=queue.subject,
                    status="outcome_unknown",
                    attempt=queue.attempt_count + 1,
                    error_message=(
                        "Worker lease expired after SMTP sending began; delivery outcome "
                        "is unknown and automatic retry was prevented."
                    ),
                )
            )
        if expired:
            s.commit()


def _queue_payload(queue: EmailQueue, token: str, claimed_from_status: str) -> dict:
    return {
        "id": queue.id,
        "campaign_id": queue.campaign_id,
        "lead_id": queue.lead_id,
        "recipient_email": queue.recipient_email,
        "subject": queue.subject,
        "body": queue.body,
        "attempt_count": queue.attempt_count,
        "max_attempts": queue.max_attempts,
        "claim_token": token,
        "claimed_from_status": claimed_from_status,
    }


def _claim_batch(
    batch_size: int,
    include_pending: bool,
    include_retries: bool,
    include_expired: bool,
    campaign_id: int | None = None,
) -> list[dict]:
    now = _utcnow()
    _recover_expired_send_outcomes(now)
    claimable = _claimable_filter(now, include_pending, include_retries, include_expired)
    campaign_filter = _active_campaign_filter(campaign_id)
    with Session() as s:
        candidates = (
            s.query(EmailQueue)
            .filter(claimable, campaign_filter)
            .order_by(EmailQueue.created_at.asc(), EmailQueue.id.asc())
            .limit(batch_size)
            .all()
        )

    claimed = []
    for queue in candidates:
        token = secrets.token_urlsafe(32)
        claimed_from_status = (
            queue.claimed_from_status or "pending"
            if queue.status == "processing"
            else queue.status
        )
        with Session() as s:
            result = s.execute(
                update(EmailQueue)
                .where(EmailQueue.id == queue.id, claimable, campaign_filter)
                .values(
                    status="processing",
                    claimed_at=now,
                    claim_token=token, 
                    claimed_from_status=claimed_from_status,
                    send_started_at=None,
                    sender_id=None,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount == 1:
                claimed.append(_queue_payload(queue, token, claimed_from_status))
            s.commit()
    return claimed


def _claim_one(email_id: int) -> tuple[str, str] | None:
    now = _utcnow()
    _recover_expired_send_outcomes(now)
    claimable = _claimable_filter(
        now,
        include_pending=True,
        include_retries=True,
        include_expired=True,
    )
    with Session() as s:
        current_status = s.query(EmailQueue.status).filter(EmailQueue.id == email_id).scalar()
        if current_status is None:
            return None
        s.commit()

        current = s.get(EmailQueue, email_id)
        claimed_from_status = (
            current.claimed_from_status or "pending"
            if current_status == "processing"
            else current_status
        )
        token = secrets.token_urlsafe(32)
        result = s.execute(
            update(EmailQueue)
            .where(EmailQueue.id == email_id, claimable, _active_campaign_filter())
            .values(
                status="processing",
                claimed_at=now,
                claim_token=token,
                claimed_from_status=claimed_from_status,
                send_started_at=None,
                sender_id=None,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            return None
        s.commit()
        return token, claimed_from_status


def _owns_claim(queue: EmailQueue | None, token: str) -> bool:
    return bool(queue and queue.status == "processing" and queue.claim_token == token)


def _release_claim(email_id: int, token: str, status: str) -> None:
    with Session() as s:
        result = s.execute(
            update(EmailQueue)
            .where(
                EmailQueue.id == email_id,
                EmailQueue.status == "processing",
                EmailQueue.claim_token == token,
                EmailQueue.send_started_at.is_(None),
            )
            .values(
                status=status if status in ("pending", "retry_scheduled") else "pending",
                claimed_at=None,
                claim_token=None,
                claimed_from_status=None,
                sender_id=None,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount:
            s.commit()


def _clear_claim(queue: EmailQueue) -> None:
    queue.claimed_at = None
    queue.claim_token = None
    queue.claimed_from_status = None
    queue.send_started_at = None


def _mark_send_started(email_id: int, token: str) -> bool:
    active_pause = (
        select(SMTPQuotaPause.id)
        .where(SMTPQuotaPause.is_paused == True)
        .exists()
    )
    with Session() as s:
        result = s.execute(
            update(EmailQueue)
            .where(
                EmailQueue.id == email_id,
                EmailQueue.status == "processing",
                EmailQueue.claim_token == token,
                EmailQueue.send_started_at.is_(None),
                _active_campaign_filter(),
                ~active_pause,
            )
            .values(send_started_at=_utcnow())
            .execution_options(synchronize_session=False)
        )
        s.commit()
        return result.rowcount == 1


def _defer_for_quota(
    email_id: int,
    claim_token: str,
    claimed_from_status: str,
    sender: EmailSender | None,
    message: str,
) -> None:
    with Session() as s:
        queue = s.get(EmailQueue, email_id)
        if not _owns_claim(queue, claim_token):
            return
        queue.status = "quota_deferred"
        queue.quota_deferred_from_status = (
            claimed_from_status
            if claimed_from_status in ("pending", "retry_scheduled")
            else "pending"
        )
        queue.sender_id = sender.id if sender and sender.id is not None else None
        _clear_claim(queue)
        s.add(
            EmailLog(
                campaign_id=queue.campaign_id,
                lead_id=queue.lead_id,
                queue_id=queue.id,
                recipient=queue.recipient_email,
                sender_id=queue.sender_id,
                subject=queue.subject,
                status="quota_deferred",
                attempt=(
                    s.query(func.max(EmailLog.attempt))
                    .filter(EmailLog.queue_id == queue.id)
                    .scalar()
                    or 0
                )
                + 1,
                error_message=message,
            )
        )
        s.commit()


def get_pending_emails(batch_size: int = 10) -> list[dict]:
    """
    Get next batch of pending emails to send.

    Returns:
        List of EmailQueue objects
    """
    return _claim_batch(
        batch_size,
        include_pending=True,
        include_retries=False,
        include_expired=True,
    )


def get_retry_emails(batch_size: int = 5) -> list[dict]:
    """
    Get emails scheduled for retry.

    Returns:
        List of EmailQueue objects ready for retry
    """
    return _claim_batch(
        batch_size,
        include_pending=False,
        include_retries=True,
        include_expired=False,
    )


def get_pending_campaign_emails(campaign_id: int, batch_size: int = 20) -> list[dict]:
    return _claim_batch(
        batch_size,
        include_pending=True,
        include_retries=True,
        include_expired=True,
        campaign_id=campaign_id,
    )


def is_suppressed(email: str) -> bool:
    """Check if email is on suppression list."""
    normalized_email = (email or "").strip().casefold()
    if not normalized_email:
        return False
    with Session() as s:
        return (
            s.query(EmailSuppression)
            .filter(func.lower(func.trim(EmailSuppression.email)) == normalized_email)
            .first()
            is not None
        )


def process_email(email_data: dict) -> Tuple[bool, str]:
    """
    Process a single email: select sender, send, log result.
    
    Distinguishes between:
    - Permanent failures (credential issues) - no retry
    - Temporary failures (network, rate limits) - retry with backoff

    Returns:
        (success, message)
    """
    email_id = email_data["id"]
    campaign_id = email_data["campaign_id"]
    lead_id = email_data["lead_id"]
    recipient_email = email_data["recipient_email"]
    subject = email_data["subject"]
    body = email_data["body"]
    attempt_count = email_data["attempt_count"]
    max_attempts = email_data["max_attempts"]
    claim_token = email_data.get("claim_token")
    claimed_from_status = email_data.get("claimed_from_status", "pending")

    if not claim_token:
        claim = _claim_one(email_id)
        if claim is None:
            return False, "Email queue item is already claimed or unavailable"
        claim_token, claimed_from_status = claim
    else:
        with Session() as s:
            if not _owns_claim(s.get(EmailQueue, email_id), claim_token):
                return False, "Email queue claim is no longer valid"

    with Session() as s:
        campaign = s.get(EmailCampaign, campaign_id)
        if not campaign or campaign.status not in ("running", "active"):
            _release_claim(email_id, claim_token, claimed_from_status)
            return False, "Campaign is not active; email remains queued."

    if has_active_quota_pause():
        _defer_for_quota(
            email_id,
            claim_token,
            claimed_from_status,
            None,
            "SMTP queue paused after a provider daily-quota response.",
        )
        return False, "SMTP queue paused after a provider daily-quota response."

    # Check suppression
    with Session() as s:
        lead = s.get(Lead, lead_id)
        lead_status_suppresses = bool(
            lead and is_do_not_contact_status(lead.status)
        )
    email_is_suppressed = is_suppressed(recipient_email)
    if email_is_suppressed or lead_status_suppresses:
        suppression_message = (
            "Lead status suppresses outreach."
            if lead_status_suppresses and not email_is_suppressed
            else "Email on suppression list"
        )
        with Session() as s:
            queue = s.get(EmailQueue, email_id)
            if _owns_claim(queue, claim_token):
                queue.status = "cancelled"
                queue.sender_id = None
                _clear_claim(queue)
                campaign = s.get(EmailCampaign, campaign_id)
                if campaign:
                    campaign.queued_count = max(0, campaign.queued_count - 1)
                s.add(
                    EmailLog(
                        campaign_id=campaign_id,
                        lead_id=lead_id,
                        queue_id=email_id,
                        recipient=recipient_email,
                        subject=subject,
                        status="cancelled",
                        attempt=attempt_count + 1,
                        error_message=suppression_message,
                    )
                )
                s.commit()
        return False, suppression_message

    # Defense in depth for legacy queue rows and retries: malformed recipients
    # are cancelled before sender selection or SMTP access.
    normalized_recipient = normalize_email(recipient_email)
    with Session() as s:
        lead = s.get(Lead, lead_id)
        lead_email = normalize_email(lead.email if lead else "")
    if not normalized_recipient or normalized_recipient != lead_email:
        with Session() as s:
            queue = s.get(EmailQueue, email_id)
            if _owns_claim(queue, claim_token):
                queue.status = "cancelled"
                queue.sender_id = None
                _clear_claim(queue)
                campaign = s.get(EmailCampaign, campaign_id)
                if campaign:
                    campaign.queued_count = max(0, campaign.queued_count - 1)
                s.add(EmailLog(
                    campaign_id=campaign_id,
                    lead_id=lead_id,
                    queue_id=email_id,
                    recipient="",
                    subject=subject,
                    status="cancelled",
                    attempt=attempt_count,
                    error_message="Recipient email is missing, invalid, or does not match the lead.",
                ))
                s.commit()
        return False, "Recipient email is missing, invalid, or does not match the lead; queue item cancelled."

    # Select sender via round-robin
    sender, err = get_next_eligible_sender()
    if not sender:
        if has_active_quota_pause():
            _defer_for_quota(
                email_id,
                claim_token,
                claimed_from_status,
                None,
                "SMTP queue paused after a provider daily-quota response.",
            )
            return False, "SMTP queue paused after a provider daily-quota response."
        _release_claim(email_id, claim_token, claimed_from_status)
        return False, f"No eligible senders: {err}"
    sender_id = sender.id
    environment_sender = sender_id is None

    # Record the send boundary atomically with the campaign-state check.
    with Session() as s:
        queue = s.get(EmailQueue, email_id)
        if not _owns_claim(queue, claim_token):
            return False, "Email queue claim is no longer valid"
        queue.sender_id = None if environment_sender else sender_id
        s.commit()
    if has_active_quota_pause():
        _defer_for_quota(
            email_id,
            claim_token,
            claimed_from_status,
            sender,
            "SMTP queue paused after a provider daily-quota response.",
        )
        return False, "SMTP queue paused after a provider daily-quota response."
    if not _mark_send_started(email_id, claim_token):
        if has_active_quota_pause():
            _defer_for_quota(
                email_id,
                claim_token,
                claimed_from_status,
                sender,
                "SMTP queue paused after a provider daily-quota response.",
            )
        else:
            _release_claim(email_id, claim_token, claimed_from_status)
        return False, "Campaign or SMTP quota state changed before sending."

    # Send email
    success, response = send_email_via_sender(sender, recipient_email, subject, body)

    from backend.email.email_service import is_daily_quota_error

    if not success and is_daily_quota_error(response):
        record_smtp_quota_pause(sender)
        _defer_for_quota(
            email_id,
            claim_token,
            claimed_from_status,
            sender,
            "SMTP daily sending quota exceeded (550 5.4.5).",
        )
        return False, "SMTP daily sending quota exceeded; sender paused for manual resume."

    # Log attempt and update queue
    with Session() as s:
        queue = s.get(EmailQueue, email_id)
        if not _owns_claim(queue, claim_token):
            return False, "Email queue claim expired before the send result could be recorded"

        log_attempt = (
            s.query(func.max(EmailLog.attempt))
            .filter(EmailLog.queue_id == email_id)
            .scalar()
            or 0
        ) + 1
        queue.attempt_count = attempt_count + 1
        _clear_claim(queue)

        log_entry = EmailLog(
            campaign_id=campaign_id,
            lead_id=lead_id,
            queue_id=email_id,
            recipient=recipient_email,
            sender_id=None if environment_sender else sender_id,
            subject=subject,
            attempt=log_attempt,
        )

        if success:
            queue.status = "sent"
            queue.sent_at = _utcnow()
            log_entry.status = "sent"
            log_entry.smtp_response = response

            # Update sender stats
            if not environment_sender:
                database_sender = s.get(EmailSender, sender_id)
                if database_sender:
                    database_sender.total_sent += 1
                    database_sender.last_sent_at = _utcnow()
                    if database_sender.health_status != "healthy":
                        database_sender.health_status = "healthy"

            # Update campaign
            campaign = s.get(EmailCampaign, campaign_id)
            if campaign:
                campaign.sent_count += 1
                campaign.queued_count = max(0, campaign.queued_count - 1)

            s.add(log_entry)
            s.commit()

            # Mirror sent email into Unified Inbox (best-effort; never alters send outcome)
            try:
                from backend.services_tracking.unified_inbox import record_outbound_message

                sender_addr = getattr(sender, "sender_email", "") or ""
                record_outbound_message(
                    message_id=f"<leadpilot-q-{email_id}@local>",
                    sender_account_id=None if environment_sender else sender_id,
                    sender_account_email=sender_addr,
                    recipient_email=recipient_email,
                    subject=subject,
                    body=body,
                    campaign_id=campaign_id,
                    lead_id=lead_id,
                    delivery_status="smtp_accepted",
                    smtp_response=response or "",
                )
            except Exception as _inbox_exc:
                logger.warning(
                    "Sent email queue_id=%s could not be mirrored to Unified Inbox (%s).",
                    email_id,
                    type(_inbox_exc).__name__,
                )

            return True, "Email sent successfully"
        else:
            log_entry.status = "failed"
            log_entry.error_message = response[:500]
            if "outcome unknown" in response.lower():
                queue.status = "outcome_unknown"
                log_entry.status = "outcome_unknown"
                log_entry.error_message = (
                    "SMTP connection ended after sending began; delivery outcome is unknown. "
                    "Automatic retry was prevented."
                )
                s.add(log_entry)
                s.commit()
                return False, (
                    f"Delivery outcome is unknown for queue item {email_id}; "
                    "manual review is required before retrying."
                )

            is_recipient_rejection = "smtp recipient rejected" in response.lower()
            is_permanent_failure = is_recipient_rejection or any([
                "decryption failed" in response.lower(),
                "corrupted or unrecoverable" in response.lower(),
                "password decryption failed" in response.lower(),
                "invalid credentials" in response.lower(),
                "smtp authentication failed" in response.lower(),
                "smtp permanent rejection" in response.lower(),
            ])
            if is_recipient_rejection:
                normalized_recipient = recipient_email.strip().casefold()
                if normalized_recipient:
                    existing_suppression = s.scalar(
                        select(EmailSuppression.id).where(
                            func.lower(func.trim(EmailSuppression.email))
                            == normalized_recipient
                        )
                    )
                    if existing_suppression is None:
                        s.add(
                            EmailSuppression(
                                email=normalized_recipient,
                                reason="smtp_recipient_rejection",
                            )
                        )

            # Update sender failure count
            database_sender = None
            if not environment_sender:
                database_sender = s.get(EmailSender, sender_id)
                if database_sender:
                    database_sender.total_failed += 1
                    database_sender.last_test_error = response[:200]

            # Handle PERMANENT vs TEMPORARY failures differently
            if is_permanent_failure:
                # PERMANENT FAILURE: Don't retry, mark as permanently failed
                queue.status = "failed"
                if is_recipient_rejection:
                    log_entry.error_message = (
                        response[:500]
                        + "\n[PERMANENT RECIPIENT REJECTION - recipient suppressed]"
                    )
                else:
                    log_entry.error_message = (
                        response[:500]
                        + "\n[PERMANENT FAILURE - Credentials need reconfiguration]"
                    )
                
                # Update campaign failed count
                campaign = s.get(EmailCampaign, campaign_id)
                if campaign:
                    campaign.failed_count += 1
                    campaign.queued_count = max(0, campaign.queued_count - 1)
                
                # Sender is already marked with health_status = "credentials_invalid"
                # by send_email_via_sender()
                
                s.add(log_entry)
                s.commit()
                
                if is_recipient_rejection:
                    return False, (
                        f"Permanent SMTP recipient rejection (attempt {queue.attempt_count}); "
                        "recipient suppressed."
                    )
                return False, (
                    f"Permanent credential failure (attempt {queue.attempt_count}): {response[:100]}. "
                    "SMTP credentials must be reconfigured."
                )
            else:
                # TEMPORARY FAILURE: Retry with exponential backoff
                # Schedule retry or mark failed
                if queue.attempt_count < max_attempts:
                    # Exponential backoff: 5, 15, 45, 135, then at most 360 minutes.
                    backoff_minutes = min(5 * (3 ** (queue.attempt_count - 1)), 360)
                    queue.status = "retry_scheduled"
                    queue.retry_at = _utcnow() + timedelta(minutes=backoff_minutes)
                else:
                    queue.status = "failed"

                    # Update sender health after repeated temporary failures
                    if database_sender and queue.attempt_count >= 3:
                        if database_sender.health_status == "healthy":
                            database_sender.health_status = "warning"
                        elif database_sender.health_status == "warning":
                            database_sender.cooldown_until = _utcnow() + timedelta(minutes=30)

                    # Update campaign
                    campaign = s.get(EmailCampaign, campaign_id)
                    if campaign:
                        campaign.failed_count += 1
                        campaign.queued_count = max(0, campaign.queued_count - 1)

                s.add(log_entry)
                s.commit()
                return False, f"Failed (attempt {queue.attempt_count}/{max_attempts}): {response[:100]}"


def suppress_email(email: str, reason: str = "bounce") -> Tuple[bool, str]:
    """
    Add email to suppression list.

    Returns:
        (success, error message)
    """
    try:
        normalized_email = (email or "").strip().casefold()
        if not normalized_email:
            return False, "An email address is required for suppression."
        with Session() as s:
            existing = s.query(EmailSuppression).filter(
                func.lower(func.trim(EmailSuppression.email)) == normalized_email
            ).first()
            if existing:
                return True, "Already suppressed"

            suppression = EmailSuppression(email=normalized_email, reason=reason)
            s.add(suppression)
            s.commit()
            return True, ""
    except Exception as e:
        return False, str(e)


def get_campaign_queue_status(campaign_id: int) -> dict:
    """
    Get detailed queue status for a campaign.

    Returns:
        Dict with queue statistics
    """
    with Session() as s:
        total = (
            s.query(func.count(EmailQueue.id))
            .filter(EmailQueue.campaign_id == campaign_id)
            .scalar()
            or 0
        )
        pending = (
            s.query(func.count(EmailQueue.id))
            .filter(
                EmailQueue.campaign_id == campaign_id,
                EmailQueue.status == "pending",
            )
            .scalar()
            or 0
        )
        processing = (
            s.query(func.count(EmailQueue.id))
            .filter(
                EmailQueue.campaign_id == campaign_id,
                EmailQueue.status == "processing",
            )
            .scalar()
            or 0
        )
        sent = (
            s.query(func.count(EmailQueue.id))
            .filter(
                EmailQueue.campaign_id == campaign_id,
                EmailQueue.status == "sent",
            )
            .scalar()
            or 0
        )
        failed = (
            s.query(func.count(EmailQueue.id))
            .filter(
                EmailQueue.campaign_id == campaign_id,
                EmailQueue.status == "failed",
            )
            .scalar()
            or 0
        )
        retry_scheduled = (
            s.query(func.count(EmailQueue.id))
            .filter(
                EmailQueue.campaign_id == campaign_id,
                EmailQueue.status == "retry_scheduled",
            )
            .scalar()
            or 0
        )
        cancelled = (
            s.query(func.count(EmailQueue.id))
            .filter(
                EmailQueue.campaign_id == campaign_id,
                EmailQueue.status == "cancelled",
            )
            .scalar()
            or 0
        )
        quota_deferred = (
            s.query(func.count(EmailQueue.id))
            .filter(
                EmailQueue.campaign_id == campaign_id,
                EmailQueue.status == "quota_deferred",
            )
            .scalar()
            or 0
        )
        outcome_unknown = (
            s.query(func.count(EmailQueue.id))
            .filter(
                EmailQueue.campaign_id == campaign_id,
                EmailQueue.status == "outcome_unknown",
            )
            .scalar()
            or 0
        )

        return {
            "total": total,
            "pending": pending,
            "processing": processing,
            "sent": sent,
            "failed": failed,
            "retry_scheduled": retry_scheduled,
            "cancelled": cancelled,
            "quota_deferred": quota_deferred,
            "outcome_unknown": outcome_unknown,
        }
