"""
Google Maps Serper API Scraper

Wraps the existing Serper.dev Maps API integration with enhanced error handling
and fallback support. Preserves all existing functionality and API contracts.
"""

import logging
import os
from typing import Callable

import requests

logger = logging.getLogger(__name__)

SERPER_MAPS_URL = "https://google.serper.dev/maps"
SERPER_MAX_ALL_PAGES = 15


# Custom Exceptions for Serper Scraper
class SerperScraperError(Exception):
    """Base exception for Serper scraper errors."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class SerperTransientError(SerperScraperError):
    """Transient Serper errors eligible for fallback (timeout, 5xx, 429)."""
    pass


class SerperAuthenticationError(SerperScraperError):
    """Authentication/authorization errors (401, 403) - configuration issue."""
    pass


class SerperRequestError(SerperScraperError):
    """Invalid request errors (400) - request problem."""
    pass


def _parse_place(place: dict) -> dict | None:
    """
    Parse a Serper place result into normalized lead format.
    
    Preserves the existing field mapping from backend/services/services.py.
    """
    name = (place.get("title") or "").strip()
    if not name:
        return None
    
    address = (place.get("address") or "").strip()
    phone = (place.get("phoneNumber") or "").strip()
    website = (place.get("website") or "").strip()
    category = (place.get("type") or "").strip()
    
    if not category:
        types = place.get("types") or []
        category = str(types[0]).strip() if types else ""
    
    place_id = str(place.get("placeId") or place.get("cid") or "").strip()
    
    try:
        rating = float(place.get("rating") or 0.0)
    except (TypeError, ValueError):
        rating = 0.0
    
    try:
        reviews = int(place.get("ratingCount") or 0)
    except (TypeError, ValueError):
        reviews = 0
    
    return {
        "business_name": name,
        "category": category,
        "phone": phone,
        "website": website,
        "address": address,
        "rating": rating,
        "reviews": reviews,
        "place_id": place_id,
        "source": "serper",
    }


def scrape_google_maps_serper(
    query: str,
    limit: int | None = 20,
    on_page: Callable[[list[dict]], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[dict]:
    """
    Scrape Google Maps places via Serper.dev Maps API.
    
    Preserves the exact signature and behaviour of the original
    scrape_google_maps() function in backend/services/services.py.
    
    Args:
        query: Google Maps search query (e.g., "Dental Clinic in Noida, India")
        limit: Target number of leads to retrieve (default 20)
        on_page: Optional callback called with batches of results
        
    Returns:
        List of normalized lead dictionaries
        
    Raises:
        SerperTransientError: Timeout, 5xx, or 429 errors (eligible for fallback)
        SerperAuthenticationError: 401/403 errors (configuration issue)
        SerperRequestError: 400 errors (invalid request)
        SerperScraperError: Other errors
    """
    
    # Validate API key
    key = (os.getenv("SERPER_API_KEY") or "").strip()
    if not key:
        raise SerperAuthenticationError(
            "SERPER_API_KEY missing in .env. Add it and restart the server."
        )
    
    # Validate query
    query = (query or "").strip()
    if not query:
        raise SerperRequestError("Google Maps search query is required.")
    
    # Validate limit (None or <= 0 means unbounded / all available up to safety cap)
    target: int | None
    if limit is None or int(limit) <= 0:
        target = None
        max_pages = SERPER_MAX_ALL_PAGES
    else:
        target = int(limit)
        max_pages = max(1, (target + 19) // 20 + 1)
    headers = {"X-API-KEY": key, "Content-Type": "application/json"}
    
    # Track seen places to avoid duplicates within this scrape job
    seen: set[str] = set()
    collected: list[dict] = []
    ll = ""  # Location latlong for pagination
    
    for page_num in range(1, max_pages + 1):
        if should_stop and should_stop():
            break
        if target is not None and len(collected) >= target:
            break
        
        payload: dict = {"q": query, "page": page_num}
        if ll:
            payload["ll"] = ll
        
        try:
            resp = requests.post(
                SERPER_MAPS_URL,
                headers=headers,
                json=payload,
                timeout=30
            )
        except requests.Timeout as e:
            raise SerperTransientError("Serper API request timed out") from e
        except requests.ConnectionError as e:
            raise SerperTransientError("Serper API connection failed") from e
        
        # Handle authentication errors
        if resp.status_code in (401, 403):
            raise SerperAuthenticationError(
                f"Invalid SERPER_API_KEY or unauthorized (HTTP {resp.status_code})",
                status_code=resp.status_code,
            )
        
        # Handle request errors
        if resp.status_code == 400:
            raise SerperRequestError(
                f"Invalid Serper request (HTTP {resp.status_code})",
                status_code=resp.status_code,
            )
        
        # Handle transient errors (5xx, 429)
        if resp.status_code == 429:
            raise SerperTransientError(
                "Serper API rate limited (HTTP 429)",
                status_code=429,
            )
        
        if resp.status_code >= 500:
            raise SerperTransientError(
                f"Serper API server error (HTTP {resp.status_code})",
                status_code=resp.status_code,
            )
        
        # Raise for other non-2xx status codes
        if resp.status_code >= 400:
            raise SerperScraperError(
                f"Serper API error (HTTP {resp.status_code})",
                status_code=resp.status_code,
            )
        
        try:
            data = resp.json()
        except Exception as e:
            raise SerperScraperError(f"Invalid Serper API response (JSON parsing): {e}") from e
        
        # Update location coordinates whenever present for subsequent pages
        new_ll = (data.get("ll") or "").strip()
        if new_ll:
            ll = new_ll
        
        # Extract places from response
        raw_places = data.get("places") or []
        if not raw_places:
            # Empty response on this page - stop pagination
            break
        
        page_batch: list[dict] = []
        
        for raw in raw_places:
            if should_stop and should_stop():
                break
            item = _parse_place(raw)
            if not item:
                continue
            
            # Deduplicate within this scrape job
            dedupe_key = (
                f"pid:{item['place_id']}"
                if item["place_id"]
                else f"na:{item['business_name'].lower()}|{item['address'].lower()}"
            )
            
            if dedupe_key in seen:
                continue
            
            seen.add(dedupe_key)
            collected.append(item)
            page_batch.append(item)
            
            if target is not None and len(collected) >= target:
                break
        
        # Call on_page callback with this batch
        if page_batch and on_page:
            try:
                on_page(page_batch)
            except Exception as e:
                logger.warning("Serper page callback failed category=%s", type(e).__name__)
        
        # Stop if no items were added this page
        if not page_batch:
            break
    
    return collected
