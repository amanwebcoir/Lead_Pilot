"""Tests for LeadPilot transformation: LangChain schemas, LangGraph workflow, reply tracking, and follow-ups."""

import json
import pytest

from backend.ai.groq_client import (
    analyze_lead_intelligence,
    classify_reply,
    generate_email_draft_structured,
)
from backend.core.db import Campaign, Lead, Session
from backend.services_tracking.followup_service import (
    cancel_followups_for_lead,
    schedule_followup,
)
from backend.services_tracking.reply_tracker import get_inbox_status, record_incoming_reply
from backend.workflows.checkpoints import load_checkpoint
from backend.workflows.graph import run_lead_workflow
from backend.workflows.state import sanitize_state_for_checkpoint


def test_structured_intelligence_validates_and_handles_invalid_json():
    def good_invoker(system, prompt):
        return True, json.dumps({
            "business_summary": "Local dental clinic",
            "industry": "Healthcare",
            "business_needs": ["Online booking"],
            "pain_points": ["Missing meta description"],
            "sales_opportunities": ["SEO audit"],
            "recommendations": ["Add meta description"],
            "outreach_angle": "Quick SEO win",
            "confidence_score": 82,
        })

    ok, parsed, err = analyze_lead_intelligence(
        "Smile Dental", "Dentist", "https://smile.example", "HTTPS: Yes", invoker=good_invoker
    )
    assert ok is True
    assert err == ""
    assert parsed is not None
    assert parsed.confidence_score == 82

    def bad_invoker(system, prompt):
        return True, "not json at all"

    ok2, parsed2, err2 = analyze_lead_intelligence(
        "Smile Dental", "Dentist", "https://smile.example", "HTTPS: Yes", invoker=bad_invoker
    )
    assert ok2 is False
    assert parsed2 is None
    assert "Invalid structured AI output" in err2


def test_structured_email_and_reply_classification():
    def email_invoker(system, prompt):
        return True, json.dumps({
            "subject": "Quick idea for Smile Dental",
            "body": "Hi team, noticed your site lacks a meta description.",
            "call_to_action": "Open to a 10-minute chat?",
            "context_used": "Missing meta description",
        })

    ok, draft, err = generate_email_draft_structured(
        "Smile Dental", "Dentist", "https://smile.example", "No meta desc", "SEO", invoker=email_invoker
    )
    assert ok is True
    assert draft is not None
    assert "Smile Dental" in draft.subject

    def reply_invoker(system, prompt):
        return True, json.dumps({
            "category": "Meeting Requested",
            "confidence": 91,
            "summary": "Wants a call Tuesday",
            "recommended_action": "Send calendar invite",
            "should_cancel_followup": True,
        })

    ok_r, r_parsed, _ = classify_reply(
        "Re: Quick idea", "owner@smile.example", "Sure, let's meet Tuesday!", invoker=reply_invoker
    )
    assert ok_r is True
    assert r_parsed is not None
    assert r_parsed.category == "Meeting Requested"


def test_sanitize_state_strips_secrets():
    raw = {
        "lead_id": 1,
        "business_name": "Acme",
        "groq_api_key": "gsk_secret",
        "smtp_password": "pw",
        "api_key": "should_be_removed",
    }
    clean = sanitize_state_for_checkpoint(raw)
    assert "business_name" in clean
    assert "groq_api_key" not in clean
    assert "smtp_password" not in clean
    assert "api_key" not in clean


def test_workflow_routing_invalid_duplicate_approval_and_reply():
    # Invalid lead stops at cleaning
    s_invalid = run_lead_workflow({"thread_id": "t-invalid", "business_name": "   "})
    assert s_invalid["status"] == "skipped"
    assert s_invalid["current_node"] == "lead_cleaning"

    # Duplicate lead stops at deduplication
    s_dup = run_lead_workflow({
        "thread_id": "t-dup",
        "business_name": "Acme",
        "is_duplicate": True,
    })
    assert s_dup["status"] == "skipped"
    assert s_dup["current_node"] == "deduplication"

    # Qualified lead without approval waits for approval and persists checkpoint
    s_wait = run_lead_workflow({
        "thread_id": "t-wait",
        "business_name": "Acme",
        "email": "info@acme.example",
        "intelligence_score": 75,
        "approval_status": "pending_approval",
    })
    assert s_wait["status"] == "waiting_approval"
    assert s_wait["current_node"] == "approval"
    cp = load_checkpoint("t-wait")
    assert cp is not None
    assert cp["status"] == "waiting_approval"

    # Reply cancels follow-up
    s_reply = run_lead_workflow({
        "thread_id": "t-reply",
        "business_name": "Acme",
        "email": "info@acme.example",
        "intelligence_score": 75,
        "approval_status": "approved",
        "reply_detected": True,
    })
    assert s_reply["status"] == "completed"
    assert s_reply["followup_scheduled"] is False


def test_reply_tracking_dedup_and_followup_cancellation():
    # Disconnected by default when IMAP env vars are unset
    status = get_inbox_status()
    assert status["status"] in ("disconnected", "configured", "connected", "error")

    with Session() as s:
        camp = Campaign(name="Test Followup Camp", category="Dentist", location="NYC")
        s.add(camp)
        s.flush()
        lead = Lead(campaign_id=camp.id, business_name="NYC Smile", email="hello@nycsmile.example")
        s.add(lead)
        s.commit()
        lead_id = lead.id

    ok_f, fid, _ = schedule_followup(lead_id=lead_id, delay_days=3, max_followups=2, sequence_number=1)
    assert ok_f is True
    assert fid is not None

    # Max follow-up cap enforced
    ok_cap, _, msg_cap = schedule_followup(lead_id=lead_id, delay_days=3, max_followups=2, sequence_number=3)
    assert ok_cap is False
    assert "Maximum" in msg_cap

    def mock_classifier(system, prompt):
        return True, json.dumps({
            "category": "Interested",
            "confidence": 88,
            "summary": "Interested in pricing",
            "recommended_action": "Reply with pricing",
            "should_cancel_followup": True,
        })

    created, rid, _ = record_incoming_reply(
        message_id="<msg-unique-001@nycsmile.example>",
        sender_email="hello@nycsmile.example",
        subject="Re: Hello",
        body_snippet="Please send pricing.",
        classifier_invoker=mock_classifier,
    )
    assert created is True
    assert rid is not None

    # Duplicate message_id ignored
    created_dup, rid_dup, _ = record_incoming_reply(
        message_id="<msg-unique-001@nycsmile.example>",
        sender_email="hello@nycsmile.example",
        subject="Re: Hello",
        body_snippet="Please send pricing.",
        classifier_invoker=mock_classifier,
    )
    assert created_dup is False
    assert rid_dup == rid

    # Follow-up was already cancelled by the reply
    assert cancel_followups_for_lead(lead_id) == 0
