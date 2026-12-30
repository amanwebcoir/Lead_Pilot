"""End-to-end tests for the Unified Gmail-like Email Inbox."""

import json
import uuid

from backend.core.db import Campaign, Lead, Session
from backend.email.email_models import EmailCampaign, EmailSender, EmailSuppression
from backend.core.security import encrypt_key
from backend.services_tracking.followup_service import schedule_followup
from backend.services_tracking.unified_inbox import (
    SPAM_VISIBILITY_NOTE,
    get_thread_conversation,
    list_inbox_messages,
    record_delivery_event,
    record_inbound_reply_message,
    record_outbound_message,
)


def _setup_fixture():
    suffix = uuid.uuid4().hex[:10]
    with Session() as s:
        camp = Campaign(name=f"Unified Camp {suffix}", category="SaaS", location="NYC")
        s.add(camp)
        s.flush()
        email_camp = EmailCampaign(name=f"Email Camp {suffix}", source_campaign_id=camp.id)
        s.add(email_camp)
        s.flush()
        lead = Lead(
            campaign_id=camp.id,
            business_name=f"Lead {suffix}",
            email=f"lead-{suffix}@example.com",
        )
        s.add(lead)
        s.flush()
        sender = EmailSender(
            smtp_host="smtp.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username=f"sender-{suffix}@example.com",
            encrypted_password=encrypt_key("pw"),
            sender_email=f"sender-{suffix}@example.com",
            enabled=True,
        )
        s.add(sender)
        s.commit()
        return suffix, camp.id, email_camp.id, lead.id, sender.id, sender.sender_email, lead.email


def test_send_reply_match_classify_and_cancel_followup():
    suffix, _camp_id, email_camp_id, lead_id, sender_id, sender_email, lead_email = _setup_fixture()
    out_mid = f"<out-{suffix}@example.com>"
    in_mid = f"<in-{suffix}@example.com>"

    # 1. Record outbound email
    out_id = record_outbound_message(
        message_id=out_mid,
        sender_account_id=sender_id,
        sender_account_email=sender_email,
        recipient_email=lead_email,
        subject=f"Hello {suffix}",
        body="Quick idea for your business.",
        campaign_id=email_camp_id,
        lead_id=lead_id,
        delivery_status="smtp_accepted",
        smtp_response="250 OK",
    )
    assert out_id > 0

    # 2. Schedule a follow-up
    ok_f, _fid, _ = schedule_followup(lead_id=lead_id, campaign_id=email_camp_id, delay_days=3, max_followups=2)
    assert ok_f is True

    # 3. Record inbound reply (mocked Groq classifier)
    def mock_classifier(system, prompt):
        return True, json.dumps({
            "category": "Interested",
            "confidence": 90,
            "summary": "Wants to learn more",
            "recommended_action": "Send calendar link",
            "should_cancel_followup": True,
        })

    res = record_inbound_reply_message(
        message_id=in_mid,
        sender_email=lead_email,
        recipient_email=sender_email,
        subject=f"Re: Hello {suffix}",
        body="Yes, let's talk!",
        in_reply_to=out_mid,
        classifier_invoker=mock_classifier,
    )
    assert res["created"] is True
    assert res["lead_id"] == lead_id
    assert res["campaign_id"] == email_camp_id
    assert res["sentiment"] == "positive"
    assert res["followups_cancelled"] == 1

    # 4. Duplicate reply ignored
    dup = record_inbound_reply_message(
        message_id=in_mid,
        sender_email=lead_email,
        recipient_email=sender_email,
        subject=f"Re: Hello {suffix}",
        body="Yes, let's talk!",
        in_reply_to=out_mid,
        classifier_invoker=mock_classifier,
    )
    assert dup["created"] is False
    assert dup["duplicate"] is True

    # 5. Thread conversation contains both outbound & inbound
    convo = get_thread_conversation(res["thread_id"])
    assert convo is not None
    assert convo["thread"]["message_count"] == 2
    assert convo["thread"]["has_reply"] is True

    # 6. Folder filtering & spam note
    sent_view = list_inbox_messages(folder="sent", account_id=sender_id)
    assert len(sent_view["messages"]) == 1
    assert sent_view["spam_visibility_note"] == SPAM_VISIBILITY_NOTE

    replies_view = list_inbox_messages(folder="replies", account_id=sender_id)
    assert len(replies_view["messages"]) == 1


def test_hard_bounce_updates_status_suppresses_and_cancels_followup():
    suffix, _camp_id, email_camp_id, lead_id, sender_id, sender_email, lead_email = _setup_fixture()
    out_mid = f"<bounce-{suffix}@example.com>"

    record_outbound_message(
        message_id=out_mid,
        sender_account_id=sender_id,
        sender_account_email=sender_email,
        recipient_email=lead_email,
        subject="Bounce test",
        body="Hello",
        campaign_id=email_camp_id,
        lead_id=lead_id,
    )
    schedule_followup(lead_id=lead_id, campaign_id=email_camp_id, delay_days=2, max_followups=2)

    ev = record_delivery_event(out_mid, "bounced", provider="smtp", detail="550 5.1.1 User unknown")
    assert ev["ok"] is True
    assert ev["followups_cancelled"] == 1

    bounced_view = list_inbox_messages(folder="bounced", account_id=sender_id)
    assert len(bounced_view["messages"]) == 1

    with Session() as s:
        sup = s.query(EmailSuppression).filter_by(email=lead_email.lower()).first()
        assert sup is not None
        assert sup.reason == "hard_bounce"
