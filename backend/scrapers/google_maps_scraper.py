"""
Google Maps Playwright Browser Scraper

Implements Google Maps lead discovery through browser automation using Playwright.
No stealth evasion, no proxy rotation, no CAPTCHA bypass.
Respects Google Maps access policies and stops on blocking restrictions.
"""

import asyncio
import logging
import re
import time
from typing import Callable, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)
MAX_SCROLL_ITERATIONS = 40
MAX_SCRAPE_SECONDS = 180
RESULTS_WAIT_MS = 10000
RESULTS_CONTAINER_SELECTOR = '[role="feed"]'
LISTING_SELECTOR = '[role="feed"] [role="article"]'

# Try to import playwright - will fail gracefully if not installed
try:
    from playwright.async_api import async_playwright, Browser, Page, BrowserContext
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False
    Browser = None
    Page = None
    BrowserContext = None


class BrowserScraperError(Exception):
    """Base exception for browser scraper errors."""
    pass


class GoogleMapsBlockedError(BrowserScraperError):
    """Google Maps is blocking access (CAPTCHA, etc)."""
    pass


class BrowserLaunchError(BrowserScraperError):
    """Failed to launch browser."""
    pass


class NavigationError(BrowserScraperError):
    """Failed to navigate to Google Maps."""
    pass


def _normalize_phone(phone: str) -> str:
    """Normalize phone number by removing extra spaces."""
    return " ".join(phone.split()) if phone else ""


def _extract_place_id_from_url(url: str) -> str:
    """
    Extract Google Maps place ID from URL.
    
    Handles formats like:
    - https://www.google.com/maps/place/.../@...,0x...,17z/data=...!8m2!3m1!1e3!4m7!3m6!1s0x...:0x...!8m2!3d...!4d...!16s%2Fg%2F...
    - Extracts the last component after 'place/'
    """
    if not url:
        return ""
    
    # Try to extract from place/NAME/...@coordinates format
    try:
        # Extract part after /place/ and before the next /
        match = re.search(r'/place/([^/@]+)/', url)
        if match:
            place_part = match.group(1)
            # URL decode the common encoding
            place_part = place_part.replace('%20', ' ')
            return place_part[:100]  # Limit length
    except Exception:
        pass
    
    return ""


def _sanitize_text(text: str) -> str:
    """Clean and normalize extracted text."""
    if not text:
        return ""
    # Remove extra whitespace
    text = " ".join(text.split())
    # Remove common noise
    text = text.strip()
    return text[:500]  # Limit length


async def _inspect_page_state(page: Page, navigation_status: int | None, wait_ms: int) -> dict:
    """Collect bounded page diagnostics without logging page body or listing values."""
    try:
        body_text = await page.locator("body").inner_text(timeout=1500)
    except Exception:
        body_text = ""
    normalized_body = (body_text or "").casefold()
    consent_markers = (
        "before you continue to google",
        "accept all",
        "reject all",
        "cookie consent",
        "consent.google.com",
    )
    restriction_markers = (
        "unusual traffic",
        "access denied",
        "automated queries",
    )
    captcha_markers = ("captcha", "not a robot", "verify you are human")
    no_results_markers = (
        "no results",
        "couldn't find",
        "could not find",
        "no places found",
        "try searching for something else",
    )
    try:
        title = _sanitize_text(await page.title())
    except Exception:
        title = ""
    try:
        dialog_texts = await page.locator('[role="dialog"]').all_text_contents()
    except Exception:
        dialog_texts = []
    try:
        final_url = str(page.url or "")[:500]
    except Exception:
        final_url = ""
    try:
        results_container = await page.query_selector(RESULTS_CONTAINER_SELECTOR)
        listing_elements = await page.query_selector_all(LISTING_SELECTOR)
    except Exception:
        results_container = None
        listing_elements = []

    state = {
        "final_url": final_url,
        "title": title,
        "navigation_status": navigation_status,
        "results_container": results_container is not None,
        "listing_count": len(listing_elements),
        "consent_dialog": any(marker in normalized_body for marker in consent_markers)
        or any(marker in str(dialog).casefold() for dialog in dialog_texts for marker in consent_markers),
        "access_restriction": navigation_status in (401, 403, 429)
        or any(marker in normalized_body or marker in title.casefold() for marker in restriction_markers),
        "captcha_detected": any(marker in normalized_body or marker in title.casefold() for marker in captcha_markers),
        "no_results": any(marker in normalized_body for marker in no_results_markers),
        "wait_ms": wait_ms,
        "listing_elements": listing_elements,
    }
    logger.debug(
        "Google Maps page diagnostic final_url=%r title=%r navigation_status=%s "
        "results_container=%s listing_count=%s consent_dialog=%s access_restriction=%s "
        "captcha_detected=%s no_results=%s results_wait_ms=%s",
        state["final_url"],
        state["title"],
        state["navigation_status"],
        state["results_container"],
        state["listing_count"],
        state["consent_dialog"],
        state["access_restriction"],
        state["captcha_detected"],
        state["no_results"],
        state["wait_ms"],
    )
    return state


async def _wait_for_listing_elements(
    page: Page,
    navigation_status: int | None,
    should_stop: Callable[[], bool] | None = None,
    timeout_ms: int = RESULTS_WAIT_MS,
) -> list:
    """Poll the verified feed/article selectors until results, stop, or deadline."""
    wait_started = time.monotonic()
    deadline = wait_started + max(0, timeout_ms) / 1000
    listing_elements = []
    while True:
        if should_stop and should_stop():
            break
        try:
            listing_elements = await page.query_selector_all(LISTING_SELECTOR)
        except Exception as exc:
            logger.warning("Google Maps result query failed category=%s", type(exc).__name__)
            break
        if listing_elements or time.monotonic() >= deadline:
            break
        await asyncio.sleep(min(0.25, max(0, deadline - time.monotonic())))

    wait_ms = int((time.monotonic() - wait_started) * 1000)
    state = await _inspect_page_state(page, navigation_status, wait_ms)
    if state["access_restriction"] or state["captcha_detected"]:
        raise GoogleMapsBlockedError("Google Maps reported an access restriction; scraping stopped.")
    if state["consent_dialog"]:
        raise NavigationError("Google Maps is showing a consent dialog; scraping stopped for manual review.")
    if should_stop and should_stop():
        return []
    if listing_elements:
        return listing_elements
    if state["no_results"]:
        logger.info("Google Maps returned a valid no-results page; source=google_maps_browser")
        return []
    raise NavigationError("Google Maps result cards did not load before the bounded wait expired.")


async def _extract_listing_details(page: Page, listing_element) -> dict | None:
    """
    Extract details from a single listing element.
    
    Args:
        page: Playwright Page object
        listing_element: The listing div element
        
    Returns:
        Dictionary with extracted lead data or None if extraction fails
    """
    try:
        # Current Maps result cards expose a semantic article and .qBF1Pd name.
        name_elem = None
        try:
            name_elem = await listing_element.query_selector(".qBF1Pd")
            if name_elem:
                name = await name_elem.text_content()
                name = _sanitize_text(name)
            else:
                name_link = await listing_element.query_selector("a.hfpxzc[aria-label]")
                name = _sanitize_text(await name_link.get_attribute("aria-label")) if name_link else ""
        except Exception as e:
            logger.debug("Could not extract name category=%s", type(e).__name__)
            name = ""
        
        if not name:
            return None
        
        # Result cards expose summary rows in .W4Efsd. Prefer a row with
        # address-like content and no review-count marker; keep it optional.
        address = ""
        try:
            address_candidates = []
            rows = await listing_element.query_selector_all(".W4Efsd")
            for row in rows:
                text = _sanitize_text(await row.text_content())
                if not text or len(text) < 5:
                    continue
                lower_text = text.casefold()
                if re.match(r"^(open|closed|opens|closes)\b", lower_text):
                    continue
                address_pattern = re.compile(
                    r"\b(street|road|avenue|lane|blvd|highway|marg|nagar|colony)\b", re.IGNORECASE
                )
                parts = await row.query_selector_all("span")
                address_part = ""
                for part in parts:
                    part_text = _sanitize_text(await part.text_content())
                    if address_pattern.search(part_text) or (
                        "," in part_text and re.search(r"\d", part_text)
                    ):
                        address_part = part_text
                        break
                address_like = bool(address_pattern.search(text) or ("," in text and re.search(r"\d", text)))
                if address_part or address_like:
                    has_review_marker = bool(await row.query_selector(".UsdlK"))
                    address_candidates.append((has_review_marker, address_part or text))
            if address_candidates:
                address = next((text for has_review, text in address_candidates if not has_review), address_candidates[0][1])
        except Exception as e:
            logger.debug("Could not extract address category=%s", type(e).__name__)
        
        # Extract phone number
        phone = ""
        try:
            phone_link = await listing_element.query_selector('a[href^="tel:"]')
            if phone_link:
                phone_href = await phone_link.get_attribute("href")
                if phone_href and phone_href.startswith("tel:"):
                    phone = phone_href[4:]  # Remove 'tel:' prefix
                    phone = _normalize_phone(phone)
        except Exception as e:
            logger.debug("Could not extract phone category=%s", type(e).__name__)
        
        # Extract website
        website = ""
        try:
            # Verified in the current result-card DOM: a.lcr4fd is the Website action.
            links = await listing_element.query_selector_all('a.lcr4fd[href^="http"]')
            for link in links:
                href = await link.get_attribute("href")
                if href and href.startswith("http") and "google" not in href.lower():
                    website = href[:500]  # Limit length
                    break
        except Exception as e:
            logger.debug("Could not extract website category=%s", type(e).__name__)
        
        # Extract rating
        rating = 0.0
        reviews = 0
        try:
            rating_elem = await listing_element.query_selector('span[role="img"][aria-label*="stars"]')
            if rating_elem:
                aria_label = await rating_elem.get_attribute("aria-label")
                if aria_label:
                    # Parse "4.5 stars" format
                    match = re.search(r'([\d.]+)\s*stars?', aria_label)
                    if match:
                        rating = float(match.group(1))
                    
                    # Try to extract review count
                    match = re.search(r"([\d,]+)\s*reviews?", aria_label, re.IGNORECASE)
                    if match:
                        reviews = int(match.group(1).replace(",", ""))
            if not reviews:
                review_elem = await listing_element.query_selector(".UsdlK")
                if review_elem:
                    review_text = await review_elem.text_content() or ""
                    match = re.search(r"([\d,]+)", review_text)
                    if match:
                        reviews = int(match.group(1).replace(",", ""))
        except Exception as e:
            logger.debug("Could not extract rating category=%s", type(e).__name__)
        
        # Try to get the Google Maps place URL and extract place ID
        place_id = ""
        try:
            # Look for the link that opens the place details
            place_link = await listing_element.query_selector("a[href*='/maps/place']")
            if place_link:
                href = await place_link.get_attribute("href")
                if href:
                    place_id = _extract_place_id_from_url(href)
        except Exception as e:
            logger.debug("Could not extract place ID category=%s", type(e).__name__)
        
        # Build result
        result = {
            "business_name": name,
            "address": address,
            "phone": phone,
            "website": website,
            "rating": rating,
            "reviews": reviews,
            "place_id": place_id,
            "category": "",  # Browser automation doesn't easily extract category
            "source": "google_maps_browser",
        }
        
        return result
        
    except Exception as e:
        logger.debug("Listing detail extraction failed category=%s", type(e).__name__)
        return None


async def _scroll_results_feed(page: Page) -> dict:
    """Scroll the Google Maps results feed and return movement / end-of-list state."""
    return await page.evaluate(
        """({ feedSelector, articleSelector }) => {
            const feed = document.querySelector(feedSelector);
            if (!feed) {
                return { found: false, moved: false, reachedEnd: false, scrollTop: 0, scrollHeight: 0 };
            }
            const beforeTop = feed.scrollTop;
            const beforeHeight = feed.scrollHeight;
            feed.scrollTop = feed.scrollHeight;
            let moved = feed.scrollTop > beforeTop || feed.scrollHeight > beforeHeight;
            if (!moved) {
                const articles = feed.querySelectorAll(articleSelector);
                if (articles.length > 0) {
                    const lastArticle = articles[articles.length - 1];
                    lastArticle.scrollIntoView({ block: 'end', behavior: 'instant' });
                    moved = feed.scrollTop > beforeTop || feed.scrollHeight > beforeHeight;
                }
            }
            const feedText = (feed.innerText || '').toLowerCase();
            const reachedEnd = (
                feedText.includes("you've reached the end of the list") ||
                feedText.includes("reached the end of the list")
            );
            return {
                found: true,
                moved,
                reachedEnd,
                scrollTop: feed.scrollTop,
                scrollHeight: feed.scrollHeight,
            };
        }""",
        {"feedSelector": RESULTS_CONTAINER_SELECTOR, "articleSelector": LISTING_SELECTOR},
    )


async def scrape_google_maps_browser(
    query: str,
    limit: int | None = 20,
    location: str = "",
    on_page: Callable[[list[dict]], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[dict]:
    """Run one browser scrape under a hard wall-clock deadline."""
    try:
        return await asyncio.wait_for(
            _scrape_google_maps_browser_impl(
                query=query,
                limit=limit,
                location=location,
                on_page=on_page,
                should_stop=should_stop,
            ),
            timeout=MAX_SCRAPE_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        raise BrowserScraperError("Scrape exceeded the maximum duration limit.") from exc


async def _scrape_google_maps_browser_impl(
    query: str,
    limit: int | None = 20,
    location: str = "",
    on_page: Callable[[list[dict]], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[dict]:
    """
    Scrape Google Maps using Playwright browser automation.
    
    Args:
        query: Search query (e.g., "Dental Clinic")
        limit: Target number of results to retrieve (default 20)
        location: Optional location context (e.g., "Noida, India")
        on_page: Optional callback called with batches of results
        should_stop: Optional callable that returns True to stop scraping
        
    Returns:
        List of normalized lead dictionaries
        
    Raises:
        BrowserLaunchError: Failed to launch browser
        NavigationError: Failed to navigate to Google Maps
        GoogleMapsBlockedError: Google Maps is blocking access
        BrowserScraperError: Other browser scraping errors
    """
    
    if not PLAYWRIGHT_AVAILABLE:
        raise BrowserScraperError(
            "Playwright is not installed. Install with: pip install playwright && "
            "playwright install chromium"
        )
    
    # Validate inputs
    query = (query or "").strip()
    if not query:
        raise BrowserScraperError("Search query is required.")
    
    target: int | None
    if limit is None or int(limit) <= 0:
        target = None
    else:
        target = int(limit)
    
    # Build the Google Maps search URL
    search_query = query
    if location:
        search_query = f"{query} {location}".strip()
    
    # URL-encode the search query
    maps_url = f"https://www.google.com/maps/search/{search_query.replace(' ', '+')}"
    
    browser = None
    context = None
    page = None
    playwright_driver = None
    collected = []
    seen_names = set()  # Track deduplicated listings within this job
    started_at = time.monotonic()
    
    try:
        # Launch browser
        try:
            playwright_driver = await async_playwright().start()
            browser = await playwright_driver.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",  # Prevent OOM on small instances
                ],
            )
        except Exception as e:
            raise BrowserLaunchError(f"Failed to launch browser ({type(e).__name__})") from e
        
        # Create page with timeout
        try:
            context = await browser.new_context()
            page = await context.new_page()
            page.set_default_navigation_timeout(30000)  # 30 seconds
            page.set_default_timeout(10000)  # 10 seconds for other operations
        except Exception as e:
            raise BrowserLaunchError(f"Failed to create page ({type(e).__name__})") from e
        
        # Navigate to Google Maps
        navigation_status = None
        try:
            response = await page.goto(maps_url, wait_until="domcontentloaded", timeout=30000)
            navigation_status = response.status if response else None
        except Exception as e:
            await _inspect_page_state(page, navigation_status, 0)
            raise NavigationError(f"Failed to navigate to Google Maps ({type(e).__name__})") from e
        
        listing_elements = await _wait_for_listing_elements(
            page,
            navigation_status=navigation_status,
            should_stop=should_stop,
        )
        if not listing_elements:
            return []
        
        # Extract listings
        last_scroll_count = 0
        no_new_items_count = 0
        max_no_new_items = 5  # Stop if no new items after 5 scroll attempts
        
        scroll_iteration = 0
        while (target is None or len(collected) < target) and scroll_iteration < MAX_SCROLL_ITERATIONS:
            if time.monotonic() - started_at >= MAX_SCRAPE_SECONDS:
                logger.info("Browser scrape reached elapsed-time limit; stopping safely")
                break
            # Check stop signal
            if should_stop and should_stop():
                logger.info(f"Scraping stopped by signal after {len(collected)} listings")
                break
            
            # Get all current listings
            try:
                listing_elements = await page.query_selector_all(LISTING_SELECTOR)
            except Exception as e:
                logger.warning("Could not query browser listings category=%s", type(e).__name__)
                break
            
            # Extract details from new listings
            batch = []
            for idx, elem in enumerate(listing_elements):
                if time.monotonic() - started_at >= MAX_SCRAPE_SECONDS:
                    break
                if should_stop and should_stop():
                    break
                if target is not None and len(collected) >= target:
                    break
                
                try:
                    # Try to get a unique key (name + partial address)
                    text = await elem.text_content()
                    if not text:
                        continue
                    
                    # Skip if we've likely seen this before
                    text_key = text[:50]  # Use first 50 chars as key
                    if text_key in seen_names:
                        continue
                    seen_names.add(text_key)
                    
                    # Extract listing details
                    listing = await _extract_listing_details(page, elem)
                    if listing and listing["business_name"]:
                        collected.append(listing)
                        batch.append(listing)
                        
                        if target is not None and len(collected) >= target:
                            break
                            
                except Exception as e:
                    logger.debug("Browser listing extraction failed index=%s category=%s", idx, type(e).__name__)
                    continue
            
            # Call batch callback
            if batch and on_page:
                try:
                    on_page(batch)
                except Exception as e:
                    logger.warning("Browser batch callback failed category=%s", type(e).__name__)
            
            # Check if we got new items
            if len(listing_elements) == last_scroll_count:
                no_new_items_count += 1
                if no_new_items_count >= max_no_new_items:
                    logger.info(f"No new listings found after {max_no_new_items} scroll attempts")
                    break
            else:
                no_new_items_count = 0
                last_scroll_count = len(listing_elements)
            
            # Scroll results panel to load more listings
            try:
                scroll_iteration += 1
                scroll_state = await _scroll_results_feed(page)
                if scroll_state.get("reachedEnd") and not scroll_state.get("moved") and no_new_items_count >= 1:
                    logger.info("Reached end of Google Maps results list")
                    break
                # Wait a bit for new items to load
                await asyncio.sleep(1.5)
            except Exception as e:
                logger.debug("Browser scrolling failed category=%s", type(e).__name__)
                break
        
        return collected
        
    except GoogleMapsBlockedError:
        raise  # Re-raise blocking errors
    except (BrowserLaunchError, NavigationError):
        raise  # Re-raise specific errors
    except Exception as e:
        raise BrowserScraperError(f"Unexpected error during scraping: {e}") from e
        
    finally:
        # Clean up browser resources
        cleanup_errors = []
        try:
            if page:
                await page.close()
        except Exception as e:
            cleanup_errors.append(f"page.close:{type(e).__name__}")
        
        try:
            if context:
                await context.close()
        except Exception as e:
            cleanup_errors.append(f"context.close:{type(e).__name__}")
        
        try:
            if browser:
                await browser.close()
        except Exception as e:
            cleanup_errors.append(f"browser.close:{type(e).__name__}")

        try:
            if playwright_driver:
                await playwright_driver.stop()
        except Exception as e:
            cleanup_errors.append(f"playwright.stop:{type(e).__name__}")
        
        if cleanup_errors:
            logger.warning("Browser cleanup errors categories=%s", ",".join(cleanup_errors))
