import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

from backend.ai.groq_client import (
    _default_groq_invoke,
    analyze_lead_intelligence,
    classify_reply,
    generate_email_draft_structured,
    generate_followup_copy,
)
from backend.ai.output_schemas import LeadIntelligenceOutput
from backend.ai.prompts import match_webcoir_services
from backend.automation.automation_models import EmailMessage, EmailReply, FollowUpSchedule
from backend.core.db import Campaign, Lead, Session
from backend.email.email_models import EmailCampaign, EmailLog, EmailQueue, EmailSuppression
from backend.email.email_queue import _utcnow, is_suppressed, process_email
from backend.services_tracking.followup_service import process_due_followups
from backend.services_tracking.reply_tracker import record_incoming_reply
from backend.workflows.graph import build_groq_workflow_handlers, run_lead_workflow


def test_service_matching_requires_explicit_audit_evidence():
    matches = match_webcoir_services(
        "Meta description: Missing\nMobile viewport: Missing\nAI/ML requirements"
    )

    assert [item["service"] for item in matches] == [
        "Website Design & UI/UX",
        "AI/ML Development",
        "Digital Marketing",
    ]
    assert match_webcoir_services("A cafe in Mumbai with 12 employees") == []


def test_structured_intelligence_repairs_invalid_json_once_and_uses_catalogue():
    calls = []

    def invoker(system, prompt):
        calls.append((system, prompt))
        if len(calls) == 1:
            return True, "not json"
        return True, json.dumps({
            "business_summary": "A local business.",
            "industry": "Retail",
            "business_needs": ["Improve search visibility"],
            "pain_points": ["Missing meta description"],
            "sales_opportunities": ["Improve organic discovery"],
            "recommendations": [
                "Digital Marketing, supported by the missing meta description"
            ],
            "outreach_angle": "Ask if they are reviewing search visibility.",
            "confidence_score": 82,
        })

    ok, result, error = analyze_lead_intelligence(
        "Shop", "Retail", "https://shop.example",
        "Meta description: Missing", invoker=invoker,
    )

    assert ok is True
    assert error == ""
    assert isinstance(result, LeadIntelligenceOutput)
    assert result.confidence_score == 82
    assert len(calls) == 2
    assert "Digital Marketing" in calls[0][1]
    assert "Required schema" in calls[1][1]


def test_missing_groq_configuration_does_not_fall_back_to_another_provider(monkeypatch):
    monkeypatch.setattr("backend.ai.groq_client._groq_slots", lambda: [])
    monkeypatch.setattr(
        "backend.ai.ollama_client._default_ollama_invoke",
        lambda system, prompt: (False, "Ollama unavailable (mocked)."),
    )

    ok, response = _default_groq_invoke("system", "prompt")

    assert ok is False
    assert "Ollama unavailable (mocked)." in response


def test_legacy_outreach_entrypoint_uses_structured_groq_draft(monkeypatch):
    captured = {}

    def generate(**kwargs):
        captured.update(kwargs)
        from backend.ai.output_schemas import EmailDraftOutput

        return True, EmailDraftOutput(
            subject="A thought on your site",
            body="Hello, I noticed the missing meta description.",
            call_to_action="Would a short conversation be useful?",
            context_used="Meta description: Missing",
        ), ""

    monkeypatch.setattr(
        "backend.ai.groq_client.generate_email_draft_structured", generate
    )
    from backend.services.services import generate_outreach_email

    ok, subject, body = generate_outreach_email(
        "Shop", "Retail", "https://shop.example",
        "Meta description: Missing", "Digital marketing",
    )

    assert ok is True
    assert subject == "A thought on your site"
    assert "Would a short conversation be useful?" in body
    assert captured["pain_points"] == "Meta description: Missing"


def test_email_reply_and_followup_prompts_keep_business_tone_and_actual_context():
    captured = {}

    def email_invoker(system, prompt):
        captured["email_system"] = system
        captured["email_prompt"] = prompt
        return True, json.dumps({
            "subject": "A thought on your search visibility",
            "body": "Hello, I noticed the missing meta description on your site.",
            "call_to_action": "Would a short conversation be useful?",
            "context_used": "Meta description: Missing",
        })

    ok, draft, error = generate_email_draft_structured(
        "Shop", "Retail", "https://shop.example",
        "Meta description: Missing", "Improve search visibility",
        invoker=email_invoker,
    )
    assert ok is True and error == ""
    assert draft is not None
    assert "WebCoir IT Solutions Pvt. Ltd." in captured["email_prompt"]
    assert "consultative" in captured["email_system"]
    assert "Digital Marketing" in captured["email_prompt"]

    generate_email_draft_structured(
        "Shop", "Retail", "https://shop.example",
        "Meta description: Present\n\nAI INSIGHTS\nThe prospect needs SEO and social media",
        "", invoker=email_invoker,
    )
    assert "Evidence-matched WebCoir service candidates:\n[]" in captured["email_prompt"]

    def reply_invoker(system, prompt):
        captured["reply_system"] = system
        captured["reply_prompt"] = prompt
        return True, json.dumps({
            "category": "Not Interested",
            "confidence": 96,
            "summary": "Asked to stop receiving outreach.",
            "recommended_action": "Do not contact again.",
            "should_cancel_followup": True,
        })

    reply_ok, reply, _ = classify_reply(
        "Re: Search visibility", "owner@shop.example",
        "Please unsubscribe me and do not contact me again.",
        invoker=reply_invoker,
    )
    assert reply_ok is True
    assert reply is not None and reply.should_cancel_followup is True
    assert "do-not-contact" in captured["reply_system"]

    history = "OUTBOUND: I noticed your site is missing a meta description."

    def followup_invoker(system, prompt):
        captured["followup_prompt"] = prompt
        return True, json.dumps({
            "should_send": True,
            "subject": "Following up on search visibility",
            "body": "Would it be useful to compare a few options?",
            "reason": "No reply is recorded.",
        })

    followup_ok, followup, _ = generate_followup_copy(
        "Shop", "Search visibility", 1, 3,
        invoker=followup_invoker,
        conversation_history=history,
    )
    assert followup_ok is True
    assert followup is not None and followup.should_send is True
    assert history in captured["followup_prompt"]


def test_groq_handlers_integrate_with_workflow_without_live_ai_calls():
    def invoker(system, prompt):
        if "business_summary" in prompt:
            response = {
                "business_summary": "A local business.",
                "industry": "Retail",
                "business_needs": [],
                "pain_points": ["Missing meta description"],
                "sales_opportunities": [],
                "recommendations": ["Digital Marketing, supported by missing metadata"],
                "outreach_angle": "Ask about search visibility.",
                "confidence_score": 80,
            }
        elif "should_send" in prompt:
            response = {
                "should_send": True,
                "subject": "Following up",
                "body": "Would a short discussion be useful?",
                "reason": "No reply was recorded.",
            }
        else:
            response = {
                "subject": "A thought on search visibility",
                "body": "I noticed your missing meta description.",
                "call_to_action": "Would a short discussion be useful?",
                "context_used": "Meta description: Missing",
            }
        return True, json.dumps(response)

    handlers = build_groq_workflow_handlers(invoker=invoker)
    handlers["approval"] = lambda state: {**state, "approval_status": "approved"}
    handlers["email_sending"] = lambda state: {**state, "email_sent": False}
    handlers["reply_tracking"] = lambda state: state

    result = run_lead_workflow(
        {
            "thread_id": f"webcoir-{uuid.uuid4().hex}",
            "business_name": "Shop",
            "category": "Retail",
            "website": "https://shop.example",
            "email": "owner@shop.example",
            "verified_facts": "Meta description: Missing",
            "intelligence_score": 80,
            "approval_status": "pending_approval",
            "conversation_history": "OUTBOUND: I noticed your missing meta description.",
        },
        node_handlers=handlers,
        persist_checkpoints=False,
    )

    assert result["intelligence_ready"] is True
    assert result["email_generated"] is True
    assert result["followup_scheduled"] is True
    assert result["email_sent"] is False


def test_followup_service_passes_stored_conversation_and_never_sends_email():
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"AI Followup {suffix}")
        session.add(campaign)
        session.flush()
        lead = Lead(
            campaign_id=campaign.id,
            business_name=f"Lead {suffix}",
            email=f"{suffix}@example.test",
            subject="Website review",
        )
        session.add(lead)
        session.flush()
        schedule = FollowUpSchedule(
            lead_id=lead.id,
            sequence_number=1,
            max_followups=2,
            delay_days=3,
            scheduled_for=_utcnow() - timedelta(minutes=1),
            status="scheduled",
            subject="Website review",
        )
        session.add(schedule)
        message = EmailMessage(
            message_id=f"<{suffix}@example.test>",
            lead_id=lead.id,
            direction="outbound",
            sender_email="team@webcoir.com",
            recipient_email=lead.email,
            subject="Website review",
            body="I noticed the mobile viewport is missing.",
            created_at=_utcnow() - timedelta(days=1),
        )
        session.add(message)
        session.commit()
        lead_id, schedule_id, campaign_id = lead.id, schedule.id, campaign.id
        message_id = message.id

    prompts = []

    def invoker(system, prompt):
        prompts.append(prompt)
        return True, json.dumps({
            "should_send": True,
            "subject": "Following up on the website review",
            "body": "Would it be useful to discuss a mobile-friendly update?",
            "reason": "No reply is recorded.",
        })

    try:
        result = process_due_followups(require_approval=True, ai_invoker=invoker)
        assert result["awaiting_approval"] == 1
        assert "I noticed the mobile viewport is missing." in prompts[0]
        with Session() as session:
            assert session.get(FollowUpSchedule, schedule_id).status == "awaiting_approval"
    finally:
        with Session() as session:
            session.query(EmailMessage).filter_by(id=message_id).delete()
            session.query(FollowUpSchedule).filter_by(id=schedule_id).delete()
            session.query(Lead).filter_by(id=lead_id).delete()
            session.query(Campaign).filter_by(id=campaign_id).delete()
            session.commit()


def test_rejected_reply_is_suppressed_and_do_not_contact_queue_is_cancelled(monkeypatch):
    suffix = uuid.uuid4().hex
    address = f"no-thanks-{suffix}@example.test"
    rejected_recipient = f"rejected-{suffix}@example.test"
    with Session() as session:
        campaign = Campaign(name=f"Suppression {suffix}")
        session.add(campaign)
        session.flush()
        lead = Lead(
            campaign_id=campaign.id,
            business_name=f"Lead {suffix}",
            email=address,
            status="NEW",
        )
        session.add(lead)
        session.commit()
        lead_id, campaign_id = lead.id, campaign.id

    def reject_invoker(system, prompt):
        return True, json.dumps({
            "category": "Not Interested",
            "confidence": 95,
            "summary": "Declined future outreach.",
            "recommended_action": "Do not contact again.",
            "should_cancel_followup": True,
        })

    try:
        created, _, _ = record_incoming_reply(
            message_id=f"<reply-{suffix}@example.test>",
            sender_email=address.upper(),
            subject="Re: Intro",
            body_snippet="No thanks.",
            classifier_invoker=reject_invoker,
        )
        assert created is True
        assert is_suppressed(address.upper())

        with Session() as session:
            email_campaign = EmailCampaign(
                name=f"Outbound {suffix}",
                status="running",
                queued_count=1,
            )
            session.add(email_campaign)
            session.flush()
            lead = session.get(Lead, lead_id)
            lead.status = "DO_NOT_CONTACT"
            queue = EmailQueue(
                campaign_id=email_campaign.id,
                lead_id=lead_id,
                recipient_email=f"allowed-{suffix}@example.test",
                subject="No send",
                body="Mock only",
            )
            session.add(queue)
            session.commit()
            email_campaign_id, queue_id = email_campaign.id, queue.id

        from backend.email import email_queue

        monkeypatch.setattr(
            email_queue,
            "get_next_eligible_sender",
            lambda: (_ for _ in ()).throw(AssertionError("Suppressed lead reached SMTP")),
        )
        sent, message = process_email({
            "id": queue_id,
            "campaign_id": email_campaign_id,
            "lead_id": lead_id,
            "recipient_email": f"allowed-{suffix}@example.test",
            "subject": "No send",
            "body": "Mock only",
            "attempt_count": 0,
            "max_attempts": 5,
        })
        assert sent is False
        assert "suppresses outreach" in message
        with Session() as session:
            assert session.get(EmailQueue, queue_id).status == "cancelled"

        with Session() as session:
            lead = session.get(Lead, lead_id)
            lead.status = "NEW"
            lead.email = rejected_recipient
            rejected_campaign = EmailCampaign(
                name=f"Rejected {suffix}",
                status="running",
                queued_count=1,
            )
            session.add(rejected_campaign)
            session.flush()
            rejected_queue = EmailQueue(
                campaign_id=rejected_campaign.id,
                lead_id=lead_id,
                recipient_email=rejected_recipient,
                subject="Mock rejection",
                body="Mock only",
            )
            session.add(rejected_queue)
            session.commit()
            rejected_queue_id, rejected_campaign_id = rejected_queue.id, rejected_campaign.id

        monkeypatch.setattr(
            email_queue,
            "get_next_eligible_sender",
            lambda: (SimpleNamespace(id=None), ""),
        )
        monkeypatch.setattr(
            email_queue,
            "send_email_via_sender",
            lambda *args: (False, "SMTP recipient rejected the message."),
        )
        rejected, rejection_message = process_email({
            "id": rejected_queue_id,
            "campaign_id": rejected_campaign_id,
            "lead_id": lead_id,
            "recipient_email": rejected_recipient,
            "subject": "Mock rejection",
            "body": "Mock only",
            "attempt_count": 0,
            "max_attempts": 5,
        })
        assert rejected is False
        assert "recipient suppressed" in rejection_message
        assert is_suppressed(rejected_recipient)
    finally:
        with Session() as session:
            session.query(EmailReply).filter_by(lead_id=lead_id).delete()
            session.query(EmailSuppression).filter(
                EmailSuppression.email.in_(
                    (address.casefold(), rejected_recipient.casefold())
                )
            ).delete()
            session.query(EmailLog).filter_by(lead_id=lead_id).delete()
            session.query(EmailQueue).filter_by(lead_id=lead_id).delete()
            session.query(EmailCampaign).filter(
                EmailCampaign.name.in_((f"Outbound {suffix}", f"Rejected {suffix}"))
            ).delete()
            session.query(Lead).filter_by(id=lead_id).delete()
            session.query(Campaign).filter_by(id=campaign_id).delete()
            session.commit()
