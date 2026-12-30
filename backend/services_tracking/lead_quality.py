"""
Mandatory lead quality filtering & normalization.

Rules:
- A lead is valid ONLY if it has at least ONE valid contact method: email OR phone.
- Emails are lowercased, trimmed, and checked for valid format.
- Phones are normalized to optional leading '+' + 7-15 digits.
- Deduplication checks place_id, normalized email, normalized phone, and (business_name, address).
"""

from __future__ import annotations

import re

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
ASSET_EXT_RE = re.compile(r"\.(png|jpe?g|gif|svg|webp|ico|css|js|woff2?|ttf|eot)$", re.IGNORECASE)
IGNORED_EMAIL_RE = re.compile(
    r"(sentry|wixpress|example\.com|yourdomain|email\.com|domain\.com|noreply|no-reply)",
    re.IGNORECASE,
)


def normalize_email(raw: str | None) -> str:
    """Return normalized valid email, or empty string if invalid/missing."""
    value = (raw or "").strip().lower()
    if not value or ASSET_EXT_RE.search(value) or IGNORED_EMAIL_RE.search(value):
        return ""
    if not EMAIL_RE.fullmatch(value):
        return ""
    return value


def normalize_phone(raw: str | None) -> str:
    """Return normalized phone (optional '+' + 7-15 digits), or empty string if invalid."""
    value = (raw or "").strip()
    if not value:
        return ""
    has_plus = value.startswith("+")
    digits = re.sub(r"\D", "", value)
    if not (7 <= len(digits) <= 15):
        return ""
    return f"+{digits}" if has_plus else digits


def validate_lead_contact(email: str | None, phone: str | None) -> dict:
    """Validate that a lead has at least ONE valid contact method (email OR phone)."""
    clean_email = normalize_email(email)
    clean_phone = normalize_phone(phone)
    if clean_email or clean_phone:
        return {
            "valid": True,
            "email": clean_email,
            "phone": clean_phone,
            "reason": "",
        }
    return {
        "valid": False,
        "email": "",
        "phone": "",
        "reason": "Missing or invalid email and phone.",
    }


def dedupe_and_filter_leads(leads: list[dict]) -> dict:
    """
    Filter out leads without a valid email or phone and deduplicate using
    place_id, normalized email, normalized phone, and (business_name, address).
    """
    seen_pids: set[str] = set()
    seen_emails: set[str] = set()
    seen_phones: set[str] = set()
    seen_na: set[tuple[str, str]] = set()

    valid_leads: list[dict] = []
    rejected_count = 0
    duplicate_count = 0

    for item in leads:
        check = validate_lead_contact(item.get("email"), item.get("phone"))
        if not check["valid"]:
            rejected_count += 1
            continue

        pid = (item.get("place_id") or "").strip()
        email = check["email"]
        phone = check["phone"]
        na = (
            (item.get("business_name") or "").strip().lower(),
            (item.get("address") or "").strip().lower(),
        )

        is_dup = (
            (pid and pid in seen_pids)
            or (email and email in seen_emails)
            or (phone and phone in seen_phones)
            or (na[0] and na in seen_na)
        )
        if is_dup:
            duplicate_count += 1
            continue

        if pid:
            seen_pids.add(pid)
        if email:
            seen_emails.add(email)
        if phone:
            seen_phones.add(phone)
        if na[0]:
            seen_na.add(na)

        cleaned = dict(item)
        cleaned["email"] = email
        cleaned["phone"] = phone
        valid_leads.append(cleaned)

    return {
        "total_scraped": len(leads),
        "valid_count": len(valid_leads),
        "rejected_count": rejected_count,
        "duplicate_count": duplicate_count,
        "valid_leads": valid_leads,
    }
