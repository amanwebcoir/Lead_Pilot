import os
from unittest.mock import patch
from uuid import uuid4
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from app import app
from backend.core.db import Campaign, Session


def _campaign_id() -> int:
    with Session() as session:
        campaign = Campaign(name=f"Scraper source test {uuid4().hex}", category="Clinic", location="Pune")
        session.add(campaign)
        session.commit()
        return campaign.id


def test_sources_page_exposes_both_scraper_choices():
    _campaign_id()
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.get("/sources")
    assert response.status_code == 200
    assert 'value="serper"' in response.text
    assert 'value="google_maps_browser"' in response.text


def test_browser_source_is_passed_to_multi_campaign_worker():
    campaign_id = _campaign_id()
    with TestClient(app, base_url="http://127.0.0.1", follow_redirects=False) as client, patch("app.launch_scrape_jobs", return_value=([101], [])) as launch:
        response = client.post(
            "/sources/scrape",
            data={"campaign_ids": str(campaign_id), "target_count": "12", "source": "google_maps_browser"},
        )
    assert response.status_code == 303
    launch.assert_called_once()
    assert launch.call_args.kwargs["source"] == "google_maps_browser"


def test_serper_source_is_passed_to_multi_campaign_worker():
    campaign_id = _campaign_id()
    with patch.dict(os.environ, {"SERPER_API_KEY": "test-key"}):
        with TestClient(app, base_url="http://127.0.0.1", follow_redirects=False) as client, patch("app.launch_scrape_jobs", return_value=([102], [])) as launch:
            response = client.post(
                "/sources/scrape",
                data={"campaign_ids": str(campaign_id), "target_count": "12", "source": "serper"},
            )
    assert response.status_code == 303
    launch.assert_called_once()
    assert launch.call_args.kwargs["source"] == "serper"


def test_invalid_source_is_rejected_without_launching_jobs():
    campaign_id = _campaign_id()
    with TestClient(app, base_url="http://127.0.0.1", follow_redirects=False) as client, patch("app.launch_scrape_jobs") as launch:
        response = client.post(
            "/sources/scrape",
            data={"campaign_ids": str(campaign_id), "target_count": "12", "source": "other"},
        )
    assert response.status_code == 303
    message = parse_qs(urlsplit(response.headers["location"]).query)["error"][0]
    assert "Unsupported scraper source" in message
    launch.assert_not_called()


def test_single_campaign_launch_passes_browser_source():
    campaign_id = _campaign_id()
    with TestClient(app, base_url="http://127.0.0.1", follow_redirects=False) as client, patch("app.launch_scrape_jobs", return_value=([103], [])) as launch:
        response = client.post(f"/campaigns/{campaign_id}/run", data={"target_count": "5", "source": "google_maps_browser"})
    assert response.status_code == 303
    assert launch.call_args.kwargs["source"] == "google_maps_browser"
