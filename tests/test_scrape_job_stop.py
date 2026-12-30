import threading
import time
from uuid import uuid4
from unittest.mock import patch

from backend.core.db import Campaign, ScrapeJob, Session
from backend.core import runner
from backend.core.runner import _execute_scrape_job, stop_scrape_job


def _queued_job() -> int:
    with Session() as session:
        campaign = Campaign(name=f"Stop test {uuid4().hex}", category="Clinic", location="Pune")
        session.add(campaign)
        session.flush()
        job = ScrapeJob(campaign_id=campaign.id, query="clinic", target_count=5, status="queued")
        session.add(job)
        session.commit()
        return job.id


def _job_snapshot(job_id: int):
    with Session() as session:
        job = session.get(ScrapeJob, job_id)
        return job.status, job.found_count, job.saved_count, job.skipped_count


def test_running_scrape_stops_independently_and_preserves_saved_leads():
    job_id = _queued_job()
    entered = threading.Event()
    lead = {
        "business_name": "Saved Before Stop Clinic",
        "category": "Clinic",
        "email": "contact@clinic.test",
        "phone": "+14155552671",
        "website": "https://clinic.test",
        "address": "1 Main Road",
        "rating": 4.2,
        "reviews": 10,
        "place_id": "stop-preserve-1",
    }

    def fake_discovery(*, on_page, should_stop, **kwargs):
        on_page([lead])
        entered.set()
        deadline = time.monotonic() + 3
        while not should_stop() and time.monotonic() < deadline:
            time.sleep(0.01)
        return [lead], None

    worker = threading.Thread(target=_execute_scrape_job, args=(job_id,))
    with patch("backend.scrapers.scraper_manager.run_discovery", side_effect=fake_discovery):
        worker.start()
        assert entered.wait(3)
        ok, _ = stop_scrape_job(job_id)
        assert ok
        worker.join(3)

    assert not worker.is_alive()
    assert _job_snapshot(job_id) == ("stopped", 1, 1, 0)


def test_concurrent_scrape_jobs_have_independent_stop_signals():
    first_id = _queued_job()
    second_id = _queued_job()
    entered = {"clinic": threading.Event(), "dentist": threading.Event()}
    allow_second_finish = threading.Event()

    def fake_discovery(*, query, should_stop, **kwargs):
        entered[query].set()
        deadline = time.monotonic() + 3
        if query == "clinic":
            while not should_stop() and time.monotonic() < deadline:
                time.sleep(0.01)
        else:
            while not allow_second_finish.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
        return [], None

    with Session() as session:
        session.get(ScrapeJob, first_id).query = "clinic"
        session.get(ScrapeJob, second_id).query = "dentist"
        session.commit()

    first = threading.Thread(target=_execute_scrape_job, args=(first_id,))
    second = threading.Thread(target=_execute_scrape_job, args=(second_id,))
    with patch("backend.scrapers.scraper_manager.run_discovery", side_effect=fake_discovery):
        first.start()
        second.start()
        assert entered["clinic"].wait(3)
        assert entered["dentist"].wait(3)
        assert stop_scrape_job(first_id)[0]
        first.join(3)
        allow_second_finish.set()
        second.join(3)

    assert not first.is_alive() and not second.is_alive()
    assert _job_snapshot(first_id)[0] == "stopped"
    assert _job_snapshot(second_id)[0] == "completed"


def test_queued_scrape_can_be_stopped_without_dispatch():
    job_id = _queued_job()
    assert stop_scrape_job(job_id)[0]
    assert _job_snapshot(job_id)[0] == "stopped"


def test_launch_persists_selected_source_on_each_job():
    with Session() as session:
        campaigns = [Campaign(name=f"Source job {uuid4().hex}") for _ in range(2)]
        session.add_all(campaigns)
        session.commit()
        campaign_ids = [campaign.id for campaign in campaigns]

    with patch.object(runner._scrape_executor, "submit") as submit:
        launched, skipped = runner.launch_scrape_jobs(
            [(campaign_ids[0], "clinic", 4), (campaign_ids[1], "dentist", 6)],
            source="google_maps_browser",
        )
    assert len(launched) == 2 and not skipped
    assert submit.call_count == 2
    with Session() as session:
        jobs = session.query(ScrapeJob).filter(ScrapeJob.id.in_(launched)).all()
        assert {job.scraper_source for job in jobs} == {"google_maps_browser"}
