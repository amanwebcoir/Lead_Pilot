"""Tests for the 3 newly wired email integrations:
1. Outbound SMTP mirror -> Unified Inbox
2. Automatic IMAP sync (with Message-ID / In-Reply-To / References & duplicate prevention)
3. Automatic AI follow-up processor (Groq copy, manual approval, suppression & reply cancellation)
"""

import json
import uuid
from datetime import datetime, timedelta, timezone

from backend.automation.automation_models import EmailMessage, FollowUpSchedule
from backend.core.db import Campaign, Lead, Session
from backend.email.email_models import EmailCampaign, EmailSender, EmailSuppression
from backend.core.security import encrypt_key
from backend.services_tracking.followup_service import process_due_followups
from backend.services_tracking.imap_sync import sync_account_imap
from backend.services_tracking.unified_inbox import record_outbound_message


class _FakeIMAP:
    def __init__(self, messages: dict[bytes, bytes]):
        self._messages = messages
        self.logged_out = False

    def login(self, user, pw):
        return "OK", [b"Logged in"]

    def select(self, mailbox):
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "search":
            return "OK", [b" ".join(self._messages.keys())]
        if command == "fetch":
            uid = args[0]
            if isinstance(uid, str):
                uid = uid.encode()
            raw = self._messages.get(uid, b"")
            return "OK", [(b"1 (RFC822)", raw)]
        return "NO", []

    def logout(self):
        self.logged_out = True


def _setup_account_and_lead():
    suffix = uuid.uuid4().hex[:10]
    with Session() as s:
        camp = Campaign(name=f"Intg Camp {suffix}", category="Agency", location="NYC")
        s.add(camp)
        s.flush()
        email_camp = EmailCampaign(name=f"Intg Email Camp {suffix}", source_campaign_id=camp.id)
        s.add(email_camp)
        s.flush()
        lead = Lead(
            campaign_id=camp.id,
            business_name=f"Acme {suffix}",
            email=f"buyer-{suffix}@example.com",
            subject=f"Hello Acme {suffix}",
        )
        s.add(lead)
        s.flush()
        sender = EmailSender(
            smtp_host="smtp.example.com",
            smtp_port=587,
            encryption_type="starttls",
            username=f"rep-{suffix}@example.com",
            encrypted_password=encrypt_key("smtp-pw"),
            sender_email=f"rep-{suffix}@example.com",
            imap_host="imap.example.com",
            imap_port=993,
            imap_username=f"rep-{suffix}@example.com",
            imap_encrypted_password=encrypt_key("imap-pw"),
            imap_enabled=True,
            enabled=True,
        )
        s.add(sender)
        s.commit()
        return suffix, camp.id, email_camp.id, lead.id, sender.id, sender.sender_email, lead.email


def test_imap_sync_matches_thread_and_prevents_duplicates():
    suffix, _camp_id, email_camp_id, lead_id, sender_id, sender_email, lead_email = _setup_account_and_lead()
    out_mid = f"<out-{suffix}@example.com>"
    reply_mid = f"<rep-{suffix}@example.com>"

    record_outbound_message(
        message_id=out_mid,
        sender_account_id=sender_id,
        sender_account_email=sender_email,
        recipient_email=lead_email,
        subject=f"Hello {suffix}",
        body="Initial outreach",
        campaign_id=email_camp_id,
        lead_id=lead_id,
    )

    raw_reply = (
        f"Message-ID: {reply_mid}\r\n"
        f"From: Buyer <{lead_email}>\r\n"
        f"To: {sender_email}\r\n"
        f"Subject: Re: Hello {suffix}\r\n"
        f"In-Reply-To: {out_mid}\r\n"
        f"References: {out_mid}\r\n"
        "\r\n"
        "Thanks, let's schedule a call!"
    ).encode("utf-8")

    def mock_classifier(system, prompt):
        return True, json.dumps({
            "category": "Meeting Requested",
            "confidence": 92,
            "summary": "Wants a call",
            "recommended_action": "Send link",
            "should_cancel_followup": True,
        })

    fake = _FakeIMAP({b"10": raw_reply})
    res1 = sync_account_imap(sender_id, imap_factory=lambda h, p: fake, classifier_invoker=mock_classifier)
    assert res1["ok"] is True
    assert res1["imported"] == 1
    assert res1["last_uid"] == "10"

    # Second run skips already-synced UID / prevents duplicate import
    fake2 = _FakeIMAP({b"10": raw_reply})
    res2 = sync_account_imap(sender_id, imap_factory=lambda h, p: fake2, classifier_invoker=mock_classifier)
    assert res2["ok"] is True
    assert res2["imported"] == 0

    with Session() as s:
        msgs = s.query(EmailMessage).filter_by(lead_id=lead_id).all()
        assert len(msgs) == 2


def test_followup_processor_approval_and_suppression_cancellation():
    suffix, _camp_id, email_camp_id, lead_id, _sender_id, _sender_email, lead_email = _setup_account_and_lead()
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)

    with Session() as s:
        fu = FollowUpSchedule(
            lead_id=lead_id,
            campaign_id=email_camp_id,
            sequence_number=1,
            max_followups=2,
            delay_days=3,
            scheduled_for=past,
            status="scheduled",
            reason="No reply received",
        )
        s.add(fu)
        s.commit()
        fu_id = fu.id

    def mock_ai(system, prompt):
        return True, json.dumps({
            "should_send": True,
            "subject": f"Quick follow-up {suffix}",
            "body": "Just bumping this to the top of your inbox.",
            "reason": "No reply after 3 days",
        })

    summary = process_due_followups(limit=10, require_approval=True, ai_invoker=mock_ai)
    assert summary["processed"] >= 1
    assert summary["awaiting_approval"] >= 1

    with Session() as s:
        loaded = s.get(FollowUpSchedule, fu_id)
        assert loaded.status == "awaiting_approval"
        assert "bumping" in loaded.body

    # Now verify suppression cancels a due follow-up
    with Session() as s:
        s.add(EmailSuppression(email=lead_email.lower(), reason="unsubscribe"))
        fu2 = FollowUpSchedule(
            lead_id=lead_id,
            campaign_id=email_camp_id,
            sequence_number=2,
            max_followups=2,
            delay_days=3,
            scheduled_for=past,
            status="scheduled",
            reason="No reply received",
        )
        s.add(fu2)
        s.commit()
        fu2_id = fu2.id

    summary2 = process_due_followups(limit=10, require_approval=True, ai_invoker=mock_ai)
    assert summary2["cancelled"] >= 1
    with Session() as s:
        assert s.get(FollowUpSchedule, fu2_id).status == "cancelled"
