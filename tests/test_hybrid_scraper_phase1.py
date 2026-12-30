"""
Phase 1: Serper Scraper Modularization Tests

Verifies that the existing Serper implementation has been successfully
modularized into backend/scrapers/serper_scraper.py while maintaining
backward compatibility through the services.py wrapper.
"""

import os
from unittest.mock import Mock, patch, MagicMock
import json

import pytest
import requests

from backend.scrapers.serper_scraper import (
    scrape_google_maps_serper,
    SerperTransientError,
    SerperAuthenticationError,
    SerperRequestError,
    SerperScraperError,
    _parse_place,
)
from backend.services.services import scrape_google_maps  # Backward-compatible wrapper


class TestParsePlace:
    """Test the _parse_place helper function."""
    
    def test_parse_valid_place(self):
        """Parse a complete place record."""
        place = {
            "title": "ABC Dental Clinic",
            "address": "123 Main St, Noida",
            "phoneNumber": "+91-9876543210",
            "website": "https://abcdental.com",
            "type": "Dental Clinic",
            "placeId": "ChIJ_place_id_123",
            "rating": 4.5,
            "ratingCount": 42,
        }
        result = _parse_place(place)
        assert result is not None
        assert result["business_name"] == "ABC Dental Clinic"
        assert result["address"] == "123 Main St, Noida"
        assert result["phone"] == "+91-9876543210"
        assert result["website"] == "https://abcdental.com"
        assert result["category"] == "Dental Clinic"
        assert result["place_id"] == "ChIJ_place_id_123"
        assert result["rating"] == 4.5
        assert result["reviews"] == 42
        assert result["source"] == "serper"
    
    def test_parse_missing_fields(self):
        """Parse place with missing optional fields."""
        place = {
            "title": "Simple Business",
            "address": "Street Address",
        }
        result = _parse_place(place)
        assert result is not None
        assert result["business_name"] == "Simple Business"
        assert result["phone"] == ""
        assert result["website"] == ""
        assert result["rating"] == 0.0
        assert result["reviews"] == 0
        assert result["place_id"] == ""
    
    def test_parse_no_name_returns_none(self):
        """Place without name returns None."""
        place = {
            "title": "",
            "address": "Some Address",
        }
        result = _parse_place(place)
        assert result is None
    
    def test_parse_fallback_to_cid(self):
        """Use cid when placeId is missing."""
        place = {
            "title": "Business",
            "cid": "12345",
        }
        result = _parse_place(place)
        assert result["place_id"] == "12345"


class TestSerperScraperExceptions:
    """Test Serper-specific exceptions."""
    
    def test_exception_hierarchy(self):
        """Verify exception inheritance."""
        assert issubclass(SerperTransientError, SerperScraperError)
        assert issubclass(SerperAuthenticationError, SerperScraperError)
        assert issubclass(SerperRequestError, SerperScraperError)


class TestSerperScraperValidation:
    """Test input validation."""
    
    def test_missing_api_key(self):
        """Missing SERPER_API_KEY raises SerperAuthenticationError."""
        with patch.dict(os.environ, {"SERPER_API_KEY": ""}):
            with pytest.raises(SerperAuthenticationError):
                scrape_google_maps_serper("test query")
    
    def test_empty_query(self):
        """Empty query raises SerperRequestError."""
        with patch.dict(os.environ, {"SERPER_API_KEY": "test_key"}):
            with pytest.raises(SerperRequestError):
                scrape_google_maps_serper("")
    
    def test_invalid_limit(self):
        """Invalid limit raises SerperRequestError."""
        with patch.dict(os.environ, {"SERPER_API_KEY": "test_key"}):
            with pytest.raises(SerperRequestError):
                scrape_google_maps_serper("test", limit=0)


class TestSerperScraperHTTPErrors:
    """Test HTTP error handling."""
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_http_401_authentication_error(self, mock_post):
        """HTTP 401 raises SerperAuthenticationError."""
        mock_post.return_value = MagicMock(status_code=401, text="Unauthorized")
        with patch.dict(os.environ, {"SERPER_API_KEY": "bad_key"}):
            with pytest.raises(SerperAuthenticationError):
                scrape_google_maps_serper("test query")
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_http_403_authentication_error(self, mock_post):
        """HTTP 403 raises SerperAuthenticationError."""
        mock_post.return_value = MagicMock(status_code=403, text="Forbidden")
        with patch.dict(os.environ, {"SERPER_API_KEY": "no_access"}):
            with pytest.raises(SerperAuthenticationError):
                scrape_google_maps_serper("test query")
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_http_400_request_error(self, mock_post):
        """HTTP 400 raises SerperRequestError."""
        mock_post.return_value = MagicMock(status_code=400, text="Bad request")
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            with pytest.raises(SerperRequestError):
                scrape_google_maps_serper("invalid query!")
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_http_429_transient_error(self, mock_post):
        """HTTP 429 raises SerperTransientError."""
        mock_post.return_value = MagicMock(status_code=429, text="Rate limited")
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            with pytest.raises(SerperTransientError):
                scrape_google_maps_serper("test query")
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_http_500_transient_error(self, mock_post):
        """HTTP 500 raises SerperTransientError."""
        mock_post.return_value = MagicMock(status_code=500, text="Server error")
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            with pytest.raises(SerperTransientError):
                scrape_google_maps_serper("test query")
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_http_503_transient_error(self, mock_post):
        """HTTP 503 raises SerperTransientError."""
        mock_post.return_value = MagicMock(status_code=503, text="Service unavailable")
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            with pytest.raises(SerperTransientError):
                scrape_google_maps_serper("test query")

    @pytest.mark.parametrize("status", [502, 504])
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_gateway_and_timeout_server_errors_are_transient(self, mock_post, status):
        mock_post.return_value = MagicMock(status_code=status, text="private response body")
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            with pytest.raises(SerperTransientError, match=str(status)):
                scrape_google_maps_serper("test query")


class TestSerperScraperNetworkErrors:
    """Test network error handling."""
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_timeout_raises_transient_error(self, mock_post):
        """Timeout raises SerperTransientError."""
        mock_post.side_effect = requests.Timeout("Connection timeout")
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            with pytest.raises(SerperTransientError):
                scrape_google_maps_serper("test query")
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_connection_error_raises_transient_error(self, mock_post):
        """ConnectionError raises SerperTransientError."""
        mock_post.side_effect = requests.ConnectionError("Network unreachable")
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            with pytest.raises(SerperTransientError):
                scrape_google_maps_serper("test query")


class TestSerperScraperSuccessful:
    """Test successful scraping."""
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_successful_scrape_single_page(self, mock_post):
        """Successful scrape with single page of results."""
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "ll": "28.5355,77.3910",
            "places": [
                {
                    "title": "Dental Clinic A",
                    "address": "123 Main St",
                    "phoneNumber": "+91-123",
                    "website": "https://a.com",
                    "type": "Dental",
                    "placeId": "place_1",
                    "rating": 4.5,
                    "ratingCount": 10,
                },
                {
                    "title": "Dental Clinic B",
                    "address": "456 Oak St",
                    "phoneNumber": "+91-456",
                    "website": "https://b.com",
                    "placeId": "place_2",
                    "rating": 4.0,
                    "ratingCount": 5,
                },
            ]
        }
        mock_post.return_value = response
        
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            results = scrape_google_maps_serper("Dental Clinic in Noida", limit=20)
        
        assert len(results) == 2
        assert results[0]["business_name"] == "Dental Clinic A"
        assert results[1]["business_name"] == "Dental Clinic B"
        assert all(r["source"] == "serper" for r in results)
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_empty_response_no_fallback(self, mock_post):
        """Empty but valid response returns empty list."""
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"places": []}
        mock_post.return_value = response
        
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            results = scrape_google_maps_serper("Nonexistent place", limit=20)
        
        assert results == []
        # Should NOT raise an exception - this is a valid response

    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_stop_signal_is_checked_between_pages(self, mock_post):
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "ll": "coordinates",
            "places": [{"title": f"Place {index}", "placeId": f"p-{index}"} for index in range(20)],
        }
        mock_post.return_value = response
        stop = {"requested": False}

        def on_page(batch):
            stop["requested"] = True

        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            results = scrape_google_maps_serper(
                "test query", limit=40, on_page=on_page,
                should_stop=lambda: stop["requested"],
            )
        assert len(results) == 20
        assert mock_post.call_count == 1
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_on_page_callback_called(self, mock_post):
        """on_page callback is called with batches."""
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "ll": "28.5355,77.3910",
            "places": [
                {"title": f"Place {i}", "placeId": f"p_{i}"} for i in range(5)
            ]
        }
        mock_post.return_value = response
        
        callback = Mock()
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            results = scrape_google_maps_serper("test", limit=20, on_page=callback)
        
        assert len(results) == 5
        callback.assert_called_once()
        called_batch = callback.call_args[0][0]
        assert len(called_batch) == 5


class TestBackwardCompatibility:
    """Test that the old scrape_google_maps() wrapper still works."""
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_wrapper_delegates_to_serper_scraper(self, mock_post):
        """The old scrape_google_maps() delegates to new Serper module."""
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "ll": "28.5355,77.3910",
            "places": [
                {
                    "title": "Test Business",
                    "address": "Test Address",
                    "placeId": "test_place_1",
                }
            ]
        }
        mock_post.return_value = response
        
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            # Call the old wrapper function
            results = scrape_google_maps("test query", limit=20)
        
        assert len(results) == 1
        assert results[0]["business_name"] == "Test Business"
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_wrapper_handles_errors(self, mock_post):
        """Wrapper properly propagates errors from Serper module."""
        mock_post.return_value = MagicMock(status_code=429, text="Rate limited")
        
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            with pytest.raises(SerperTransientError):
                scrape_google_maps("test query")


class TestSerperDeduplication:
    """Test deduplication within a scrape job."""
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_duplicates_within_job_removed(self, mock_post):
        """Duplicate places (same place_id) are skipped."""
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "ll": "28.5355,77.3910",
            "places": [
                {
                    "title": "Business A",
                    "address": "Address A",
                    "placeId": "place_1",
                },
                {
                    "title": "Business A (duplicate)",
                    "address": "Address A",
                    "placeId": "place_1",  # Same place_id
                },
                {
                    "title": "Business B",
                    "address": "Address B",
                    "placeId": "place_2",
                },
            ]
        }
        mock_post.return_value = response
        
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            results = scrape_google_maps_serper("test", limit=20)
        
        # Should only have 2 unique places
        assert len(results) == 2
        assert results[0]["business_name"] == "Business A"
        assert results[1]["business_name"] == "Business B"


class TestSerperPagination:
    """Test multi-page pagination."""
    
    @patch("backend.scrapers.serper_scraper.requests.post")
    def test_pagination_continues_until_limit_reached(self, mock_post):
        """Pagination continues across multiple pages."""
        # First page
        response1 = MagicMock()
        response1.status_code = 200
        response1.json.return_value = {
            "ll": "28.5355,77.3910",
            "places": [
                {"title": f"Place {i}", "placeId": f"p_{i}"} for i in range(1, 21)
            ]
        }
        
        # Second page (but we stop after first page reaches limit)
        response2 = MagicMock()
        response2.status_code = 200
        response2.json.return_value = {
            "ll": "28.5355,77.3910",
            "places": [
                {"title": f"Place {i}", "placeId": f"p_{i}"} for i in range(21, 30)
            ]
        }
        
        mock_post.side_effect = [response1]
        
        with patch.dict(os.environ, {"SERPER_API_KEY": "valid_key"}):
            results = scrape_google_maps_serper("test", limit=20)
        
        # Should stop at 20 (limit)
        assert len(results) == 20


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
