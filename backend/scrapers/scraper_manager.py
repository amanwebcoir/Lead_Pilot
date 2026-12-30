"""
Lead Discovery Scraper Manager

Central dispatcher for the hybrid scraping system.
Handles manual source selection, automatic fallback, and unified error reporting.
"""

import asyncio
import logging
import os
import re
from typing import Callable, Literal, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


def _normalized(value: object) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _website_domain(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        host = urlsplit(raw if "://" in raw else f"//{raw}").hostname or ""
    except ValueError:
        return ""
    host = host.casefold().removeprefix("www.").rstrip(".")
    return host


def _record_keys(record: dict) -> set[str]:
    keys = set()
    place_id = _normalized(record.get("place_id"))
    domain = _website_domain(record.get("website"))
    phone = re.sub(r"\D+", "", str(record.get("phone") or ""))
    name = _normalized(record.get("business_name"))
    address = _normalized(record.get("address"))
    if place_id:
        keys.add(f"pid:{place_id}")
    if domain:
        keys.add(f"domain:{domain}")
    if phone:
        keys.add(f"phone:{phone}")
    if name and address:
        keys.add(f"name-address:{name}|{address}")
    return keys


def _safe_transient_reason(error: Exception) -> str:
    message = str(error).casefold()
    if "timeout" in message or "timed out" in message:
        return "timeout"
    if "connection" in message:
        return "connection error"
    if "429" in message or "rate limit" in message:
        return "rate limited (HTTP 429)"
    for status in (429, 500, 502, 503, 504):
        if str(status) in message:
            return f"HTTP {status}"
    return type(error).__name__


def _merge_records(records: list[dict]) -> list[dict]:
    """Merge matching records while retaining every populated field."""
    merged: list[dict] = []
    for record in records:
        combined = dict(record)
        keys = _record_keys(combined)
        matches = [index for index, existing in enumerate(merged) if keys & _record_keys(existing)]
        if not matches:
            merged.append(combined)
        else:
            index = matches[0]
            for other_index in matches:
                for field, value in merged[other_index].items():
                    if merged[index].get(field) in (None, "", 0, 0.0, [], {}) and value not in (None, "", 0, 0.0, [], {}):
                        merged[index][field] = value
            for field, value in combined.items():
                if merged[index].get(field) in (None, "", 0, 0.0, [], {}) and value not in (None, "", 0, 0.0, [], {}):
                    merged[index][field] = value
            for other_index in reversed(matches[1:]):
                for field, value in merged[other_index].items():
                    if merged[index].get(field) in (None, "", 0, 0.0, [], {}) and value not in (None, "", 0, 0.0, [], {}):
                        merged[index][field] = value
                merged.pop(other_index)
    return merged

# Import scrapers
from backend.scrapers.serper_scraper import (
    scrape_google_maps_serper,
    SerperTransientError,
    SerperAuthenticationError,
    SerperRequestError,
)

from backend.scrapers.google_maps_scraper import (
    scrape_google_maps_browser,
    GoogleMapsBlockedError,
    BrowserScraperError,
    PLAYWRIGHT_AVAILABLE,
)


class FallbackEvent:
    """Record of a fallback event for logging and UI display."""
    
    def __init__(
        self,
        primary_source: str,
        fallback_source: str,
        reason: str,
        error_message: str = "",
    ):
        self.primary_source = primary_source
        self.fallback_source = fallback_source
        self.reason = reason
        self.error_message = error_message
    
    def __str__(self) -> str:
        """Human-readable fallback message."""
        msg = f"{self.primary_source.upper()} failed: {self.reason}"
        if self.error_message:
            msg += f" ({self.error_message})"
        msg += f". Switching to {self.fallback_source.upper()}."
        return msg


def run_discovery(
    query: str,
    limit: int | None = 20,
    source: Literal["serper", "google_maps_browser"] = "serper",
    location: str = "",
    on_page: Callable[[list[dict]], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    job_id: int | None = None,
    fetch_all: bool = False,
) -> tuple[list[dict], Optional[FallbackEvent]]:
    """
    Unified lead discovery interface supporting multiple sources.
    
    Dispatches to the appropriate scraper based on source selection.
    Handles automatic fallback from Serper to Browser on transient errors.
    
    Args:
        query: Search query (required)
        limit: Target number of leads (default 20)
        source: Scraper source - "serper" or "google_maps_browser" (default "serper")
        location: Optional location context (for browser scraper)
        on_page: Optional callback called with batches
        should_stop: Optional callable to signal stop
        
    Returns:
        Tuple of (results, fallback_event)
        - results: List of lead dictionaries
        - fallback_event: FallbackEvent if fallback occurred, else None
        
    Raises:
        ValueError: Invalid source or parameters
        SerperAuthenticationError: Serper auth issue (don't fallback on this)
        SerperRequestError: Serper request issue (don't fallback on this)
        BrowserScraperError: Browser scraping error (only if no fallback available)
    """
    
    # Validate source
    if source not in ("serper", "google_maps_browser"):
        raise ValueError(f"Invalid source: {source}. Must be 'serper' or 'google_maps_browser'.")
    
    # Validate query and limit
    query = (query or "").strip()
    if not query:
        raise ValueError("Search query is required.")
    
    try:
        if fetch_all or limit is None or int(limit) <= 0:
            limit = None
        else:
            limit = int(limit)
    except (TypeError, ValueError) as e:
        raise ValueError(f"Invalid limit: {e}")
    
    fallback_event = None
    
    # SERPER MODE: Try Serper first, fallback to browser on transient errors
    if source == "serper":
        partial_results: list[dict] = []
        fallback_triggered = False

        def collect_serper_batch(batch: list[dict]) -> None:
            partial_results.extend(dict(item) for item in batch)
            if on_page:
                on_page(batch)
        
        try:
            # Try Serper
            logger.info("Starting Serper scrape source=serper job_id=%s limit=%s", job_id, limit)
            results = scrape_google_maps_serper(
                query=query,
                limit=limit,
                on_page=collect_serper_batch,
                should_stop=should_stop,
            )
            logger.info("Serper succeeded source=serper results=%s", len(results))
            return results, None
            
        except SerperAuthenticationError as e:
            # Auth error - configuration issue, don't fallback
            logger.error("Serper authentication failure source=serper job_id=%s status=%s; fallback=disabled", job_id, e.status_code)
            raise
            
        except SerperRequestError as e:
            # Request error - malformed request, don't fallback
            logger.error("Serper request failure source=serper job_id=%s status=%s; fallback=disabled", job_id, e.status_code)
            raise
            
        except SerperTransientError as e:
            # Transient error - eligible for fallback
            logger.warning("Serper transient failure source=serper job_id=%s status=%s category=%s; fallback=eligible", job_id, e.status_code, type(e).__name__)
            fallback_triggered = True
            error_str = _safe_transient_reason(e)
        
        except Exception as e:
            # Unexpected error - still try fallback if available
            logger.warning("Unexpected Serper failure source=serper job_id=%s category=%s; fallback=eligible", job_id, type(e).__name__)
            fallback_triggered = True
            error_str = type(e).__name__
        
        # Check if browser fallback is available
        if fallback_triggered:
            if not PLAYWRIGHT_AVAILABLE:
                logger.error("Serper failed and browser fallback not available (Playwright not installed)")
                raise BrowserScraperError(
                    "Serper failed and browser fallback not available. Install Playwright with: "
                    "pip install playwright && playwright install chromium"
                )
            
            # Trigger browser fallback
            fallback_event = FallbackEvent(
                primary_source="serper",
                fallback_source="google_maps_browser",
                reason="Serper API transient failure",
                error_message=error_str,
            )
            logger.info("Fallback decision source=serper destination=google_maps_browser job_id=%s reason=%s", job_id, error_str)
            
            # Run browser scraper
            try:
                results = asyncio.run(
                    scrape_google_maps_browser(
                        query=query,
                        limit=limit,
                        location=location,
                        on_page=on_page,
                        should_stop=should_stop,
                    )
                )
                combined = _merge_records(partial_results + results)
                logger.info("Browser fallback completed source=google_maps_browser job_id=%s serper_partial=%s combined=%s", job_id, len(partial_results), len(combined))
                return combined, fallback_event
                
            except GoogleMapsBlockedError as e:
                logger.error("Browser fallback blocked by Google Maps source=google_maps_browser job_id=%s; stopping safely", job_id)
                raise BrowserScraperError(str(e)) from e
                
            except BrowserScraperError as e:
                logger.error("Browser fallback failed source=google_maps_browser job_id=%s category=%s", job_id, type(e).__name__)
                raise
    
    # BROWSER MODE: Run browser directly, with gated Serper fallback
    elif source == "google_maps_browser":
        if not PLAYWRIGHT_AVAILABLE:
            raise BrowserScraperError(
                "Playwright is not installed. Install with: "
                "pip install playwright && playwright install chromium"
            )
        
        logger.info("Starting Google Maps Browser scrape source=google_maps_browser job_id=%s limit=%s", job_id, limit)
        serper_key = (os.getenv("SERPER_API_KEY") or "").strip()

        def _try_serper_fallback(reason: str, error_message: str) -> tuple[list[dict], FallbackEvent]:
            event = FallbackEvent(
                primary_source="google_maps_browser",
                fallback_source="serper",
                reason=reason,
                error_message=error_message,
            )
            logger.info(
                "Fallback decision source=google_maps_browser destination=serper job_id=%s reason=%s",
                job_id,
                reason,
            )
            fallback_results = scrape_google_maps_serper(
                query=query,
                limit=limit,
                on_page=on_page,
                should_stop=should_stop,
            )
            logger.info(
                "Serper fallback completed source=serper job_id=%s results=%s",
                job_id,
                len(fallback_results),
            )
            return fallback_results, event
        
        try:
            results = asyncio.run(
                scrape_google_maps_browser(
                    query=query,
                    limit=limit,
                    location=location,
                    on_page=on_page,
                    should_stop=should_stop,
                )
            )
            if not results and serper_key and not (should_stop and should_stop()):
                return _try_serper_fallback(
                    reason="Google Maps browser returned 0 results",
                    error_message="",
                )
            logger.info("Browser scrape succeeded source=google_maps_browser results=%s", len(results))
            return results, None
            
        except GoogleMapsBlockedError as e:
            logger.error("Google Maps blocked browser access source=google_maps_browser job_id=%s; stopping safely", job_id)
            if serper_key and not (should_stop and should_stop()):
                return _try_serper_fallback(
                    reason="Google Maps browser blocked",
                    error_message=type(e).__name__,
                )
            raise BrowserScraperError(str(e)) from e
            
        except BrowserScraperError as e:
            logger.error("Browser scrape failed source=google_maps_browser job_id=%s category=%s", job_id, type(e).__name__)
            if serper_key and not (should_stop and should_stop()):
                return _try_serper_fallback(
                    reason="Google Maps browser scraper failed",
                    error_message=type(e).__name__,
                )
            raise
    
    # Should not reach here
    raise ValueError(f"Unexpected source state: {source}")
