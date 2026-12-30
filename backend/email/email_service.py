"""
SMTP connection and testing service for LeadPilot.

Handles:
- Connection tests
- TLS/SSL configuration
- Authentication verification
- Test email sending
- Production email delivery
"""

import logging
import smtplib
import socket
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timezone
from typing import Tuple

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    """Get current UTC datetime without tzinfo (for SQLAlchemy compatibility)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_daily_quota_error(value: object) -> bool:
    """Recognize Gmail's daily-limit response without retaining provider text."""
    detail = str(value).lower()
    return "5.4.5" in detail and (
        "daily" in detail or "sending limit" in detail or "quota" in detail
    )


class SMTPConnectionError(Exception):
    """SMTP connection or authentication error."""

    pass


def test_smtp_connection(
    smtp_host: str,
    smtp_port: int,
    encryption_type: str,  # none, ssl, starttls
    username: str,
    password: str,
) -> Tuple[bool, str]:
    """
    Test SMTP connection, TLS/SSL, and authentication.

    Returns:
        (success, error_message)
    """
    server = None
    try:
        if encryption_type == "ssl":
            server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10)
        else:
            server = smtplib.SMTP(smtp_host, smtp_port, timeout=10)

        if encryption_type == "starttls":
            server.starttls()

        # Authenticate
        server.login(username, password)
        return True, ""
    except smtplib.SMTPAuthenticationError:
        return False, "Authentication failed. Check the configured SMTP credentials."
    except smtplib.SMTPResponseException as e:
        if is_daily_quota_error(e):
            return False, "SMTP daily sending quota exceeded."
        return False, "SMTP server rejected the connection or authentication."
    except smtplib.SMTPException as e:
        return False, f"SMTP error: {type(e).__name__}"
    except socket.timeout:
        return False, "Connection timeout"
    except Exception as e:
        return False, f"Connection failed: {type(e).__name__}"
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                try:
                    server.close()
                except Exception:
                    logger.debug("SMTP test connection cleanup failed.")


def send_smtp_email(
    smtp_host: str,
    smtp_port: int,
    encryption_type: str,
    username: str,
    password: str,
    sender_email: str,
    sender_name: str,
    recipient: str,
    subject: str,
    body: str,
) -> Tuple[bool, str]:
    """
    Send a test or actual email via SMTP.

    Returns:
        (success, smtp_response_or_error)
    """
    server = None
    send_started = False
    try:
        if encryption_type == "ssl":
            server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30)
        else:
            server = smtplib.SMTP(smtp_host, smtp_port, timeout=30)

        if encryption_type == "starttls":
            server.starttls()

        server.login(username, password)

        # Build MIME message
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        from_header = f"{sender_name} <{sender_email}>" if sender_name else sender_email
        msg["From"] = from_header
        msg["To"] = recipient

        msg.attach(MIMEText(body, "plain"))

        # Send
        send_started = True
        result = server.sendmail(sender_email, [recipient], msg.as_string())
        if result:
            return False, "SMTP recipient rejected the message."
        return True, "SMTP accepted"
    except smtplib.SMTPAuthenticationError:
        return False, "SMTP authentication failed; check the configured username and password."
    except smtplib.SMTPRecipientsRefused:
        return False, "SMTP recipient rejected the message."
    except smtplib.SMTPResponseException as e:
        if is_daily_quota_error(e):
            return False, "SMTP daily sending quota exceeded (550 5.4.5)."
        if getattr(e, "smtp_code", 0) >= 500:
            return False, f"SMTP permanent rejection ({getattr(e, 'smtp_code', '5xx')})."
        return False, f"Temporary SMTP rejection ({getattr(e, 'smtp_code', '4xx')})."
    except smtplib.SMTPException as e:
        if send_started:
            return False, "SMTP outcome unknown after send began; automatic retry is unsafe."
        return False, f"SMTP connection error: {type(e).__name__}"
    except socket.timeout:
        if send_started:
            return False, "SMTP outcome unknown after send began; automatic retry is unsafe."
        return False, "SMTP connection timeout."
    except Exception as e:
        if send_started:
            return False, "SMTP outcome unknown after send began; automatic retry is unsafe."
        return False, f"SMTP connection failed: {type(e).__name__}"
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                try:
                    server.close()
                except Exception:
                    logger.debug("SMTP connection cleanup failed.")
