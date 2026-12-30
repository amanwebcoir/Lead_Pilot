"""
Phase 2: Google Maps Playwright Browser Scraper Tests

Tests the browser automation scraper without actually launching a browser.
Uses mocks and fixtures to simulate Playwright behavior.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch, Mock
import pytest

from backend.scrapers.google_maps_scraper import (
    LISTING_SELECTOR,
    scrape_google_maps_browser,
    BrowserScraperError,
    GoogleMapsBlockedError,
    BrowserLaunchError,
    NavigationError,
    _normalize_phone,
    _extract_place_id_from_url,
    _sanitize_text,
    _extract_listing_details,
    _wait_for_listing_elements,
    PLAYWRIGHT_AVAILABLE,
)
from playwright.async_api import async_playwright


def _browser_mocks(listings=None):
    page = MagicMock()
    page.goto = AsyncMock()
    page.wait_for_selector = AsyncMock()
    page.query_selector_all = AsyncMock(return_value=listings or [])
    page.evaluate = AsyncMock()
    page.close = AsyncMock()
    page.set_default_navigation_timeout = MagicMock()
    page.set_default_timeout = MagicMock()
    context = MagicMock()
    context.new_page = AsyncMock(return_value=page)
    context.close = AsyncMock()
    browser = MagicMock()
    browser.new_context = AsyncMock(return_value=context)
    browser.close = AsyncMock()
    driver = MagicMock()
    driver.chromium.launch = AsyncMock(return_value=browser)
    driver.stop = AsyncMock()
    playwright = MagicMock()
    playwright.start = AsyncMock(return_value=driver)
    return playwright, driver, browser, context, page


class TestHelperFunctions:
    """Test utility functions in the browser scraper."""
    
    def test_normalize_phone_removes_extra_spaces(self):
        """Phone normalization removes extra spaces."""
        assert _normalize_phone("+91  9876  5432  10") == "+91 9876 5432 10"
        assert _normalize_phone("+91-9876543210") == "+91-9876543210"
        assert _normalize_phone("") == ""
    
    def test_extract_place_id_from_url(self):
        """Extract place ID from various URL formats."""
        # Format with place/name in URL
        url = "https://www.google.com/maps/place/ABC+Dental/@28.5,77.3,17z/data=!4m6!3m5!1s0x..."
        result = _extract_place_id_from_url(url)
        assert result == "ABC+Dental"
        
        # URL with encoded spaces
        url = "https://www.google.com/maps/place/Test%20Business/..."
        result = _extract_place_id_from_url(url)
        assert result  # Should extract something
        
        # Empty URL
        assert _extract_place_id_from_url("") == ""
        assert _extract_place_id_from_url(None) == ""
    
    def test_sanitize_text_cleans_whitespace(self):
        """Text sanitization removes extra whitespace."""
        assert _sanitize_text("  Test   Business  ") == "Test Business"
        assert _sanitize_text("") == ""
        assert _sanitize_text(None) == ""
    
    def test_sanitize_text_limits_length(self):
        """Text sanitization limits output length."""
        long_text = "A" * 600
        result = _sanitize_text(long_text)
        assert len(result) == 500


class TestBrowserScraperValidation:
    """Test input validation."""
    
    @pytest.mark.asyncio
    async def test_missing_query(self):
        """Missing query raises BrowserScraperError."""
        with pytest.raises(BrowserScraperError):
            await scrape_google_maps_browser("")
    
    @pytest.mark.asyncio
    async def test_invalid_limit(self):
        """Invalid limit raises BrowserScraperError."""
        with pytest.raises(BrowserScraperError):
            await scrape_google_maps_browser("test query", limit=0)
        
        with pytest.raises(BrowserScraperError):
            await scrape_google_maps_browser("test query", limit=-1)


class TestBrowserExecutionBoundsAndCleanup:
    @pytest.mark.asyncio
    async def test_success_closes_every_browser_resource(self):
        element = MagicMock()
        element.text_content = AsyncMock(return_value="Clinic listing")
        playwright, driver, browser, context, page = _browser_mocks([element])
        expected = {"business_name": "Clinic", "place_id": "p1"}
        with patch("backend.scrapers.google_maps_scraper.async_playwright", return_value=playwright), \
             patch("backend.scrapers.google_maps_scraper._extract_listing_details", new=AsyncMock(return_value=expected)):
            results = await scrape_google_maps_browser("clinic", limit=1)
        assert results == [expected]
        page.close.assert_awaited_once()
        context.close.assert_awaited_once()
        browser.close.assert_awaited_once()
        driver.stop.assert_awaited_once()


HTML_RESULT_FIXTURE = """
<main>
  <div role="feed">
    <div role="article" class="Nv2PK">
      <a class="hfpxzc" aria-label="Fixture Dental Clinic" href="https://www.google.com/maps/place/Fixture+Dental/@18,73,17z"></a>
      <div class="qBF1Pd fontHeadlineSmall">Fixture Dental Clinic</div>
      <div class="W4Efsd">
        <span role="img" aria-label="4.6 stars 1,234 reviews">
          <span class="MW4etd">4.6</span><span class="UsdlK">1,234 reviews</span>
        </span>
      </div>
      <div class="W4Efsd"><span>Dental clinic</span><span>12 North Road, Pune 411001</span></div>
      <a class="lcr4fd S9kvJb" aria-label="Website" href="https://fixture-dental.test">Website</a>
    </div>
  </div>
</main>
"""


class TestRenderedMapsSelectors:
    @pytest.mark.asyncio
    async def test_current_feed_and_card_selectors_are_detected(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content(HTML_RESULT_FIXTURE)
                cards = await _wait_for_listing_elements(page, navigation_status=200, timeout_ms=100)
                assert len(cards) == 1
                assert await page.locator(LISTING_SELECTOR).count() == 1
            finally:
                await page.close()
                await browser.close()

    @pytest.mark.asyncio
    async def test_observed_card_selectors_extract_fields_and_keep_phone_optional(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content(HTML_RESULT_FIXTURE)
                card = await page.query_selector(LISTING_SELECTOR)
                result = await _extract_listing_details(page, card)
                assert result == {
                    "business_name": "Fixture Dental Clinic",
                    "address": "12 North Road, Pune 411001",
                    "phone": "",
                    "website": "https://fixture-dental.test",
                    "rating": 4.6,
                    "reviews": 1234,
                    "place_id": "Fixture+Dental",
                    "category": "",
                    "source": "google_maps_browser",
                }
            finally:
                await page.close()
                await browser.close()

    @pytest.mark.asyncio
    async def test_missing_optional_fields_do_not_discard_listing(self):
        html = '<div role="feed"><div role="article"><div class="qBF1Pd">Minimal Clinic</div></div></div>'
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content(html)
                result = await _extract_listing_details(page, await page.query_selector(LISTING_SELECTOR))
                assert result["business_name"] == "Minimal Clinic"
                assert result["address"] == result["phone"] == result["website"] == ""
                assert result["rating"] == result["reviews"] == 0
            finally:
                await page.close()
                await browser.close()

    @pytest.mark.asyncio
    async def test_no_results_page_returns_empty(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content('<main><p>No results found</p></main>')
                assert await _wait_for_listing_elements(page, 200, timeout_ms=10) == []
            finally:
                await page.close()
                await browser.close()

    @pytest.mark.asyncio
    async def test_consent_dialog_is_reported_without_automatic_acceptance(self):
        html = '<div role="dialog"><p>Before you continue to Google</p></div>'
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content(html)
                with pytest.raises(NavigationError, match="consent dialog"):
                    await _wait_for_listing_elements(page, 200, timeout_ms=10)
            finally:
                await page.close()
                await browser.close()

    @pytest.mark.asyncio
    async def test_access_restriction_is_reported_without_bypass(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content('<main>Unusual traffic from your network</main>')
                with pytest.raises(GoogleMapsBlockedError):
                    await _wait_for_listing_elements(page, 403, timeout_ms=10)
            finally:
                await page.close()
                await browser.close()

    @pytest.mark.asyncio
    async def test_results_wait_times_out_with_diagnostics(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content('<main>Loading map results</main>')
                with pytest.raises(NavigationError, match="bounded wait"):
                    await _wait_for_listing_elements(page, 200, timeout_ms=10)
            finally:
                await page.close()
                await browser.close()

    @pytest.mark.asyncio
    async def test_stop_signal_returns_partial_results_and_cleans_up(self):
        playwright, driver, browser, context, page = _browser_mocks()
        with patch("backend.scrapers.google_maps_scraper.async_playwright", return_value=playwright):
            results = await scrape_google_maps_browser("clinic", should_stop=lambda: True)
        assert results == []
        driver.stop.assert_awaited_once()
        browser.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_total_duration_timeout_cleans_up_driver(self):
        playwright, driver, browser, context, page = _browser_mocks()
        async def slow_goto(*args, **kwargs):
            await asyncio.sleep(1)
        page.goto.side_effect = slow_goto
        with patch("backend.scrapers.google_maps_scraper.async_playwright", return_value=playwright), \
             patch("backend.scrapers.google_maps_scraper.MAX_SCRAPE_SECONDS", 0.01):
            with pytest.raises(BrowserScraperError, match="maximum duration"):
                await scrape_google_maps_browser("clinic")
        page.close.assert_awaited_once()
        context.close.assert_awaited_once()
        browser.close.assert_awaited_once()
        driver.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_scroll_iteration_limit_is_hard_bounded(self):
        elements = [MagicMock() for _ in range(5)]
        for index, element in enumerate(elements):
            element.text_content = AsyncMock(return_value=f"Listing {index}")
        playwright, driver, browser, context, page = _browser_mocks(elements)
        with patch("backend.scrapers.google_maps_scraper.async_playwright", return_value=playwright), \
             patch("backend.scrapers.google_maps_scraper._extract_listing_details", new=AsyncMock(return_value=None)), \
             patch("backend.scrapers.google_maps_scraper.MAX_SCROLL_ITERATIONS", 2):
            await scrape_google_maps_browser("clinic")
        assert page.query_selector_all.await_count <= 4
        assert page.evaluate.await_count == 2
        driver.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_navigation_failure_still_closes_driver(self):
        playwright, driver, browser, context, page = _browser_mocks()
        page.goto.side_effect = RuntimeError("navigation failed")
        with patch("backend.scrapers.google_maps_scraper.async_playwright", return_value=playwright):
            with pytest.raises(NavigationError):
                await scrape_google_maps_browser("clinic")
        driver.stop.assert_awaited_once()
        browser.close.assert_awaited_once()


@pytest.mark.skipif(not PLAYWRIGHT_AVAILABLE, reason="Playwright not installed")
class TestBrowserNotInstalled:
    """Test graceful handling when Playwright is not installed."""
    
    @pytest.mark.asyncio
    async def test_error_when_playwright_not_available(self):
        """Raises error with helpful message when Playwright not installed."""
        with patch("backend.scrapers.google_maps_scraper.PLAYWRIGHT_AVAILABLE", False):
            with pytest.raises(BrowserScraperError) as exc_info:
                await scrape_google_maps_browser("test query")
            assert "not installed" in str(exc_info.value).lower()
            assert "playwright" in str(exc_info.value).lower()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

