"""
Phase 2: Integration tests for duplicate detection in production pipeline.

Tests that:
1. detect_duplicate_comprehensive() correctly detects duplicates using multiple signals
2. Duplicates are tracked in RejectedLead table
3. save_page() calls duplicate detection BEFORE lead insertion
4. Repeated scraping doesn't create duplicate qualified leads
5. All signals work: place_id, name+address, email, phone, website
6. False positives are prevented (different businesses with shared resources)
"""

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from backend.core.db import Campaign, Lead, RejectedLead, ScrapeJob, Session
from backend.services_tracking.duplicate_detection import detect_duplicate_comprehensive
from backend.services_tracking.rejection_tracking import track_rejected_lead, was_lead_rejected


@pytest.fixture
def test_campaign():
    """Create a test campaign with unique name."""
    unique_name = f"Test Campaign {uuid.uuid4().hex[:8]}"
    with Session() as s:
        camp = Campaign(name=unique_name, category="test", location="Test City")
        s.add(camp)
        s.commit()
        camp_id = camp.id
    return camp_id


@pytest.fixture
def test_lead(test_campaign):
    """Create a test lead."""
    from backend.services_tracking.lead_quality import normalize_email, normalize_phone
    
    with Session() as s:
        lead = Lead(
            campaign_id=test_campaign,
            business_name="Acme Corp",
            category="B2B Services",
            email=normalize_email("contact@acme.com"),
            phone=normalize_phone("555-1234"),
            website="https://acme.com",
            address="123 Main St, Test City",
            rating=4.5,
            reviews=10,
            place_id="ChIJ1234567890",
            source="google_maps",
            status="NEW",
        )
        s.add(lead)
        s.commit()
        lead_id = lead.id
    return lead_id


class TestDuplicateDetectionSignals:
    """Test each duplicate detection signal."""

    def test_detect_duplicate_by_place_id(self, test_campaign, test_lead):
        """Place ID is the strongest signal."""
        with Session() as s:
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                place_id="ChIJ1234567890",
                business_name="Different Name",
                address="Different Address",
                session=s,
            )
        
        assert dup is not None
        assert dup.id == test_lead
        assert "place_id:" in signal

    def test_detect_duplicate_by_name_address(self, test_campaign, test_lead):
        """Name + Address is second strongest signal."""
        with Session() as s:
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                place_id="",  # Weak Place ID signal
                business_name="Acme Corp",
                address="123 Main St, Test City",
                email="different@email.com",
                phone="555-9999",
                session=s,
            )
        
        assert dup is not None
        assert dup.id == test_lead
        assert "name_address:" in signal

    def test_detect_duplicate_by_email_with_name_match(self, test_campaign, test_lead):
        """Email is weaker but OK when name also matches."""
        with Session() as s:
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                place_id="",
                business_name="Acme Corp",
                address="Different Address",
                email="contact@acme.com",
                phone="555-9999",
                session=s,
            )
        
        # Should detect because email + similar name both present
        assert dup is not None
        assert dup.id == test_lead
        assert "email" in signal

    def test_detect_duplicate_by_phone_with_name_match(self, test_campaign, test_lead):
        """Phone is weaker but OK when name also matches."""
        with Session() as s:
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                place_id="",
                business_name="Acme Corp",
                address="Different Address",
                email="different@email.com",
                phone="555-1234",
                session=s,
            )
        
        # Should detect because phone + similar name both present
        assert dup is not None
        assert dup.id == test_lead
        assert "phone" in signal

    def test_detect_duplicate_by_domain_exact_name(self, test_campaign, test_lead):
        """Domain is weakest and only used with exact name match."""
        with Session() as s:
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                place_id="",
                business_name="Acme Corp",
                address="Different Address",
                email="different@email.com",
                phone="555-9999",
                website="https://www.acme.com",
                session=s,
            )
        
        # Should detect because domain + exact name match
        assert dup is not None
        assert dup.id == test_lead
        assert "domain" in signal

    def test_no_false_positive_on_shared_email(self, test_campaign, test_lead):
        """Don't flag as duplicate if only email matches without name similarity."""
        # Create a second business with same email but different name
        with Session() as s:
            other_lead = Lead(
                campaign_id=test_campaign,
                business_name="Shared Email Business",
                category="Shared Service",
                email="contact@acme.com",  # Same email (e.g., company receptionist)
                phone="555-5555",
                website="https://shared-email.com",
                address="456 Oak St, Test City",
                rating=3.0,
                reviews=5,
                place_id="ChIJdifferent999",
                source="google_maps",
                status="NEW",
            )
            s.add(other_lead)
            s.commit()

        # Try to match with very different name
        with Session() as s:
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                place_id="",
                business_name="Completely Different Corp",  # Very different name
                address="789 Elm St",
                email="contact@acme.com",  # Same email but no name match
                phone="555-9999",
                session=s,
            )
        
        # Should NOT flag as duplicate (no name similarity)
        assert dup is None
        assert signal == ""

    def test_no_false_positive_on_shared_phone(self, test_campaign, test_lead):
        """Don't flag as duplicate if only phone matches without name similarity."""
        with Session() as s:
            other_lead = Lead(
                campaign_id=test_campaign,
                business_name="Different Business",
                category="Different Service",
                email="different@email.com",
                phone="555-1234",  # Same phone (e.g., main line)
                website="https://different.com",
                address="789 Oak St, Test City",
                rating=3.0,
                reviews=5,
                place_id="ChIJdifferent888",
                source="google_maps",
                status="NEW",
            )
            s.add(other_lead)
            s.commit()

        with Session() as s:
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                place_id="",
                business_name="Totally Different Corp",
                address="999 Pine St",
                email="new@email.com",
                phone="555-1234",  # Same phone but no name match
                session=s,
            )
        
        assert dup is None
        assert signal == ""

    def test_session_parameter_works(self, test_campaign, test_lead):
        """Session parameter prevents nested session issues."""
        with Session() as s:
            # Pass session explicitly
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                place_id="ChIJ1234567890",
                session=s,  # Should not create nested session
            )
        
        assert dup is not None
        assert dup.id == test_lead


class TestDuplicateTracking:
    """Test rejection tracking for duplicates."""

    def test_track_rejected_lead_as_duplicate(self, test_campaign, test_lead):
        """Track a lead as duplicate rejection."""
        source_data = {
            "business_name": "Acme Corp",
            "email": "contact@acme.com",
            "phone": "555-1234",
            "address": "123 Main St, Test City",
            "place_id": "ChIJ1234567890",
        }
        
        success = track_rejected_lead(
            campaign_id=test_campaign,
            source_data=source_data,
            rejection_reason=f"Duplicate of lead #{test_lead}",
            rejection_category="DUPLICATE",
            duplicate_of_lead_id=test_lead,
            scrape_job_id=None,
        )
        
        assert success is True
        
        # Verify it was recorded
        was_rejected, reason = was_lead_rejected(test_campaign, source_data)
        assert was_rejected is True
        assert "Duplicate" in reason

    def test_track_rejected_lead_invalid_contact(self, test_campaign):
        """Track a lead as invalid contact rejection."""
        source_data = {
            "business_name": "Bad Contact Corp",
            "email": "not-an-email",
            "phone": "",
            "address": "123 Main St",
            "place_id": "",
        }
        
        success = track_rejected_lead(
            campaign_id=test_campaign,
            source_data=source_data,
            rejection_reason="Invalid or missing contact information",
            rejection_category="INVALID_CONTACT",
            invalid_email="not-an-email",
            invalid_phone="",
            scrape_job_id=None,
        )
        
        assert success is True
        
        was_rejected, reason = was_lead_rejected(test_campaign, source_data)
        assert was_rejected is True
        assert "Invalid" in reason

    def test_no_duplicate_rejection_tracking(self, test_campaign):
        """Same rejection is not tracked twice (idempotent)."""
        source_data = {
            "business_name": "Test Corp",
            "email": "test@test.com",
            "phone": "555-9999",
            "address": "1 Test Way",
            "place_id": "ChIJtest123",
        }
        
        # First time
        success1 = track_rejected_lead(
            campaign_id=test_campaign,
            source_data=source_data,
            rejection_reason="Test rejection",
            rejection_category="TEST",
        )
        assert success1 is True
        
        # Second time - should be idempotent
        success2 = track_rejected_lead(
            campaign_id=test_campaign,
            source_data=source_data,
            rejection_reason="Test rejection",
            rejection_category="TEST",
        )
        assert success2 is False  # Already rejected


class TestPipelineIntegration:
    """Test integration with runner.py pipeline."""

    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    def test_save_page_calls_duplicate_detection(self, mock_scrape, test_campaign):
        """save_page() should call detect_duplicate_comprehensive() before insertion."""
        from backend.core.runner import _execute_scrape_job
        from backend.services_tracking.lead_quality import validate_lead_contact

        # Create initial lead to detect as duplicate
        with Session() as s:
            initial_lead = Lead(
                campaign_id=test_campaign,
                business_name="Tech Solutions Inc",
                category="IT Services",
                email="info@techsol.com",
                phone="555-2000",
                website="https://techsol.com",
                address="100 Tech Blvd, Silicon Valley",
                rating=4.8,
                reviews=25,
                place_id="ChIJ_tech_123",
                source="google_maps",
                status="NEW",
            )
            s.add(initial_lead)
            s.commit()
            initial_lead_id = initial_lead.id

        # Setup mock to return same lead as duplicate
        def mock_scrape_function(query, limit, on_page, should_stop=None):
            # Simulate scraping and finding the same lead again
            batch = [{
                "business_name": "Tech Solutions Inc",
                "category": "IT Services",
                "email": "info@techsol.com",
                "phone": "555-2000",
                "website": "https://techsol.com",
                "address": "100 Tech Blvd, Silicon Valley",
                "rating": 4.8,
                "reviews": 25,
                "place_id": "ChIJ_tech_123",
            }]
            on_page(batch)
            return batch

        mock_scrape.side_effect = mock_scrape_function

        # Create a scrape job
        with Session() as s:
            job = ScrapeJob(
                campaign_id=test_campaign,
                query="tech solutions silicon valley",
                target_count=5,
                status="queued",
            )
            s.add(job)
            s.commit()
            job_id = job.id

        # Execute the job
        _execute_scrape_job(job_id)

        # Verify: job should complete successfully
        with Session() as s:
            job = s.get(ScrapeJob, job_id)
            assert job is not None
            assert job.status == "completed"
            assert job.found_count == 1
            assert job.saved_count == 0  # Duplicate not saved
            assert job.skipped_count == 1  # Skipped as duplicate

        # Verify: rejection was tracked
        with Session() as s:
            rejections = s.query(RejectedLead).filter(
                RejectedLead.campaign_id == test_campaign,
                RejectedLead.duplicate_of_lead_id == initial_lead_id,
            ).all()
            assert len(rejections) > 0
            assert rejections[0].rejection_category == "DUPLICATE"

    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    def test_save_page_detects_duplicate_by_multiple_signals(self, mock_scrape, test_campaign):
        """save_page() should detect duplicates using all signals: place_id, name+address, etc."""
        from backend.core.runner import _execute_scrape_job

        # Create initial lead
        with Session() as s:
            initial_lead = Lead(
                campaign_id=test_campaign,
                business_name="Marketing Pro Agency",
                category="Marketing",
                email="hello@marketpro.com",
                phone="555-3000",
                website="https://marketpro.com",
                address="200 Marketing Way, Ad City",
                rating=4.6,
                reviews=15,
                place_id="ChIJ_market_456",
                source="google_maps",
                status="NEW",
            )
            s.add(initial_lead)
            s.commit()

        # Scrape returns lead with slightly different data but same signals
        def mock_scrape_function(query, limit, on_page, should_stop=None):
            # Same business but different capitalization/formatting
            batch = [{
                "business_name": "MARKETING PRO AGENCY",  # Different case
                "category": "Marketing",
                "email": "HELLO@MARKETPRO.COM",  # Different case
                "phone": "555-3000",  # Same phone
                "website": "https://www.marketpro.com",  # www prefix variation
                "address": "200 Marketing Way, Ad City",
                "rating": 4.6,
                "reviews": 15,
                "place_id": "ChIJ_market_456",  # Same place ID
            }]
            on_page(batch)
            return batch

        mock_scrape.side_effect = mock_scrape_function

        with Session() as s:
            job = ScrapeJob(
                campaign_id=test_campaign,
                query="marketing agency",
                target_count=5,
                status="queued",
            )
            s.add(job)
            s.commit()
            job_id = job.id

        _execute_scrape_job(job_id)

        with Session() as s:
            job = s.get(ScrapeJob, job_id)
            assert job.status == "completed"
            assert job.saved_count == 0  # Detected as duplicate
            assert job.skipped_count == 1

    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    def test_repeated_scraping_prevents_duplicates(self, mock_scrape, test_campaign):
        """Repeated scraping of same query should not create duplicate leads."""
        from backend.core.runner import _execute_scrape_job

        leads_data = [
            {
                "business_name": "Coffee Shop A",
                "category": "Food & Beverage",
                "email": "a@coffee.com",
                "phone": "555-4001",
                "website": "https://coffeea.com",
                "address": "1 Coffee Ln",
                "rating": 4.2,
                "reviews": 30,
                "place_id": "ChIJ_coffee_1",
            },
            {
                "business_name": "Coffee Shop B",
                "category": "Food & Beverage",
                "email": "b@coffee.com",
                "phone": "555-4002",
                "website": "https://coffeeb.com",
                "address": "2 Coffee Ln",
                "rating": 4.3,
                "reviews": 25,
                "place_id": "ChIJ_coffee_2",
            },
        ]

        def mock_scrape_function(query, limit, on_page, should_stop=None):
            on_page(leads_data)
            return leads_data

        mock_scrape.side_effect = mock_scrape_function

        # First scrape
        with Session() as s:
            job1 = ScrapeJob(
                campaign_id=test_campaign,
                query="coffee shops",
                target_count=5,
                status="queued",
            )
            s.add(job1)
            s.commit()
            job1_id = job1.id

        _execute_scrape_job(job1_id)

        with Session() as s:
            leads_after_1 = s.query(Lead).filter(Lead.campaign_id == test_campaign).count()
            assert leads_after_1 == 2  # Both leads saved

        # Second scrape (simulating replay)
        with Session() as s:
            job2 = ScrapeJob(
                campaign_id=test_campaign,
                query="coffee shops",
                target_count=5,
                status="queued",
            )
            s.add(job2)
            s.commit()
            job2_id = job2.id

        _execute_scrape_job(job2_id)

        with Session() as s:
            leads_after_2 = s.query(Lead).filter(Lead.campaign_id == test_campaign).count()
            assert leads_after_2 == 2  # Still 2 leads (duplicates not created)

            job2 = s.get(ScrapeJob, job2_id)
            assert job2.saved_count == 0
            assert job2.skipped_count == 2  # Both detected as duplicates

    def test_concurrent_scraping_safe(self, test_campaign):
        """Safe session handling prevents nested session issues during concurrent scraping."""
        from backend.core.runner import _execute_scrape_job
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import MagicMock, patch

        jobs_created = []

        # Create multiple scrape jobs
        with Session() as s:
            for i in range(3):
                job = ScrapeJob(
                    campaign_id=test_campaign,
                    query=f"query {i}",
                    target_count=5,
                    status="queued",
                )
                s.add(job)
                s.commit()
                jobs_created.append(job.id)

        # Mock scrape to return different leads for each job
        def mock_scrape_factory(job_id):
            def mock_scrape(query, limit, on_page, should_stop=None):
                batch = [{
                    "business_name": f"Business {job_id}",
                    "category": "Test",
                    "email": f"contact{job_id}@test.com",
                    "phone": f"555-{5000 + job_id}",
                    "website": f"https://business{job_id}.com",
                    "address": f"{job_id} Test St",
                    "rating": 4.0,
                    "reviews": 10,
                    "place_id": f"ChIJ_job_{job_id}",
                }]
                on_page(batch)
                return batch
            return mock_scrape

        with patch("backend.scrapers.scraper_manager.scrape_google_maps_serper") as mock_scrape:
            # Execute jobs concurrently
            with ThreadPoolExecutor(max_workers=3) as executor:
                futures = []
                for job_id in jobs_created:
                    mock_scrape.side_effect = mock_scrape_factory(job_id)
                    futures.append(executor.submit(_execute_scrape_job, job_id))

                # Wait for all to complete
                for future in futures:
                    future.result()

        # Verify all jobs completed successfully without nested session errors
        with Session() as s:
            completed_jobs = s.query(ScrapeJob).filter(
                ScrapeJob.id.in_(jobs_created)
            ).all()
            assert len(completed_jobs) == 3
            for job in completed_jobs:
                assert job.status == "completed"
                assert job.error == ""
                assert job.saved_count >= 0


class TestEdgeCases:
    """Test edge cases and error conditions."""

    def test_empty_values_handled_safely(self, test_campaign):
        """Empty/None values should not cause errors."""
        with Session() as s:
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                place_id="",
                business_name="",
                address="",
                email="",
                phone="",
                website="",
                session=s,
            )
        
        assert dup is None
        assert signal == ""

    def test_normalization_works(self, test_campaign, test_lead):
        """Email and phone normalization should work."""
        with Session() as s:
            # Try with different formatting
            dup, signal = detect_duplicate_comprehensive(
                campaign_id=test_campaign,
                business_name="Acme Corp",
                address="123 Main St, Test City",
                email="  CONTACT@ACME.COM  ",  # Spaces and caps
                phone="(555) 123-4",  # Different format
                session=s,
            )
        
        assert dup is not None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
