"""
SMTP account management, CSV import, and validation for LeadPilot.

Handles:
- SMTP account CRUD operations
- CSV import with validation
- Safe password masking (never return plaintext)
- Account listing and filtering
"""

import csv
import io
from typing import List, Tuple, Dict

from backend.core.db import Session
from backend.email.email_models import EmailSender
from backend.core.security import encrypt_key, decrypt_key, mask_key

REQUIRED_COLUMNS = {
    "smtp_host",
    "smtp_port",
    "encryption_type",
    "username",
    "password",
    "sender_name",
    "sender_email",
    "hourly_limit",
    "daily_limit",
}


def validate_csv_row(row: Dict, row_num: int) -> Tuple[bool, str]:
    """
    Validate a CSV row.

    Returns:
        (valid, error_message)
    """
    errors = []

    # Check required columns
    for col in REQUIRED_COLUMNS:
        if col not in row or not row[col].strip():
            errors.append(f"Row {row_num}: Missing '{col}'")

    # Validate smtp_port
    try:
        int(row.get("smtp_port", "587"))
    except ValueError:
        errors.append(f"Row {row_num}: Invalid smtp_port (must be integer)")

    # Validate encryption_type
    enc_type = row.get("encryption_type", "").lower().strip()
    if enc_type not in ("none", "ssl", "starttls"):
        errors.append(f"Row {row_num}: Invalid encryption_type (must be: none, ssl, or starttls)")

    # Validate hourly_limit
    try:
        int(row.get("hourly_limit", "100"))
    except ValueError:
        errors.append(f"Row {row_num}: Invalid hourly_limit (must be integer)")

    # Validate daily_limit
    try:
        int(row.get("daily_limit", "1000"))
    except ValueError:
        errors.append(f"Row {row_num}: Invalid daily_limit (must be integer)")

    # Validate sender_email format (basic)
    sender_email = row.get("sender_email", "").strip()
    if "@" not in sender_email or "." not in sender_email:
        errors.append(f"Row {row_num}: Invalid sender_email format")

    if errors:
        return False, "; ".join(errors)
    return True, ""


def parse_csv_import(csv_content: str) -> Tuple[List[Dict], List[str]]:
    """
    Parse CSV content.

    Returns:
        (list of valid rows, list of error messages)
    """
    errors = []
    valid_rows = []

    try:
        reader = csv.DictReader(io.StringIO(csv_content))
        if not reader.fieldnames:
            raise ValueError("Empty CSV or no headers")

        for i, row in enumerate(reader, start=2):  # start=2 because row 1 is header
            if not row or not any(row.values()):  # Skip empty rows
                continue
            valid, error = validate_csv_row(row, i)
            if not valid:
                errors.append(error)
            else:
                valid_rows.append(row)
    except Exception as e:
        errors.append(f"CSV parse error: {str(e)}")

    return valid_rows, errors


def import_smtp_accounts(csv_rows: List[Dict]) -> Tuple[int, List[str]]:
    """
    Import SMTP accounts from validated CSV rows.

    Returns:
        (count_imported, errors)
    """
    imported = 0
    errors = []

    with Session() as s:
        for i, row in enumerate(csv_rows):
            try:
                smtp_host = row["smtp_host"].strip()
                username = row["username"].strip()
                sender_email = row["sender_email"].strip()

                # Check for duplicate
                existing = s.query(EmailSender).filter_by(
                    smtp_host=smtp_host,
                    username=username,
                    sender_email=sender_email,
                ).first()

                if existing:
                    errors.append(f"Row {i+2}: Duplicate account ({sender_email} @ {smtp_host})")
                    continue

                # Encrypt password
                encrypted_pwd = encrypt_key(row["password"].strip())

                # Create account
                account = EmailSender(
                    smtp_host=smtp_host,
                    smtp_port=int(row["smtp_port"]),
                    encryption_type=row["encryption_type"].lower().strip(),
                    username=username,
                    encrypted_password=encrypted_pwd,
                    sender_name=row["sender_name"].strip(),
                    sender_email=sender_email,
                    hourly_limit=int(row["hourly_limit"]),
                    daily_limit=int(row["daily_limit"]),
                    health_status="untested",
                )

                s.add(account)
                imported += 1
            except Exception as e:
                errors.append(f"Row {i+2}: Import error: {str(e)[:100]}")

        if imported > 0:
            s.commit()

    return imported, errors


def get_sender_safe(sender_id: int) -> Dict | None:
    """
    Get sender with masked password (safe for responses).

    Returns:
        Dict with safe fields or None if not found
    """
    with Session() as s:
        sender = s.get(EmailSender, sender_id)
        if not sender:
            return None

        decrypted_pwd = decrypt_key(sender.encrypted_password)
        return {
            "id": sender.id,
            "smtp_host": sender.smtp_host,
            "smtp_port": sender.smtp_port,
            "encryption_type": sender.encryption_type,
            "username": sender.username,
            "masked_password": mask_key(decrypted_pwd),
            "sender_name": sender.sender_name,
            "sender_email": sender.sender_email,
            "priority": sender.priority,
            "enabled": sender.enabled,
            "production_active": sender.production_active,
            "hourly_limit": sender.hourly_limit,
            "daily_limit": sender.daily_limit,
            "health_status": sender.health_status,
            "total_sent": sender.total_sent,
            "total_failed": sender.total_failed,
            "last_test_at": sender.last_test_at.isoformat() if sender.last_test_at else None,
            "last_test_success": sender.last_test_success,
            "last_test_error": sender.last_test_error,
            "last_sent_at": sender.last_sent_at.isoformat() if sender.last_sent_at else None,
        }


def get_all_senders_safe(limit: int = 100, offset: int = 0) -> Tuple[List[Dict], int]:
    """
    Get paginated list of senders with safe data (no plaintext passwords).

    Returns:
        (list of sender dicts, total count)
    """
    with Session() as s:
        total = s.query(EmailSender).count()
        senders = (
            s.query(EmailSender)
            .order_by(EmailSender.priority.asc(), EmailSender.id.asc())
            .limit(limit)
            .offset(offset)
            .all()
        )

        result = []
        for sender in senders:
            result.append(
                {
                    "id": sender.id,
                    "sender_email": sender.sender_email,
                    "smtp_host": sender.smtp_host,
                    "smtp_port": sender.smtp_port,
                    "enabled": sender.enabled,
                    "production_active": sender.production_active,
                    "health_status": sender.health_status,
                    "total_sent": sender.total_sent,
                    "total_failed": sender.total_failed,
                    "last_sent_at": sender.last_sent_at.isoformat() if sender.last_sent_at else None,
                    "priority": sender.priority,
                }
            )

        return result, total


def create_sender(
    smtp_host: str,
    smtp_port: int,
    encryption_type: str,
    username: str,
    password: str,
    sender_name: str,
    sender_email: str,
    hourly_limit: int = 100,
    daily_limit: int = 1000,
    priority: int = 100,
    connection_verified: bool = False,
) -> Tuple[EmailSender | None, str]:
    """
    Create a new SMTP sender account.

    Returns:
        (sender object or None, error message)
    """
    try:
        with Session() as s:
            # Check for duplicate
            existing = s.query(EmailSender).filter_by(
                smtp_host=smtp_host,
                username=username,
                sender_email=sender_email,
            ).first()

            if existing:
                return None, "Account with same host/username/email already exists"

            encrypted_pwd = encrypt_key(password)
            sender = EmailSender(
                smtp_host=smtp_host,
                smtp_port=smtp_port,
                encryption_type=encryption_type.lower(),
                username=username,
                encrypted_password=encrypted_pwd,
                sender_name=sender_name,
                sender_email=sender_email,
                hourly_limit=hourly_limit,
                daily_limit=daily_limit,
                priority=priority,
                health_status="healthy" if connection_verified else "untested",
            )

            s.add(sender)
            s.commit()
            return sender, ""
    except Exception as e:
        return None, str(e)


def update_sender(
    sender_id: int,
    priority: int = None,
    enabled: bool = None,
    production_active: bool = None,
    hourly_limit: int = None,
    daily_limit: int = None,
) -> Tuple[bool, str]:
    """
    Update sender settings.

    Returns:
        (success, error message)
    """
    try:
        with Session() as s:
            sender = s.get(EmailSender, sender_id)
            if not sender:
                return False, "Sender not found"

            if priority is not None:
                sender.priority = max(1, priority)
            if enabled is not None:
                sender.enabled = enabled
            if production_active is not None:
                sender.production_active = production_active
            if hourly_limit is not None:
                sender.hourly_limit = max(1, hourly_limit)
            if daily_limit is not None:
                sender.daily_limit = max(1, daily_limit)

            s.commit()
            return True, ""
    except Exception as e:
        return False, str(e)


def delete_sender(sender_id: int) -> Tuple[bool, str]:
    """
    Delete an SMTP sender account.

    Returns:
        (success, error message)
    """
    try:
        with Session() as s:
            sender = s.get(EmailSender, sender_id)
            if not sender:
                return False, "Sender not found"

            s.delete(sender)
            s.commit()
            return True, ""
    except Exception as e:
        return False, str(e)
