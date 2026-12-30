"""Tests for mandatory lead quality filtering and deduplication."""

from backend.services_tracking.lead_quality import (
    dedupe_and_filter_leads,
    normalize_email,
    normalize_phone,
    validate_lead_contact,
)


def test_email_only_phone_only_both_and_neither():
    # Email only -> valid
    r1 = validate_lead_contact("INFO@Clinic.com", "")
    assert r1["valid"] is True
    assert r1["email"] == "info@clinic.com"
    assert r1["phone"] == ""

    # Phone only -> valid
    r2 = validate_lead_contact("", "+1 (555) 234-5678")
    assert r2["valid"] is True
    assert r2["email"] == ""
    assert r2["phone"] == "+15552345678"

    # Both -> valid
    r3 = validate_lead_contact("hello@shop.org", "9876543210")
    assert r3["valid"] is True
    assert r3["email"] == "hello@shop.org"
    assert r3["phone"] == "9876543210"

    # Neither -> rejected
    r4 = validate_lead_contact("", "")
    assert r4["valid"] is False

    # Both invalid -> rejected
    r5 = validate_lead_contact("not-an-email", "123")
    assert r5["valid"] is False


def test_invalid_emails_and_phones_rejected():
    assert normalize_email("noreply@company.com") == ""
    assert normalize_email("test@example.com") == ""
    assert normalize_email("logo.png") == ""
    assert normalize_phone("12345") == ""
    assert normalize_phone("abc-def-ghij") == ""


def test_dedupe_and_filter_counts():
    raw = [
        {"business_name": "A", "email": "a@biz.com", "phone": ""},
        {"business_name": "B", "email": "", "phone": "+1 555-000-1111"},
        {"business_name": "C", "email": "", "phone": ""},  # rejected
        {"business_name": "D", "email": "bad-email", "phone": "123"},  # rejected
        {"business_name": "A2", "email": "A@BIZ.COM", "phone": ""},  # dup email
        {"business_name": "B2", "email": "", "phone": "+15550001111"},  # dup phone
    ]
    res = dedupe_and_filter_leads(raw)
    assert res["total_scraped"] == 6
    assert res["valid_count"] == 2
    assert res["rejected_count"] == 2
    assert res["duplicate_count"] == 2
