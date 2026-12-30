import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.exc import IntegrityError

from backend.core.db import Campaign, Lead, Session
from backend.services.services import scrape_google_maps


def test_concurrent_place_id_insert_is_database_unique():
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"Lead uniqueness {suffix}")
        session.add(campaign)
        session.commit()
        campaign_id = campaign.id

    barrier = threading.Barrier(3)

    def insert():
        barrier.wait()
        try:
            with Session() as session:
                session.add(
                    Lead(
                        campaign_id=campaign_id,
                        business_name=f"Lead {suffix}",
                        address="1 Main Street",
                        place_id=f"place-{suffix}",
                    )
                )
                session.commit()
            return True
        except IntegrityError:
            return False

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(insert) for _ in range(2)]
            barrier.wait()
            results = [future.result(timeout=15) for future in futures]

        assert sum(results) == 1
        with Session() as session:
            assert (
                session.query(Lead)
                .filter_by(campaign_id=campaign_id, place_id=f"place-{suffix}")
                .count()
                == 1
            )
    finally:
        with Session() as session:
            session.query(Lead).filter_by(campaign_id=campaign_id).delete(
                synchronize_session=False
            )
            session.query(Campaign).filter_by(id=campaign_id).delete(
                synchronize_session=False
            )
            session.commit()


def test_concurrent_normalized_name_address_insert_is_unique():
    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"Name address uniqueness {suffix}")
        session.add(campaign)
        session.commit()
        campaign_id = campaign.id

    barrier = threading.Barrier(3)

    def insert(name, address):
        barrier.wait()
        try:
            with Session() as session:
                session.add(
                    Lead(
                        campaign_id=campaign_id,
                        business_name=name,
                        address=address,
                    )
                )
                session.commit()
            return True
        except IntegrityError:
            return False

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(insert, "Same Business", "1 Main Street"),
                executor.submit(insert, "  same business ", " 1 Main Street "),
            ]
            barrier.wait()
            results = [future.result(timeout=15) for future in futures]

        assert sum(results) == 1
        with Session() as session:
            assert session.query(Lead).filter_by(campaign_id=campaign_id).count() == 1
    finally:
        with Session() as session:
            session.query(Lead).filter_by(campaign_id=campaign_id).delete(
                synchronize_session=False
            )
            session.query(Campaign).filter_by(id=campaign_id).delete(
                synchronize_session=False
            )
            session.commit()


def test_scrape_target_above_one_hundred_is_not_clamped(monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", "dummy-mocked-key")
    requested_pages = []

    class MockResponse:
        status_code = 200

        def __init__(self, page):
            self.page = page

        def raise_for_status(self):
            return None

        def json(self):
            count = 1 if self.page == 6 else 20
            return {
                "ll": "@test" if self.page == 1 else "",
                "places": [
                    {
                        "title": f"Business {self.page}-{index}",
                        "address": f"{self.page}-{index} Main Street",
                        "placeId": f"place-{self.page}-{index}",
                    }
                    for index in range(count)
                ],
            }

    def mocked_post(url, *, headers, json, timeout):
        requested_pages.append(json["page"])
        return MockResponse(json["page"])

    monkeypatch.setattr("backend.services.services.requests.post", mocked_post)

    leads = scrape_google_maps("test query", limit=101)

    assert len(leads) == 101
    assert requested_pages == [1, 2, 3, 4, 5, 6]
