"""
Automatic IMAP synchronization service for all enabled email accounts.

Uses Python stdlib `imaplib` and `email` to:
- Poll enabled `EmailSender` accounts with IMAP credentials
- Fetch incoming messages since the last synced UID (`InboxSyncState.last_uid`)
- Match threads using Message-ID, In-Reply-To, and References headers
- Store replies in Unified Inbox via `record_inbound_reply_message()`
- Prevent duplicate imports and never crash the worker on a single bad account
"""

from __future__ import annotations

import email
import email.header
import email.utils
import imaplib
import logging
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import select

from backend.automation.automation_models import InboxSyncState
from backend.core.db import Session
from backend.email.email_models import EmailSender
from backend.core.security import decrypt_key
from backend.services_tracking.unified_inbox import record_inbound_reply_message

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _decode_header_value(raw: str | None) -> str:
    if not raw:
        return ""
    parts = email.header.decode_header(raw)
    out = []
    for data, enc in parts:
        if isinstance(data, bytes):
            out.append(data.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(str(data))
    return "".join(out).strip()


def _extract_plain_body(msg: email.message.Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition") or ""):
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace")
        return ""
    payload = msg.get_payload(decode=True)
    if not payload:
        return ""
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="replace")


def _extract_in_reply_to(msg: email.message.Message) -> str:
    """Return the best parent Message-ID from In-Reply-To or References."""
    in_reply_to = (msg.get("In-Reply-To") or "").strip()
    if in_reply_to:
        return in_reply_to.split()[0]
    refs = (msg.get("References") or "").strip()
    if refs:
        return refs.split()[-1]
    return ""


def _update_sync_state(
    account_key: str,
    status: str,
    last_uid: str | None = None,
    last_error: str = "",
) -> None:
    now = _utcnow()
    with Session() as s:
        row = s.scalar(select(InboxSyncState).where(InboxSyncState.account_key == account_key))
        if not row:
            row = InboxSyncState(
                account_key=account_key,
                provider="imap",
                last_uid=last_uid or "",
                status=status,
                last_error=last_error[:500],
                last_synced_at=now,
            )
            s.add(row)
        else:
            row.status = status
            if last_uid is not None:
                row.last_uid = last_uid
            row.last_error = last_error[:500]
            row.last_synced_at = now
        s.commit()


def sync_account_imap(
    sender_id: int,
    imap_factory: Callable[[str, int], imaplib.IMAP4_SSL] | None = None,
    classifier_invoker: Callable[[str, str], tuple[bool, str]] | None = None,
) -> dict:
    """Synchronize incoming replies for a single IMAP-enabled EmailSender."""
    with Session() as s:
        sender = s.get(EmailSender, sender_id)
        if not sender:
            return {"ok": False, "error": "Sender account not found.", "imported": 0}
        if not sender.imap_enabled or not sender.imap_host or not sender.imap_username:
            return {"ok": False, "error": "IMAP not enabled or incomplete.", "imported": 0}
        host = sender.imap_host
        port = sender.imap_port or 993
        username = sender.imap_username
        enc_pw = sender.imap_encrypted_password
        sender_email = sender.sender_email
        account_key = f"sender:{sender.id}:{username}"

    try:
        password = decrypt_key(enc_pw) if enc_pw else ""
    except Exception:
        _update_sync_state(account_key, "error", last_error="IMAP password decryption failed.")
        return {"ok": False, "error": "IMAP password decryption failed.", "imported": 0}

    with Session() as s:
        state = s.scalar(select(InboxSyncState).where(InboxSyncState.account_key == account_key))
        last_uid = (state.last_uid or "").strip() if state else ""

    factory = imap_factory or (lambda h, p: imaplib.IMAP4_SSL(h, p))
    imported = 0
    duplicates = 0
    newest_uid = last_uid

    conn = None
    try:
        conn = factory(host, port)
        conn.login(username, password)
        conn.select("INBOX")
        criteria = f"UID {int(last_uid) + 1}:*" if last_uid.isdigit() else "ALL"
        typ, data = conn.uid("search", None, criteria)
        if typ != "OK" or not data or not data[0]:
            _update_sync_state(account_key, "connected", last_uid=newest_uid)
            return {"ok": True, "imported": 0, "duplicates": 0, "last_uid": newest_uid}

        uids = [u.decode() if isinstance(u, bytes) else str(u) for u in data[0].split()]
        for uid in uids:
            if last_uid.isdigit() and uid.isdigit() and int(uid) <= int(last_uid):
                continue
            ftyp, fdata = conn.uid("fetch", uid, "(RFC822)")
            if ftyp != "OK" or not fdata or not fdata[0]:
                continue
            raw_bytes = fdata[0][1] if isinstance(fdata[0], tuple) else b""
            if not raw_bytes:
                continue
            msg = email.message_from_bytes(raw_bytes)
            mid = (msg.get("Message-ID") or f"<imap-{sender_id}-{uid}@local>").strip()
            _, from_addr = email.utils.parseaddr(msg.get("From") or "")
            subject = _decode_header_value(msg.get("Subject"))
            body = _extract_plain_body(msg)
            in_reply_to = _extract_in_reply_to(msg)

            res = record_inbound_reply_message(
                message_id=mid,
                sender_email=from_addr,
                recipient_email=sender_email,
                subject=subject,
                body=body,
                in_reply_to=in_reply_to,
                sender_account_id=sender_id,
                classifier_invoker=classifier_invoker,
            )
            if res.get("created"):
                imported += 1
            elif res.get("duplicate"):
                duplicates += 1
            if uid.isdigit() and (not newest_uid.isdigit() or int(uid) > int(newest_uid)):
                newest_uid = uid

        _update_sync_state(account_key, "connected", last_uid=newest_uid)
        with Session() as s:
            snd = s.get(EmailSender, sender_id)
            if snd:
                snd.last_imap_sync_at = _utcnow()
                s.commit()

        return {"ok": True, "imported": imported, "duplicates": duplicates, "last_uid": newest_uid}
    except Exception as exc:
        logger.warning("IMAP sync failed for sender_id=%s (%s).", sender_id, type(exc).__name__)
        _update_sync_state(account_key, "error", last_error=f"IMAP sync error: {type(exc).__name__}")
        return {"ok": False, "error": str(exc), "imported": imported, "duplicates": duplicates}
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass


def sync_all_enabled_imap_accounts(
    imap_factory: Callable[[str, int], imaplib.IMAP4_SSL] | None = None,
    classifier_invoker: Callable[[str, str], tuple[bool, str]] | None = None,
) -> dict:
    """Poll all enabled IMAP EmailSender accounts safely."""
    with Session() as s:
        sender_ids = list(
            s.scalars(
                select(EmailSender.id).where(
                    EmailSender.enabled.is_(True),
                    EmailSender.imap_enabled.is_(True),
                )
            ).all()
        )
    results = []
    total_imported = 0
    for sid in sender_ids:
        res = sync_account_imap(sid, imap_factory=imap_factory, classifier_invoker=classifier_invoker)
        results.append({"sender_id": sid, **res})
        total_imported += int(res.get("imported") or 0)
    return {"accounts_polled": len(sender_ids), "total_imported": total_imported, "results": results}
