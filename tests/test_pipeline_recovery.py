import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from backend.core import runner
from backend.core.db import Base, Campaign, Lead, PipelineJob, ScrapeJob, Session, engine

Base.metadata.create_all(engine)


@pytest.fixture
def recovery_records():
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"Recovery Campaign {suffix}")
        session.add(campaign)
        session.flush()
        completed_lead = Lead(
            campaign_id=campaign.id,
            business_name=f"Existing Lead {suffix}",
            place_id=f"place-existing-{suffix}",
            address="Main Street",
        )
        remaining_lead = Lead(
            campaign_id=campaign.id,
            business_name=f"Remaining Lead {suffix}",
            website="",
        )
        session.add_all([completed_lead, remaining_lead])
        session.flush()

        scrape = ScrapeJob(
            campaign_id=campaign.id,
            query="test query",
            target_count=5,
            status="running",
            found_count=1,
            saved_count=1,
            progress_json=json.dumps([f"pid:{completed_lead.place_id}"]),
        )
        pipeline = PipelineJob(
            campaign_id=campaign.id,
            mode="outreach",
            status="running",
            total_count=2,
            done_count=1,
            success_count=1,
            lead_ids_json=json.dumps([completed_lead.id, remaining_lead.id]),
            completed_ids_json=json.dumps([completed_lead.id]),
        )
        session.add_all([scrape, pipeline])
        session.commit()
        record_ids = {
            "campaign": campaign.id,
            "completed_lead": completed_lead.id,
            "remaining_lead": remaining_lead.id,
            "scrape": scrape.id,
            "pipeline": pipeline.id,
        }

    yield record_ids

    with Session() as session:
        for model, record_id in (
            (ScrapeJob, record_ids["scrape"]),
            (PipelineJob, record_ids["pipeline"]),
            (Lead, record_ids["completed_lead"]),
            (Lead, record_ids["remaining_lead"]),
            (Campaign, record_ids["campaign"]),
        ):
            record = session.get(model, record_id)
            if record:
                session.delete(record)
        session.commit()
    with runner._lock:
        runner._pipeline_signals.pop(record_ids["pipeline"], None)
        runner._active_pipeline_ids.discard(record_ids["pipeline"])


def test_scrape_recovery_preserves_completed_leads_and_dedupes_replayed_pages(
    recovery_records, monkeypatch
):
    scrape_id = recovery_records["scrape"]
    suffix = _campaign_suffix(recovery_records)
    with Session() as session:
        scrape = session.get(ScrapeJob, scrape_id)
        scrape.status = "queued"
        scrape.claimed_at = None
        scrape.claim_token = None
        session.commit()

    def fake_scrape(query, limit, on_page, should_stop=None):
        on_page(
            [
                {
                    "place_id": f"place-existing-{suffix}",
                    "business_name": f"Existing Lead {suffix}",
                    "address": "Main Street",
                    "category": "Test",
                    "phone": "",
                    "email": f"replayed-{suffix}@audit.test",
                    "website": "",
                    "rating": 0.0,
                    "reviews": 0,
                },
                {
                    "place_id": "recovery-new-place",
                    "business_name": "Recovered New Lead",
                    "address": "New Street",
                    "category": "Test",
                    "phone": "",
                    "email": f"recovered-{suffix}@audit.test",
                    "website": "",
                    "rating": 0.0,
                    "reviews": 0,
                },
            ]
        )
        return []

    monkeypatch.setattr("backend.scrapers.scraper_manager.scrape_google_maps_serper", fake_scrape)
    runner._execute_scrape_job(scrape_id)

    with Session() as session:
        scrape = session.get(ScrapeJob, scrape_id)
        leads = session.query(Lead).filter_by(campaign_id=recovery_records["campaign"]).all()
        assert scrape.status == "completed"
        assert scrape.saved_count == 2
        assert scrape.skipped_count == 1
        assert len(leads) == 3
        assert sum(lead.place_id == "recovery-new-place" for lead in leads) == 1


def _campaign_suffix(records):
    with Session() as session:
        lead = session.get(Lead, records["completed_lead"])
        return lead.business_name.removeprefix("Existing Lead ")


def test_expired_jobs_are_recovered_and_pipeline_resume_skips_completed_leads(
    recovery_records, monkeypatch
):
    with Session() as session:
        scrape = session.get(ScrapeJob, recovery_records["scrape"])
        scrape.claimed_at = runner._utcnow() - runner._SCRAPE_LOCK_TIMEOUT - timedelta(seconds=1)
        pipeline = session.get(PipelineJob, recovery_records["pipeline"])
        pipeline.claimed_at = (
            runner._utcnow() - runner._PIPELINE_LOCK_TIMEOUT - timedelta(seconds=1)
        )
        session.commit()

    runner.mark_stale_jobs_failed()

    with Session() as session:
        scrape = session.get(ScrapeJob, recovery_records["scrape"])
        pipeline = session.get(PipelineJob, recovery_records["pipeline"])
        completed_lead = session.get(Lead, recovery_records["completed_lead"])
        assert scrape.status == "queued"
        assert "Recovered" in scrape.error
        assert pipeline.status == "paused"
        assert json.loads(pipeline.completed_ids_json) == [recovery_records["completed_lead"]]
        assert completed_lead is not None

    submitted = []
    monkeypatch.setattr(
        runner._pipeline_executor,
        "submit",
        lambda function, job_id: submitted.append((function, job_id)),
    )
    ok, _ = runner.resume_pipeline_job(recovery_records["pipeline"])

    assert ok is True
    assert submitted == [(runner._execute_pipeline_job, recovery_records["pipeline"])]
    with Session() as session:
        pipeline = session.get(PipelineJob, recovery_records["pipeline"])
        assert pipeline.status == "queued"
        assert pipeline.claim_token is None


def test_concurrent_workers_cannot_process_the_same_scrape_job(recovery_records, monkeypatch):
    scrape_id = recovery_records["scrape"]
    with Session() as session:
        scrape = session.get(ScrapeJob, scrape_id)
        scrape.status = "queued"
        scrape.claimed_at = None
        scrape.claim_token = None
        session.commit()
    called = []
    started = threading.Event()
    finish = threading.Event()
    barrier = threading.Barrier(3)

    def fake_scrape(query, limit, on_page, should_stop=None):
        called.append(True)
        started.set()
        assert finish.wait(timeout=5)
        return []

    monkeypatch.setattr("backend.scrapers.scraper_manager.scrape_google_maps_serper", fake_scrape)

    def execute():
        barrier.wait()
        runner._execute_scrape_job(scrape_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(execute) for _ in range(2)]
        barrier.wait()
        assert started.wait(timeout=5)
        finish.set()
        for future in futures:
            future.result(timeout=10)

    assert len(called) == 1
    with Session() as session:
        assert session.get(ScrapeJob, scrape_id).status == "completed"


def test_concurrent_workers_cannot_process_the_same_pipeline_job(
    recovery_records, monkeypatch
):
    pipeline_id = recovery_records["pipeline"]
    with Session() as session:
        pipeline = session.get(PipelineJob, pipeline_id)
        pipeline.status = "queued"
        pipeline.claimed_at = None
        pipeline.claim_token = None
        session.commit()

    calls = []
    started = threading.Event()
    finish = threading.Event()
    barrier = threading.Barrier(3)

    def fake_process(lead_id, mode):
        calls.append(lead_id)
        started.set()
        assert finish.wait(timeout=5)
        return True, "Remaining lead", ""

    monkeypatch.setattr(runner, "_process_lead", fake_process)

    def execute():
        barrier.wait()
        runner._execute_pipeline_job(pipeline_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(execute) for _ in range(2)]
        barrier.wait()
        assert started.wait(timeout=5)
        finish.set()
        for future in futures:
            future.result(timeout=10)

    assert calls == [recovery_records["remaining_lead"]]
    with Session() as session:
        pipeline = session.get(PipelineJob, pipeline_id)
        assert pipeline.status == "completed"
        assert json.loads(pipeline.completed_ids_json) == [
            recovery_records["completed_lead"],
            recovery_records["remaining_lead"],
        ]
