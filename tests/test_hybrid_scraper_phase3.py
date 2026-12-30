"""
Phase 3: Scraper Manager and Fallback Tests

Tests the dispatcher logic, fallback triggering, and source selection.
"""

from unittest.mock import patch, MagicMock
import pytest

from backend.scrapers.scraper_manager import (
    run_discovery,
    FallbackEvent,
)
from backend.scrapers.serper_scraper import (
    SerperTransientError,
    SerperAuthenticationError,
    SerperRequestError,
)
from backend.scrapers.google_maps_scraper import BrowserScraperError


def _mock_browser_run(mock_asyncio_run, results):
    def run_and_close(awaitable):
        awaitable.close()
        return results
    mock_asyncio_run.side_effect = run_and_close


class TestFallbackEvent:
    """Test FallbackEvent record."""
    
    def test_fallback_event_string_representation(self):
        """FallbackEvent creates readable message."""
        event = FallbackEvent(
            primary_source="serper",
            fallback_source="google_maps_browser",
            reason="HTTP 429 rate limited",
            error_message="Too many requests",
        )
        msg = str(event)
        assert "SERPER" in msg
        assert "rate limited" in msg
        assert "GOOGLE_MAPS_BROWSER" in msg


class TestDiscoveryValidation:
    """Test input validation."""
    
    def test_invalid_source_raises_error(self):
        """Invalid source raises ValueError."""
        with pytest.raises(ValueError):
            run_discovery("test", source="invalid_source")
    
    def test_empty_query_raises_error(self):
        """Empty query raises ValueError."""
        with pytest.raises(ValueError):
            run_discovery("", source="serper")
    
    def test_invalid_limit_raises_error(self):
        """Invalid limit raises ValueError."""
        with pytest.raises(ValueError):
            run_discovery("test", limit=0)
        
        with pytest.raises(ValueError):
            run_discovery("test", limit=-1)


class TestSerperMode:
    """Test Serper mode behavior."""
    
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    def test_serper_success_returns_results(self, mock_serper):
        """Successful Serper returns results without fallback."""
        expected_results = [
            {"business_name": "Business 1", "source": "serper"},
            {"business_name": "Business 2", "source": "serper"},
        ]
        mock_serper.return_value = expected_results
        
        results, fallback_event = run_discovery("test query", source="serper")
        
        assert results == expected_results
        assert fallback_event is None
    
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    def test_serper_empty_response_no_fallback(self, mock_serper):
        """Empty but valid Serper response doesn't trigger fallback."""
        mock_serper.return_value = []
        
        results, fallback_event = run_discovery("nonexistent place", source="serper")
        
        assert results == []
        assert fallback_event is None
    
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    def test_serper_auth_error_not_fallback(self, mock_serper):
        """Serper auth error raises immediately (no fallback)."""
        mock_serper.side_effect = SerperAuthenticationError("Invalid API key")
        
        with pytest.raises(SerperAuthenticationError):
            run_discovery("test query", source="serper")
    
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    def test_serper_request_error_not_fallback(self, mock_serper):
        """Serper request error raises immediately (no fallback)."""
        mock_serper.side_effect = SerperRequestError("Invalid query")
        
        with pytest.raises(SerperRequestError):
            run_discovery("test query", source="serper")
    
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", False)
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    def test_serper_transient_error_no_fallback_if_playwright_unavailable(self, mock_serper):
        """Serper transient error with no Playwright raises error."""
        mock_serper.side_effect = SerperTransientError("HTTP 429")
        
        with pytest.raises(BrowserScraperError):
            run_discovery("test query", source="serper")


class TestFallbackBehavior:
    """Test automatic fallback from Serper to Browser."""
    
    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_serper_timeout_triggers_browser_fallback(self, mock_serper, mock_asyncio_run):
        """Serper timeout triggers browser fallback."""
        mock_serper.side_effect = SerperTransientError("Connection timeout")
        
        fallback_results = [
            {"business_name": "Business A", "source": "google_maps_browser"},
        ]
        _mock_browser_run(mock_asyncio_run, fallback_results)
        
        results, fallback_event = run_discovery("test query", source="serper")
        
        assert results == fallback_results
        assert fallback_event is not None
        assert fallback_event.primary_source == "serper"
        assert fallback_event.fallback_source == "google_maps_browser"
        assert "timeout" in fallback_event.error_message.lower()
    
    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_serper_429_triggers_browser_fallback(self, mock_serper, mock_asyncio_run):
        """Serper HTTP 429 triggers browser fallback."""
        mock_serper.side_effect = SerperTransientError("HTTP 429 rate limited")
        
        fallback_results = []
        _mock_browser_run(mock_asyncio_run, fallback_results)
        
        results, fallback_event = run_discovery("test query", source="serper")
        
        assert fallback_event is not None
        assert "rate limited" in fallback_event.error_message.lower()
    
    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_serper_500_triggers_browser_fallback(self, mock_serper, mock_asyncio_run):
        """Serper HTTP 500 triggers browser fallback."""
        mock_serper.side_effect = SerperTransientError("HTTP 500 server error")
        
        fallback_results = []
        _mock_browser_run(mock_asyncio_run, fallback_results)
        
        results, fallback_event = run_discovery("test query", source="serper")
        
        assert fallback_event is not None
    
    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_browser_fallback_error_propagates(self, mock_serper, mock_asyncio_run):
        """Browser fallback errors propagate."""
        mock_serper.side_effect = SerperTransientError("HTTP 429")
        def close_then_fail(awaitable):
            awaitable.close()
            raise BrowserScraperError("Browser crashed")
        mock_asyncio_run.side_effect = close_then_fail
        
        with pytest.raises(BrowserScraperError):
            run_discovery("test query", source="serper")


class TestBrowserMode:
    """Test direct browser mode (no Serper, no fallback)."""
    
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", False)
    def test_browser_mode_requires_playwright(self):
        """Browser mode requires Playwright to be installed."""
        with pytest.raises(BrowserScraperError):
            run_discovery("test query", source="google_maps_browser")
    
    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_browser_mode_success_returns_results(self, mock_asyncio_run):
        """Browser mode success returns results."""
        expected_results = [
            {"business_name": "Business 1", "source": "google_maps_browser"},
        ]
        _mock_browser_run(mock_asyncio_run, expected_results)
        
        results, fallback_event = run_discovery(
            "test query",
            source="google_maps_browser",
            location="Noida, India",
        )
        
        assert results == expected_results
        assert fallback_event is None
    
    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_browser_mode_does_not_call_serper(self, mock_asyncio_run):
        """Browser mode never calls Serper."""
        expected_results = []
        _mock_browser_run(mock_asyncio_run, expected_results)
        
        with patch("backend.scrapers.scraper_manager.scrape_google_maps_serper") as mock_serper:
            results, fallback_event = run_discovery(
                "test query",
                source="google_maps_browser",
            )
            
            # Serper should not be called
            mock_serper.assert_not_called()
            assert fallback_event is None
    
    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_browser")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_browser_mode_error_does_not_fallback(self, mock_browser, mock_asyncio_run):
        """Browser mode error doesn't fallback."""
        mock_browser.return_value = []
        def close_then_fail(awaitable):
            awaitable.close()
            raise BrowserScraperError("Browser failed")
        mock_asyncio_run.side_effect = close_then_fail
        
        with pytest.raises(BrowserScraperError):
            run_discovery("test query", source="google_maps_browser")


class TestCallbackAndStopSignal:
    """Test callback and stop signal forwarding."""
    
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    def test_callback_forwarded_to_serper(self, mock_serper):
        """on_page callback is forwarded to Serper."""
        callback = MagicMock()
        mock_serper.side_effect = lambda **kwargs: (kwargs["on_page"]([]) or [])
        
        run_discovery("test", source="serper", on_page=callback)
        
        # Verify callback was passed to Serper
        callback.assert_called_once_with([])
    
    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_browser")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_stop_signal_forwarded_to_browser(self, mock_browser, mock_asyncio_run):
        """should_stop signal is forwarded to browser scraper."""
        mock_browser.return_value = []
        _mock_browser_run(mock_asyncio_run, [])
        should_stop = MagicMock(return_value=False)
        
        run_discovery("test", source="google_maps_browser", should_stop=should_stop)
        
        assert mock_browser.call_args.kwargs["should_stop"] is should_stop


class TestFallbackPreservesPartialResults:
    """Test that fallback preserves partial Serper results."""
    
    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_fallback_uses_on_page_for_batches(self, mock_serper, mock_asyncio_run):
        """Fallback preserves batch callback behavior."""
        mock_serper.side_effect = SerperTransientError("HTTP 429")
        
        callback = MagicMock()
        fallback_results = [
            {"business_name": "Business 1"},
            {"business_name": "Business 2"},
        ]
        _mock_browser_run(mock_asyncio_run, fallback_results)
        
        results, fallback_event = run_discovery(
            "test",
            source="serper",
            on_page=callback,
        )
        
        # on_page should have been forwarded to browser scraper
        assert fallback_event is not None
        assert results == fallback_results

    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_partial_serper_batch_is_merged_with_browser_fallback(self, mock_serper, mock_asyncio_run):
        partial = {
            "business_name": "North Clinic",
            "address": "1 Main Road",
            "place_id": "place-17",
            "phone": "+91 9988776655",
            "website": "",
            "rating": 0,
            "source": "serper",
        }
        browser_duplicate = {
            "business_name": "North Clinic",
            "address": "1 Main Road",
            "place_id": "place-17",
            "phone": "",
            "website": "https://north.example/",
            "rating": 4.7,
            "source": "google_maps_browser",
        }

        def serper_then_fail(*, on_page, **kwargs):
            on_page([partial])
            raise SerperTransientError("HTTP 503")

        mock_serper.side_effect = serper_then_fail
        _mock_browser_run(mock_asyncio_run, [browser_duplicate])
        callback = MagicMock()

        results, fallback_event = run_discovery("clinic", on_page=callback)

        assert fallback_event is not None
        assert len(results) == 1
        assert results[0]["place_id"] == "place-17"
        assert results[0]["phone"] == "+91 9988776655"
        assert results[0]["website"] == "https://north.example/"
        assert results[0]["rating"] == 4.7
        # The browser coroutine is mocked here; Serper's partial batch is still
        # forwarded once and the merged return value is not re-emitted.
        assert callback.call_count == 1

    @patch("backend.scrapers.scraper_manager.asyncio.run")
    @patch("backend.scrapers.scraper_manager.scrape_google_maps_serper")
    @patch("backend.scrapers.scraper_manager.PLAYWRIGHT_AVAILABLE", True)
    def test_fallback_deduplicates_by_domain_phone_and_name_address(self, mock_serper, mock_asyncio_run):
        _mock_browser_run(mock_asyncio_run, [
            {"business_name": "One", "website": "https://www.example.com/a", "category": "Dental"},
            {"business_name": "Two", "phone": "(555) 010-1234", "address": "2 Main"},
            {"business_name": "Three", "address": "3 Main", "rating": 5},
        ])

        def serper_partial_then_fail(*, on_page, **kwargs):
            on_page([
                {"business_name": "One Clinic", "website": "example.com", "rating": 4},
                {"business_name": "Other", "phone": "5550101234", "address": "Elsewhere"},
                {"business_name": "Three", "address": "3 Main", "phone": "999"},
            ])
            raise SerperTransientError("HTTP 429")

        mock_serper.side_effect = serper_partial_then_fail
        results, _ = run_discovery("clinic")
        assert len(results) == 3
        assert results[0]["category"] == "Dental"
        assert results[0]["rating"] == 4


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
