"""
LeadPilot Lead Discovery Scrapers

This module contains multiple lead discovery engines:
- serper_scraper: Google Maps Serper API integration
- google_maps_scraper: Google Maps Playwright browser automation (Phase 2)
- scraper_manager: Source dispatcher with fallback support (Phase 3)
"""

from backend.scrapers.serper_scraper import (
    scrape_google_maps_serper,
    SerperTransientError,
    SerperAuthenticationError,
    SerperRequestError,
)

from backend.scrapers.scraper_manager import (
    run_discovery,
    FallbackEvent,
)

__all__ = [
    "scrape_google_maps_serper",
    "run_discovery",
    "FallbackEvent",
    "SerperTransientError",
    "SerperAuthenticationError",
    "SerperRequestError",
]
