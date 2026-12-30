"""
Smart Round-Robin sender selection with database persistence for LeadPilot.

Handles:
- Persistent round-robin rotation (survives restarts)
- Hourly and daily rate limit checks
- Health status and cooldown validation
- Priority-based fallback
- Thread-safe concurrent access
- Credential validation and re-entry prompts
"""

import os
import hashlib
import threading
from datetime import datetime, timedelta, timezone
from typing import Tuple

from sqlalchemy import func, and_, or_

from backend.core.db import Session
from backend.email.email_models import EmailSender, SMTPRotationState, EmailLog, SMTPQuotaPause, EmailQueue
from backend.email.email_service import send_smtp_email, test_smtp_connection
from backend.core.security import decrypt_key, encrypt_key

_rr_lock = threading.Lock()
_environment_sender_lock = threading.Lock()
_environment_sender_cache: EmailSender | None = None


def _utcnow() -> datetime:
    """Get current UTC datetime without tzinfo (for SQLAlchemy compatibility)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _sender_quota_key(sender: EmailSender) -> tuple[str, str]:
    if sender.id is not None:
        return f"db:{sender.id}", "database"
    identity = "\0".join(
        (
            (sender.smtp_host or "").strip().casefold(),
            str(sender.smtp_port),
            (sender.username or "").strip().casefold(),
            (sender.sender_email or "").strip().casefold(),
        )
    )
    return f"env:{hashlib.sha256(identity.encode('utf-8')).hexdigest()}", "environment"


def has_active_quota_pause() -> bool:
    with Session() as s:
        return s.query(SMTPQuotaPause.id).filter_by(is_paused=True).first() is not None


def record_smtp_quota_pause(sender: EmailSender) -> None:
    sender_key, sender_kind = _sender_quota_key(sender)
    with Session() as s:
        pause = s.query(SMTPQuotaPause).filter_by(sender_key=sender_key).first()
        if pause is None:
            pause = SMTPQuotaPause(
                sender_key=sender_key,
                sender_kind=sender_kind,
                sender_id=sender.id,
                sender_label=sender.sender_email or sender.username,
                reason="Daily sending quota exceeded",
                is_paused=True,
                paused_at=_utcnow(),
                resumed_at=None,
            )
            s.add(pause)
        else:
            pause.is_paused = True
            pause.paused_at = _utcnow()
            pause.resumed_at = None
        s.commit()


def get_smtp_quota_pauses() -> list[dict]:
    with Session() as s:
        pauses = (
            s.query(SMTPQuotaPause)
            .filter_by(is_paused=True)
            .order_by(SMTPQuotaPause.paused_at.asc(), SMTPQuotaPause.id.asc())
            .all()
        )
        return [
            {
                "id": pause.id,
                "sender_kind": pause.sender_kind,
                "sender_label": pause.sender_label,
                "reason": pause.reason,
                "paused_at": pause.paused_at.isoformat() if pause.paused_at else None,
            }
            for pause in pauses
        ]


def resume_smtp_quota_pause(pause_id: int) -> tuple[bool, str]:
    with Session() as s:
        pause = s.get(SMTPQuotaPause, pause_id)
        if pause is None:
            return False, "Quota pause not found."
        if pause.is_paused:
            pause.is_paused = False
            pause.resumed_at = _utcnow()
        still_paused = s.query(SMTPQuotaPause.id).filter_by(is_paused=True).first()
        if still_paused is None:
            deferred = (
                s.query(EmailQueue)
                .filter(EmailQueue.status == "quota_deferred")
                .all()
            )
            for queue in deferred:
                queue.status = (
                    queue.quota_deferred_from_status
                    if queue.quota_deferred_from_status in ("pending", "retry_scheduled")
                    else "pending"
                )
                queue.quota_deferred_from_status = None
        s.commit()
        return True, "SMTP queue resumed. Confirm that the provider quota has reset before sending."


def _get_environment_sender() -> Tuple[EmailSender | None, str]:
    """Return a validated, non-persisted environment sender when explicitly enabled."""
    global _environment_sender_cache

    if os.getenv("SMTP_ENV_ENABLED", "").strip().lower() != "true":
        return None, ""

    if _environment_sender_cache is not None:
        if _environment_sender_cache.health_status == "healthy":
            return _environment_sender_cache, ""
        return None, "Environment SMTP sender failed authentication; verify settings and restart."

    with _environment_sender_lock:
        if _environment_sender_cache is not None:
            if _environment_sender_cache.health_status == "healthy":
                return _environment_sender_cache, ""
            return None, "Environment SMTP sender failed authentication; verify settings and restart."

        smtp_host = (os.getenv("SMTP_ENV_HOST") or "").strip()
        username = (os.getenv("SMTP_ENV_USERNAME") or "").strip()
        password = (os.getenv("SMTP_ENV_PASSWORD") or "").strip()
        sender_email = (os.getenv("SMTP_ENV_SENDER_EMAIL") or username).strip()
        sender_name = (os.getenv("SMTP_ENV_SENDER_NAME") or "LeadPilot").strip()
        missing = [
            name
            for name, value in (
                ("SMTP_ENV_HOST", smtp_host),
                ("SMTP_ENV_USERNAME", username),
                ("SMTP_ENV_PASSWORD", password),
                ("SMTP_ENV_SENDER_EMAIL", sender_email),
            )
            if not value
        ]
        if missing:
            return None, f"Environment SMTP configuration missing: {', '.join(missing)}"

        try:
            smtp_port = int(os.getenv("SMTP_ENV_PORT", "587"))
        except ValueError:
            return None, "SMTP_ENV_PORT must be an integer"
        if not 1 <= smtp_port <= 65535:
            return None, "SMTP_ENV_PORT must be between 1 and 65535"

        encryption_type = (os.getenv("SMTP_ENV_ENCRYPTION_TYPE") or "starttls").strip().lower()
        if encryption_type not in ("none", "ssl", "starttls"):
            return None, "SMTP_ENV_ENCRYPTION_TYPE must be none, ssl, or starttls"

        connection_ok, _ = test_smtp_connection(
            smtp_host,
            smtp_port,
            encryption_type,
            username,
            password,
        )
        if not connection_ok:
            return None, "Environment SMTP connection validation failed"

        _environment_sender_cache = EmailSender(
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            encryption_type=encryption_type,
            username=username,
            encrypted_password=encrypt_key(password),
            sender_name=sender_name,
            sender_email=sender_email,
            health_status="healthy",
            production_active=True,
        )
        return _environment_sender_cache, ""


def validate_sender_credentials(sender_id: int) -> Tuple[bool, str]:
    """
    Validate that a sender's encrypted password can be decrypted.
    
    This catches credential misconfiguration early before attempting to send.
    
    Returns:
        (is_valid, error_message)
    """
    with Session() as s:
        sender = s.get(EmailSender, sender_id)
        if not sender:
            return False, "Sender not found"
        
        # Try to decrypt the password
        decrypted_pwd = decrypt_key(sender.encrypted_password)
        
        if not decrypted_pwd:
            return False, (
                f"Sender '{sender.sender_email}' has invalid credentials. "
                "The password cannot be decrypted. "
                "This usually means the encryption key was changed or the credential is corrupted. "
                "Please re-enter the SMTP password in the sender settings."
            )
        
        # Validate it's not empty after decryption
        if not decrypted_pwd.strip():
            return False, f"Sender '{sender.sender_email}' has empty password after decryption"
        
        return True, ""


def mark_sender_credentials_invalid(sender_id: int) -> Tuple[bool, str]:
    """
    Mark a sender as having invalid credentials (permanent issue, not temporary).
    
    Sets health_status to 'credentials_invalid' so users know to re-enter the password.
    
    Returns:
        (success, error_message)
    """
    try:
        with Session() as s:
            sender = s.get(EmailSender, sender_id)
            if not sender:
                return False, "Sender not found"

            sender.health_status = "credentials_invalid"
            sender.last_test_error = "Password decryption failed - please re-enter credentials"
            sender.last_test_at = _utcnow()
            s.commit()
            return True, ""
    except Exception as e:
        return False, str(e)


def get_next_eligible_sender() -> Tuple[EmailSender | None, str]:
    """
    Select the next eligible sender using persistent round-robin.

    Respects:
    - enabled flag
    - production_active flag
    - health_status (must be healthy, NOT credentials_invalid, NOT failed, NOT warning)
    - hourly_limit
    - daily_limit
    - cooldown periods

    Returns:
        (sender_object or None, error_message)
    """
    with _rr_lock:
        if has_active_quota_pause():
            return None, (
                "SMTP delivery is paused after a provider daily-quota response. "
                "Manually resume after the provider quota resets."
            )
        with Session() as s:
            # Get or create rotation state
            rotation = s.query(SMTPRotationState).filter_by(name="default").first()
            if not rotation:
                rotation = SMTPRotationState(name="default", last_sender_id=None)
                s.add(rotation)
                s.commit()

            last_id = rotation.last_sender_id or 0
            now = _utcnow()

            # Get all eligible senders (enabled, production, healthy ONLY)
            # Exclude credentials_invalid, failed, warning status
            eligible = (
                s.query(EmailSender)
                .filter(
                    EmailSender.enabled == True,
                    EmailSender.production_active == True,
                    EmailSender.health_status == "healthy",  # ONLY healthy
                    or_(
                        EmailSender.cooldown_until.is_(None),
                        EmailSender.cooldown_until <= now,
                    ),
                )
                .order_by(EmailSender.priority.asc(), EmailSender.id.asc())
                .all()
            )

            if not eligible:
                environment_sender, environment_error = _get_environment_sender()
                if environment_sender:
                    return environment_sender, ""

                # Provide helpful error message
                all_senders = s.query(EmailSender).filter(
                    EmailSender.enabled == True,
                    EmailSender.production_active == True,
                ).all()
                
                if not all_senders:
                    return None, environment_error or "No eligible senders configured"
                
                # List why each sender is ineligible
                reasons = []
                for sender in all_senders:
                    if sender.health_status == "credentials_invalid":
                        reasons.append(f"- {sender.sender_email}: Invalid credentials (password decryption failed)")
                    elif sender.health_status == "warning":
                        reasons.append(f"- {sender.sender_email}: On warning status (repeated failures)")
                    elif sender.health_status == "failed":
                        reasons.append(f"- {sender.sender_email}: On failed status")
                    elif sender.cooldown_until and now < sender.cooldown_until:
                        remaining = (sender.cooldown_until - now).total_seconds() / 60
                        reasons.append(f"- {sender.sender_email}: On cooldown ({remaining:.0f} min remaining)")
                    else:
                        reasons.append(f"- {sender.sender_email}: Untested or unknown status")
                
                error_msg = "No healthy SMTP senders available:\n" + "\n".join(reasons)
                if environment_error:
                    error_msg += f"\n{environment_error}"
                return None, error_msg

            # Start after the last successful selection and check every account's app limits.
            today = now.date()
            hour_ago = now - timedelta(hours=1)
            candidates = [sender for sender in eligible if sender.id > last_id]
            candidates.extend(sender for sender in eligible if sender.id <= last_id)
            next_sender = None
            limit_reasons = []
            for candidate in candidates:
                hourly_sent = (
                    s.query(func.count(EmailLog.id))
                    .filter(
                        EmailLog.sender_id == candidate.id,
                        EmailLog.created_at >= hour_ago,
                        EmailLog.status == "sent",
                    )
                    .scalar()
                    or 0
                )
                daily_sent = (
                    s.query(func.count(EmailLog.id))
                    .filter(
                        EmailLog.sender_id == candidate.id,
                        func.date(EmailLog.created_at) == today,
                        EmailLog.status == "sent",
                    )
                    .scalar()
                    or 0
                )
                if hourly_sent >= candidate.hourly_limit:
                    limit_reasons.append(
                        f"{candidate.sender_email} hourly limit reached "
                        f"({hourly_sent}/{candidate.hourly_limit})"
                    )
                    continue
                if daily_sent >= candidate.daily_limit:
                    limit_reasons.append(
                        f"{candidate.sender_email} daily limit reached "
                        f"({daily_sent}/{candidate.daily_limit})"
                    )
                    continue
                next_sender = candidate
                break

            if next_sender is None:
                return None, "No sender is within its application rate limits: " + "; ".join(limit_reasons)

            # Update rotation pointer
            rotation.last_sender_id = next_sender.id
            rotation.updated_at = now
            s.commit()

            return next_sender, ""


def send_email_via_sender(
    sender: EmailSender,
    recipient: str,
    subject: str,
    body: str,
) -> Tuple[bool, str]:
    """
    Send email via specific sender.
    
    First validates that credentials can be decrypted before attempting send.
    If decryption fails, marks sender as having invalid credentials and returns permanent failure.

    Returns:
        (success, response_or_error)
    """
    # CRITICAL: Validate credentials can be decrypted BEFORE attempting send
    # This prevents repeated retry attempts for permanent decryption failures
    decrypted_pwd = decrypt_key(sender.encrypted_password)
    if not decrypted_pwd:
        # Mark as permanent credential issue, not temporary network issue
        if sender.id is None:
            sender.health_status = "credentials_invalid"
        else:
            mark_sender_credentials_invalid(sender.id)
        return False, (
            f"Sender '{sender.sender_email}' has corrupted or unrecoverable password. "
            "Password decryption failed with current encryption key. "
            "Please verify your LEADPILOT_ENCRYPTION_KEY in .env or re-enter the SMTP password."
        )
    
    if not decrypted_pwd.strip():
        if sender.id is None:
            sender.health_status = "credentials_invalid"
        else:
            mark_sender_credentials_invalid(sender.id)
        return False, f"Sender '{sender.sender_email}' has empty password after decryption"

    try:
        success, response = send_smtp_email(
            smtp_host=sender.smtp_host,
            smtp_port=sender.smtp_port,
            encryption_type=sender.encryption_type,
            username=sender.username,
            password=decrypted_pwd,
            sender_email=sender.sender_email,
            sender_name=sender.sender_name,
            recipient=recipient,
            subject=subject,
            body=body,
        )

        if not success and "smtp authentication failed" in response.lower():
            if sender.id is None:
                sender.health_status = "credentials_invalid"
            else:
                mark_sender_credentials_invalid(sender.id)

        return success, response
    except Exception as e:
        return False, str(e)


def mark_sender_cooldown(sender_id: int, minutes: int = 15) -> Tuple[bool, str]:
    """
    Put a sender on cooldown (after repeated failures).
    
    Only use for temporary network/SMTP server issues, NOT for credential problems.

    Returns:
        (success, error_message)
    """
    try:
        with Session() as s:
            sender = s.get(EmailSender, sender_id)
            if not sender:
                return False, "Sender not found"

            now = _utcnow()
            sender.cooldown_until = now + timedelta(minutes=minutes)
            sender.health_status = "warning"
            s.commit()
            return True, ""
    except Exception as e:
        return False, str(e)


def reset_sender_cooldown(sender_id: int) -> Tuple[bool, str]:
    """
    Clear cooldown and restore sender to healthy status.

    Returns:
        (success, error_message)
    """
    try:
        with Session() as s:
            sender = s.get(EmailSender, sender_id)
            if not sender:
                return False, "Sender not found"

            sender.cooldown_until = None
            sender.health_status = "healthy"
            s.commit()
            return True, ""
    except Exception as e:
        return False, str(e)
