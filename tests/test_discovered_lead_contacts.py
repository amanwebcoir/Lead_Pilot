from unittest.mock import patch
from uuid import uuid4

import pytest

from backend.core.db import Campaign, Lead, LeadQualityScore, ScrapeJob, Session
from backend.email.email_campaign import create_campaign, schedule_campaign
from backend.email.email_models import EmailCampaign, EmailQueue
from backend.email.email_outreach import create_email_campaign_from_leads
from backend.email.email_queue import process_email
from backend.core.runner import _execute_scrape_job, _process_lead


def _campaign_and_job(source="serper"):
    with Session() as session:
        campaign = Campaign(name=f"Contact persistence {uuid4().hex}", category="Business", location="Pune")
        session.add(campaign)
        session.flush()
        job = ScrapeJob(
            campaign_id=campaign.id,
            query="business Pune",
            target_count=10,
            scraper_source=source,
            status="queued",
        )
        session.add(job)
        session.commit()
        return campaign.id, job.id


def _run_listing(monkeypatch, source, listing):
    campaign_id, job_id = _campaign_and_job(source)

    def discover(*, on_page, **kwargs):
        on_page([listing])
        return [listing], None

    monkeypatch.setattr("backend.scrapers.scraper_manager.run_discovery", discover)
    _execute_scrape_job(job_id)
    with Session() as session:
        job = session.get(ScrapeJob, job_id)
        leads = session.query(Lead).filter_by(campaign_id=campaign_id).all()
        score = session.query(LeadQualityScore).filter_by(lead_id=leads[0].id).one() if leads else None
        return job, leads, score


@pytest.mark.parametrize(
    "source,extra,expected_email,expected_phone",
    [
        ("google_maps_browser", {"website": "https://browser-contact.test", "phone": "+1 (415) 555-2671", "email": "owner@browser-contact.test"}, "owner@browser-contact.test", "+14155552671"),
        ("google_maps_browser", {"website": "https://browser-no-contact.test"}, "", ""),
        ("serper", {"phone": "4155552672"}, "", "4155552672"),
        ("google_maps_browser", {"email": "owner@email-only.test"}, "owner@email-only.test", ""),
        ("serper", {}, "", ""),
    ],
)
def test_scrape_persists_identified_businesses_regardless_of_contact(source, extra, expected_email, expected_phone, monkeypatch):
    listing = {
        "business_name": f"Contact test {uuid4().hex}",
        "category": "Business",
        "address": "10 Main Road, Pune",
        "website": "",
        "email": "",
        "phone": "",
        "rating": 4.6,
        "reviews": 22,
        "place_id": f"place-{uuid4().hex}",
        **extra,
    }
    job, leads, score = _run_listing(monkeypatch, source, listing)
    assert job.status == "completed"
    assert job.saved_count == 1
    assert len(leads) == 1
    assert leads[0].email == expected_email
    assert leads[0].phone == expected_phone
    assert leads[0].address == listing["address"]
    assert leads[0].website == listing["website"]
    assert score.contact_validity_score == (25 if expected_email and expected_phone else 20 if (expected_email or expected_phone) else 0)


def test_listing_without_identity_is_still_skipped(monkeypatch):
    listing = {"business_name": "", "category": "", "address": "", "website": "", "email": "", "phone": "", "rating": 0, "reviews": 0, "place_id": ""}
    job, leads, _ = _run_listing(monkeypatch, "google_maps_browser", listing)
    assert not leads
    assert job.saved_count == 0
    assert job.skipped_count == 1


def test_same_business_from_both_sources_is_deduplicated(monkeypatch):
    campaign_id, first_job = _campaign_and_job("serper")
    listing = {
        "business_name": "Cross source clinic", "category": "Clinic", "email": "", "phone": "",
        "website": "https://cross-source.test", "address": "5 Clinic Road", "rating": 4.5,
        "reviews": 10, "place_id": "cross-source-place-1",
    }

    def discover(*, on_page, **kwargs):
        on_page([listing])
        return [listing], None

    monkeypatch.setattr("backend.scrapers.scraper_manager.run_discovery", discover)
    _execute_scrape_job(first_job)
    with Session() as session:
        second = ScrapeJob(campaign_id=campaign_id, query="clinic", target_count=5, scraper_source="google_maps_browser", status="queued")
        session.add(second)
        session.commit()
        second_job_id = second.id
    _execute_scrape_job(second_job_id)
    with Session() as session:
        assert session.query(Lead).filter_by(campaign_id=campaign_id, place_id="cross-source-place-1").count() == 1
        assert session.get(ScrapeJob, second_job_id).skipped_count == 1


def test_existing_enrichment_can_add_contacts_after_persistence(monkeypatch):
    with Session() as session:
        campaign = Campaign(name=f"Enrichment {uuid4().hex}")
        session.add(campaign)
        session.flush()
        lead = Lead(campaign_id=campaign.id, business_name="Enrichable business", website="https://enrich.test", address="1 Main Road")
        session.add(lead)
        session.commit()
        lead_id = lead.id
    monkeypatch.setattr("backend.core.runner.enrich_site", lambda *a, **k: {"email": "public@enrich.test", "phone": "4155552600", "error": ""})
    assert _process_lead(lead_id, "enrich")[0]
    with Session() as session:
        lead = session.get(Lead, lead_id)
        assert lead.email == "public@enrich.test"
        assert lead.phone == "4155552600"


def test_email_campaign_creation_never_queues_missing_or_invalid_email():
    with Session() as session:
        source = Campaign(name=f"Email eligibility {uuid4().hex}")
        session.add(source)
        session.flush()
        missing = Lead(campaign_id=source.id, business_name="No contact", address="1 Road")
        invalid = Lead(campaign_id=source.id, business_name="Invalid contact", email="not-an-email", address="2 Road")
        session.add_all([missing, invalid])
        session.commit()
        source_id, missing_id, invalid_id = source.id, missing.id, invalid.id

    campaign, error = create_campaign(f"Email safety {uuid4().hex}", "Subject", "Body")
    assert error == ""
    assert schedule_campaign(campaign.id, [missing_id, invalid_id]) == (True, "")
    ok, count, error = create_email_campaign_from_leads(
        f"Email safety {uuid4().hex}", source_id,
        [
            {"lead_id": missing_id, "recipient_email": "guessed@somewhere.test", "subject": "S", "body": "B"},
            {"lead_id": invalid_id, "subject": "S", "body": "B"},
        ],
    )
    assert ok and not error and count == 0
    with Session() as session:
        assert session.query(EmailQueue).filter_by(campaign_id=campaign.id).count() == 0
        outreach = session.query(EmailCampaign).filter_by(source_campaign_id=source_id).one()
        assert session.query(EmailQueue).filter_by(campaign_id=outreach.id).count() == 0


def test_smtp_worker_cancels_legacy_queue_without_valid_lead_email(monkeypatch):
    with Session() as session:
        source = Campaign(name=f"SMTP safety {uuid4().hex}")
        session.add(source)
        session.flush()
        lead = Lead(campaign_id=source.id, business_name="No email", address="1 Road")
        email_campaign = EmailCampaign(name="SMTP safety", status="active")
        session.add_all([lead, email_campaign])
        session.flush()
        queue = EmailQueue(campaign_id=email_campaign.id, lead_id=lead.id, recipient_email="guessed@somewhere.test", subject="S", body="B", status="pending", attempt_count=0, max_attempts=5)
        session.add(queue)
        session.commit()
        queue_data = {"id": queue.id, "campaign_id": email_campaign.id, "lead_id": lead.id, "recipient_email": queue.recipient_email, "subject": queue.subject, "body": queue.body, "attempt_count": 0, "max_attempts": 5}
        queue_id = queue.id
    sender_called = False
    def forbidden_send(*args, **kwargs):
        nonlocal sender_called
        sender_called = True
        return True, "sent"
    monkeypatch.setattr("backend.email.email_queue.get_next_eligible_sender", lambda: (object(), ""))
    monkeypatch.setattr("backend.email.email_queue.send_email_via_sender", forbidden_send)
    ok, _ = process_email(queue_data)
    assert not ok
    assert not sender_called
    with Session() as session:
        assert session.get(EmailQueue, queue_id).status == "cancelled"
