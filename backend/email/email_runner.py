"""
Email sending worker with queue processing for LeadPilot.

Handles:
- Dequeuing pending and retry emails
- Sending via round-robin senders
- Tracking delivery and failures
- Logging email metrics
"""

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, update

from backend.email.email_queue import (
    get_pending_emails,
    get_retry_emails,
    process_email,
    get_campaign_queue_status,
)
from backend.email.email_models import EmailCampaign, EmailLog, EmailQueue
from backend.core.db import Session

logger = logging.getLogger(__name__)

_email_runner_active = False
_email_runner_thread: threading.Thread | None = None
_runner_lock = threading.Lock()
_runner_stop_event = threading.Event()


def _utcnow() -> datetime:
    """Get current UTC datetime without tzinfo (for SQLAlchemy compatibility)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def initialize_email_runner(max_workers: int = 3) -> None:
    """Keep the legacy initializer callable; queue sending is intentionally sequential."""
    if max_workers < 1:
        raise ValueError("max_workers must be positive")


def start_email_worker() -> None:
    """Start the background email processing worker."""
    global _email_runner_active, _email_runner_thread
    
    with _runner_lock:
        if _email_runner_thread and _email_runner_thread.is_alive():
            logger.warning("Email runner already active")
            return
        
        initialize_email_runner()
        _runner_stop_event.clear()
        _email_runner_active = True
        _email_runner_thread = threading.Thread(
            target=_email_worker_loop,
            daemon=True,
            name="email-worker-main"
        )
        _email_runner_thread.start()
        logger.info("Email worker started")


def stop_email_worker() -> None:
    """Stop the background email processing worker."""
    global _email_runner_active
    
    with _runner_lock:
        _email_runner_active = False
        _runner_stop_event.set()
        thread = _email_runner_thread
    if thread and thread is not threading.current_thread():
        thread.join(timeout=40)
        if thread.is_alive():
            logger.warning("Email worker did not stop before the graceful shutdown deadline")
            return
    logger.info("Email worker stopped")


def _email_worker_loop() -> None:
    """
    Main email processing loop.
    
    - Dequeues pending emails in batches
    - Processes retries on schedule
    - Logs metrics and failures
    """
    global _email_runner_active, _email_runner_thread
    retry_check_interval = 30
    last_retry_check = time.time()
    try:
        while _email_runner_active and not _runner_stop_event.is_set():
            try:
                pending = get_pending_emails(batch_size=1)
                if pending:
                    success, msg = process_email(pending[0])
                    if not success:
                        logger.warning("Email queue item %s: %s", pending[0]["id"], msg)
                    continue

                now = time.time()
                if now - last_retry_check >= retry_check_interval:
                    last_retry_check = now
                    retries = get_retry_emails(batch_size=1)
                    if retries:
                        success, msg = process_email(retries[0])
                        if not success:
                            logger.warning("Email retry item %s: %s", retries[0]["id"], msg)
                        continue

                _runner_stop_event.wait(2)
            except Exception:
                logger.exception("Email worker error")
                _runner_stop_event.wait(5)
    finally:
        with _runner_lock:
            _email_runner_active = False
            _email_runner_thread = None


def get_email_send_stats(campaign_id: int | None = None) -> dict:
    """
    Get email sending statistics.
    
    Returns:
        Dict with metrics: total, sent, failed, pending, etc.
    """
    try:
        with Session() as s:
            if campaign_id:
                # Campaign-specific stats
                status_dict = get_campaign_queue_status(campaign_id)
                
                # Get logs for detailed metrics
                logs = (
                    s.query(EmailLog)
                    .filter(EmailLog.campaign_id == campaign_id)
                    .all()
                )
                
                sent_today = sum(
                    1 for l in logs
                    if l.status == "sent" and l.created_at.date() == _utcnow().date()
                )
                
                return {
                    "campaign_id": campaign_id,
                    "queue_status": status_dict,
                    "sent_today": sent_today,
                    "total_logs": len(logs),
                }
            else:
                # Global stats
                queue_counts = dict(
                    s.query(EmailQueue.status, func.count(EmailQueue.id))
                    .group_by(EmailQueue.status)
                    .all()
                )
                total_queued = sum(
                    queue_counts.get(status, 0)
                    for status in (
                        "pending",
                        "processing",
                        "retry_scheduled",
                        "quota_deferred",
                        "outcome_unknown",
                    )
                )
                sent_today = (
                    s.query(func.count(EmailLog.id))
                    .filter(
                        EmailLog.status == "sent",
                        func.date(EmailLog.created_at) == _utcnow().date(),
                    )
                    .scalar()
                    or 0
                )
                total_logs = s.query(func.count(EmailLog.id)).scalar() or 0
                
                return {
                    "total_queued": total_queued,
                    "total_items": sum(queue_counts.values()),
                    "sent_today": sent_today,
                    "total_logs": total_logs,
                    "queue_status": queue_counts,
                }
    except Exception as e:
        logger.error(f"Error getting email stats: {e}")
        return {"error": str(e)}


def get_email_logs(
    campaign_id: int | None = None,
    limit: int = 50,
    status_filter: Optional[str] = None
) -> list:
    """
    Get email logs with optional filtering.
    
    Args:
        campaign_id: Filter by campaign (optional)
        limit: Maximum logs to return
        status_filter: Filter by status (sent, failed, cancelled, etc.)
    
    Returns:
        List of email log dicts
    """
    try:
        with Session() as s:
            query = s.query(EmailLog)
            
            if campaign_id:
                query = query.filter(EmailLog.campaign_id == campaign_id)
            
            if status_filter:
                query = query.filter(EmailLog.status == status_filter)
            
            logs = (
                query
                .order_by(EmailLog.created_at.desc())
                .limit(limit)
                .all()
            )
            
            return [
                {
                    "id": log.id,
                    "queue_id": log.queue_id,
                    "recipient": log.recipient,
                    "subject": log.subject[:60] if log.subject else "—",
                    "status": log.status,
                    "attempt": log.attempt,
                    "sent_at": log.created_at.isoformat() if log.created_at else None,
                    "error": log.error_message,
                    "smtp_response": log.smtp_response,
                }
                for log in logs
            ]
    except Exception as e:
        logger.error(f"Error getting email logs: {e}")
        return []


def retry_failed_email(queue_id: int) -> tuple[bool, str]:
    """
    Manually retry a failed email.
    
    Returns:
        (success, message)
    """
    try:
        with Session() as s:
            queue = s.get(EmailQueue, queue_id)
            if not queue:
                return False, "Queue item not found."
            if queue.status != "failed":
                return False, "Only failed queue items can be retried."
            campaign = s.get(EmailCampaign, queue.campaign_id)
            if not campaign or campaign.status == "stopped":
                return False, "Stopped or missing campaigns cannot be retried."

            result = s.execute(
                update(EmailQueue)
                .where(EmailQueue.id == queue_id, EmailQueue.status == "failed")
                .values(
                    status="pending",
                    attempt_count=0,
                    retry_at=None,
                    sender_id=None,
                    claimed_at=None,
                    claim_token=None,
                    claimed_from_status=None,
                    send_started_at=None,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                s.rollback()
                return False, "Queue item changed before the retry could be scheduled."
            campaign.failed_count = max(0, campaign.failed_count - 1)
            campaign.queued_count += 1
            s.commit()
            return True, "Failed email returned to the queue for manual retry."
    except Exception as e:
        return False, str(e)


def resolve_ambiguous_email(queue_id: int, action: str) -> tuple[bool, str]:
    """Resolve an ambiguous SMTP result only after an explicit operator decision."""
    if action not in ("assume_sent", "retry_with_duplicate_risk"):
        return False, "Resolution action must be assume_sent or retry_with_duplicate_risk."

    with Session() as s:
        queue = s.get(EmailQueue, queue_id)
        if not queue or queue.status != "outcome_unknown":
            return False, "Queue item is not awaiting ambiguous-delivery resolution."
        campaign = s.get(EmailCampaign, queue.campaign_id)
        if campaign is None:
            return False, "Campaign not found."
        if action == "retry_with_duplicate_risk" and campaign.status == "stopped":
            return False, "Stopped campaigns cannot be retried."

        next_attempt = (
            s.query(func.max(EmailLog.attempt))
            .filter(EmailLog.queue_id == queue_id)
            .scalar()
            or 0
        ) + 1
        if action == "assume_sent":
            queue.status = "sent"
            queue.sent_at = _utcnow()
            campaign.sent_count += 1
            campaign.queued_count = max(0, campaign.queued_count - 1)
            if queue.sender_id is not None:
                from backend.email.email_models import EmailSender

                sender = s.get(EmailSender, queue.sender_id)
                if sender:
                    sender.total_sent += 1
                    sender.last_sent_at = _utcnow()
            log_status = "sent"
            note = "Operator resolved ambiguous SMTP outcome as sent."
        else:
            queue.status = "pending"
            queue.attempt_count = 0
            queue.retry_at = None
            queue.sender_id = None
            log_status = "manual_retry_authorized"
            note = "Operator authorized retry despite duplicate-delivery risk."

        queue.claimed_at = None
        queue.claim_token = None
        queue.claimed_from_status = None
        queue.send_started_at = None
        queue.quota_deferred_from_status = None
        s.add(
            EmailLog(
                campaign_id=queue.campaign_id,
                lead_id=queue.lead_id,
                queue_id=queue.id,
                recipient=queue.recipient_email,
                sender_id=queue.sender_id,
                subject=queue.subject,
                status=log_status,
                attempt=next_attempt,
                error_message=note,
            )
        )
        s.commit()
        return True, note
